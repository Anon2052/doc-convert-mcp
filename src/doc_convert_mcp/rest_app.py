"""Combined ASGI app: REST API + FastMCP (streamable HTTP) + /health.

Run with:  uvicorn doc_convert_mcp.rest_app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import collections
import ipaddress
import json
import logging
import os
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from starlette.datastructures import UploadFile
from starlette.responses import FileResponse, Response
from starlette.routing import Route

from . import __version__
from .billing import (
    create_checkout_session,
    get_subscriber_credit_usage,
    handle_stripe_webhook,
    issue_key_for_session,
    stripe_effective_enabled,
    subscriber_key_valid,
)
from .converters import (
    MAX_FILE_BYTES,
    ConversionError,
    convert_document,
    ocr_image,
    parse_spreadsheet,
    pdf_to_markdown,
)
from .converters import url_to_clean_text as _url_to_clean_text
from .errors import hinted, transport_error_rewrite
from .legal_docs import PRIVACY_POLICY, REFUND_POLICY, SUPPORT_PAGE, TERMS_OF_SERVICE
from .mcp_server import TOOL_SERVERS, mcp
from .x402 import (
    X402PaymentMiddleware,
    build_discovery_manifest,
    warn_if_payments_misconfigured,
    x402_effective_enabled,
)

log = logging.getLogger("doc_convert_mcp")

DEFAULT_RATE_LIMIT = os.environ.get("RATE_LIMIT", "60/minute")

# --- MCP transport security (MCPize B-grade fix, 2026-12-08) ---------------
# The MCP streamable-HTTP spec requires servers to validate the Origin
# header (DNS-rebinding defense). FastMCP only enforces Host/Origin checks
# when host_origin_protection is enabled with allowlists; without them the
# checks are disabled. Defaults cover every host this service is
# legitimately reached by (canonical CF hostname, the Render hostname
# that stale directory listings still point at, and local dev/test
# hosts). Absent Origin always passes (server-side MCP clients send
# none); a present Origin must match the allowlist. Both lists are
# env-overridable (comma-separated) so a new checker/client origin can
# be admitted without a code change.
_DEFAULT_MCP_ALLOWED_HOSTS = (
    "convert.ioconnex.dev",
    "doc-convert-mcp.onrender.com",
    "localhost:*",
    "127.0.0.1:*",
    "testserver",
)
_DEFAULT_MCP_ALLOWED_ORIGINS = (
    "https://ioconnex.dev",
    "https://convert.ioconnex.dev",
    "http://localhost:*",
    "https://localhost:*",
    "http://127.0.0.1:*",
    "https://127.0.0.1:*",
)


def _env_list(name: str, default: tuple[str, ...]) -> list[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def mcp_allowed_hosts() -> list[str]:
    return _env_list("MCP_ALLOWED_HOSTS", _DEFAULT_MCP_ALLOWED_HOSTS)


def mcp_allowed_origins() -> list[str]:
    return _env_list("MCP_ALLOWED_ORIGINS", _DEFAULT_MCP_ALLOWED_ORIGINS)


def jsonrpc_error_response(
    status_code: int, code: int, message: str, data: dict | None = None
) -> JSONResponse:
    """JSON-RPC 2.0 error envelope for errors raised on the /mcp surface.

    Middleware errors (rate limit, payment-layer 429/503) must speak
    JSON-RPC on /mcp or spec-strict clients and conformance checkers
    score them as malformed. REST paths keep their REST error shapes.
    """
    error: dict = {"code": code, "message": message}
    if data:
        error["data"] = data
    return JSONResponse(
        status_code=status_code,
        content={"jsonrpc": "2.0", "id": None, "error": error},
    )


MAX_UPLOAD_BYTES = 30 * 1024 * 1024  # 30 MB — matches the 25 MB file cap + headroom (H-4)


# Cloudflare edge IP ranges, hardcoded 2026-10-01 from
# https://www.cloudflare.com/ips-v4 and https://www.cloudflare.com/ips-v6.
# Refresh these if Cloudflare publishes an update; stale ranges would
# silently disable the CF-Connecting-IP fast path in _client_ip_from_scope.
_CLOUDFLARE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        # IPv4
        "173.245.48.0/20",
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "141.101.64.0/18",
        "108.162.192.0/18",
        "190.93.240.0/20",
        "188.114.96.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "162.158.0.0/15",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "172.64.0.0/13",
        "131.0.72.0/22",
        # IPv6
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)


def _peer_is_cloudflare(peer: str) -> bool:
    """True when the direct TCP peer is a Cloudflare edge IP."""
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(addr in net for net in _CLOUDFLARE_NETWORKS)


def _client_ip_from_scope(scope) -> str:  # noqa: ANN001, ANN202
    """Proxy-aware client IP for rate limiting (M-3).

    The X-Forwarded-For first entry is trusted ONLY when the direct TCP peer
    is a non-global address (i.e. we are behind Render's load balancer or
    another proxy). A client connecting directly always has a global peer
    address, so a spoofed XFF from a direct connection is ignored.

    When the direct TCP peer is a Cloudflare edge IP (the domain is proxied
    through Cloudflare), CF-Connecting-IP is trusted instead — spoof-proof,
    because the header is honored only for verifiably Cloudflare peers.
    """
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])
    }
    client = scope.get("client")
    peer = client[0] if client else ""
    if _peer_is_cloudflare(peer):
        # Proxied through Cloudflare: CF-Connecting-IP carries the real
        # client IP. The header is honored ONLY when the TCP peer is
        # verifiably a Cloudflare edge IP, so spoofing from any other
        # peer is impossible.
        cf_ip = headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            try:
                ipaddress.ip_address(cf_ip)
                return cf_ip
            except ValueError:
                pass  # garbage header: fall through to existing logic
    try:
        behind_proxy = not ipaddress.ip_address(peer).is_global
    except ValueError:
        # Unparseable peer (e.g. TestClient's "testclient"): a test harness
        # with no real TCP peer — trust XFF as before. A real direct client
        # always presents a parseable global IP, so spoofing stays blocked.
        behind_proxy = True
    if behind_proxy:
        first = headers.get("x-forwarded-for", "").split(",")[0].strip()
        if first:
            try:
                ipaddress.ip_address(first)
                return first
            except ValueError:
                pass  # garbage XFF value: fall through to the peer
    return peer or "unknown"


def _rate_limit_key(request: Request) -> str:
    """slowapi key_func: one bucket per real client IP (M-3)."""
    return _client_ip_from_scope(request.scope)


def _mcp_scope_key(scope) -> str:  # noqa: ANN001, ANN202
    """Key func for the MCP rate-limit wrapper (takes the raw ASGI scope)."""
    return _client_ip_from_scope(scope)


def _parse_per_minute(limit: str) -> int:
    """Parse a slowapi-style limit string ('60/minute') to requests/minute."""
    try:
        count_raw, _, per = limit.strip().partition("/")
        count = int(count_raw)
        factor = {"second": 60, "minute": 1, "hour": 1 / 60, "day": 1 / 1440}.get(
            (per or "minute").strip().lower()
        )
        if factor is None or count <= 0:
            raise ValueError
        return max(1, int(count * factor))
    except (ValueError, AttributeError):
        log.warning("Unparseable RATE_LIMIT=%r; MCP limit defaulting to 60/minute", limit)
        return 60


class _McpRateLimitMiddleware:
    """Per-IP sliding-window rate limiter for the mounted MCP sub-app (H-5).

    SlowAPI's default_limits cannot see through a Starlette Mount (a Mount
    has no ``endpoint`` attribute, so SlowAPI's middleware exempts it),
    which left /mcp/* completely unthrottled. This pure-ASGI wrapper applies
    the same per-minute budget around the MCP app, covering both the /mcp/*
    mount and the bare-/mcp route.
    """

    def __init__(self, app, per_minute: int, key_func) -> None:  # noqa: ANN001, ANN204
        self._app = app
        self._per_minute = per_minute
        self._key_func = key_func
        self._hits: dict[str, collections.deque[float]] = {}
        self._lock = threading.Lock()

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001, ANN202
        if scope.get("type") == "http":
            key = self._key_func(scope)
            now = time.monotonic()
            cutoff = now - 60.0
            with self._lock:
                dq = self._hits.get(key)
                if dq is None:
                    dq = self._hits[key] = collections.deque()
                while dq and dq[0] <= cutoff:
                    dq.popleft()
                over = len(dq) >= self._per_minute
                if not over:
                    dq.append(now)
                if len(self._hits) > 20000:  # memory hygiene
                    self._hits = {k: v for k, v in self._hits.items() if v}
            if over:
                resp = jsonrpc_error_response(
                    429,
                    -32000,
                    "Rate limited: too many requests, slow down.",
                    data={"reason": "rate_limited", "retry_after_seconds": 60},
                )
                resp.headers["Retry-After"] = "60"
                await resp(scope, receive, send)
                return
        await self._app(scope, receive, send)


class _HstsMiddleware:
    """Strict-Transport-Security on every HTTP response.

    Pure ASGI, added outermost in create_app so 402 challenges and
    middleware-generated errors carry it too, not just route
    responses. No includeSubDomains: this host is itself a subdomain
    (convert.ioconnex.dev) and must not pin its siblings.
    """

    _VALUE = b"max-age=31536000"

    def __init__(self, app) -> None:  # noqa: ANN001, ANN204
        self._app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001, ANN202
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        async def send_with_hsts(message) -> None:  # noqa: ANN001, ANN202
            if message.get("type") == "http.response.start":
                headers = message.setdefault("headers", [])
                if not any(k.lower() == b"strict-transport-security" for k, _ in headers):
                    headers.append((b"strict-transport-security", self._VALUE))
            await send(message)

        await self._app(scope, receive, send_with_hsts)


class _UploadSizeLimitMiddleware:
    """Reject oversized request bodies before the app buffers them (H-4).

    FastAPI's UploadFile spools to memory/disk per request; a 10GB declared
    Content-Length on /convert/* would tie up workers for minutes. This
    pure-ASGI middleware 413s any /convert/* or /paid/convert/* POST whose
    declared Content-Length exceeds MAX_UPLOAD_BYTES (multipart uploads
    and JSON base64 bodies alike). Chunked bodies with no Content-Length
    are caught by the running totals in _read_upload_capped /
    _read_body_capped.
    """

    def __init__(self, app) -> None:  # noqa: ANN001, ANN204
        self._app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001, ANN202
        if scope.get("type") == "http" and scope.get("method") == "POST":
            path = scope.get("path", "")
            if path.startswith(("/convert/", "/paid/convert/")):
                headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in scope.get("headers", [])
                }
                try:
                    declared = int(headers.get("content-length", "0"))
                except ValueError:
                    declared = 0
                if declared > MAX_UPLOAD_BYTES:
                    resp = JSONResponse(
                        status_code=413,
                        content={
                            "error": "upload_too_large",
                            "message": f"Upload exceeds the {MAX_UPLOAD_BYTES} byte limit.",
                        },
                    )
                    await resp(scope, receive, send)
                    return
        await self._app(scope, receive, send)


async def _read_upload_capped(file: UploadFile, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
    """Read an UploadFile in chunks with a running size cap (H-4).

    Starlette's UploadFile.spool_max_size only spills to disk — it does not
    cap total size. A single `await file.read()` on a chunked (no
    Content-Length) upload would buffer an unbounded body into RAM.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ConversionError(f"upload: {total} bytes exceeds {max_bytes} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


# --- JSON alternative bodies for the conversion routes ----------------------
# Directory canary checkers (PayAPI et al.) execute the bazaar example body
# verbatim; a multipart example can only name a file, never carry its
# bytes, so the declared examples are JSON bodies with base64 payloads
# ({"pdf_base64": ...}, {"image_base64": ..., "lang": "eng"},
# {"file_base64": ..., "filename": ...}). The routes therefore dispatch
# on Content-Type: multipart/form-data keeps the original `file` upload
# path byte-for-byte, application/json decodes the base64 field. Errors
# raise ConversionError with a Hint:, so both surfaces answer the same
# structured 422 shape as a corrupt upload.


async def _read_body_capped(request: Request, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
    """Stream a request body with a running size cap (chunked-body twin of
    _read_upload_capped; declared lengths are 413'd by the middleware)."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise ConversionError(
                hinted(
                    f"request body: {total} bytes exceeds {max_bytes} byte limit",
                    "inputs are limited to 25 MB decoded; split the file or "
                    "convert a smaller excerpt",
                )
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _json_body(request: Request, label: str, example: str) -> dict:
    raw = await _read_body_capped(request)
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ConversionError(
            hinted(
                f"{label}: invalid JSON body ({exc})",
                f"send a JSON object like {example}, or upload the file "
                "as multipart/form-data in the 'file' field",
            )
        ) from exc
    if not isinstance(body, dict):
        raise ConversionError(
            hinted(
                f"{label}: JSON body must be an object",
                f"send a JSON object like {example}, or upload the file "
                "as multipart/form-data in the 'file' field",
            )
        )
    return body


def _decode_base64_field(body: dict, field: str, label: str, example: str) -> bytes:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ConversionError(
            hinted(
                f"{label}: missing or invalid '{field}'",
                f"'{field}' must be a non-empty base64 string; send a JSON "
                f"object like {example}, or upload the file as "
                "multipart/form-data in the 'file' field",
            )
        )
    try:
        data = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ConversionError(
            hinted(
                f"{label}: invalid base64 in '{field}' ({exc})",
                "pass standard base64 (A-Z, a-z, 0-9, +, /, = padding) of "
                "the raw file bytes, with no data: URL prefix or line breaks",
            )
        ) from exc
    if len(data) > MAX_FILE_BYTES:
        raise ConversionError(
            hinted(
                f"{label}: {len(data)} bytes exceeds {MAX_FILE_BYTES} byte limit",
                "inputs are limited to 25 MB; split the file or convert a smaller excerpt",
            )
        )
    return data


def _string_field(
    extra: dict, field: str, default: str, label: str, *, min_length: int, max_length: int
) -> str:
    value = extra.get(field, default)
    if not isinstance(value, str) or not min_length <= len(value) <= max_length:
        raise ConversionError(
            hinted(
                f"{label}: invalid '{field}'",
                f"'{field}' must be a string of {min_length}-{max_length} "
                f"characters, e.g. {default!r}",
            )
        )
    return value


def _max_pages_field(extra: dict) -> int:
    value = extra.get("max_pages", 100)
    if isinstance(value, str) and value.strip().isdigit():  # multipart form field
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1000:
        raise ConversionError(
            hinted(
                "PDF: invalid 'max_pages'",
                "'max_pages' must be an integer between 1 and 1000 (default 100)",
            )
        )
    return value


async def _convert_input(
    request: Request, *, field: str, label: str, example: str, default_filename: str
) -> tuple[bytes, str, dict]:
    """Resolve one conversion route's input from either body form.

    Returns ``(data, filename, extra)`` where ``extra`` carries the other
    fields (JSON body fields, or multipart text fields) for route options
    like ``lang`` / ``max_pages``.
    """
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type == "multipart/form-data":
        async with request.form() as form:
            upload = form.get("file")
            if not isinstance(upload, UploadFile):
                raise ConversionError(
                    hinted(
                        f"{label}: missing 'file' upload",
                        "upload the file as multipart/form-data in the "
                        f"'file' field, or send a JSON object like {example}",
                    )
                )
            data = await _read_upload_capped(upload)
            filename = upload.filename or default_filename
            extra = {k: v for k, v in form.items() if isinstance(v, str)}
        return data, filename, extra
    if content_type == "application/json" or content_type.endswith("+json"):
        body = await _json_body(request, label, example)
        data = _decode_base64_field(body, field, label, example)
        # Only the file_base64 routes dispatch on filename; pdf/ocr ignore it.
        filename = (
            _string_field(body, "filename", default_filename, label, min_length=1, max_length=255)
            if field == "file_base64"
            else default_filename
        )
        return data, filename, body
    raise ConversionError(
        hinted(
            f"{label}: unsupported Content-Type {content_type or '(none)'!r}",
            "send multipart/form-data with the file in the 'file' field, "
            f"or application/json like {example}",
        )
    )


def _dual_body_openapi(json_properties: dict, json_required: list[str]) -> dict:
    """OpenAPI requestBody declaring both accepted body forms (the handlers
    take a bare Request for Content-Type dispatch, so FastAPI cannot infer
    either schema on its own)."""
    return {
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {"file": {"type": "string", "format": "binary"}},
                        "required": ["file"],
                    }
                },
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": json_properties,
                        "required": json_required,
                    }
                },
            },
        }
    }


class UrlRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)


# Transport-level rejects that FastMCP/Starlette emit as text/plain on the
# MCP surface (MCPize rescan 2026-12-08: "does not return proper JSON-RPC
# error format" persisted after the middleware-envelope fix because these
# originate inside the MCP sub-app, below our middleware). Map each to a
# JSON-RPC error code; HTTP status and headers (e.g. Allow on 405) are
# preserved, only the body becomes an envelope.
_MCP_PLAINTEXT_ERROR_CODES = {
    400: -32600,  # Invalid Request (e.g. bad Content-Type)
    403: -32600,  # Invalid Request (forbidden Origin)
    404: -32601,  # Method not found (unknown sub-path under the mount)
    405: -32600,  # Invalid Request (GET/HEAD on a POST-only endpoint)
    421: -32600,  # Invalid Request (misdirected Host)
}
_MCP_PLAINTEXT_ERROR_MESSAGES = {
    400: "Invalid request",
    403: "Forbidden",
    404: "Method not found",
    405: "Method not allowed",
    421: "Misdirected request",
}


# Caps for the transport-hint rewrite below. Request bodies are teed
# (never held back from the app): at most this many bytes are kept as
# context for building a hint, so a multi-MB base64 document still
# streams through intact and simply gets the generic hint if it
# errors. JSON responses are buffered up to the response cap; beyond
# it the buffered prefix is flushed and the rest streams untouched.
_MCP_REQUEST_CONTEXT_CAP = 256 * 1024
_MCP_RESPONSE_BUFFER_CAP = 512 * 1024


class _McpEnvelopeMiddleware:
    """Rewrite transport errors on the MCP surface as hinted envelopes.

    Two rewrites, both preserving HTTP status and non-body headers:

    1. Plain-text transport rejects (the statuses above) become
       JSON-RPC 2.0 error envelopes, as before.
    2. Bare or validation-dump JSON-RPC -32601/-32602 errors from the
       MCP SDK below FastMCP's middleware (bad tools/call params
       shapes, unknown methods, malformed envelopes) gain a Hint:
       with an example call, built from the request context by
       ``errors.transport_error_rewrite``. Status, JSON-RPC id, and
       error code are preserved exactly.

    Everything else passes through untouched: success responses, tool
    isError results (already hinted), -32700 parse errors, 202
    notifications, and any 402 / payment-required response (x402
    challenge bytes stay byte-identical).
    """

    def __init__(self, app) -> None:  # noqa: ANN001, ANN204
        self._app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001, ANN202
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        is_post = scope.get("method") == "POST"
        # Tee the request body for POSTs: every chunk is replayed
        # downstream unchanged as it arrives; a capped copy is kept
        # as hint context. Past the cap the context is unknown and
        # the generic hint applies.
        request_chunks: list[bytes] = []
        request_stored = 0
        request_context_known = is_post

        async def _receive():  # noqa: ANN202
            nonlocal request_stored, request_context_known
            message = await receive()
            if is_post and message.get("type") == "http.request":
                body = message.get("body", b"")
                if request_context_known and body:
                    if request_stored + len(body) <= _MCP_REQUEST_CONTEXT_CAP:
                        request_chunks.append(body)
                        request_stored += len(body)
                    else:
                        request_context_known = False
                        request_chunks.clear()
            return message

        start: dict = {}
        chunks: list[bytes] = []
        buffered_bytes = 0
        mode = ""  # "" passthrough, "plaintext" rewrite, "json" maybe-rewrite

        async def _flush_buffered():  # noqa: ANN202
            await send(start)
            await send(
                {
                    "type": "http.response.body",
                    "body": b"".join(chunks),
                    "more_body": True,
                }
            )

        async def _send(message):  # noqa: ANN001, ANN202
            nonlocal mode, buffered_bytes
            if message["type"] == "http.response.start":
                headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in message.get("headers", [])
                }
                ctype = headers.get("content-type", "")
                if message["status"] in _MCP_PLAINTEXT_ERROR_CODES and not ctype.startswith(
                    "application/json"
                ):
                    mode = "plaintext"
                    start.update(message)
                    return
                if (
                    is_post
                    and message["status"] not in (202, 402)
                    and "payment-required" not in headers
                    and ctype.startswith("application/json")
                    and not message.get("trailers")
                ):
                    mode = "json"
                    start.update(message)
                    return
                await send(message)
                return
            if mode and message["type"] == "http.response.body":
                body = message.get("body", b"")
                chunks.append(body)
                buffered_bytes += len(body)
                if message.get("more_body"):
                    if mode == "json" and buffered_bytes > _MCP_RESPONSE_BUFFER_CAP:
                        # Too large to inspect: flush and stream the
                        # rest untouched.
                        mode = ""
                        await _flush_buffered()
                    return
                raw = b"".join(chunks)
                if mode == "plaintext":
                    status = start["status"]
                    text = raw.decode("utf-8", "replace").strip()
                    resp = jsonrpc_error_response(
                        status,
                        _MCP_PLAINTEXT_ERROR_CODES[status],
                        text or _MCP_PLAINTEXT_ERROR_MESSAGES[status],
                    )
                    # Preserve non-body headers from the original response
                    # (Allow on 405, etc.); JSONResponse supplies its own
                    # content-type/content-length.
                    for k, v in start.get("headers", []):
                        name = k.decode("latin-1").lower()
                        if name not in ("content-type", "content-length"):
                            resp.headers[name] = v.decode("latin-1")
                    await resp(scope, receive, send)
                    return
                # JSON mode: rewrite only the bare/dump -32601/-32602
                # shapes; anything else is replayed byte-identical.
                rewritten = (
                    self._rewrite_json_error(
                        raw, b"".join(request_chunks) if request_context_known else None
                    )
                    if buffered_bytes <= _MCP_RESPONSE_BUFFER_CAP
                    else None
                )
                if rewritten is None:
                    await send(start)
                    await send({"type": "http.response.body", "body": raw})
                    return
                new_headers = [
                    (k, v)
                    for k, v in start.get("headers", [])
                    if k.decode("latin-1").lower() != "content-length"
                ]
                new_headers.append((b"content-length", str(len(rewritten)).encode("latin-1")))
                await send({**start, "headers": new_headers})
                await send({"type": "http.response.body", "body": rewritten})
                return
            if mode:
                # Unexpected message type mid-buffer: flush what we
                # hold, then pass this and everything after through.
                mode = ""
                await _flush_buffered()
            await send(message)

        await self._app(scope, _receive, _send)

    @staticmethod
    def _rewrite_json_error(raw: bytes, request_body: bytes | None) -> bytes | None:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        error = parsed.get("error")
        if not isinstance(error, dict):
            return None
        code = error.get("code")
        message = error.get("message")
        if not isinstance(code, int) or not isinstance(message, str):
            return None
        rewrite = transport_error_rewrite(code, message, request_body)
        if rewrite is None:
            return None
        new_message, data = rewrite
        if isinstance(error.get("data"), str) and error["data"]:
            data["method"] = error["data"]
        elif isinstance(error.get("data"), dict):
            # Keep structured context the SDK attached (e.g. the
            # missing resource URI) alongside the hint/example.
            for key, value in error["data"].items():
                data.setdefault(key, value)
        # Preserve the envelope (jsonrpc, id, any extra keys) and the
        # error code exactly; only message and data change.
        new_error = {**error, "message": new_message, "data": data}
        return json.dumps({**parsed, "error": new_error}).encode("utf-8")


class _BareMcpAsgi:
    """Serve the MCP ASGI app on a bare mount path (no trailing slash).

    Starlette's Mount only matches /mcp/*, so the router 307-redirects the
    bare /mcp to /mcp/ — and many MCP clients don't follow redirects. This
    endpoint serves the same ASGI app directly, mirroring the child scope a
    Mount would build (path "/" with root_path extended by the mount path).
    ``mount_path`` defaults to "/mcp" (the canonical surface); the
    always-paid alias passes "/paid/mcp" (2026-11-18 alias expansion).
    """

    def __init__(self, mcp_asgi, mount_path: str = "/mcp"):  # noqa: ANN001, ANN204
        self.mcp_asgi = mcp_asgi
        self.mount_path = mount_path
        # SlowAPI's middleware builds a route name from endpoint.__name__;
        # plain instances don't have one, so provide it. Per-tool mounts
        # (2026-11-21) get unique names derived from their mount path.
        if mount_path == "/mcp":
            self.__name__ = "mcp_bare_path"
        elif mount_path == "/paid/mcp":
            self.__name__ = "mcp_bare_path_paid"
        else:
            self.__name__ = "mcp_bare_path_" + mount_path.strip("/").replace("/", "_")
        self.__module__ = __name__

    async def __call__(self, scope, receive, send):  # noqa: ANN001, ANN202
        bare = dict(scope)
        bare["path"] = "/"
        bare["root_path"] = scope.get("root_path", "") + self.mount_path
        await self.mcp_asgi(bare, receive, send)


def create_app(rate_limit: str | None = None) -> FastAPI:
    # MCP sub-app first: its lifespan must be handed to the parent FastAPI app,
    # otherwise FastMCP's session task group never initializes and every
    # request 500s ("Task group is not initialized"). path="/" serves the MCP
    # endpoint at the mount root, i.e. POST /mcp (the http_app default path
    # would double it to /mcp/mcp).
    mcp_asgi = mcp.http_app(
        path="/",
        transport="streamable-http",
        stateless_http=True,
        json_response=True,
        # Stateless by design: session IDs are server-optional in the
        # MCP spec, and per-call x402 payment is stateless. Host/Origin
        # validation is the spec-required DNS-rebinding defense;
        # FastMCP defaults it OFF, so enable it explicitly.
        host_origin_protection=True,
        allowed_hosts=mcp_allowed_hosts(),
        allowed_origins=mcp_allowed_origins(),
    )
    mcp_lifespan = mcp_asgi.lifespan  # capture BEFORE wrapping (wrapper has none)
    limit = rate_limit or DEFAULT_RATE_LIMIT
    # H-5: the MCP surface gets its own per-IP rate limiter — SlowAPI's
    # default_limits cannot cover a Starlette Mount (see _McpRateLimitMiddleware).
    mcp_asgi = _McpEnvelopeMiddleware(mcp_asgi)
    mcp_asgi = _McpRateLimitMiddleware(mcp_asgi, _parse_per_minute(limit), _mcp_scope_key)

    # Per-tool MCP apps (2026-11-21 per-tool-URL round): one single-tool
    # FastMCP app per tool, mounted at /paid/mcp/<tool> below. Each app has
    # its own lifespan; all lifespans are composed into the parent app's.
    tool_asgis: dict[str, object] = {}
    lifespans = [mcp_lifespan]
    for tool_name, tool_srv in TOOL_SERVERS.items():
        tool_asgi = tool_srv.http_app(
            path="/",
            transport="streamable-http",
            stateless_http=True,
            json_response=True,
            host_origin_protection=True,
            allowed_hosts=mcp_allowed_hosts(),
            allowed_origins=mcp_allowed_origins(),
        )
        lifespans.append(tool_asgi.lifespan)  # capture BEFORE wrapping
        tool_asgis[tool_name] = _McpRateLimitMiddleware(
            _McpEnvelopeMiddleware(tool_asgi), _parse_per_minute(limit), _mcp_scope_key
        )

    @asynccontextmanager
    async def _combined_lifespan(app):  # noqa: ANN001, ANN202
        async with AsyncExitStack() as stack:
            for sub_lifespan in lifespans:
                await stack.enter_async_context(sub_lifespan(app))
            yield

    app = FastAPI(
        title="doc-convert-mcp",
        version=__version__,
        description="Document conversion API: PDF to Markdown, OCR, spreadsheets, URL to text.",
        lifespan=_combined_lifespan,
    )

    # x402 metering (env-gated, OFF by default) runs outermost.
    warn_if_payments_misconfigured()
    app.add_middleware(X402PaymentMiddleware)

    # H-4: reject oversized uploads before the app buffers them.
    app.add_middleware(_UploadSizeLimitMiddleware)

    # M-3: proxy-aware key func — one bucket per real client IP, not one
    # shared bucket keyed on Render's load balancer.
    limiter = Limiter(key_func=_rate_limit_key)

    @app.exception_handler(RateLimitExceeded)
    async def _rate_limit_handler(request, exc):  # noqa: ANN001, ANN202
        return JSONResponse(
            status_code=429,
            content={"error": "rate_limited", "message": "Too many requests, slow down."},
        )

    @app.exception_handler(ConversionError)
    async def _conversion_error_handler(request, exc):  # noqa: ANN001, ANN202
        return JSONResponse(
            status_code=422, content={"error": "conversion_failed", "message": str(exc)}
        )

    app.state.limiter = limiter
    app.add_middleware(SlowAPIMiddleware)

    # HSTS outermost (last added = outermost in Starlette): every
    # response, including x402 402s and rate-limit errors, carries it.
    app.add_middleware(_HstsMiddleware)

    @app.get("/health")
    async def health():
        return {
            "status": "ok",
            "version": __version__,
            "x402": "enabled" if x402_effective_enabled() else "disabled",
            "stripe": "enabled" if stripe_effective_enabled() else "disabled",
        }

    # --- x402 discovery manifest: public, always free -----------------------
    # Served at BOTH well-known paths (some registries read the bare path,
    # others the .json form). No @limiter.limit: discovery must never 429,
    # and the "/.well-known" prefix in EXEMPT_PREFIXES keeps the x402
    # middleware from ever 402-challenging it. Built at request time from
    # build_discovery_manifest() so prices always reflect the live single
    # source of truth (TOOL_PRICES_USDC + X402_PRICE_*_USDC env overrides).
    @app.get("/.well-known/x402", include_in_schema=False)
    @app.get("/.well-known/x402.json", include_in_schema=False)
    async def x402_discovery_manifest():
        return build_discovery_manifest()

    # --- Glama connector ownership claim: public, always free ----------------
    # HTTP challenge for glama.ai/mcp/connectors/dev.ioconnex/doc-convert-mcp.
    # Served verbatim; the "/.well-known" prefix in EXEMPT_PREFIXES keeps x402
    # from 402-challenging it.
    @app.get("/.well-known/glama.json", include_in_schema=False)
    async def glama_claim():
        return {
            "$schema": "https://glama.ai/mcp/schemas/connector.json",
            "claim": "glama_claim_rZE1zWvHzco25hY6XxC-qESh-btji64O",
        }

    # --- mcprush ownership claim: public, always free -----------------------
    # HTTP challenge for mcprush.com/ioconnex/doc-convert-mcp (claim filed
    # 2026-11-30). Served verbatim as plain text, one token per line; the
    # "/.well-known" prefix in EXEMPT_PREFIXES keeps x402 from
    # 402-challenging it. Keep until mcprush emails the claim decision,
    # then delete.
    @app.get("/.well-known/mcprush.com-claim.txt", include_in_schema=False)
    async def mcprush_claim():
        return Response(
            content="mcprush.com-3b58a244e63ca6ee19fea318\n",
            media_type="text/plain; charset=utf-8",
        )

    # --- Legal documents: public, always free (Stripe onboarding URLs) -------
    # No @limiter.limit on these: informational endpoints should never 429 or
    # 402. EXEMPT_PREFIXES in x402.py covers the whole /legal prefix.
    @app.get("/legal/terms", include_in_schema=False)
    async def legal_terms():
        return Response(content=TERMS_OF_SERVICE, media_type="text/markdown; charset=utf-8")

    @app.get("/legal/privacy", include_in_schema=False)
    async def legal_privacy():
        return Response(content=PRIVACY_POLICY, media_type="text/markdown; charset=utf-8")

    @app.get("/legal/refunds", include_in_schema=False)
    async def legal_refunds():
        return Response(content=REFUND_POLICY, media_type="text/markdown; charset=utf-8")

    # --- Public support page (directory listings' supportURL target) --------
    # Always free: "/support" is in EXEMPT_PREFIXES in x402.py.
    @app.get("/support", include_in_schema=False)
    async def support_page():
        return Response(content=SUPPORT_PAGE, media_type="text/html; charset=utf-8")

    # --- OpenAI ChatGPT apps domain verification ----------------------------
    # The portal verifies control of this host by fetching the bare token as
    # plain text. The token is issued per plugin draft and supplied via the
    # OPENAI_APPS_CHALLENGE_TOKEN env var (set in Render once the draft
    # exists); 404 until then. The "/.well-known" prefix in EXEMPT_PREFIXES
    # keeps x402 from 402-challenging it.
    @app.get("/.well-known/openai-apps-challenge", include_in_schema=False)
    async def openai_apps_challenge():
        token = os.environ.get("OPENAI_APPS_CHALLENGE_TOKEN", "").strip()
        if not token:
            return Response(status_code=404, content="not found", media_type="text/plain")
        return Response(content=token, media_type="text/plain; charset=utf-8")

    # --- ChatGPT app review demo walkthrough video ---------------------------
    # Public, always free ("/demo-walkthrough.mp4" is in EXEMPT_PREFIXES in
    # x402.py): OpenAI reviewers fetch this URL (the plugin manifest's
    # review.demo_recording_url) during app review. The file ships inside
    # the image at /app/demo-walkthrough.mp4 (DEMO_VIDEO_PATH overrides);
    # 404 when absent so local/dev runs don't need it.
    @app.get("/demo-walkthrough.mp4", include_in_schema=False)
    async def demo_walkthrough():
        video_path = os.environ.get("DEMO_VIDEO_PATH", "/app/demo-walkthrough.mp4")
        if not os.path.isfile(video_path):
            return Response(status_code=404, content="not found", media_type="text/plain")
        return FileResponse(video_path, media_type="video/mp4", filename="demo-walkthrough.mp4")

    # --- Brand icon (directory / tracker credibility) -----------------------
    # Public, always free (both paths are in EXEMPT_PREFIXES in x402.py):
    # x402 trackers and browsers resolve a service's icon from its own
    # domain; without these the services render as generic letter tiles.
    # Files ship inside the image at /app (FAVICON_PATH overrides).
    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        icon_path = os.environ.get("FAVICON_PATH", "/app/favicon.ico")
        if not os.path.isfile(icon_path):
            return Response(status_code=404, content="not found", media_type="text/plain")
        return FileResponse(icon_path, media_type="image/x-icon", filename="favicon.ico")

    @app.get("/favicon-32x32.png", include_in_schema=False)
    async def favicon_png():
        icon_path = os.environ.get("FAVICON_PNG_PATH", "/app/favicon-32x32.png")
        if not os.path.isfile(icon_path):
            return Response(status_code=404, content="not found", media_type="text/plain")
        return FileResponse(icon_path, media_type="image/png", filename="favicon-32x32.png")

    # Always-paid alias (2026-10-24): same handler as /convert/pdf, but
    # the middleware never free-tiers /paid/* — unpaid callers get the 402.
    # Both body forms: multipart `file` upload (original) or JSON
    # {"pdf_base64": ..., "max_pages": 100} (canary-executable example).
    _pdf_body = _dual_body_openapi(
        {
            "pdf_base64": {"type": "string"},
            "max_pages": {"type": "integer", "default": 100},
        },
        ["pdf_base64"],
    )

    @app.post("/paid/convert/pdf", openapi_extra=_pdf_body)
    @app.post("/convert/pdf", openapi_extra=_pdf_body)
    @limiter.limit(limit)
    async def convert_pdf(request: Request):  # noqa: ANN001, ANN202
        data, _filename, extra = await _convert_input(
            request,
            field="pdf_base64",
            label="PDF",
            example='{"pdf_base64": "<base64-encoded PDF bytes>"}',
            default_filename="upload.pdf",
        )
        return {"markdown": pdf_to_markdown(data, max_pages=_max_pages_field(extra))}

    # Always-paid alias (2026-11-18): same handler as /convert/ocr, never
    # free-tiered — the Bazaar indexer's unpaid probe gets its 402.
    # JSON form: {"image_base64": ..., "lang": "eng"}.
    _ocr_body = _dual_body_openapi(
        {
            "image_base64": {"type": "string"},
            "lang": {"type": "string", "default": "eng"},
        },
        ["image_base64"],
    )

    @app.post("/paid/convert/ocr", openapi_extra=_ocr_body)
    @app.post("/convert/ocr", openapi_extra=_ocr_body)
    @limiter.limit(limit)
    async def convert_ocr(request: Request):  # noqa: ANN001, ANN202
        data, _filename, extra = await _convert_input(
            request,
            field="image_base64",
            label="image",
            example='{"image_base64": "<base64-encoded image bytes>", "lang": "eng"}',
            default_filename="upload.png",
        )
        lang = _string_field(extra, "lang", "eng", "image", min_length=3, max_length=32)
        return {"text": ocr_image(data, lang=lang)}

    # Always-paid alias (2026-11-18): same handler as /convert/spreadsheet.
    # JSON form: {"file_base64": ..., "filename": "data.csv"}.
    _spreadsheet_body = _dual_body_openapi(
        {"file_base64": {"type": "string"}, "filename": {"type": "string"}},
        ["file_base64", "filename"],
    )

    @app.post("/paid/convert/spreadsheet", openapi_extra=_spreadsheet_body)
    @app.post("/convert/spreadsheet", openapi_extra=_spreadsheet_body)
    @limiter.limit(limit)
    async def convert_spreadsheet(request: Request):  # noqa: ANN001, ANN202
        data, filename, _extra = await _convert_input(
            request,
            field="file_base64",
            label="spreadsheet",
            example='{"file_base64": "<base64-encoded file bytes>", "filename": "data.csv"}',
            default_filename="upload.csv",
        )
        return {"markdown": parse_spreadsheet(data, filename)}

    # Unified any-format upload (2026-11-12): dispatch by filename extension
    # via converters.convert_document. Same capped read + rate limit as the
    # other /convert/* routes; x402/free-tier treatment comes from the
    # middleware's /convert/file -> convert_document price mapping.
    # Always-paid alias (2026-11-18): same handler as /convert/file.
    # JSON form: {"file_base64": ..., "filename": "report.docx"}.
    _file_body = _dual_body_openapi(
        {"file_base64": {"type": "string"}, "filename": {"type": "string"}},
        ["file_base64", "filename"],
    )

    @app.post("/paid/convert/file", openapi_extra=_file_body)
    @app.post("/convert/file", openapi_extra=_file_body)
    @limiter.limit(limit)
    async def convert_file(request: Request):  # noqa: ANN001, ANN202
        data, filename, _extra = await _convert_input(
            request,
            field="file_base64",
            label="document",
            example='{"file_base64": "<base64-encoded file bytes>", "filename": "report.docx"}',
            default_filename="upload",
        )
        return {"markdown": convert_document(data, filename)}

    # Always-paid alias (2026-11-18): same handler as /convert/url.
    @app.post("/paid/convert/url")
    @app.post("/convert/url")
    @limiter.limit(limit)
    async def convert_url(request: Request, body: UrlRequest):  # noqa: ANN001, ANN202
        # H-8: the SSRF-guarded fetch is blocking — off the event loop.
        return {"text": await asyncio.to_thread(_url_to_clean_text, body.url)}

    # --- Stripe billing (env-gated, OFF by default; exempt from x402) --------
    @app.post("/billing/checkout")
    @limiter.limit(limit)
    async def billing_checkout(request: Request):  # noqa: ANN001, ANN202
        if not stripe_effective_enabled():
            return JSONResponse(status_code=404, content={"error": "not_found"})
        if (
            not os.environ.get("STRIPE_SUCCESS_URL", "").strip()
            or not os.environ.get("STRIPE_CANCEL_URL", "").strip()
        ):
            log.error("STRIPE_SUCCESS_URL/CANCEL_URL not configured — checkout unavailable.")
            return JSONResponse(
                status_code=503,
                content={"error": "billing_not_configured"},
            )
        try:
            url = create_checkout_session()
        except Exception:  # noqa: BLE001 — Stripe API failure fails closed
            log.exception("Stripe checkout session creation failed")
            return JSONResponse(status_code=503, content={"error": "billing_unavailable"})
        return {"checkout_url": url}

    @app.post("/billing/stripe-webhook")
    async def stripe_webhook(request: Request):  # noqa: ANN001, ANN202
        if not stripe_effective_enabled():
            return JSONResponse(status_code=404, content={"error": "not_found"})
        # H-4-adjacent: Stripe events are a few KB; refuse absurd bodies
        # before buffering them.
        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            declared = 0
        if declared > 1024 * 1024:
            return JSONResponse(status_code=413, content={"error": "payload_too_large"})
        payload = await request.body()
        try:
            result = handle_stripe_webhook(payload, request.headers.get("stripe-signature"))
        except Exception:  # noqa: BLE001 — bad signature or malformed event
            return JSONResponse(status_code=400, content={"error": "invalid_signature"})
        return result

    @app.get("/billing/key")
    @limiter.limit(limit)
    async def billing_key(request: Request, session_id: str = ""):  # noqa: ANN001, ANN202
        if not stripe_effective_enabled():
            return JSONResponse(status_code=404, content={"error": "not_found"})
        if not session_id:
            return JSONResponse(status_code=400, content={"error": "missing_session_id"})
        try:
            key = issue_key_for_session(session_id)
        except LookupError as exc:
            return JSONResponse(
                status_code=404, content={"error": "session_not_found", "message": str(exc)}
            )
        except Exception:  # noqa: BLE001 — Stripe API failure fails closed
            log.exception("Subscriber key issuance failed")
            return JSONResponse(status_code=503, content={"error": "billing_unavailable"})
        return {"subscriber_key": key}

    @app.get("/billing/usage")
    async def billing_usage(request: Request):  # noqa: ANN001, ANN202
        """Current month's fair-use credit usage for a Pro subscriber.

        Authed by X-Subscriber-Key. FREE by design: /billing/* is exempt from
        the x402 middleware, and the middleware's subscriber-cap gate only runs
        on paid paths, so this endpoint is never 402'd and never 429-gated by
        the cap itself — reading usage never consumes credits.
        """
        raw_key = (request.headers.get("x-subscriber-key") or "").strip()
        if not subscriber_key_valid(raw_key):
            return JSONResponse(status_code=401, content={"error": "invalid_subscriber_key"})
        return get_subscriber_credit_usage(raw_key)

    @app.get("/billing/status")
    async def billing_status():
        return {
            "stripe_enabled": stripe_effective_enabled(),
            "x402_enabled": x402_effective_enabled(),
        }

    # MCP over streamable HTTP, mounted at /mcp (stateless: safe to mount).
    app.mount("/mcp", mcp_asgi)

    # Per-tool paid MCP URLs (2026-11-21): one single-tool MCP app per
    # tool at /paid/mcp/<tool>. Mounted BEFORE the aggregate /paid/mcp
    # mount — Starlette matches mounts in registration order, and the
    # aggregate mount's prefix would otherwise swallow the per-tool
    # paths. The middleware prices and challenges these URLs by the path
    # tool (see x402._per_tool_name), and the 402's resource URL is the
    # per-tool URL itself, so the Bazaar indexer can catalog each tool
    # as its own resource.
    for tool_name, tool_asgi in tool_asgis.items():
        app.mount(f"/paid/mcp/{tool_name}", tool_asgi)

    # Bare per-tool paths (no trailing slash) must be registered BEFORE
    # the aggregate /paid/mcp mount below: that mount's prefix matches
    # /paid/mcp/<tool> and would swallow the bare path into the aggregate
    # app (which 404s it). Exact-match Routes win by registration order.
    for tool_name, tool_asgi in tool_asgis.items():
        app.router.routes.append(
            Route(
                f"/paid/mcp/{tool_name}",
                _BareMcpAsgi(tool_asgi, f"/paid/mcp/{tool_name}"),
                methods=["GET", "POST", "DELETE"],
                include_in_schema=False,
            )
        )

    # Always-paid MCP alias (2026-11-18 alias expansion): the same MCP app
    # under /paid/mcp. The middleware never free-tiers /paid/*, so a
    # tools/call here is answered with the per-tool 402 challenge (with
    # extensions.bazaar) that the Bazaar indexer requires before it will
    # catalog a tool; discovery methods stay free, exactly as on /mcp.
    app.mount("/paid/mcp", mcp_asgi)

    # Bare /mcp must not 307-redirect: serve the MCP app directly (see
    # _BareMcpAsgi). Appended after the mount; the mount's regex can't match
    # the bare path, so this route handles exactly "/mcp".
    app.router.routes.append(
        Route(
            "/mcp",
            _BareMcpAsgi(mcp_asgi),
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
        )
    )
    # Same for the bare /paid/mcp alias path.
    app.router.routes.append(
        Route(
            "/paid/mcp",
            _BareMcpAsgi(mcp_asgi, "/paid/mcp"),
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
        )
    )
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "doc_convert_mcp.rest_app:app",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
    )
