"""Actionable error hints for MCP tool responses.

MCPize's health check scores "Error Hints" per tool: an error result
should tell the calling agent what was wrong, what a valid call looks
like, and what to do next — not just that the call failed. Five layers
deliver that here:

1. Domain errors (``ConversionError``) carry a ``Hint:``
   suffix at the raise site (see ``hinted``), so the guidance is the
   same on the MCP and REST surfaces.
2. Tool functions re-raise domain errors as ``ToolError`` so the text
   reaches the client verbatim instead of behind FastMCP's generic
   "Error calling tool" prefix.
3. ``ErrorHintsMiddleware`` rewrites the errors FastMCP produces
   itself — argument-validation failures and unknown-tool calls — into
   the same shape, and appends the tool's usage hint to any tool error
   that still lacks one.
4. Transport-level JSON-RPC errors from the MCP SDK below FastMCP
   (bare -32601/-32602 messages and raw validation dumps) are hinted
   by ``transport_error_rewrite`` here, applied by the envelope
   middleware in ``rest_app`` which sees the raw request and response.
5. Every tool error result also carries the same guidance as
   machine-readable ``structuredContent`` (an ``error`` object with
   code, message, hint, example, and per-argument problems), and
   validation problems are phrased as plain corrective requirements
   ("'max_pages' must be an integer between 1 and 1000. Valid
   example: 100") instead of raw validator wording, so an agent can
   fix its call from either the text or the structured form.
   Transport errors for unknown prompts and missing resources are
   hinted too.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp import types as mt

if TYPE_CHECKING:
    from fastmcp.server.middleware import CallNext, MiddlewareContext

# One-line "what a valid call looks like" per tool, used in error text.
TOOL_USAGE: dict[str, str] = {
    "pdf_to_markdown": (
        'pdf_to_markdown takes {"pdf_base64": "<base64-encoded PDF bytes>", '
        '"max_pages": <integer 1-1000, default 100>}. The base64 must decode '
        "to a real, unencrypted PDF (max 25 MB)."
    ),
    "ocr_image": (
        'ocr_image takes {"image_base64": "<base64-encoded image bytes>", '
        '"lang": "<tesseract language code, default eng>"}. Supported '
        "image formats: PNG, JPEG, TIFF, BMP, GIF, WEBP, PPM (max 25 MB)."
    ),
    "parse_spreadsheet": (
        'parse_spreadsheet takes {"file_base64": "<base64-encoded file '
        'bytes>", "filename": "<original filename>"}. The filename '
        "extension selects the parser: .csv, .xlsx, .xlsm, .xls, or .ods."
    ),
    "convert_document": (
        'convert_document takes {"file_base64": "<base64-encoded file '
        'bytes>", "filename": "<original filename>"}. The filename '
        "extension selects the converter: PDF, images (OCR), CSV/XLSX/"
        "XLSM/XLS/ODS, DOCX, PPTX, RTF, EPUB, TXT, MD, HTML, JSON, XML."
    ),
    "url_to_clean_text": (
        'url_to_clean_text takes {"url": "<public http(s) URL>"}. '
        'Example: {"url": "https://example.com/article"}. '
        "Private, loopback, and other non-public hosts are rejected."
    ),
}


def hinted(message: str, hint: str) -> str:
    """Append an actionable hint to an error message."""
    sep = " " if message.endswith(".") else ". "
    return f"{message}{sep}Hint: {hint}"


# Plain corrective requirement + a valid example value per argument,
# used to phrase validation problems as fixable instructions instead
# of raw validator wording.
TOOL_PARAM_GUIDANCE: dict[str, dict[str, tuple[str, str]]] = {
    "pdf_to_markdown": {
        "pdf_base64": (
            "must be a non-empty base64 string of 1-40000000 characters",
            '"JVBERi0xLjQK..."',
        ),
        "max_pages": ("must be an integer between 1 and 1000 (default 100)", "100"),
    },
    "ocr_image": {
        "image_base64": (
            "must be a non-empty base64 string of 1-40000000 characters",
            '"iVBORw0KGgo..."',
        ),
        "lang": ('must be a string of 3-32 characters (default "eng")', '"eng"'),
    },
    "parse_spreadsheet": {
        "file_base64": (
            "must be a non-empty base64 string of 1-40000000 characters",
            '"UEsDBBQ..."',
        ),
        "filename": ("must be a string of 1-255 characters", '"budget.xlsx"'),
    },
    "convert_document": {
        "file_base64": (
            "must be a non-empty base64 string of 1-40000000 characters",
            '"JVBERi0xLjQK..."',
        ),
        "filename": ("must be a string of 1-255 characters", '"report.pdf"'),
    },
    "url_to_clean_text": {
        "url": (
            "must be a public http(s) URL string of 1-4096 characters",
            '"https://example.com/article"',
        ),
    },
}


def _describe_validation_error(tool_name: str, err: dict) -> tuple[str, dict]:
    """One validation problem as (plain-language text, structured form)."""
    loc = ".".join(str(part) for part in err.get("loc", ())) or "arguments"
    kind = err.get("type", "")
    guidance = TOOL_PARAM_GUIDANCE.get(tool_name, {}).get(loc)
    got = err.get("input")
    got_text = repr(got)
    if len(got_text) > 60:
        got_text = got_text[:57] + "..."
    if kind in ("missing", "missing_argument"):
        text = f"argument '{loc}' is required but was not provided"
        if guidance:
            text += f"; '{loc}' {guidance[0]}. Valid example: {guidance[1]}"
        return text, {"argument": loc, "problem": "required argument was not provided"}
    if kind == "unexpected_keyword_argument":
        valid = ", ".join(TOOL_PARAM_GUIDANCE.get(tool_name, {})) or "none"
        text = f"argument '{loc}' is not accepted by this tool; valid arguments are: {valid}"
        return text, {"argument": loc, "problem": "argument is not accepted by this tool"}
    if guidance:
        text = f"argument '{loc}' {guidance[0]} (got {got_text}). Valid example: {guidance[1]}"
        return text, {
            "argument": loc,
            "problem": f"'{loc}' {guidance[0]}",
            "received": got_text,
        }
    detail = err.get("msg", "invalid value")
    return f"argument '{loc}': {detail} (got {got_text})", {
        "argument": loc,
        "problem": detail,
        "received": got_text,
    }


def _validation_problems(tool_name: str, error: ValidationError) -> tuple[list[str], list[dict]]:
    cause = error.__cause__
    errors = getattr(cause, "errors", None)
    if callable(errors):
        described = [_describe_validation_error(tool_name, err) for err in errors()]
        if described:
            return [text for text, _ in described], [form for _, form in described]
    return [str(error)], []


def validation_message(tool_name: str, error: ValidationError) -> str:
    """Render a FastMCP argument-validation failure with a usage hint."""
    problems, _ = _validation_problems(tool_name, error)
    usage = TOOL_USAGE.get(tool_name, "")
    text = f"Invalid arguments for tool '{tool_name}': " + "; ".join(problems) + "."
    if usage:
        text = hinted(text, usage)
    return text


def error_result(
    tool_name: str,
    code: str,
    text: str,
    hint: str,
    problems: list[dict] | None = None,
) -> ToolResult:
    """A tool error result: hinted text plus the structured error form.

    The structured form mirrors the text so an agent can act on either:
    ``error.code`` classifies the failure, ``error.hint`` and
    ``error.example`` give the fix, and ``error.problems`` (validation
    failures only) lists each offending argument.
    """
    error: dict = {"code": code, "tool": tool_name, "message": text, "hint": hint}
    example = TOOL_EXAMPLE_ARGUMENTS.get(tool_name)
    if example is not None:
        error["example"] = {"arguments": example}
    if problems:
        error["problems"] = problems
    return ToolResult(
        content=[mt.TextContent(type="text", text=text)],
        structured_content={"error": error},
        is_error=True,
    )


def unknown_tool_message(tool_name: str, available: tuple[str, ...]) -> str:
    """Render an unknown-tool call with the list of valid tools."""
    names = ", ".join(available)
    return hinted(
        f"Unknown tool: {tool_name!r}",
        f"this server provides {len(available)} tool(s): {names}. "
        "Call tools/list to see each tool's arguments, then retry with one of those names.",
    )


# --- Transport-level JSON-RPC error hints -----------------------------------
# Errors raised by the MCP SDK below FastMCP's middleware (bad
# tools/call params shapes, unknown methods, malformed envelopes)
# never reach ErrorHintsMiddleware: they surface as bare
# "Invalid request parameters" / "Method not found" messages, as
# bare not-found notices for prompts/resources, or as raw validation
# dumps. The helpers below build the same Hint: + Example guidance
# for those shapes; _McpEnvelopeMiddleware in rest_app.py applies
# them to buffered JSON-RPC error responses.

# One concrete, valid ``arguments`` object per tool, used in examples.
TOOL_EXAMPLE_ARGUMENTS: dict[str, dict] = {
    "pdf_to_markdown": {"pdf_base64": "JVBERi0xLjQK...", "max_pages": 100},
    "ocr_image": {"image_base64": "iVBORw0KGgo...", "lang": "eng"},
    "parse_spreadsheet": {"file_base64": "UEsDBBQ...", "filename": "budget.xlsx"},
    "convert_document": {"file_base64": "JVBERi0xLjQK...", "filename": "report.pdf"},
    "url_to_clean_text": {"url": "https://example.com/article"},
}

SUPPORTED_METHODS: tuple[str, ...] = (
    "initialize",
    "ping",
    "tools/list",
    "tools/call",
    "resources/list",
    "resources/read",
    "resources/templates/list",
    "prompts/list",
    "prompts/get",
    "logging/setLevel",
    "notifications/*",
)

_INITIALIZE_EXAMPLE_PARAMS: dict = {
    "protocolVersion": "2025-03-26",
    "capabilities": {},
    "clientInfo": {"name": "my-client", "version": "1.0.0"},
}

_DEFAULT_TOOL = "pdf_to_markdown"

_ENVELOPE_MESSAGE = "Invalid request: the body must be a single JSON-RPC 2.0 request object"

# SDK not-found messages that name the missing item but give no fix.
_BARE_NOT_FOUND_PREFIXES = ("Unknown prompt", "Resource not found", "Unknown resource")

# Prompts and resources this server actually serves (prompts/list and
# resources/list are the live source; these constants mirror them for
# error text). Convert serves no prompts and one skill resource.
PROMPT_NAMES: tuple[str, ...] = ()
RESOURCE_URIS: tuple[str, ...] = ("skill://doc-convert-mcp/SKILL.md",)


def _json_text(obj: object) -> str:
    return json.dumps(obj)


def _example_params(tool_name: str) -> dict:
    return {"name": tool_name, "arguments": TOOL_EXAMPLE_ARGUMENTS[tool_name]}


def _example_request(tool_name: str = _DEFAULT_TOOL) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": _example_params(tool_name),
    }


def _example_request_for_method(method: object) -> dict:
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": _INITIALIZE_EXAMPLE_PARAMS,
        }
    if isinstance(method, str) and method in SUPPORTED_METHODS:
        return {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
    return _example_request()


def _known_tool_hint(tool_name: str, prefix: str = "") -> tuple[str, dict]:
    example = _example_params(tool_name)
    parts = []
    if prefix:
        parts.append(prefix)
    parts.append(TOOL_USAGE[tool_name])
    parts.append(f"Example: {_json_text(example)}")
    return " ".join(parts), example


def _envelope_hint(method: object = None) -> tuple[str, dict]:
    example = _example_request_for_method(method)
    hint = (
        'send one JSON object with "jsonrpc": "2.0", an "id", a '
        '"method", and "params" as a JSON object. Batch arrays and '
        f"non-object bodies are not accepted. Example: {_json_text(example)}"
    )
    return hint, example


def _tools_call_hint(params: object) -> tuple[str, dict]:
    """Hint for a -32602 on tools/call, branched on the params shape."""
    if not isinstance(params, dict):
        # params missing or null (non-object params are envelope failures,
        # handled by the caller before this branch).
        example = _example_params(_DEFAULT_TOOL)
        hint = (
            'tools/call needs "params" as a JSON object of the form '
            '{"name": <tool name>, "arguments": {...}}. '
            f"Example: {_json_text(example)}"
        )
        return hint, example
    name = params.get("name")
    if not isinstance(name, str) or name not in TOOL_USAGE:
        names = ", ".join(TOOL_USAGE)
        example = _example_request()
        hint = (
            'tools/call needs "name" set to one of this server\'s tools: '
            f"{names}. Call tools/list to see each tool's arguments. "
            f"Example: {_json_text(example)}"
        )
        return hint, example
    arguments = params.get("arguments")
    if "arguments" in params and arguments is not None and not isinstance(arguments, dict):
        return _known_tool_hint(name, prefix="'arguments' must be a JSON object.")
    return _known_tool_hint(name)


def _method_not_found_hint(method: object) -> tuple[str, dict]:
    example = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    supported = ", ".join(SUPPORTED_METHODS)
    if isinstance(method, str) and method:
        lead = f"method '{method}' is not supported by this server."
    else:
        lead = "that method is not supported by this server."
    hint = f"{lead} Supported methods are: {supported}. Example: {_json_text(example)}"
    return hint, example


def _generic_params_hint(method: object) -> tuple[str, dict]:
    example = _example_request_for_method(method)
    hint = (
        '"params" must be a JSON object matching the method\'s schema '
        "(send {} when the method takes no parameters). "
        f"Example: {_json_text(example)}"
    )
    return hint, example


def _prompts_get_hint() -> tuple[str, dict]:
    """Hint for a prompts/get rejection, branched on served prompts."""
    if PROMPT_NAMES:
        example = {"name": PROMPT_NAMES[0], "arguments": {}}
        hint = (
            '"params.name" must name one of this server\'s prompts: '
            f"{', '.join(PROMPT_NAMES)}. Call prompts/list to see each "
            f"prompt's arguments, then retry. Example: {_json_text(example)}"
        )
        return hint, example
    example = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    hint = (
        "this server provides no prompts — prompts/list returns an "
        "empty list, so no prompts/get name is valid here. Call "
        "prompts/list to confirm, and use tools/list for this "
        f"server's tools. Example: {_json_text(example)}"
    )
    return hint, example


def _resources_read_hint() -> tuple[str, dict]:
    """Hint for a resources/read rejection naming the valid URIs."""
    example = {"uri": RESOURCE_URIS[0]} if RESOURCE_URIS else {"uri": "<resource URI>"}
    valid = ", ".join(RESOURCE_URIS) if RESOURCE_URIS else "none"
    hint = (
        '"params.uri" must name a resource this server provides: '
        f"{valid}. Call resources/list to see valid URIs, then retry "
        f"with one of them. Example: {_json_text(example)}"
    )
    return hint, example


def transport_error_rewrite(
    code: int, message: str, request_body: bytes | None
) -> tuple[str, dict] | None:
    """Build a hinted replacement for a bare transport-level error.

    Returns ``(new_message, data)`` for the SDK's bare
    "Invalid request parameters" / "Method not found" messages, its
    bare prompt/resource not-found notices, and its raw validation
    dumps, or ``None`` when the error is not one of those shapes.
    ``request_body`` is the request body bytes, or ``None`` when the
    body exceeded the context cap (the generic hint then applies).
    The hint is returned inside ``data`` as well as in the message,
    because checkers may read either.
    """
    stripped = message.strip()
    bare = stripped in ("Invalid request parameters", "Method not found")
    dump = "pydantic.dev" in message or stripped.startswith("Validation error:")
    not_found = stripped.startswith(_BARE_NOT_FOUND_PREFIXES)
    if code not in (-32601, -32602) or "Hint:" in stripped or not (bare or dump or not_found):
        return None

    parsed: object = None
    context_known = request_body is not None
    if context_known:
        try:
            parsed = json.loads(request_body)  # type: ignore[arg-type]
        except (ValueError, UnicodeDecodeError):
            context_known = False

    method: object = parsed.get("method") if isinstance(parsed, dict) else None

    if code == -32601:
        hint, example = _method_not_found_hint(method if context_known else None)
        return hinted("Method not found", hint), {"hint": hint, "example": example}

    # code == -32602
    if context_known and not isinstance(parsed, dict):
        # Batch array or non-object JSON body. Tailor the example when
        # a batch's first element names a known tool.
        tool = _DEFAULT_TOOL
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            first_params = parsed[0].get("params")
            if isinstance(first_params, dict):
                first_name = first_params.get("name")
                if isinstance(first_name, str) and first_name in TOOL_USAGE:
                    tool = first_name
        example = _example_request(tool)
        hint = (
            'send one JSON object with "jsonrpc": "2.0", an "id", a '
            '"method", and "params" as a JSON object. Batch arrays and '
            f"non-object bodies are not accepted. Example: {_json_text(example)}"
        )
        return hinted(_ENVELOPE_MESSAGE, hint), {"hint": hint, "example": example}

    if isinstance(parsed, dict):
        params = parsed.get("params")
        if "params" in parsed and params is not None and not isinstance(params, dict):
            hint, example = _envelope_hint(method)
            return hinted(_ENVELOPE_MESSAGE, hint), {"hint": hint, "example": example}
        if not isinstance(method, str) or not method:
            hint, example = _envelope_hint()
            return hinted(_ENVELOPE_MESSAGE, hint), {"hint": hint, "example": example}
        if method == "tools/call":
            hint, example = _tools_call_hint(params)
            return hinted("Invalid request parameters", hint), {
                "hint": hint,
                "example": example,
            }
        if method == "prompts/get":
            hint, example = _prompts_get_hint()
            # Keep the SDK's not-found wording verbatim; raw dumps are
            # replaced by the short wording so no library internals
            # reach the client.
            base = stripped if not_found else "Invalid request parameters"
            return hinted(base, hint), {"hint": hint, "example": example}
        if method == "resources/read":
            hint, example = _resources_read_hint()
            base = stripped if not_found else "Invalid request parameters"
            return hinted(base, hint), {"hint": hint, "example": example}
        if method == "initialize":
            hint = (
                'initialize needs "params" with "protocolVersion", '
                '"capabilities", and "clientInfo" (with "name" and '
                f'"version"). Example: {_json_text(_INITIALIZE_EXAMPLE_PARAMS)}'
            )
            return hinted("Invalid request parameters", hint), {
                "hint": hint,
                "example": _INITIALIZE_EXAMPLE_PARAMS,
            }

    hint, example = _generic_params_hint(method if context_known else None)
    return hinted("Invalid request parameters", hint), {"hint": hint, "example": example}


class ErrorHintsMiddleware(Middleware):
    """Ensure every tool error result carries actionable guidance.

    Errors are returned as error results (text + structured ``error``
    object) rather than raised, so both forms reach the client. The
    text is unchanged in substance from the raised form: what was
    wrong, a ``Hint:`` with the valid call shape, and an example.
    """

    def __init__(self, tool_names: tuple[str, ...]) -> None:
        self._tool_names = tool_names

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        try:
            return await call_next(context)
        except ValidationError as exc:
            problems, structured = _validation_problems(name, exc)
            usage = TOOL_USAGE.get(name, "")
            text = f"Invalid arguments for tool '{name}': " + "; ".join(problems) + "."
            if usage:
                text = hinted(text, usage)
            return error_result(name, "invalid_arguments", text, usage, structured)
        except NotFoundError:
            text = unknown_tool_message(name, self._tool_names)
            hint = text.split("Hint: ", 1)[1] if "Hint: " in text else text
            return error_result(name, "unknown_tool", text, hint)
        except ToolError as exc:
            message = str(exc)
            usage = TOOL_USAGE.get(name, "")
            if "Hint:" in message:
                text = message
                hint = message.split("Hint: ", 1)[1]
            elif usage:
                text = hinted(message, usage)
                hint = usage
            else:
                raise
            return error_result(name, "tool_error", text, hint)
