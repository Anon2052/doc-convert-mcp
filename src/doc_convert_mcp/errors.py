"""Actionable error hints for MCP tool responses.

MCPize's health check scores "Error Hints" per tool: an error result
should tell the calling agent what was wrong, what a valid call looks
like, and what to do next — not just that the call failed. Three layers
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
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.middleware import Middleware

if TYPE_CHECKING:
    from fastmcp.server.middleware import CallNext, MiddlewareContext
    from fastmcp.tools.base import ToolResult
    from mcp import types as mt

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


def _describe_validation_error(err: dict) -> str:
    loc = ".".join(str(part) for part in err.get("loc", ())) or "arguments"
    kind = err.get("type", "")
    if kind in ("missing", "missing_argument"):
        return f"argument '{loc}' is required but was not provided"
    if kind == "unexpected_keyword_argument":
        return f"argument '{loc}' is not accepted by this tool"
    detail = err.get("msg", "invalid value")
    got = err.get("input")
    got_text = repr(got)
    if len(got_text) > 60:
        got_text = got_text[:57] + "..."
    return f"argument '{loc}': {detail} (got {got_text})"


def validation_message(tool_name: str, error: ValidationError) -> str:
    """Render a FastMCP argument-validation failure with a usage hint."""
    cause = error.__cause__
    problems: list[str] = []
    errors = getattr(cause, "errors", None)
    if callable(errors):
        problems = [_describe_validation_error(err) for err in errors()]
    if not problems:
        problems = [str(error)]
    usage = TOOL_USAGE.get(tool_name, "")
    text = f"Invalid arguments for tool '{tool_name}': " + "; ".join(problems) + "."
    if usage:
        text = hinted(text, usage)
    return text


def unknown_tool_message(tool_name: str, available: tuple[str, ...]) -> str:
    """Render an unknown-tool call with the list of valid tools."""
    names = ", ".join(available)
    return hinted(
        f"Unknown tool: {tool_name!r}",
        f"this server provides {len(available)} tool(s): {names}. "
        "Call tools/list to see each tool's arguments, then retry with one of those names.",
    )


class ErrorHintsMiddleware(Middleware):
    """Ensure every tool error result carries actionable guidance."""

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
            raise ToolError(validation_message(name, exc)) from exc
        except NotFoundError as exc:
            raise ToolError(unknown_tool_message(name, self._tool_names)) from exc
        except ToolError as exc:
            message = str(exc)
            usage = TOOL_USAGE.get(name)
            if usage and "Hint:" not in message:
                raise ToolError(hinted(message, usage)) from exc
            raise
