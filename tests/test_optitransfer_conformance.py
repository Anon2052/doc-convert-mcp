"""Optitransfer / x402-conformance fixes (2026-12-17).

1. Discovery manifest lists absolute ``url`` beside ``path`` in
   ``resources[]`` (and ``rest_url`` beside ``rest_path`` in
   ``tools{}``) — P10 / DNS-discovery clients find 0 routes in a
   path-only manifest.
2. PAYMENT-REQUIRED header stays under 8,192 bytes on every paid
   route (live: 9,748 on /paid/convert/file, 10,292 on
   /paid/mcp/convert_document). The v1 ``paymentRequirements``
   duplicate rides in the JSON body only; the header keeps the
   canonical v2 object (all four networks in ``accepts`` plus
   ``extensions.bazaar``).
3. Strict-Transport-Security: max-age=31536000 on all responses,
   including 402 challenges (no includeSubDomains — subdomain host).
"""

from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

import doc_convert_mcp.x402 as x402_mod
from doc_convert_mcp.rest_app import create_app

BASE_PAY_TO = "0x000000000000000000000000000000000000dEaD"
SOL_PAY_TO = "So1anaPayToTest1111111111111111111111111111"
FEE_PAYER = "FeePayerTestSo1ana111111111111111111111111"
HSTS = "max-age=31536000"
HEADER_BUDGET = 8192


@pytest.fixture(autouse=True)
def _isolated_billing_db(monkeypatch, tmp_path):
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "billing.db"))


@pytest.fixture(autouse=True)
def _no_network_discovery(monkeypatch):
    async def _stub_resolve():
        return None

    monkeypatch.setattr(x402_mod, "resolve_solana_fee_payer", _stub_resolve)
    monkeypatch.setattr(x402_mod, "_solana_fee_payer_cache", None)


def _enable(monkeypatch, **over):
    env = {
        "X402_ENABLED": "true",
        "X402_PAY_TO": BASE_PAY_TO,
        "X402_FACILITATOR_URL": "https://x402.test/facilitator",
        "X402_NETWORKS": "base,solana,arbitrum,polygon",
        "X402_PAY_TO_SOLANA": SOL_PAY_TO,
        "X402_SOLANA_FEE_PAYER": FEE_PAYER,
        "FREE_TIER_ENABLED": "false",
    }
    env.update(over)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


# ---------------------------------------------------------- discovery URLs


def test_manifest_resources_carry_absolute_urls(monkeypatch):
    monkeypatch.delenv("X402_PUBLIC_HOST", raising=False)
    manifest = x402_mod.build_discovery_manifest()
    urls = [r["url"] for r in manifest["resources"]]
    # Every paid route P10 might probe is listed, on our own host.
    assert "https://convert.ioconnex.dev/paid/convert/file" in urls
    for resource in manifest["resources"]:
        assert resource["url"] == f"https://convert.ioconnex.dev{resource['path']}"
    for tool in manifest["tools"].values():
        assert tool["rest_url"] == f"https://convert.ioconnex.dev{tool['rest_path']}"


def test_manifest_urls_follow_public_host_env(monkeypatch):
    monkeypatch.setenv("X402_PUBLIC_HOST", "convert.example.test")
    manifest = x402_mod.build_discovery_manifest()
    assert all(r["url"].startswith("https://convert.example.test/") for r in manifest["resources"])


# ------------------------------------------------------------ header size


@pytest.mark.parametrize(
    "path",
    [
        "/paid/convert/pdf",
        "/paid/convert/ocr",
        "/paid/convert/spreadsheet",
        "/paid/convert/url",
        "/paid/convert/file",
        "/paid/mcp/convert_document",
    ],
)
def test_payment_required_header_under_budget(monkeypatch, path):
    _enable(monkeypatch)
    with TestClient(create_app()) as client:
        resp = client.post(path, json={})
    assert resp.status_code == 402
    header = resp.headers["payment-required"]
    assert len(header.encode()) < HEADER_BUDGET
    required = json.loads(base64.b64decode(header))
    # No payment option dropped: all four networks, exact scheme.
    assert [e["network"] for e in required["accepts"]] == [
        "eip155:8453",
        x402_mod.SOLANA_CAIP2,
        "eip155:42161",
        "eip155:137",
    ]
    assert all(e["scheme"] == "exact" and e["asset"] and e["payTo"] for e in required["accepts"])
    assert "bazaar" in required["extensions"]
    # The v1 duplicate is body-only now; v1 clients still get it.
    assert "paymentRequirements" not in required
    body = resp.json()
    assert [e["network"] for e in body["paymentRequirements"]] == ["base", "solana"]
    assert body["accepts"] == required["accepts"]


# ------------------------------------------------------------------- HSTS


def test_hsts_on_plain_and_discovery_responses():
    with TestClient(create_app()) as client:
        for path in ("/health", "/.well-known/x402"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert resp.headers["strict-transport-security"] == HSTS


def test_hsts_on_402_challenge(monkeypatch):
    _enable(monkeypatch)
    with TestClient(create_app()) as client:
        resp = client.post("/paid/convert/file", json={})
    assert resp.status_code == 402
    assert resp.headers["strict-transport-security"] == HSTS
