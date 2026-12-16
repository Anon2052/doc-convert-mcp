"""Pure document-conversion functions.

No web-framework dependencies here so the logic is testable in isolation and
reusable from both the MCP tools and the REST endpoints.
"""

from __future__ import annotations

import csv
import html.parser
import io
import ipaddress
import json
import posixpath
import socket
import time
import urllib.parse
import zipfile
from typing import NamedTuple

import httpcore
import httpx
import xlrd
from defusedxml import ElementTree as _SafeET
from docx import Document as _DocxDocument
from docx.table import Table as _DocxTable
from docx.text.paragraph import Paragraph as _DocxParagraph
from odf import text as _odf_text
from odf.opendocument import load as _odf_load
from odf.table import Table as _OdfTable
from odf.table import TableCell as _OdfTableCell
from odf.table import TableRow as _OdfTableRow
from openpyxl import load_workbook
from PIL import Image, UnidentifiedImageError
from pptx import Presentation as _PptxPresentation
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pytesseract import TesseractNotFoundError, image_to_string
from striprtf.striprtf import rtf_to_text as _rtf_extract

from .errors import hinted

MAX_FILE_BYTES = 25 * 1024 * 1024  # 25 MB per input file
MAX_PDF_PAGES = 100
MAX_PDF_TEXT_CHARS = 10 * 1024 * 1024  # 10M chars extracted-text cap (H-6)
MAX_TABLE_ROWS = 5000
MAX_TABLE_COLS = 50
MAX_URL_BYTES = 5 * 1024 * 1024  # 5 MB cap on fetched pages
MAX_REDIRECT_HOPS = 5  # H-1: manual redirect walk, validated per hop
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# H-6: zip-bomb guardrails for xlsx/xlsm (openpyxl inflates with no limit)
MAX_ZIP_UNCOMPRESSED_BYTES = 200 * 1024 * 1024  # 200 MB aggregate uncompressed
MAX_ZIP_COMPRESSION_RATIO = 100  # per-entry uncompressed:compressed
MAX_ZIP_ENTRIES = 10_000
URL_USER_AGENT = "doc-convert-mcp/0.1.0 (+https://github.com/Anon2052/doc-convert-mcp)"
# Ghostscript advisory (CVE-2026-125396 "Upload2Shell", Render 2026-11-25):
# Pillow renders EPS by shelling out to the `gs` binary. The live image ships
# no Ghostscript (verified 2026-12-04 against :20261203), but this allowlist
# keeps the path closed even if a future base image adds it. Enforced in
# ocr_image() after Image.open() (header parse only) and before img.load()
# (the call that would invoke Ghostscript for EPS).
OCR_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "MPO", "TIFF", "BMP", "GIF", "WEBP", "PPM"})
# Deliberate pixel cap for OCR inputs (v2.7.0 checklist, 2026-12-09): Pillow's
# default decompression-bomb guard only errors above ~2x89M pixels, so a
# crafted image inside the 25 MB input cap could transiently allocate several
# hundred MB during load() before rejection. 40M pixels (~6325x6325) is far
# above any legitimate OCR page scan while bounding worst-case decode memory
# to roughly 160 MB (RGBA). Checked from the header dimensions before load().
MAX_OCR_PIXELS = 40_000_000


class ConversionError(Exception):
    """Raised when input cannot be converted (corrupt, unsupported, oversized)."""


def _check_size(data: bytes, label: str) -> None:
    if not data:
        raise ConversionError(
            hinted(
                f"{label}: empty input",
                "pass the file contents base64-encoded; the decoded bytes must not be empty",
            )
        )
    if len(data) > MAX_FILE_BYTES:
        raise ConversionError(
            hinted(
                f"{label}: {len(data)} bytes exceeds {MAX_FILE_BYTES} byte limit",
                "inputs are limited to 25 MB; split the file or convert a smaller excerpt",
            )
        )


# ---------------------------------------------------------------- PDF -> Markdown


