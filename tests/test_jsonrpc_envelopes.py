"""JSON-RPC error-envelope coverage for every checker-probed error path.

MCPize post-fix rescan (2026-12-08) still flagged "Server does not return
proper JSON-RPC error format" + "HTTP 200 with non-JSON error body" even
though malformed JSON-RPC correctly 400s. Live probing isolated two
sources, both fixed here:

1. SSE framing: successful transports returned HTTP 200 text/event-stream
   with the JSON-RPC envelope inside `data:` frames — a checker parsing
   the body as JSON sees a non-JSON error body on error cases (unknown
   method -32601, tool isError). Fix: json_response=True.
2. Plain-text transport rejects from inside the MCP sub-app: GET /mcp
   405, bad Content-Type 400, unknown sub-path 404, forbidden Origin
   403 — all text/plain. Fix: _McpEnvelopeMiddleware rewrites them as
   JSON-RPC error envelopes, HTTP status preserved.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from doc_convert_mcp.rest_app import create_app

HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("X402_ENABLED", "false")
    with TestClient(create_app()) as c:
        yield c


def _assert_envelope(r, code: int) -> dict:
    assert r.headers["content-type"].startswith("application/json"), r.headers
    body = r.json()
    assert body["jsonrpc"] == "2.0"
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    return body


def test_tools_list_is_plain_json_not_sse(client):
    r = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=HEADERS
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert "tools" in r.json()["result"]


def test_malformed_json_parse_error_envelope(client):
    r = client.post(
        "/mcp",
        content=b"this is not json{{{",
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    assert r.status_code == 400
    _assert_envelope(r, -32700)


def test_not_jsonrpc_envelope(client):
    r = client.post("/mcp", json={"hello": "world"}, headers=HEADERS)
    assert r.status_code == 400
    _assert_envelope(r, -32602)


def test_unknown_method_envelope_not_sse(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "foo/bar"}, headers=HEADERS)
    assert r.status_code == 200
    body = _assert_envelope(r, -32601)
    assert body["id"] == 3


def test_missing_method_envelope(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 5}, headers=HEADERS)
    assert r.status_code == 400
    _assert_envelope(r, -32602)


def test_unknown_tool_iserror_plain_json(client):
    r = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "no_such_tool_xyz", "arguments": {}},
        },
        headers=HEADERS,
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["result"]["isError"] is True


def test_tools_call_missing_params_envelope(client):
    r = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 8, "method": "tools/call"}, headers=HEADERS
    )
    assert r.status_code == 200
    _assert_envelope(r, -32602)


def test_get_mcp_405_envelope_with_allow(client):
    r = client.get("/mcp", headers=HEADERS)
    assert r.status_code == 405
    _assert_envelope(r, -32600)
    assert "POST" in r.headers.get("allow", "")


def test_wrong_content_type_400_envelope(client):
    r = client.post(
        "/mcp",
        content=b'{"jsonrpc":"2.0","id":12,"method":"tools/list"}',
        headers={**HEADERS, "Content-Type": "text/plain"},
    )
    assert r.status_code == 400
    _assert_envelope(r, -32600)


def test_unknown_subpath_404_envelope(client):
    r = client.post(
        "/mcp/extra", json={"jsonrpc": "2.0", "id": 14, "method": "tools/list"}, headers=HEADERS
    )
    assert r.status_code == 404
    _assert_envelope(r, -32601)


def test_evil_origin_403_envelope(client):
    r = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={**HEADERS, "Origin": "https://evil.example.com"},
    )
    assert r.status_code == 403
    _assert_envelope(r, -32600)


def test_notification_unknown_method_202(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "foo/bar"}, headers=HEADERS)
    assert r.status_code == 202


def test_batch_envelope(client):
    r = client.post(
        "/mcp",
        json=[
            {"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 11, "method": "foo/bar"},
        ],
        headers=HEADERS,
    )
    assert r.status_code == 400
    _assert_envelope(r, -32602)


def test_empty_body_parse_error_envelope(client):
    r = client.post("/mcp", content=b"", headers={**HEADERS, "Content-Type": "application/json"})
    assert r.status_code == 400
    _assert_envelope(r, -32700)


def test_per_tool_mount_unknown_method_envelope(client):
    r = client.post(
        "/paid/mcp/pdf_to_markdown",
        json={"jsonrpc": "2.0", "id": 3, "method": "foo/bar"},
        headers=HEADERS,
    )
    assert r.status_code == 200
    _assert_envelope(r, -32601)


def test_per_tool_mount_get_405_envelope(client):
    r = client.get("/paid/mcp/pdf_to_markdown", headers=HEADERS)
    assert r.status_code == 405
    _assert_envelope(r, -32600)
