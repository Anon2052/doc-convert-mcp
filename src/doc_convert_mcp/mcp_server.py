"""FastMCP server: document-conversion tools over streamable HTTP."""

from __future__ import annotations

import base64
import binascii
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import SERVER_VERSION, converters
from .converters import ConversionError
from .errors import ErrorHintsMiddleware, hinted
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
        "Tool errors return isError results whose text names the problem "
        "and carries a Hint: with the valid call shape and an example. "
        f"Skill: {SKILL_URI} (usage instructions for these tools; "
        "SEP-2640: enumerate via skills/list, fetch one via skills/get)."
    ),
    middleware=[
        ErrorHintsMiddleware(
            (
                "pdf_to_markdown",
                "ocr_image",
                "parse_spreadsheet",
                "convert_document",
                "url_to_clean_text",
            )
        )
    ],
)


def _b64decode(data_b64: str, label: str) -> bytes:
    try:
        return base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ConversionError(
            hinted(
                f"{label}: invalid base64 ({exc})",
                "pass standard base64 (A-Z, a-z, 0-9, +, /, = padding) of "
                "the raw file bytes, with no data: URL prefix or line breaks",
            )
        ) from exc


@mcp.tool(
    name="pdf_to_markdown",
    title="Convert PDF to Markdown",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def pdf_to_markdown(
    pdf_base64: Annotated[
        str,
        Field(min_length=1, max_length=40_000_000, examples=["JVBERi0xLjQK..."]),
    ],
    max_pages: Annotated[
        int,
        Field(ge=1, le=1000, examples=[100]),
    ] = 100,
) -> str:
    """Convert a PDF (base64-encoded bytes) to Markdown, one section per page.

    Returns one "## Page N" section per extracted page; output past
    max_pages is truncated with a note naming the total page count.
    Encrypted PDFs are rejected. Input limit: 25 MB decoded.

    Example: {"pdf_base64": "JVBERi0xLjQK...", "max_pages": 100}

    Errors: invalid base64, empty input, an oversized file, a corrupt
    or non-PDF payload, or an encrypted PDF returns an isError result
    naming the failure. Every error text carries a Hint: with the
    valid call shape and the next step to try.

    Args:
        pdf_base64: The PDF file contents, base64-encoded (standard
            base64 of the raw bytes, no data: URL prefix).
        max_pages: Maximum pages to extract (integer 1-1000, default 100).
    """
    try:
        return converters.pdf_to_markdown(_b64decode(pdf_base64, "PDF"), max_pages=max_pages)
    except ConversionError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="ocr_image",
    title="OCR Image to Text",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def ocr_image(
    image_base64: Annotated[
        str,
        Field(min_length=1, max_length=40_000_000, examples=["iVBORw0KGgo..."]),
    ],
    lang: Annotated[
        str,
        Field(min_length=3, max_length=32, examples=["eng"]),
    ] = "eng",
) -> str:
    """Run OCR on an image (base64-encoded bytes) and return recognized text.

    Supported image formats: PNG, JPEG, TIFF, BMP, GIF, WEBP, PPM.
    Input limit: 25 MB decoded. Returns the recognized text only
    (empty string when no text is found).

    Example: {"image_base64": "iVBORw0KGgo...", "lang": "eng"}

    Errors: invalid base64, an unrecognized or unsupported image
    format, an oversized file, or an unknown language code returns
    an isError result naming the failure. Every error text carries a
    Hint: with the valid call shape and the next step to try.

    Args:
        image_base64: The image file contents, base64-encoded
            (standard base64 of the raw bytes, no data: URL prefix).
        lang: Tesseract language code (default 'eng'; e.g. 'spa',
            'deu', 'fra', or combinations like 'eng+spa').
    """
    try:
        return converters.ocr_image(_b64decode(image_base64, "image"), lang=lang)
    except ConversionError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="parse_spreadsheet",
    title="Parse Spreadsheet to Markdown",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def parse_spreadsheet(
    file_base64: Annotated[
        str,
        Field(min_length=1, max_length=40_000_000, examples=["UEsDBBQ..."]),
    ],
    filename: Annotated[
        str,
        Field(min_length=1, max_length=255, examples=["budget.xlsx"]),
    ],
) -> str:
    """Parse a CSV or XLSX file (base64-encoded bytes) into Markdown tables.

    Supported: .csv, .xlsx, .xlsm, .xls, .ods — the filename extension
    selects the parser, so filename must carry the real extension.
    Returns one Markdown table per sheet (max 5000 rows x 50 columns
    per sheet, truncated with a note). Input limit: 25 MB decoded.

    Example: {"file_base64": "UEsDBBQ...", "filename": "budget.xlsx"}

    Errors: invalid base64, an unsupported extension, a workbook
    whose format does not match the extension, or an oversized file
    returns an isError result naming the failure. Every error text
    carries a Hint: with the valid call shape and the next step.

    Args:
        file_base64: The spreadsheet file contents, base64-encoded
            (standard base64 of the raw bytes, no data: URL prefix).
        filename: Original filename with extension (e.g.
            'budget.xlsx' or 'data.csv'); the extension selects
            the parser.
    """
    try:
        return converters.parse_spreadsheet(_b64decode(file_base64, "spreadsheet"), filename)
    except ConversionError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="convert_document",
    title="Convert Any Document to Markdown",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def convert_document(
    file_base64: Annotated[
        str,
        Field(min_length=1, max_length=40_000_000, examples=["JVBERi0xLjQK..."]),
    ],
    filename: Annotated[
        str,
        Field(min_length=1, max_length=255, examples=["report.pdf"]),
    ],
) -> str:
    """Convert a document file (base64-encoded bytes) to Markdown or text.

    Dispatches on the filename extension. Supported: PDF, images (OCR),
    spreadsheets (CSV, XLSX, XLSM, XLS, ODS), DOCX, PPTX, RTF, EPUB,
    TXT, MD, HTML, JSON, XML. A PDF payload is also recognized by its
    %PDF header when the filename has no usable extension. Input
    limit: 25 MB decoded.

    Example: {"file_base64": "JVBERi0xLjQK...", "filename": "report.pdf"}

    Errors: invalid base64, an unsupported or missing filename
    extension, a file whose format does not match its extension, a
    corrupt file, or an oversized file returns an isError result
    naming the failure. Every error text carries a Hint: with the
    valid call shape and the next step to try.

    Args:
        file_base64: The file contents, base64-encoded (standard
            base64 of the raw bytes, no data: URL prefix).
        filename: Original filename with extension (e.g.
            'report.pdf', 'notes.docx'); the extension selects
            the converter.
    """
    try:
        return converters.convert_document(_b64decode(file_base64, "document"), filename)
    except ConversionError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="url_to_clean_text",
    title="Fetch URL as Clean Text",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
def url_to_clean_text(
    url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=4096,
            examples=["https://example.com/article"],
        ),
    ],
) -> str:
    """Fetch a public http(s) URL and return its main text content as plain text.

    Use to read one specific page you already have the URL for.
    Returns the page's main text with markup, scripts, and navigation
    stripped. Only public internet hosts are fetched: private,
    loopback, and link-local addresses are rejected, redirects are
    followed up to 5 hops, and pages over 5 MB or without readable
    text return an error.

    Example: {"url": "https://example.com/article"}

    Errors: a non-http(s) URL, a missing hostname, an unresolvable or
    non-public host, an HTTP error status, a timeout, an unsupported
    content type, or a page with no extractable text returns an
    isError result naming the failure. Every error text carries a
    Hint: with the valid call shape and the next step to try.

    Args:
        url: The http(s) URL to fetch (public host with a hostname,
            e.g. https://example.com/page). Private/loopback hosts
            are rejected.
    """
    try:
        return converters.url_to_clean_text(url)
    except ConversionError as exc:
        raise ToolError(str(exc)) from exc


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
            "on the aggregate doc-convert-mcp server. "
            "Tool errors return isError results whose text names the "
            "problem and carries a Hint: with the valid call shape."
        ),
        middleware=[ErrorHintsMiddleware((tool_name,))],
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
