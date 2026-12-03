"""PayAPI Dec 3, 2026 retest regressions.

Chet Parker's checker tests the canonical /paid/* URLs with a stock x402
v2 client. Convert's /paid/* challenges already carried extensions.bazaar,
so his client reached the payment step — and the M-1 authorization-window
bound (total window, validBefore - validAfter) rejected the stock-client
shape (v2 validAfter=0, v1 backdated ~600s) with a fresh 402. These tests
pin the remaining-lifetime fix and the surviving security bound.
"""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from doc_convert_mcp.rest_app import create_app
from tests.test_converters import make_pdf_bytes
from tests.test_payment_batch import _b64_json, _enable_x402, _v2_payload, facilitator  # noqa: F401


def _post_paid_pdf(xc, headers=None):
    return xc.post(
        "/paid/convert/pdf",
        files={"file": ("t.pdf", make_pdf_bytes("Hi"), "application/pdf")},
        headers=headers or {},
    )


def test_paid_pdf_challenge_carries_bazaar(monkeypatch, facilitator):  # noqa: F811 - pytest fixture parameter
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_paid_pdf(xc)
    assert resp.status_code == 402
    assert "bazaar" in resp.json()["extensions"]


def test_paid_pdf_v2_stock_client_window(monkeypatch, facilitator):  # noqa: F811 - pytest fixture parameter
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    now = int(time.time())
    payload = _v2_payload(validAfter="0", validBefore=str(now + 300))
    resp = _post_paid_pdf(xc, {"PAYMENT-SIGNATURE": _b64_json(payload)})
    assert resp.status_code == 200


def test_paid_pdf_v2_sdk_shape(monkeypatch, facilitator):  # noqa: F811 - pytest fixture parameter
    """Payload built from the challenge itself, like a standard v2 client."""
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    body = _post_paid_pdf(xc).json()
    payload = _v2_payload()
    payload["accepted"] = body["accepts"][0]
    payload["resource"] = body["resource"]
    resp = _post_paid_pdf(xc, {"PAYMENT-SIGNATURE": _b64_json(payload)})
    assert resp.status_code == 200


def test_overlong_remaining_window_still_rejected(monkeypatch, facilitator):  # noqa: F811 - pytest fixture parameter
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    now = int(time.time())
    payload = _v2_payload(validAfter="0", validBefore=str(now + 3600))
    resp = _post_paid_pdf(xc, {"PAYMENT-SIGNATURE": _b64_json(payload)})
    assert resp.status_code == 402
    assert resp.json()["reason"] == "authorization validity window exceeds maximum"
