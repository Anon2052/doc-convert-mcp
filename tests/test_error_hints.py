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
