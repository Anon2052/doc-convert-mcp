"""Error-hint coverage: every tool error names the problem + a Hint:.

MCPize scores "Error Hints" per tool (2026-12-09 rescan: 0/15 on the
search tools; same error shapes here). These tests pin the fix:
validation failures, unknown tools, and domain errors all return
isError results whose text says what was wrong, what a valid call
looks like, and the next step.
"""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from doc_convert_mcp.rest_app import create_app

HEADERS = {"Accept": "application/json, text/event-stream"}
B64_TXT = base64.b64encode(b"hello world").decode()
B64_CSV = base64.b64encode(b"a,b\n1,2\n").decode()


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("X402_ENABLED", "false")
    with TestClient(create_app()) as c:
        yield c


def _call(client, tool: str, arguments: dict) -> dict:
    r = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers=HEADERS,
    )
    assert r.status_code == 200
    return r.json()


def _error_text(body: dict) -> str:
    result = body["result"]
    assert result["isError"] is True
    return result["content"][0]["text"]


def test_missing_pdf_arg_error_carries_hint(client):
    text = _error_text(_call(client, "pdf_to_markdown", {}))
    assert "pdf_base64" in text and "required" in text
    assert "Hint:" in text
    assert "pydantic.dev" not in text


def test_invalid_base64_error_carries_hint(client):
    text = _error_text(_call(client, "pdf_to_markdown", {"pdf_base64": "!!!not-b64!!!"}))
    assert "invalid base64" in text
    assert "Hint:" in text
    assert "data:" in text  # names the common prefix mistake
    assert "Error calling tool" not in text


def test_not_a_pdf_error_carries_hint(client):
    text = _error_text(_call(client, "pdf_to_markdown", {"pdf_base64": B64_TXT}))
    assert "unreadable or corrupt" in text
    assert "Hint:" in text
    assert "%PDF" in text


def test_max_pages_out_of_range_error_carries_hint(client):
    text = _error_text(_call(client, "pdf_to_markdown", {"pdf_base64": B64_TXT, "max_pages": 0}))
    assert "max_pages" in text
    assert "Hint:" in text


def test_ocr_not_an_image_error_carries_hint(client):
    text = _error_text(_call(client, "ocr_image", {"image_base64": B64_TXT}))
    assert "unrecognized image data" in text
    assert "Hint:" in text
    assert "PNG" in text


def test_sheet_unsupported_extension_error_carries_hint(client):
    text = _error_text(
        _call(
            client,
            "parse_spreadsheet",
            {"file_base64": B64_CSV, "filename": "data.parquet"},
        )
    )
    assert "unsupported extension" in text
    assert "Hint:" in text
    assert "budget.xlsx" in text


def test_sheet_extension_mismatch_error_carries_hint(client):
    text = _error_text(
        _call(
            client,
            "parse_spreadsheet",
            {"file_base64": B64_CSV, "filename": "data.xlsx"},
        )
    )
    assert "unreadable workbook" in text
    assert "Hint:" in text


def test_convert_no_extension_error_carries_hint(client):
    text = _error_text(
        _call(client, "convert_document", {"file_base64": B64_TXT, "filename": "noext"})
    )
    assert "cannot determine type" in text
    assert "Hint:" in text
    assert "report.pdf" in text


def test_url_private_host_error_carries_hint(client):
    text = _error_text(_call(client, "url_to_clean_text", {"url": "http://127.0.0.1/x"}))
    assert "non-public IP" in text
    assert "Hint:" in text


def test_unknown_tool_error_lists_available_tools(client):
    text = _error_text(_call(client, "no_such_tool_xyz", {}))
    assert "Unknown tool" in text
    for name in (
        "pdf_to_markdown",
        "ocr_image",
        "parse_spreadsheet",
        "convert_document",
        "url_to_clean_text",
    ):
        assert name in text
    assert "Hint:" in text


def test_tool_schemas_declare_bounds_and_examples(client):
    r = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=HEADERS
    )
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    max_pages = tools["pdf_to_markdown"]["inputSchema"]["properties"]["max_pages"]
    assert max_pages["minimum"] == 1 and max_pages["maximum"] == 1000
    for tool in tools.values():
        for prop in tool["inputSchema"]["properties"].values():
            assert prop.get("examples"), f"{tool['name']} property lacks examples"


def test_tool_descriptions_document_errors(client):
    r = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, headers=HEADERS
    )
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    for tool in tools.values():
        assert "Errors:" in tool["description"]
        assert "Example:" in tool["description"]


# --- Transport-level JSON-RPC errors (SDK shapes below FastMCP) --------------
# Live probing (2026-12-09) found these returned bare
# "Invalid request parameters" / "Method not found" messages or raw
# validation dumps: they never reach the tool-error middleware above.
# The envelope middleware now rewrites them with a Hint: + Example,
# preserving HTTP status, JSON-RPC id, and error code.


