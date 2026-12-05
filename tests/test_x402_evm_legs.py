"""Arbitrum + Polygon x402 leg tests (Card 57, spec 2026-12-05).

Both legs settle the Base EIP-3009 exact scheme through the shared CDP
facilitator and are v2-only (CDP lists no v1 kinds for eip155:42161 /
eip155:137). These tests cover the spec §7 matrix: accepts construction
per leg, the v1/v2 challenge split, the v2-only local gate (zero
facilitator calls on v1 payloads asserting the new legs), chain-scoped
replay keys, facilitator flow, per-leg fail-closed, the discovery
manifest, MPP non-leakage, and Base/Solana byte-identity with the new
legs off. Facilitator calls are faked via the ``get_facilitator_client``
seam; the fake records the exact body ``_facilitator_body`` would POST.
Paid flows serve a real conversion of a synthetic PDF on
``/paid/convert/pdf`` (pdf_to_markdown, 0.008 USDC = 8000 atomic).

Doc-convert contract note (kept deliberately, unlike search-mcp):
sanity failures surface as ``payment_required`` with a reason;
facilitator rejections are the ``payment_invalid`` ones.
"""

from __future__ import annotations

import base64
import json
import secrets
import time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import doc_convert_mcp.x402 as x402_mod
from doc_convert_mcp.rest_app import create_app
from tests.test_converters import make_pdf_bytes

BASE_PAY_TO = "0x000000000000000000000000000000000000dEaD"
PAYER = "0xPayer000000000000000000000000000000000001"
SOL_PAY_TO = "So1anaPayToTest1111111111111111111111111111"
FEE_PAYER = "FeePayerTestSo1ana111111111111111111111111"
AMOUNT = "8000"  # pdf_to_markdown: 0.008 USDC

LEGS = {
    "arbitrum": ("eip155:42161", x402_mod.USDC_ARBITRUM_ADDRESS, 42161),
    "polygon": ("eip155:137", x402_mod.USDC_POLYGON_ADDRESS, 137),
}


@pytest.fixture(autouse=True)
def _isolated_billing_db(monkeypatch, tmp_path):
    """Replay claims persist — scratch DB per test."""
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "billing.db"))


@pytest.fixture(autouse=True)
def _no_network_discovery(monkeypatch):
    async def _stub_resolve():
        return None

    monkeypatch.setattr(x402_mod, "resolve_solana_fee_payer", _stub_resolve)
    monkeypatch.setattr(x402_mod, "_solana_fee_payer_cache", None)


def _enable(monkeypatch, networks="base,solana,arbitrum,polygon", **over):
    env = {
        "X402_ENABLED": "true",
        "X402_PAY_TO": BASE_PAY_TO,
        "X402_FACILITATOR_URL": "https://x402.test/facilitator",
        "X402_NETWORKS": networks,
        "X402_PAY_TO_SOLANA": SOL_PAY_TO,
        "X402_SOLANA_FEE_PAYER": FEE_PAYER,
        "FREE_TIER_ENABLED": "false",
    }
    env.update(over)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


class _CapturingFacilitator:
    """Fake facilitator recording the exact bodies that would be POSTed."""

    def __init__(self, valid=True, unreachable=False):
        self.valid = valid
        self.unreachable = unreachable
        self.verify_bodies: list[dict] = []
        self.settle_bodies: list[dict] = []

    async def verify(self, payment_payload, payment_requirements):
        self.verify_bodies.append(x402_mod._facilitator_body(payment_payload, payment_requirements))
        if self.unreachable:
            raise RuntimeError("down")
        return {
            "isValid": self.valid,
            "invalidReason": None if self.valid else "bad",
            "payer": PAYER,
        }

    async def settle(self, payment_payload, payment_requirements):
        self.settle_bodies.append(x402_mod._facilitator_body(payment_payload, payment_requirements))
        if self.unreachable:
            raise RuntimeError("down")
        return {"success": True, "transaction": "0xTxHash1", "payer": PAYER}


def _capturing_facilitator(monkeypatch, valid=True, unreachable=False):
    fake = _CapturingFacilitator(valid=valid, unreachable=unreachable)
    monkeypatch.setattr(x402_mod, "get_facilitator_client", lambda: fake)
    return fake


def _auth(**over):
    now = int(time.time())
    auth = {
        "from": PAYER,
        "to": BASE_PAY_TO,
        "value": AMOUNT,
        "validAfter": "0",
        "validBefore": str(now + 240),
        "nonce": "0x" + secrets.token_hex(32),
    }
    auth.update(over)
    return auth


