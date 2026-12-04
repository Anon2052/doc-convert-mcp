"""End-to-end MCP protocol tests via FastMCP's in-memory client."""

from __future__ import annotations

import asyncio
import base64

import pytest
from fastmcp import Client

from doc_convert_mcp import SERVER_VERSION
from doc_convert_mcp.mcp_server import TOOL_SERVERS, mcp
from tests.test_converters import make_pdf_bytes  # noqa: F401


@pytest.fixture(autouse=True)
def _isolated_billing_db(monkeypatch, tmp_path):
    """M-1: the replay table is persistent — point every test at a scratch
    DB so claims can never leak between tests (or touch the real path)."""
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "billing.db"))


def _run(coro):
    return asyncio.run(coro)


def test_all_five_tools_registered():
    # Nov 21 live server adds convert_document (any-format upload tool).
    async def go():
        async with Client(mcp) as client:
            tools = await client.list_tools()
            return {t.name for t in tools}

    names = _run(go())
    assert names == {
        "pdf_to_markdown",
        "ocr_image",
        "parse_spreadsheet",
        "url_to_clean_text",
        "convert_document",
    }


def test_server_info_version_matches_registry():
    # Registry drift regression (2026-12-04): serverInfo must report the
    # Official MCP Registry published version, pinned via SERVER_VERSION
    # on the aggregate server and every per-tool server alike.
    async def go(server):
        async with Client(server) as client:
            return client.server_info

    info = _run(go(mcp))
    assert info.name == "doc-convert-mcp"
    assert info.version == SERVER_VERSION == "4.1.4"
    for tool_name, server in TOOL_SERVERS.items():
        tool_info = _run(go(server))
        assert tool_info.name == f"doc-convert-mcp-{tool_name}"
        assert tool_info.version == SERVER_VERSION


def test_tool_descriptions_present():
    async def go():
        async with Client(mcp) as client:
            return await client.list_tools()

    for tool in _run(go()):
        assert tool.description, f"tool {tool.name} has no description"


def test_tool_titles_and_annotations():
    """Claude directory readiness: every tool exposes a human title plus
    readOnly/destructive/idempotent/openWorld annotation hints."""

    async def go():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {t.name: t for t in _run(go())}
    expected = {
        "pdf_to_markdown": ("Convert PDF to Markdown", False),
        "ocr_image": ("OCR Image to Text", False),
        "parse_spreadsheet": ("Parse Spreadsheet to Markdown", False),
        "url_to_clean_text": ("Fetch URL as Clean Text", True),
        "convert_document": ("Convert Any Document to Markdown", False),
    }
    assert set(tools) == set(expected)
    for name, (title, open_world) in expected.items():
        tool = tools[name]
        assert tool.title == title, f"{name} title"
        ann = tool.annotations
        assert ann is not None, f"{name} missing annotations"
        assert ann.read_only_hint is True, f"{name} readOnlyHint"
        assert ann.destructive_hint is False, f"{name} destructiveHint"
        # Open-world tools fetch live external state, so they are NOT
        # idempotent; closed-world tools are.
        assert ann.idempotent_hint is (not open_world), f"{name} idempotentHint"
        assert ann.open_world_hint is open_world, f"{name} openWorldHint"


def test_mcp_pdf_to_markdown_roundtrip():
    pdf_b64 = base64.b64encode(make_pdf_bytes("MCP Hello")).decode()

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("pdf_to_markdown", {"pdf_base64": pdf_b64})

    result = _run(go())
    text = "".join(c.text for c in result.content if hasattr(c, "text"))
    assert "MCP Hello" in text


def test_mcp_parse_spreadsheet_roundtrip():
    csv_b64 = base64.b64encode(b"a,b\n1,2\n").decode()

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(
                "parse_spreadsheet", {"file_base64": csv_b64, "filename": "t.csv"}
            )

    result = _run(go())
    text = "".join(c.text for c in result.content if hasattr(c, "text"))
    assert "| a | b |" in text


def test_mcp_tool_error_surfaces_cleanly():
    from fastmcp.exceptions import ToolError

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("pdf_to_markdown", {"pdf_base64": "!!!not-base64!!!"})

    with pytest.raises(ToolError, match="invalid base64"):
        _run(go())