def _transport_error(client, payload, status: int, code: int, req_id=7) -> dict:
    r = client.post("/mcp", json=payload, headers=HEADERS)
    assert r.status_code == status, r.text[:300]
    assert "pydantic.dev" not in r.text
    body = r.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == req_id
    error = body["error"]
    assert error["code"] == code
    assert "Hint:" in error["message"]
    assert error["data"]["hint"] in error["message"]
    assert error["data"]["example"]
    return body


def _tools_call(params, req_id=7) -> dict:
    payload = {"jsonrpc": "2.0", "id": req_id, "method": "tools/call"}
    if params is not _OMITTED:
        payload["params"] = params
    return payload


class _Omitted:
    pass


_OMITTED = _Omitted()


@pytest.mark.parametrize("arguments", [[], "a string", 42])
def test_transport_args_not_object_hinted_with_tool_example(client, arguments):
    body = _transport_error(
        client,
        _tools_call({"name": "pdf_to_markdown", "arguments": arguments}),
        200,
        -32602,
    )
    message = body["error"]["message"]
    assert "'arguments' must be a JSON object" in message
    assert "Example:" in message
    assert "pdf_base64" in message
    assert body["error"]["data"]["example"]["name"] == "pdf_to_markdown"


@pytest.mark.parametrize(
    "params",
    [
        {"arguments": {}},
        {"name": None, "arguments": {}},
        {"name": 42, "arguments": {}},
    ],
)
def test_transport_name_missing_or_invalid_lists_tools(client, params):
    body = _transport_error(client, _tools_call(params), 200, -32602)
    message = body["error"]["message"]
    for name in (
        "pdf_to_markdown",
        "ocr_image",
        "parse_spreadsheet",
        "convert_document",
        "url_to_clean_text",
    ):
        assert name in message
    assert "Example:" in message
    assert body["error"]["data"]["example"]["method"] == "tools/call"


@pytest.mark.parametrize("params", [_OMITTED, None])
def test_transport_params_missing_or_null_shows_params_shape(client, params):
    body = _transport_error(client, _tools_call(params), 200, -32602)
    message = body["error"]["message"]
    assert '"name"' in message and '"arguments"' in message
    assert "Example:" in message


def test_transport_params_array_is_hinted_envelope_error(client):
    body = _transport_error(client, _tools_call([]), 400, -32602, req_id=None)
    message = body["error"]["message"]
    assert message.startswith("Invalid request: the body must be a single JSON-RPC 2.0")
    assert "Example:" in message