def _v2_leg_payload(leg, signature=None, accepted_over=None, **auth_over):
    caip2, asset, _chain = LEGS[leg]
    accepted = {
        "scheme": "exact",
        "network": caip2,
        "amount": AMOUNT,
        "asset": asset,
        "payTo": BASE_PAY_TO,
        "maxTimeoutSeconds": 300,
        "extra": {"name": "USD Coin", "version": "2"},
    }
    if accepted_over:
        accepted.update(accepted_over)
    return {
        "x402Version": 2,
        "accepted": accepted,
        "payload": {
            "signature": signature or ("0x" + secrets.token_hex(32)),
            "authorization": _auth(**auth_over),
        },
    }


def _v1_leg_payload(leg, signature=None, **auth_over):
    return {
        "x402Version": 1,
        "scheme": "exact",
        "network": leg,
        "payload": {
            "signature": signature or ("0x" + secrets.token_hex(32)),
            "authorization": _auth(**auth_over),
        },
    }


def _b64(payload) -> str:
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _pdf_files():
    return {"file": ("t.pdf", make_pdf_bytes("Hi"), "application/pdf")}


def _post_paid_pdf(client, headers=None):
    return client.post("/paid/convert/pdf", files=_pdf_files(), headers=headers or {})


def _challenge(monkeypatch, networks="base,solana,arbitrum,polygon", **over):
    _enable(monkeypatch, networks=networks, **over)
    with TestClient(create_app()) as client:
        resp = _post_paid_pdf(client)
    assert resp.status_code == 402
    return resp


# --- §7.1 accepts construction + challenge split ---------------------------


@pytest.mark.parametrize("leg", ["arbitrum", "polygon"])
def test_402_leg_accepts(monkeypatch, leg):
    caip2, asset, _chain = LEGS[leg]
    resp = _challenge(monkeypatch)
    body = resp.json()
    accepts = {entry["network"]: entry for entry in body["accepts"]}
    entry = accepts[caip2]
    assert entry["scheme"] == "exact"
    assert entry["amount"] == AMOUNT
    assert entry["asset"] == asset
    assert entry["payTo"] == BASE_PAY_TO
    assert entry["extra"] == {"name": "USD Coin", "version": "2"}
    # Order follows X402_NETWORKS; Base stays first.
    assert [e["network"] for e in body["accepts"]] == [
        "eip155:8453",
        x402_mod.SOLANA_CAIP2,
        "eip155:42161",
        "eip155:137",
    ]
    # v1 block carries only v1-capable legs.
    v1_networks = [e["network"] for e in body["paymentRequirements"]]
    assert v1_networks == ["base", "solana"]
    # Bazaar metadata rides the challenge (stock-shaped probe parity).
    assert "bazaar" in body["extensions"]
    assert "Arbitrum" in body["message"] and "Polygon" in body["message"]


def test_402_payment_required_header_carries_all_legs(monkeypatch):
    resp = _challenge(monkeypatch)
    required = json.loads(base64.b64decode(resp.headers["PAYMENT-REQUIRED"]))
    assert [e["network"] for e in required["accepts"]] == [
        "eip155:8453",
        x402_mod.SOLANA_CAIP2,
        "eip155:42161",
        "eip155:137",
    ]


# --- §7.2 sanity checks + v2-only gate -------------------------------------


@pytest.mark.parametrize("leg", ["arbitrum", "polygon"])
def test_leg_sanity_checks(monkeypatch, leg):
    _enable(monkeypatch)
    fake = _capturing_facilitator(monkeypatch)
    with TestClient(create_app()) as client:
        ok = _post_paid_pdf(client, {"PAYMENT-SIGNATURE": _b64(_v2_leg_payload(leg))})
        assert ok.status_code == 200
        assert len(fake.verify_bodies) == 1

        # v1 payload asserting the leg: rejected locally, zero new
        # facilitator calls (CDP cannot settle v1 there).
        v1 = _post_paid_pdf(client, {"X-Payment": _b64(_v1_leg_payload(leg))})
        assert v1.status_code == 402
        assert v1.json()["reason"] == "network requires x402 v2"
        assert len(fake.verify_bodies) == 1
        assert len(fake.settle_bodies) == 1

        # Malformed: missing authorization.
        bad = _v2_leg_payload(leg)
        del bad["payload"]["authorization"]
        resp = _post_paid_pdf(client, {"PAYMENT-SIGNATURE": _b64(bad)})
        assert resp.status_code == 402
        assert len(fake.verify_bodies) == 1


# --- §7.3 accepted-terms mismatches ----------------------------------------