def pdf_to_markdown(data: bytes, max_pages: int = MAX_PDF_PAGES) -> str:
    """Extract text from a PDF and render it as Markdown, one section per page."""
    _check_size(data, "PDF")
    try:
        reader = PdfReader(io.BytesIO(data))
    except (PdfReadError, ValueError) as exc:
        raise ConversionError(
            hinted(
                f"PDF: unreadable or corrupt ({exc})",
                "pass base64 that decodes to a valid PDF file (starting "
                "with %PDF); re-export or re-download the PDF if it is damaged",
            )
        ) from exc
    if reader.is_encrypted:
        raise ConversionError(
            hinted(
                "PDF: encrypted PDFs are not supported",
                "remove the PDF password/encryption first, then retry",
            )
        )
    pages = reader.pages[: max_pages if max_pages > 0 else MAX_PDF_PAGES]
    sections: list[str] = []
    total_text = 0
    for i, page in enumerate(pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception as exc:  # a single bad page must not kill the document
            text = f"[page {i} could not be extracted: {exc}]"
        text = text.strip()
        # H-6: a crafted PDF can repeat a giant text stream on every page
        # (pypdf's cap is per-page-count, not per-text-volume).
        total_text += len(text)
        if total_text > MAX_PDF_TEXT_CHARS:
            sections.append(
                f"_[truncated: extracted text exceeded the {MAX_PDF_TEXT_CHARS} char limit]_"
            )
            break
        sections.append(f"## Page {i}\n\n{text if text else '_[no extractable text]_'}")
    if len(reader.pages) > len(pages):
        sections.append(f"_[truncated: showing first {len(pages)} of {len(reader.pages)} pages]_")
    return "\n\n".join(sections)


# ---------------------------------------------------------------- OCR


def ocr_image(data: bytes, lang: str = "eng") -> str:
    """Run OCR on an image and return the recognized text."""
    _check_size(data, "image")
    try:
        img = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError) as exc:
        raise ConversionError(
            hinted(
                f"image: unrecognized image data ({exc})",
                "pass base64 that decodes to a PNG, JPEG, TIFF, BMP, GIF, WEBP, or PPM image",
            )
        ) from exc
    # Format allowlist BEFORE load(): Image.open() only parses the header,
    # while load() decodes pixels — and for EPS that means Pillow shells out
    # to Ghostscript (CVE-2026-125396). Reject EPS and every other
    # non-allowlisted format here so no decoder outside the list ever runs.
    if img.format not in OCR_IMAGE_FORMATS:
        raise ConversionError(
            hinted(
                f"image: format {img.format!r} is not supported for OCR "
                f"(allowed: {', '.join(sorted(OCR_IMAGE_FORMATS))})",
                "convert the image to PNG or JPEG first, then retry",
            )
        )
    # Pixel cap BEFORE load(): img.size comes from the header, so an
    # oversized image is rejected without decoding a single pixel.
    width, height = img.size
    if width * height > MAX_OCR_PIXELS:
        raise ConversionError(
            hinted(
                f"image: {width}x{height} ({width * height:,} pixels) exceeds "
                f"the {MAX_OCR_PIXELS:,}-pixel OCR limit",
                "downscale the image (e.g. to under 6000x6000) and retry",
            )
        )
    try:
        img.load()
    except Image.DecompressionBombError as exc:
        raise ConversionError(
            hinted(
                f"image: decompression-bomb guard tripped ({exc})",
                "the image dimensions are implausibly large; downscale the image and retry",
            )
        ) from exc
    except (UnidentifiedImageError, OSError) as exc:
        raise ConversionError(
            hinted(
                f"image: unrecognized image data ({exc})",
                "pass base64 that decodes to a PNG, JPEG, TIFF, BMP, GIF, WEBP, or PPM image",
            )
        ) from exc
    if img.mode not in ("L", "RGB"):
        img = img.convert("RGB")
    try:
        text = image_to_string(img, lang=lang)
    except TesseractNotFoundError as exc:
        raise ConversionError(
            hinted(
                "OCR: tesseract binary not found. Install tesseract-ocr "
                "(e.g. `apt install tesseract-ocr`) to enable OCR.",
                "this is a server configuration issue, not a problem with your call; retry later",
            )
        ) from exc
    except Exception as exc:
        raise ConversionError(
            hinted(
                f"OCR failed: {exc}",
                "check that lang is a valid tesseract language code (e.g. "
                "'eng', 'spa', 'deu') and that the image is legible",
            )
        ) from exc
    return text.strip()


# ---------------------------------------------------------------- Spreadsheets