def test_transport_batch_body_is_hinted_envelope_error(client):
    body = _transport_error(
        client,
        [
            {"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 11, "method": "foo/bar"},
        ],
        400,
        -32602,
        req_id=None,
    )
    message = body["error"]["message"]
    assert message.startswith("Invalid request: the body must be a single JSON-RPC 2.0")
    assert "Batch arrays" in message
    assert "Example:" in message


@pytest.mark.parametrize("raw", [b'"hello"', b"null", b"42"])
def test_transport_non_object_body_is_hinted_envelope_error(client, raw):
    r = client.post("/mcp", content=raw, headers={**HEADERS, "Content-Type": "application/json"})
    assert r.status_code == 400
    assert "pydantic.dev" not in r.text
    body = r.json()
    assert body["id"] is None
    assert body["error"]["code"] == -32602
    assert "Hint:" in body["error"]["message"]
    assert "Example:" in body["error"]["message"]


def test_transport_initialize_no_params_hinted(client):
    body = _transport_error(
        client, {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, 200, -32602, req_id=1
    )
    message = body["error"]["message"]
    for field in ("protocolVersion", "capabilities", "clientInfo"):
        assert field in message
    assert "Example:" in message
    assert body["error"]["data"]["example"]["clientInfo"]["name"]


def test_transport_unknown_method_hinted(client):
    body = _transport_error(
        client, {"jsonrpc": "2.0", "id": 9, "method": "bogus/method"}, 200, -32601, req_id=9
    )
    message = body["error"]["message"]
    assert message.startswith("Method not found")
    for method in ("initialize", "tools/list", "tools/call"):
        assert method in message
    assert "Example:" in message


def test_transport_per_tool_mount_unknown_method_hinted(client):
    r = client.post(
        "/paid/mcp/pdf_to_markdown",
        json={"jsonrpc": "2.0", "id": 3, "method": "bogus/method"},
        headers=HEADERS,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == 3
    assert body["error"]["code"] == -32601
    assert "Hint:" in body["error"]["message"]


def test_transport_parse_error_untouched(client):
    r = client.post(
        "/mcp",
        content=b"this is not json{{{",
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    assert r.status_code == 400
    body = r.json()
    assert body["error"]["code"] == -32700
    assert "Hint:" not in body["error"]["message"]


def test_transport_oversized_body_still_succeeds(client):
    # A valid tools/call whose body exceeds the 256 KB hint-context
    # cap (and whose response exceeds the 512 KB buffer cap) must
    # stream through intact: the tee never holds the body back.
    text = "hello world\n" * 50000  # 600 KB of text
    file_b64 = base64.b64encode(text.encode()).decode()
    payload = {
        "jsonrpc": "2.0",
        "id": 21,
        "method": "tools/call",
        "params": {
            "name": "convert_document",
            "arguments": {"file_base64": file_b64, "filename": "big.txt"},
        },
    }
    assert len(file_b64) > 256 * 1024
    r = client.post("/mcp", json=payload, headers=HEADERS)
    assert r.status_code == 200
    result = r.json()["result"]
    assert result["isError"] is False
    assert result["content"][0]["text"] == text.rstrip("\n")


def test_transport_oversized_invalid_args_get_generic_hint(client):
    # Past the context cap the request shape is unknown, so the
    # generic params hint applies instead of a tool-specific one.
    body = _transport_error(
        client,
        _tools_call({"name": "pdf_to_markdown", "arguments": "x" * 300000}),
        200,
        -32602,
    )
    assert '"params" must be a JSON object' in body["error"]["message"]


# --- Structured error form + plain corrective phrasing (rubric round 3) ---
# Error results carry the same guidance as machine-readable
# structuredContent, validation problems read as "must be ..." fix
# instructions with a valid example, and prompts/resources not-found
# errors are hinted like every other error surface.


def _structured_error(body: dict) -> dict:
    result = body["result"]
    assert result["isError"] is True
    return result["structuredContent"]["error"]


def _post_raw(client, payload):
    return client.post("/mcp", json=payload, headers=HEADERS)


def test_missing_pdf_arg_error_has_structured_form(client):
    body = _call(client, "pdf_to_markdown", {})
    err = _structured_error(body)
    assert err["code"] == "invalid_arguments"
    assert err["tool"] == "pdf_to_markdown"
    assert "pdf_base64" in err["message"]
    assert "Hint:" in err["message"]
    assert err["hint"]
    assert err["example"]["arguments"] == {"pdf_base64": "JVBERi0xLjQK...", "max_pages": 100}
    assert err["problems"][0]["argument"] == "pdf_base64"


def test_validation_text_uses_plain_corrective_phrasing(client):
    text = _error_text(_call(client, "pdf_to_markdown", {}))
    assert "'pdf_base64' must be a non-empty base64 string" in text
    assert "Valid example:" in text
    text = _error_text(_call(client, "pdf_to_markdown", {"pdf_base64": B64_TXT, "max_pages": "x"}))
    assert "'max_pages' must be an integer between 1 and 1000" in text
    assert "Valid example: 100" in text
    assert "unable to parse" not in text  # no raw validator wording
    text = _error_text(_call(client, "url_to_clean_text", {"url": 42}))
    assert "'url' must be a public http(s) URL" in text


def test_multi_problem_error_lists_each_argument(client):
    body = _call(client, "pdf_to_markdown", {"pdf_base64": 42, "max_pages": "x"})
    err = _structured_error(body)
    assert {p["argument"] for p in err["problems"]} == {"pdf_base64", "max_pages"}
    text = _error_text(body)
    assert "'pdf_base64' must be" in text and "'max_pages' must be" in text


def test_domain_error_has_structured_form(client):
    body = _call(client, "url_to_clean_text", {"url": "ftp://example.com/file"})
    err = _structured_error(body)
    assert err["code"] == "tool_error"
    assert "only http(s)" in err["message"]
    assert "http" in err["hint"]
    assert err["example"]["arguments"] == {"url": "https://example.com/article"}


def test_unknown_tool_error_has_structured_form(client):
    body = _call(client, "no_such_tool", {})
    err = _structured_error(body)
    assert err["code"] == "unknown_tool"
    assert "pdf_to_markdown" in err["hint"] and "url_to_clean_text" in err["hint"]


def test_prompts_get_unknown_prompt_hinted(client):
    r = _post_raw(
        client,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "prompts/get",
            "params": {"name": "nope", "arguments": {}},
        },
    )
    assert r.status_code == 200
    err = r.json()["error"]
    assert err["code"] == -32602
    assert "Unknown prompt" in err["message"]
    assert "Hint:" in err["message"]
    assert "prompts/list" in err["data"]["hint"]


def test_resources_read_not_found_hinted(client):
    r = _post_raw(
        client,
        {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "file:///nope"}},
    )
    assert r.status_code == 200
    err = r.json()["error"]
    assert err["code"] == -32602
    assert "Hint:" in err["message"]
    assert err["data"]["uri"] == "file:///nope"  # SDK context preserved
    assert err["data"]["example"] == {"uri": "skill://doc-convert-mcp/SKILL.md"}