@pytest.mark.parametrize("leg", ["arbitrum", "polygon"])
def test_leg_accepted_terms(monkeypatch, leg):
    _enable(monkeypatch)
    fake = _capturing_facilitator(monkeypatch)
    mismatches = [
        {"amount": "7999"},
        {"payTo": "0x000000000000000000000000000000000000bEEF"},
        {"asset": x402_mod.USDC_BASE_ADDRESS},  # Base asset on this leg
        {"network": "eip155:8453"},  # Base terms presented for this leg
    ]
    with TestClient(create_app()) as client:
        for over in mismatches:
            resp = _post_paid_pdf(
                client, {"PAYMENT-SIGNATURE": _b64(_v2_leg_payload(leg, accepted_over=over))}
            )
            assert resp.status_code == 402, over
    assert fake.verify_bodies == []


def test_base_authorization_against_polygon_terms_rejected(monkeypatch):
    """A Base-signed authorization (Base accepted terms) cannot pay a
    Polygon-priced presentation: network selection binds it to Base,
    where the Polygon asset assertion fails terms checking."""
    _enable(monkeypatch)
    fake = _capturing_facilitator(monkeypatch)
    payload = _v2_leg_payload("polygon", accepted_over={"network": "eip155:8453"})
    with TestClient(create_app()) as client:
        resp = _post_paid_pdf(client, {"PAYMENT-SIGNATURE": _b64(payload)})
    assert resp.status_code == 402
    assert fake.verify_bodies == []


# --- §7.4 chain-scoped replay ----------------------------------------------


def test_replay_chain_scoped(monkeypatch):
    _enable(monkeypatch)
    _capturing_facilitator(monkeypatch)
    nonce = "0x" + "ab" * 32
    base_payload = {
        "x402Version": 2,
        "accepted": {
            "scheme": "exact",
            "network": "eip155:8453",
            "amount": AMOUNT,
            "asset": x402_mod.USDC_BASE_ADDRESS,
            "payTo": BASE_PAY_TO,
            "maxTimeoutSeconds": 300,
            "extra": {"name": "USD Coin", "version": "2"},
        },
        "payload": {
            "signature": "0x" + "11" * 32,
            "authorization": _auth(nonce=nonce),
        },
    }
    arb_payload = _v2_leg_payload("arbitrum", signature="0x" + "22" * 32, nonce=nonce)
    with TestClient(create_app()) as client:
        r1 = _post_paid_pdf(client, {"PAYMENT-SIGNATURE": _b64(base_payload)})
        assert r1.status_code == 200
        # Same signer+nonce on Arbitrum: legitimate (per-contract nonce).
        r2 = _post_paid_pdf(client, {"PAYMENT-SIGNATURE": _b64(arb_payload)})
        assert r2.status_code == 200
        # Same-chain duplicate still collides.
        r3 = _post_paid_pdf(client, {"PAYMENT-SIGNATURE": _b64(arb_payload)})
        assert r3.status_code == 402
        assert r3.json()["error"] == "duplicate_payment"


def test_replay_keys_chain_scoped_unit(monkeypatch):
    _enable(monkeypatch)
    reqs = {
        r["network"]: r
        for r in x402_mod.build_requirements_list(
            Decimal("0.008"), "https://x.test/paid/convert/pdf", "d"
        )
    }
    payload = _v2_leg_payload("polygon", signature="0x" + "33" * 32, nonce="0x" + "cd" * 32)
    keys = x402_mod.replay_keys_for(payload, reqs["polygon"])
    assert keys[1] == f"evm3009:137:{PAYER.lower()}:0x{'cd' * 32}"
    base_keys = x402_mod.replay_keys_for(payload, reqs["base"])
    assert base_keys[1].startswith("evm3009:8453:")


# --- §7.5 facilitator flow ---------------------------------------------------


@pytest.mark.parametrize("leg", ["arbitrum", "polygon"])
def test_leg_facilitator_flow(monkeypatch, leg):
    caip2, asset, _chain = LEGS[leg]
    _enable(monkeypatch)
    fake = _capturing_facilitator(monkeypatch)
    with TestClient(create_app()) as client:
        resp = _post_paid_pdf(client, {"PAYMENT-SIGNATURE": _b64(_v2_leg_payload(leg))})
    assert resp.status_code == 200
    body = fake.verify_bodies[0]
    assert body["x402Version"] == 2
    req = body["paymentRequirements"]
    assert req["network"] == caip2
    assert req["asset"] == asset
    assert req["amount"] == AMOUNT
    # Stock-shaped: resource + bazaar extension forwarded for cataloging.
    sent_payload = body["paymentPayload"]
    assert sent_payload["resource"]["url"].endswith("/paid/convert/pdf")
    assert "bazaar" in sent_payload["extensions"]
    # PAYMENT-RESPONSE carries the leg's CAIP-2, never Base's.
    receipt = json.loads(base64.b64decode(resp.headers["PAYMENT-RESPONSE"]))
    assert receipt["network"] == caip2