def _rows_to_markdown(rows: list[list[str]]) -> str:
    rows = [r[:MAX_TABLE_COLS] for r in rows[:MAX_TABLE_ROWS]]
    if not rows:
        return "_[empty sheet]_"
    width = max(len(r) for r in rows)
    norm = [r + [""] * (width - len(r)) for r in rows]

    def esc(cell: str) -> str:
        return cell.replace("|", "\\|").replace("\n", " ").strip()

    header, *body = norm
    lines = [
        "| " + " | ".join(esc(c) for c in header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    lines.extend("| " + " | ".join(esc(c) for c in r) + " |" for r in body)
    if len(rows) >= MAX_TABLE_ROWS:
        lines.append(f"\n_[truncated at {MAX_TABLE_ROWS} rows]_")
    return "\n".join(lines)


def _guard_zip(data: bytes, label: str) -> None:
    """Pre-scan a zip container (xlsx/xlsm) for decompression bombs (H-6).

    openpyxl inflates zip entries into memory with no limit — a ~42KB file
    of highly-compressible zeros can hold gigabytes. The pre-scan reads only
    the zip central directory (headers, no entry data), so it is cheap.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ConversionError(
            hinted(
                f"{label}: unreadable workbook ({exc})",
                "pass base64 that decodes to a valid workbook whose format "
                "matches the filename extension (.xlsx/.xlsm/.xls/.ods)",
            )
        ) from exc
    entries = zf.infolist()
    if len(entries) > MAX_ZIP_ENTRIES:
        raise ConversionError(
            hinted(
                f"{label}: zip has {len(entries)} entries (max {MAX_ZIP_ENTRIES})",
                "the workbook archive is too large; split it into smaller files",
            )
        )
    total_uncompressed = 0
    for info in entries:
        size = info.file_size
        total_uncompressed += size
        if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ConversionError(
                hinted(
                    f"{label}: uncompressed zip contents exceed "
                    f"{MAX_ZIP_UNCOMPRESSED_BYTES} byte limit",
                    "the workbook expands beyond the safety limit; split it into smaller files",
                )
            )
        # Per-entry compression ratio catches a single giant entry hiding
        # inside an otherwise-small archive. Skip tiny/directory entries.
        if info.compress_size >= 512 and size > info.compress_size * MAX_ZIP_COMPRESSION_RATIO:
            raise ConversionError(
                hinted(
                    f"{label}: zip entry {info.filename!r} has suspicious "
                    f"compression ratio ({size}/{info.compress_size})",
                    "the workbook archive looks like a decompression bomb "
                    "and was rejected; re-save the workbook and retry",
                )
            )
    zf.close()


def parse_spreadsheet(data: bytes, filename: str) -> str:
    """Parse a CSV or XLSX file into Markdown tables (one section per sheet)."""
    _check_size(data, "spreadsheet")
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext == "csv":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        rows = [row for row in csv.reader(io.StringIO(text)) if any(c.strip() for c in row)]
        return f"## {filename}\n\n{_rows_to_markdown(rows)}"
    if ext in ("xlsx", "xlsm"):
        _guard_zip(data, "spreadsheet")  # H-6: zip-bomb pre-scan
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise ConversionError(
                hinted(
                    f"spreadsheet: unreadable workbook ({exc})",
                    "pass base64 that decodes to a valid workbook whose "
                    "format matches the filename extension",
                )
            ) from exc
        sections = []
        for ws in wb.worksheets:
            rows = [
                ["" if v is None else str(v) for v in row] for row in ws.iter_rows(values_only=True)
            ]
            rows = [r for r in rows if any(c.strip() for c in r)]
            sections.append(f"## Sheet: {ws.title}\n\n{_rows_to_markdown(rows)}")
        wb.close()
        return "\n\n".join(sections) if sections else "_[workbook has no sheets]_"
    if ext == "xls":
        try:
            book = xlrd.open_workbook(file_contents=data)
        except Exception as exc:
            raise ConversionError(
                hinted(
                    f"spreadsheet: unreadable workbook ({exc})",
                    "pass base64 that decodes to a valid workbook whose "
                    "format matches the filename extension",
                )
            ) from exc
        sections = []
        for idx in range(book.nsheets):
            sheet = book.sheet_by_index(idx)
            rows = []
            for r in range(sheet.nrows):
                row = []
                for c in range(sheet.ncols):
                    value = sheet.cell_value(r, c)
                    if isinstance(value, float) and value.is_integer():
                        value = int(value)
                    row.append("" if value is None else str(value))
                rows.append(row)
            rows = [r for r in rows if any(c.strip() for c in r)]
            sections.append(f"## Sheet: {sheet.name}\n\n{_rows_to_markdown(rows)}")
        return "\n\n".join(sections) if sections else "_[workbook has no sheets]_"
    if ext == "ods":
        _guard_zip(data, "spreadsheet")  # H-6: zip-bomb pre-scan
        try:
            ods_doc = _odf_load(io.BytesIO(data))
        except Exception as exc:
            raise ConversionError(
                hinted(
                    f"spreadsheet: unreadable workbook ({exc})",
                    "pass base64 that decodes to a valid workbook whose "
                    "format matches the filename extension",
                )
            ) from exc
        sections = []
        for table in ods_doc.spreadsheet.getElementsByType(_OdfTable):
            rows = []
            for trow in table.getElementsByType(_OdfTableRow):
                cells = []
                for cell in trow.getElementsByType(_OdfTableCell):
                    paras = [
                        "".join(n.data for n in p.childNodes if n.nodeType == n.TEXT_NODE)
                        for p in cell.getElementsByType(_odf_text.P)
                    ]
                    cells.append(" ".join(paras))
                rows.append(cells)
            rows = [r for r in rows if any(c.strip() for c in r)]
            name = table.getAttribute("name") or "Sheet"
            sections.append(f"## Sheet: {name}\n\n{_rows_to_markdown(rows)}")
        return "\n\n".join(sections) if sections else "_[workbook has no sheets]_"
    raise ConversionError(
        hinted(
            f"spreadsheet: unsupported extension '.{ext}' "
            "(supported: .csv, .xlsx, .xlsm, .xls, .ods)",
            "set filename to the original filename with its real "
            "extension, e.g. 'budget.xlsx' or 'data.csv'",
        )
    )


# ---------------------------------------------------------------- URL -> clean text


class _TextExtractor(html.parser.HTMLParser):
    """Minimal HTML -> text: drops script/style, keeps block structure."""

    BLOCK_TAGS = {
        "p",
        "div",
        "br",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "section",
        "article",
        "header",
        "footer",
    }

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        elif tag in self.BLOCK_TAGS and not self._skip:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK_TAGS and not self._skip:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        lines = (line.strip() for line in "".join(self._parts).splitlines())
        return "\n".join(line for line in lines if line)


class _FetchResult(NamedTuple):
    final_url: str
    headers: dict
    status_code: int
    body: bytes
    encoding: str | None


def _validate_url(url: str) -> tuple[urllib.parse.ParseResult, str]:
    """Parse a URL, resolve its host ONCE, and reject anything non-public.

    Returns ``(parsed_parts, pinned_ip)``: the single validated IP literal
    the TCP connection must dial. Every resolved A/AAAA record must be a
    public unicast address.

    Hardening (pre-launch security audit, 2026-10-01):
    - H-1: redirects are walked MANUALLY (follow_redirects=False, max 5
      hops). Every hop's Location is validated BEFORE it is followed.
    - H-2: DNS is resolved exactly ONCE per hop, here. The TCP connection
      dials that validated IP literal via a pinned httpcore network backend
      instead of letting httpcore re-resolve the hostname at connect time
      (the DNS-rebinding TOCTOU). The request URL keeps the original
      hostname, so the Host header and TLS SNI are unchanged. trust_env=False
      on the fetch client: an ambient HTTP(S)_PROXY would do its own DNS and
      silently bypass the pin.
    - H-3: bodies stream (httpx.stream + iter_bytes) with a running byte
      cap on the DECODED body (catches gzip bombs), a Content-Length
      pre-check, and a shared per-fetch deadline against slow-drip.
    """
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError as exc:
        raise ConversionError(
            hinted(
                f"URL: malformed ({exc})",
                "pass a complete http(s) URL with a hostname, e.g. https://ioconnex.dev/trust",
            )
        ) from exc
    if parts.scheme not in ("http", "https"):
        raise ConversionError(
            hinted(
                "URL: only http(s) URLs are allowed",
                "use an http:// or https:// URL, e.g. https://ioconnex.dev/trust",
            )
        )
    host = parts.hostname or ""
    if not host:
        raise ConversionError(
            hinted(
                "URL: missing hostname",
                "include the host in the URL, e.g. https://ioconnex.dev/trust",
            )
        )
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ConversionError(
            hinted(
                f"URL: cannot resolve host '{host}' ({exc})",
                "check the hostname spelling; the host must resolve in public DNS",
            )
        ) from exc
    pinned: str | None = None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        # `not is_global` covers private, loopback, link-local, multicast,
        # reserved, unspecified — AND carrier-grade NAT (100.64.0.0/10),
        # which the individual is_* flags miss on some Python builds.
        if not ip.is_global:
            raise ConversionError(
                hinted(
                    f"URL: host '{host}' resolves to a non-public IP ({ip})",
                    "only public internet hosts can be fetched; private, "
                    "loopback, and link-local addresses are rejected",
                )
            )
        if pinned is None:
            pinned = info[4][0]
    if pinned is None:
        raise ConversionError(
            hinted(
                f"URL: host '{host}' did not resolve to any address",
                "check the hostname spelling; the host must resolve in public DNS",
            )
        )
    return parts, pinned


class _PinnedIPBackend(httpcore.NetworkBackend):
    """httpcore network backend that dials a pre-validated IP literal (H-2)."""

    def __init__(self, pinned_ip: str) -> None:
        self._pinned_ip = pinned_ip
        self._inner = httpcore.SyncBackend()

    def connect_tcp(  # noqa: ANN001, ANN202
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        # `host` is intentionally ignored: the socket must dial the vetted IP.
        return self._inner.connect_tcp(
            self._pinned_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    def connect_unix_socket(self, path, timeout=None, socket_options=None):  # noqa: ANN001, ANN202
        raise httpcore.ConnectError("unix sockets are not supported by the fetch guard")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class _PinnedIPTransport(httpx.HTTPTransport):
    """httpx transport pinning every TCP dial to one validated IP (H-2)."""

    def __init__(self, pinned_ip: str) -> None:
        # Build the pool directly (mirroring httpx.HTTPTransport defaults)
        # with the pinned backend. super().__init__() is deliberately NOT
        # called: it would build an unpinned pool we immediately discard.
        # Coupled to pinned httpx==0.28.1 / httpcore==1.0.9 (see
        # requirements.txt); handle_request/close only touch self._pool.
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, cert=None, trust_env=False),
            network_backend=_PinnedIPBackend(pinned_ip),
        )


def _read_capped(resp: httpx.Response, max_bytes: int, deadline: float) -> bytes:
    """Stream the (decoded) response body with a running byte cap (H-3)."""
    declared = resp.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise ConversionError(
                    hinted(
                        f"URL: content-length {declared} exceeds {max_bytes} byte limit",
                        "the page is larger than the fetch limit; try a "
                        "smaller page or a direct content URL",
                    )
                )
        except ValueError:
            pass  # malformed header; the streaming cap below still applies
    chunks: list[bytes] = []
    total = 0
    # iter_bytes() yields DECODED bytes (gzip/deflate already inflated), so
    # the running total caps decompression bombs, not just wire bytes.
    for chunk in resp.iter_bytes(chunk_size=65536):
        total += len(chunk)
        if total > max_bytes:
            raise ConversionError(
                hinted(
                    f"URL: response body exceeds {max_bytes} byte limit",
                    "the page is larger than the fetch limit; try a smaller "
                    "page or a direct content URL",
                )
            )
        if time.monotonic() > deadline:
            raise ConversionError(
                hinted(
                    "URL: fetch timed out",
                    "the host did not respond in time; retry, or try another "
                    "URL for the same content",
                )
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_guarded(url: str, timeout: int = 20) -> _FetchResult:
    """Fetch with per-hop redirect validation (H-1), DNS pinning (H-2),
    and a streaming body cap (H-3).
    """
    deadline = time.monotonic() + timeout
    current = url
    for _hop in range(MAX_REDIRECT_HOPS + 1):
        # Resolve + validate THIS hop before any socket is opened for it.
        _parts, pinned_ip = _validate_url(current)
        hop_timeout = max(1.0, deadline - time.monotonic())
        transport = _PinnedIPTransport(pinned_ip)
        try:
            with httpx.Client(
                transport=transport,
                timeout=hop_timeout,
                headers={"User-Agent": URL_USER_AGENT},
            ) as client:
                with client.stream("GET", current, follow_redirects=False) as resp:
                    if resp.status_code in _REDIRECT_STATUSES:
                        location = resp.headers.get("location")
                        if not location:
                            raise ConversionError(
                                hinted(
                                    "URL: redirect without Location header",
                                    "the host returned a redirect with no target; "
                                    "try the final URL directly",
                                )
                            )
                        # Next hop is validated at the top of the loop.
                        current = urllib.parse.urljoin(current, location)
                        continue
                    if resp.status_code >= 400:
                        return _FetchResult(
                            str(resp.url), dict(resp.headers), resp.status_code, b"", None
                        )
                    body = _read_capped(resp, MAX_URL_BYTES, deadline)
                    return _FetchResult(
                        str(resp.url),
                        dict(resp.headers),
                        resp.status_code,
                        body,
                        resp.encoding,
                    )
        except httpx.HTTPError as exc:
            raise ConversionError(
                hinted(
                    f"URL: fetch failed ({exc})",
                    "the request could not be completed; verify the URL is reachable and retry",
                )
            ) from exc
    raise ConversionError(
        hinted(
            f"URL: too many redirects (>{MAX_REDIRECT_HOPS} hops)",
            "the URL redirects too many times; pass the final destination URL",
        )
    )


def url_to_clean_text(url: str, timeout: int = 20) -> str:
    """Fetch a web page and return its main text content, stripped of markup."""
    result = _fetch_guarded(url, timeout)
    content_type = result.headers.get("content-type", "")
    if "html" not in content_type and "text" not in content_type:
        raise ConversionError(
            hinted(
                f"URL: unsupported content type '{content_type}'",
                "only HTML/text pages can be fetched; pass a web page URL, "
                "not a binary or download URL",
            )
        )
    if result.status_code >= 400:
        raise ConversionError(
            hinted(
                f"URL: HTTP {result.status_code} for {url}",
                "the host returned an error status; verify the URL exists "
                "and is publicly accessible without a login or paywall",
            )
        )
    try:
        html_text = result.body.decode(result.encoding or "utf-8", errors="replace")
    except (LookupError, UnicodeDecodeError) as exc:
        raise ConversionError(
            hinted(
                f"URL: undecodable response ({exc})",
                "the page encoding could not be decoded; try another URL for the same content",
            )
        ) from exc
    extractor = _TextExtractor()
    extractor.feed(html_text)
    text = extractor.text()
    if not text:
        raise ConversionError(
            hinted(
                "URL: no extractable text found",
                "the page returned no readable text (script-only or empty "
                "pages); try a content or article URL",
            )
        )
    return text


# ------------------------------------------------- Office / ebook / text formats
# Added 2026-11-12 (full-format expansion): DOCX, PPTX, RTF, EPUB, plain text,
# HTML files, JSON, XML — plus XLS/ODS inside parse_spreadsheet above. All
# converters share the module's caps and ConversionError contract.


def _require_zip(data: bytes, label: str) -> None:
    """Fail with a clear message when a zip-package format is not a zip."""
    try:
        zipfile.ZipFile(io.BytesIO(data)).close()
    except zipfile.BadZipFile as exc:
        raise ConversionError(
            hinted(
                f"{label}: unreadable document (not a valid zip package)",
                "pass base64 that decodes to a valid Office Open XML file "
                "(.docx/.pptx are zip packages); re-export the document if damaged",
            )
        ) from exc


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def docx_to_markdown(data: bytes) -> str:
    """Extract a DOCX document to Markdown: headings, paragraphs, tables."""
    _check_size(data, "DOCX")
    _require_zip(data, "DOCX")
    _guard_zip(data, "DOCX")  # H-6: zip-bomb pre-scan
    try:
        doc = _DocxDocument(io.BytesIO(data))
    except Exception as exc:
        raise ConversionError(
            hinted(
                f"DOCX: unreadable document ({exc})",
                "pass base64 that decodes to a valid .docx file; legacy "
                ".doc files are not supported — save as .docx first",
            )
        ) from exc
    parts: list[str] = []
    for child in doc.element.body.iterchildren():
        if child.tag.endswith("}p"):
            para = _DocxParagraph(child, doc)
            text = para.text.strip()
            if not text:
                continue
            style = para.style.name if para.style is not None else ""
            if style == "Title":
                parts.append(f"# {text}")
            elif style.startswith("Heading") and style[-1:].isdigit():
                parts.append(f"{'#' * min(int(style[-1]) + 1, 6)} {text}")
            else:
                parts.append(text)
        elif child.tag.endswith("}tbl"):
            table = _DocxTable(child, doc)
            rows = [
                [cell.text.replace("\n", " ").strip() for cell in row.cells] for row in table.rows
            ]
            rows = [r for r in rows if any(r)]
            if rows:
                parts.append(_rows_to_markdown(rows))
    return "\n\n".join(parts) if parts else "_[no extractable text]_"


def pptx_to_markdown(data: bytes) -> str:
    """Extract a PPTX deck to Markdown, one section per slide (incl. notes)."""
    _check_size(data, "PPTX")
    _require_zip(data, "PPTX")
    _guard_zip(data, "PPTX")  # H-6: zip-bomb pre-scan
    try:
        prs = _PptxPresentation(io.BytesIO(data))
    except Exception as exc:
        raise ConversionError(
            hinted(
                f"PPTX: unreadable presentation ({exc})",
                "pass base64 that decodes to a valid .pptx file; legacy "
                ".ppt files are not supported — save as .pptx first",
            )
        ) from exc
    sections: list[str] = []
    for i, slide in enumerate(prs.slides, start=1):
        lines = [f"## Slide {i}"]
        for shape in slide.shapes:
            if shape.has_table:
                rows = [
                    [cell.text.replace("\n", " ").strip() for cell in row.cells]
                    for row in shape.table.rows
                ]
                rows = [r for r in rows if any(r)]
                if rows:
                    lines.append(_rows_to_markdown(rows))
            elif shape.has_text_frame:
                text = shape.text_frame.text.strip()
                if text:
                    lines.append(text)
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                lines.append(f"_Notes: {notes}_")
        sections.append("\n\n".join(lines))
    return "\n\n".join(sections) if sections else "_[presentation has no slides]_"


def rtf_to_text(data: bytes) -> str:
    """Extract plain text from an RTF document."""
    _check_size(data, "RTF")
    raw = _decode_text(data)
    if not raw.lstrip().startswith("{\\rtf"):
        raise ConversionError(
            hinted(
                "RTF: missing {\\rtf header (not an RTF document)",
                "pass base64 that decodes to a real RTF file starting with "
                "{\\rtf; plain text should use a .txt filename instead",
            )
        )
    try:
        return _rtf_extract(raw).strip()
    except Exception as exc:
        raise ConversionError(
            hinted(
                f"RTF: could not parse document ({exc})",
                "the RTF file appears damaged; re-export it and retry",
            )
        ) from exc


def epub_to_text(data: bytes) -> str:
    """Extract an EPUB ebook to text, following the OPF spine order.

    Stdlib only: zipfile for the container, defusedxml for container/OPF
    metadata, and the module's HTML extractor for chapter content.
    """
    _check_size(data, "EPUB")
    _require_zip(data, "EPUB")
    _guard_zip(data, "EPUB")  # H-6: zip-bomb pre-scan
    zf = zipfile.ZipFile(io.BytesIO(data))
    try:
        names = zf.namelist()
        opf_path = None
        if "META-INF/container.xml" in names:
            try:
                container = _SafeET.fromstring(zf.read("META-INF/container.xml"))
                for el in container.iter():
                    if el.tag.endswith("rootfile"):
                        opf_path = el.get("full-path")
                        break
            except Exception:
                opf_path = None
        if not opf_path:
            opf_path = next((n for n in names if n.lower().endswith(".opf")), None)
        if not opf_path:
            raise ConversionError(
                hinted(
                    "EPUB: no package document (.opf) found",
                    "pass base64 that decodes to a valid EPUB file; the "
                    "archive is missing its package document",
                )
            )
        try:
            opf = _SafeET.fromstring(zf.read(opf_path))
        except Exception as exc:
            raise ConversionError(
                hinted(
                    f"EPUB: unreadable package document ({exc})",
                    "the EPUB package document is damaged; re-export the EPUB and retry",
                )
            ) from exc
        manifest: dict[str, str] = {}
        spine: list[str] = []
        for el in opf.iter():
            if el.tag.endswith("item") and el.get("id") and el.get("href"):
                manifest[el.get("id")] = el.get("href")
            elif el.tag.endswith("itemref") and el.get("idref"):
                spine.append(el.get("idref"))
        base = posixpath.dirname(opf_path)
        chapters: list[str] = []
        for idref in spine:
            href = manifest.get(idref)
            if not href:
                continue
            href = urllib.parse.unquote(href)
            path = posixpath.normpath(posixpath.join(base, href)) if base else href
            if path not in names:
                continue
            extractor = _TextExtractor()
            extractor.feed(zf.read(path).decode("utf-8", errors="replace"))
            text = extractor.text()
            if text:
                chapters.append(text)
        if not chapters:
            raise ConversionError(
                hinted(
                    "EPUB: no readable content documents found",
                    "the EPUB contains no readable chapters; verify the "
                    "file opens in an e-reader and retry",
                )
            )
        return "\n\n".join(chapters)
    finally:
        zf.close()


def plain_text(data: bytes) -> str:
    """Return a plain-text / Markdown file's contents as-is."""
    _check_size(data, "text")
    return _decode_text(data).strip()


def html_file_to_text(data: bytes) -> str:
    """Extract text from an HTML file's bytes (same extractor as URL fetch)."""
    _check_size(data, "HTML")
    extractor = _TextExtractor()
    extractor.feed(_decode_text(data))
    return extractor.text()


def json_to_text(data: bytes) -> str:
    """Validate a JSON document and return it pretty-printed."""
    _check_size(data, "JSON")
    try:
        obj = json.loads(_decode_text(data))
    except ValueError as exc:
        raise ConversionError(
            hinted(
                f"JSON: invalid document ({exc})",
                "pass base64 that decodes to valid JSON; check for trailing "
                "commas or unquoted keys near the reported position",
            )
        ) from exc
    return json.dumps(obj, indent=2, ensure_ascii=False)


def xml_to_text(data: bytes) -> str:
    """Extract text content from an XML document (defusedxml parsing)."""
    _check_size(data, "XML")
    try:
        root = _SafeET.fromstring(data)
    except Exception as exc:
        raise ConversionError(
            hinted(
                f"XML: unreadable document ({exc})",
                "pass base64 that decodes to well-formed XML; check for "
                "unclosed tags near the reported position",
            )
        ) from exc
    chunks = [t.strip() for t in root.itertext() if t and t.strip()]
    return "\n".join(chunks)


_IMAGE_EXTENSIONS = ("png", "jpg", "jpeg", "tiff", "tif", "bmp", "webp", "gif")
_SPREADSHEET_EXTENSIONS = ("csv", "xlsx", "xlsm", "xls", "ods")
SUPPORTED_DOCUMENT_EXTENSIONS = (
    "pdf",
    *_IMAGE_EXTENSIONS,
    *_SPREADSHEET_EXTENSIONS,
    "docx",
    "pptx",
    "rtf",
    "epub",
    "txt",
    "md",
    "html",
    "htm",
    "json",
    "xml",
)


def convert_document(data: bytes, filename: str) -> str:
    """Convert any supported document to Markdown/text, dispatched by extension.

    Falls back to PDF content sniffing when the filename carries no usable
    extension. Unknown types raise ConversionError naming what is supported.
    """
    _check_size(data, "document")
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext == "pdf":
        return pdf_to_markdown(data)
    if ext in _IMAGE_EXTENSIONS:
        return ocr_image(data)
    if ext in _SPREADSHEET_EXTENSIONS:
        return parse_spreadsheet(data, filename)
    if ext == "docx":
        return docx_to_markdown(data)
    if ext == "pptx":
        return pptx_to_markdown(data)
    if ext == "rtf":
        return rtf_to_text(data)
    if ext == "epub":
        return epub_to_text(data)
    if ext in ("txt", "md"):
        return plain_text(data)
    if ext in ("html", "htm"):
        return html_file_to_text(data)
    if ext == "json":
        return json_to_text(data)
    if ext == "xml":
        return xml_to_text(data)
    if data.startswith(b"%PDF"):
        return pdf_to_markdown(data)
    supported = ", ".join(SUPPORTED_DOCUMENT_EXTENSIONS)
    if ext:
        raise ConversionError(
            hinted(
                f"document: unsupported extension '.{ext}' (supported: {supported})",
                "set filename to the original filename with a supported "
                "extension, or convert the file to a supported format first",
            )
        )
    raise ConversionError(
        hinted(
            f"document: cannot determine type from filename {filename!r} (supported: {supported})",
            "include the file extension in filename, e.g. 'report.pdf' or 'notes.docx'",
        )
    )
