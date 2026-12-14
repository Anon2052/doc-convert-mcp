"""PayAPI canary regression: bazaar example inputs must execute verbatim.

Directory checkers (PayAPI et al.) pay, then send the bazaar extension's
example body / example_args exactly as declared. The old examples were
multipart filename strings ({"file": "example.pdf"}) and truncated
base64 ("JVBERi0xLjQK", "iVBORw0KGgo=", "UEsDBA=="): payment settled,
conversion 422'd, listing rejected. These tests pin the fix: every
declared example is a complete tiny document, REST routes accept the
declared JSON body form (multipart uploads keep working), and each
example sent verbatim returns 200 / a successful tool result with real
output. No live network: the URL example's fetch is fixture-backed.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import shutil
import zipfile

import jsonschema
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client

from doc_convert_mcp import converters
from doc_convert_mcp import x402 as x402_mod
from doc_convert_mcp.mcp_server import mcp
from doc_convert_mcp.rest_app import create_app

TESSERACT = shutil.which("tesseract")
needs_tesseract = pytest.mark.skipif(not TESSERACT, reason="tesseract binary not installed")

EXAMPLE_URL = "https://ioconnex.dev/trust"

# route -> (response key, substring the real output must contain)
REST_EXPECTED = {
    "/convert/pdf": ("markdown", "Hello PDF"),
    "/convert/ocr": ("text", "Hello OCR"),
    "/convert/spreadsheet": ("markdown", "| value1 | value2 |"),
    "/convert/file": ("markdown", "Hello DOCX"),
    "/convert/url": ("text", "Verification evidence for paid agent services."),
}

TOOL_EXPECTED = {
    "pdf_to_markdown": "Hello PDF",
    "ocr_image": "Hello OCR",
    "parse_spreadsheet": "| value1 | value2 |",
    "convert_document": "Hello DOCX",
    "url_to_clean_text": "Verification evidence for paid agent services.",
}

# Typical article HTML, shaped like the live trust page: nav/script/style
# chrome around a heading and paragraphs the extractor must surface.
TRUST_PAGE_HTML = """<!DOCTYPE html>
<html><head><title>IOConnex Trust Registry</title>
<style>body { color: black; }</style>
<script>console.log("tracking");</script></head>
<body>
<header><nav>Home Services Trust Contact</nav></header>
<main><article>
<h1>IOConnex Trust Registry</h1>
<p>Verification evidence for paid agent services.</p>
<p>Every listing carries machine-readable proof of what was checked,
when it was checked, and what the checker observed.</p>
</article></main>
<footer>IOConnex LLC</footer>
</body></html>"""


@pytest.fixture(autouse=True)
def _isolated_billing_db(monkeypatch, tmp_path):
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "billing.db"))
    # Examples execute against the handlers, not the payment gate.
    monkeypatch.delenv("X402_ENABLED", raising=False)
    monkeypatch.delenv("X402_PAY_TO", raising=False)


@pytest.fixture()
def client():
    return TestClient(create_app())


@pytest.fixture()
def url_fetch_fixture(monkeypatch):
    """Serve TRUST_PAGE_HTML for the example URL; record requested URLs."""
    requested: list[str] = []

    def fake_fetch(url, timeout=20):
        requested.append(url)
        return converters._FetchResult(
            url,
            {"content-type": "text/html; charset=utf-8"},
            200,
            TRUST_PAGE_HTML.encode(),
            "utf-8",
        )

    monkeypatch.setattr(converters, "_fetch_guarded", fake_fetch)
    return requested


def _route_params():
    params = []
    for route in REST_EXPECTED:
        marks = [needs_tesseract] if route == "/convert/ocr" else []
        params.append(pytest.param(route, marks=marks))
    return params


def _tool_params():
    params = []
    for tool in TOOL_EXPECTED:
        marks = [needs_tesseract] if tool == "ocr_image" else []
        params.append(pytest.param(tool, marks=marks))
    return params


# ------------------------------------------------------- declared metadata


def test_bazaar_examples_are_json_and_self_consistent():
    for route, meta in x402_mod._BAZAAR_ROUTES.items():
        assert meta["body_type"] == "json", route
        extension = x402_mod._bazaar_extension(
            f"https://convert.ioconnex.dev{route}", f"REST {route} (tool '{meta['tool']}')"
        )
        jsonschema.validate(extension["info"], extension["schema"])
        assert extension["info"]["input"]["bodyType"] == "json"
        assert extension["info"]["input"]["body"] == meta["body_example"]
        v1 = x402_mod._bazaar_output_schema(
            f"https://convert.ioconnex.dev{route}", f"REST {route} (tool '{meta['tool']}')"
        )
        assert v1["input"]["bodyType"] == "json"
        assert v1["input"]["bodyFields"] == meta["body_example"]
    for tool, meta in x402_mod._BAZAAR_TOOLS.items():
        extension = x402_mod._bazaar_extension(
            "https://convert.ioconnex.dev/mcp", f"MCP tool '{tool}'"
        )
        jsonschema.validate(extension["info"], extension["schema"])
        body = extension["info"]["input"]["body"]
        assert body["params"]["name"] == tool
        assert body["params"]["arguments"] == meta["example_args"]


def test_example_payloads_are_complete_tiny_documents():
    pdf = base64.b64decode(x402_mod._EXAMPLE_PDF_B64, validate=True)
    assert pdf.startswith(b"%PDF") and pdf.rstrip().endswith(b"%%EOF")
    png = base64.b64decode(x402_mod._EXAMPLE_PNG_B64, validate=True)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    csv_bytes = base64.b64decode(x402_mod._EXAMPLE_CSV_B64, validate=True)
    assert csv_bytes == b"col1,col2\nvalue1,value2\n"
    docx = base64.b64decode(x402_mod._EXAMPLE_DOCX_B64, validate=True)
    with zipfile.ZipFile(io.BytesIO(docx)) as zf:
        assert "word/document.xml" in zf.namelist()
        assert b"Hello DOCX" in zf.read("word/document.xml")
    # Canary examples ride in every 402 challenge: keep them tiny.
    for payload in (pdf, png, csv_bytes, docx):
        assert len(payload) < 2048
    assert x402_mod._BAZAAR_TOOLS["url_to_clean_text"]["example_args"] == {"url": EXAMPLE_URL}
    assert x402_mod._BAZAAR_ROUTES["/convert/url"]["body_example"] == {"url": EXAMPLE_URL}


# ------------------------------------------------- verbatim execution: REST


@pytest.mark.parametrize("route", _route_params())
def test_rest_bazaar_example_executes_verbatim(client, url_fetch_fixture, route):
    body = copy.deepcopy(x402_mod._BAZAAR_ROUTES[route]["body_example"])
    key, needle = REST_EXPECTED[route]
    for prefix in ("", "/paid"):  # free route and its always-paid twin
        resp = client.post(prefix + route, json=body)
        assert resp.status_code == 200, (prefix + route, resp.text)
        assert needle in resp.json()[key]
    if route == "/convert/url":
        assert url_fetch_fixture == [EXAMPLE_URL, EXAMPLE_URL]


def test_rest_ocr_example_plumbing_without_tesseract(client, monkeypatch):
    """Even where tesseract is absent, the verbatim example must reach OCR
    as a valid decoded image (the real-OCR assertion runs in CI/prod)."""
    seen = {}

    def fake_ocr(img, lang="eng"):
        seen["size"] = img.size
        seen["lang"] = lang
        return "Hello OCR"

    monkeypatch.setattr(converters, "image_to_string", fake_ocr)
    body = copy.deepcopy(x402_mod._BAZAAR_ROUTES["/convert/ocr"]["body_example"])
    resp = client.post("/paid/convert/ocr", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"text": "Hello OCR"}
    assert seen == {"size": (360, 120), "lang": "eng"}


# ------------------------------------------- verbatim execution: MCP tools


@pytest.mark.parametrize("tool", _tool_params())
def test_mcp_example_args_execute_verbatim(url_fetch_fixture, tool):
    args = copy.deepcopy(x402_mod._BAZAAR_TOOLS[tool]["example_args"])

    async def go():
        async with Client(mcp) as mcp_client:
            return await mcp_client.call_tool(tool, args)

    result = asyncio.run(go())
    text = "".join(c.text for c in result.content if hasattr(c, "text"))
    assert TOOL_EXPECTED[tool] in text
    if tool == "url_to_clean_text":
        assert url_fetch_fixture == [EXAMPLE_URL]


# ------------------------------------------ JSON bodies: errors stay shaped


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("/convert/pdf", {}),
        ("/convert/pdf", {"pdf_base64": "!!!not-base64!!!"}),
        ("/convert/pdf", {"pdf_base64": 42}),
        ("/convert/pdf", {"pdf_base64": x402_mod._EXAMPLE_PDF_B64, "max_pages": 0}),
        ("/convert/ocr", {"image_base64": x402_mod._EXAMPLE_PNG_B64, "lang": "e"}),
        ("/convert/spreadsheet", {"file_base64": x402_mod._EXAMPLE_CSV_B64, "filename": 7}),
        ("/convert/file", {"filename": "report.docx"}),
    ],
)
def test_rest_json_body_errors_are_structured_422(client, route, body):
    resp = client.post(route, json=body)
    assert resp.status_code == 422, resp.text
    payload = resp.json()
    assert payload["error"] == "conversion_failed"
    assert "Hint:" in payload["message"]


def test_rest_rejects_non_json_non_multipart_body(client):
    resp = client.post("/convert/pdf", content=b"hello", headers={"content-type": "text/plain"})
    assert resp.status_code == 422
    assert "Hint:" in resp.json()["message"]


def test_rest_multipart_missing_file_is_structured_422(client):
    resp = client.post("/convert/pdf", files={"other": ("t.pdf", b"%PDF", "application/pdf")})
    assert resp.status_code == 422
    assert "Hint:" in resp.json()["message"]


# --------------------------------------- multipart callers keep working


def test_rest_multipart_uploads_still_work(client):
    pdf = base64.b64decode(x402_mod._EXAMPLE_PDF_B64)
    resp = client.post("/convert/pdf", files={"file": ("t.pdf", pdf, "application/pdf")})
    assert resp.status_code == 200, resp.text
    assert "Hello PDF" in resp.json()["markdown"]

    resp = client.post(
        "/paid/convert/spreadsheet",
        files={"file": ("a.csv", b"x,y\n1,2\n", "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    assert "| x | y |" in resp.json()["markdown"]

    docx = base64.b64decode(x402_mod._EXAMPLE_DOCX_B64)
    resp = client.post(
        "/convert/file",
        files={
            "file": (
                "report.docx",
                docx,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["markdown"] == "Hello DOCX"