def test_leg_facilitator_down_fails_closed(monkeypatch):
    _enable(monkeypatch)
    _capturing_facilitator(monkeypatch, unreachable=True)
    with TestClient(create_app()) as client:
        resp = _post_paid_pdf(client, {"PAYMENT-SIGNATURE": _b64(_v2_leg_payload("arbitrum"))})
    assert resp.status_code == 503


# --- §7.6 per-leg fail-closed ----------------------------------------------


def test_leg_dropped_when_misconfigured(monkeypatch, caplog):
    _enable(monkeypatch, X402_PAY_TO_ARBITRUM="not-an-address")
    with caplog.at_level("ERROR"):
        configs = x402_mod.network_configs()
    assert "arbitrum" not in configs
    assert {"base", "solana", "polygon"} <= set(configs)
    assert any("arbitrum leg dropped" in r.message for r in caplog.records)
    resp = _challenge(monkeypatch, X402_PAY_TO_ARBITRUM="not-an-address")
    networks = [e["network"] for e in resp.json()["accepts"]]
    assert "eip155:42161" not in networks
    assert "eip155:137" in networks


def test_leg_payto_override_used(monkeypatch):
    override = "0x000000000000000000000000000000000000CAFE"
    _enable(monkeypatch, X402_PAY_TO_POLYGON=override)
    configs = x402_mod.network_configs()
    assert configs["polygon"]["pay_to"] == override
    assert configs["arbitrum"]["pay_to"] == BASE_PAY_TO
    assert configs["polygon"]["chain_id"] == 137
    assert configs["polygon"]["v1_capable"] is False
    assert configs["base"]["v1_capable"] is True


# --- §7.7 discovery manifest -------------------------------------------------


def test_discovery_manifest_evm_legs(monkeypatch):
    _enable(monkeypatch)
    manifest = x402_mod.build_discovery_manifest()
    by_network = {n["network"]: n for n in manifest["networks"]}
    assert by_network["arbitrum"]["asset_contract"] == x402_mod.USDC_ARBITRUM_ADDRESS
    assert by_network["arbitrum"]["x402_versions"] == [2]
    assert by_network["arbitrum"]["pay_to"] == BASE_PAY_TO
    assert by_network["polygon"]["asset_contract"] == x402_mod.USDC_POLYGON_ADDRESS
    assert by_network["polygon"]["x402_versions"] == [2]
    assert by_network["base"]["x402_versions"] == [1, 2]
    assert by_network["solana"]["x402_versions"] == [1, 2]


# --- §7.8 MPP unchanged -------------------------------------------------------


def test_mpp_unchanged_with_evm_legs(monkeypatch):
    _enable(monkeypatch, MPP_ENABLED="true")
    with TestClient(create_app()) as client:
        resp = _post_paid_pdf(client)
    assert resp.status_code == 402
    mpp_values = [v for v in resp.headers.get_list("www-authenticate") if v.startswith("Payment ")]
    assert len(mpp_values) == 1
    # MPP challenge stays Base-bound: decode its request param and
    # assert chainId 8453 + Base USDC, with no new-leg leakage.
    import re

    params = dict(re.findall(r'(\w+)="([^"]*)"', mpp_values[0]))
    raw = params["request"]
    request = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert request["methodDetails"]["chainId"] == 8453
    assert request["currency"].lower() == x402_mod.USDC_BASE_ADDRESS.lower()
    assert request["recipient"] == BASE_PAY_TO


# --- §7.9 default behavior unchanged (PayAPI regression guard) ---------------


def test_default_behavior_unchanged(monkeypatch):
    """With the new legs off, challenge bodies match the pre-Card-57 shape."""
    resp = _challenge(monkeypatch, networks="base,solana")
    body = resp.json()
    assert body["message"] == x402_mod.CHALLENGE_MESSAGE_MULTI
    assert [e["network"] for e in body["accepts"]] == ["eip155:8453", x402_mod.SOLANA_CAIP2]
    assert [e["network"] for e in body["paymentRequirements"]] == ["base", "solana"]

    resp = _challenge(monkeypatch, networks="base")
    body = resp.json()
    assert body["message"] == x402_mod.CHALLENGE_MESSAGE
    assert isinstance(body["paymentRequirements"], dict)
    assert body["paymentRequirements"]["network"] == "base"


def test_unknown_network_still_rejected(monkeypatch):
    _enable(monkeypatch, networks="base,ethereum")
    assert x402_mod.valid_networks() == ["base"]
    assert x402_mod.leg_config_problems("ethereum")
