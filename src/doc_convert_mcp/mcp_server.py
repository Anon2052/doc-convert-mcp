"""FastMCP server: document-conversion tools over streamable HTTP."""

from __future__ import annotations

import base64
import binascii

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import SERVER_VERSION, converters
from .converters import ConversionError
from .skills import (
    SKILL_MD,
    SKILL_MIME,
    SKILL_NAME,
    SKILL_URI,
    SkillsExtension,
    skill_frontmatter,
)

mcp = FastMCP(
    "doc-convert-mcp",
    version=SERVER_VERSION,
    instructions=(
        "Document conversion tools. "
        "pdf_to_markdown: PDF bytes (base64) -> Markdown, one section per page. "
        "ocr_image: image bytes (base64) -> recognized text. "
        "parse_spreadsheet: CSV/XLSX bytes (base64) + filename -> Markdown tables. "
        "url_to_clean_text: fetch a public http(s) URL -> main text content. "
        f"Skill: {SKILL_URI} (usage instructions for these tools; "
        "SEP-2640: enumerate via skills/list, fetch one via skills/get)."
    ),
)


def _b64decode(data_b64: str, label: str) -> bytes:
    try:
        return base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ConversionError(f"{label}: invalid base64 ({exc})") from exc


@mcp.tool(
    name="pdf_to_markdown",
    title="Convert PDF to Markdown",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def pdf_to_markdown(pdf_base64: str, max_pages: int = 100) -> str:
    """Convert a PDF (base64-encoded bytes) to Markdown, one section per page.

    Args:
        pdf_base64: The PDF file contents, base64-encoded.
        max_pages: Maximum pages to extract (default 100).
    """
    return converters.pdf_to_markdown(_b64decode(pdf_base64, "PDF"), max_pages=max_pages)


@mcp.tool(
    name="ocr_image",
    title="OCR Image to Text",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def ocr_image(image_base64: str, lang: str = "eng") -> str:
    """Run OCR on an image (base64-encoded bytes) and return recognized text.

    Args:
        image_base64: The image file contents, base64-encoded.
        lang: Tesseract language code (default 'eng').
    """
    return converters.ocr_image(_b64decode(image_base64, "image"), lang=lang)


@mcp.tool(
    name="parse_spreadsheet",
    title="Parse Spreadsheet to Markdown",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def parse_spreadsheet(file_base64: str, filename: str) -> str:
    """Parse a CSV or XLSX file (base64-encoded bytes) into Markdown tables.

    Args:
        file_base64: The spreadsheet file contents, base64-encoded.
        filename: Original filename (used to detect .csv vs .xlsx).
    """
    return converters.parse_spreadsheet(_b64decode(file_base64, "spreadsheet"), filename)


@mcp.tool(
    name="convert_document",
    title="Convert Any Document to Markdown",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def convert_document(file_base64: str, filename: str) -> str:
    """Convert a document file (base64-encoded bytes) to Markdown or text.

    Dispatches on the filename extension. Supported: PDF, images (OCR),
    spreadsheets (CSV, XLSX, XLSM, XLS, ODS), DOCX, PPTX, RTF, EPUB,
    TXT, MD, HTML, JSON, XML.

    Args:
        file_base64: The file contents, base64-encoded.
        filename: Original filename (its extension selects the converter).
    """
    return converters.convert_document(_b64decode(file_base64, "document"), filename)


@mcp.tool(
    name="url_to_clean_text",
    title="Fetch URL as Clean Text",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
def url_to_clean_text(url: str) -> str:
    """Fetch a public http(s) URL and return its main text content as plain text.

    Args:
        url: The http(s) URL to fetch. Private/loopback hosts are rejected.
    """
    return converters.url_to_clean_text(url)


@mcp.resource(
    SKILL_URI,
    mime_type=SKILL_MIME,
    name=SKILL_NAME,
    description=skill_frontmatter()["description"],
)
def skill_readme() -> str:
    """SEP-2640 skill payload: usage instructions for this server's tools."""
    return SKILL_MD


# SEP-2640 skills extension: skills/list + skills/get (+ capability declaration).
mcp.add_extension(SkillsExtension())


# --- Per-tool servers (2026-11-21 per-tool-URL round) ------------------------
# Each cataloged tool is ALSO registered on its own single-tool FastMCP
# server so rest_app can mount it at /paid/mcp/<tool>. The Bazaar indexer
# catalogs a resource per URL; the shared aggregate /paid/mcp URL never
# indexed, so every tool gets its own paid URL whose endpoint serves
# exactly that one tool. Registrations reuse the SAME function objects
# and the SAME name/title/annotations as the aggregate server above —
# the tool objects are identical, only the server (and therefore the
# mount URL) differs. convert_document joined the per-tool set on
# 2026-12-04: its /paid/mcp/convert_document resource is in fact
# cataloged in the Bazaar feed, but without a per-tool mount its 402
# challenge resolved bazaar metadata only for tools/call-envelope
# bodies — empty-body indexer probes got none, so settled payments
# never credited the resource (attribution gap).


def _single_tool_server(tool_name: str, title: str, annotations, fn) -> FastMCP:  # noqa: ANN001, ANN202
    srv = FastMCP(
        f"doc-convert-mcp-{tool_name}",
        version=SERVER_VERSION,
        instructions=(
            f"Single-tool endpoint for the doc-convert-mcp {tool_name} tool. "
            "This server exposes exactly one tool; the full tool set lives "
            "on the aggregate doc-convert-mcp server."
        ),
    )
    srv.tool(name=tool_name, title=title, annotations=annotations)(fn)
    return srv


TOOL_SERVERS: dict[str, FastMCP] = {
    "pdf_to_markdown": _single_tool_server(
        "pdf_to_markdown",
        "Convert PDF to Markdown",
        ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
        pdf_to_markdown,
    ),
    "ocr_image": _single_tool_server(
        "ocr_image",
        "OCR Image to Text",
        ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
        ocr_image,
    ),
    "parse_spreadsheet": _single_tool_server(
        "parse_spreadsheet",
        "Parse Spreadsheet to Markdown",
        ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
        parse_spreadsheet,
    ),
    "url_to_clean_text": _single_tool_server(
        "url_to_clean_text",
        "Fetch URL as Clean Text",
        ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
        ),
        url_to_clean_text,
    ),
    "convert_document": _single_tool_server(
        "convert_document",
        "Convert Any Document to Markdown",
        ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
        convert_document,
    ),
}
