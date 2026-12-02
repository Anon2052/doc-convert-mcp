"""Payment-batch tests (2026-12-02): x402 v2 acceptance + MPP-evm.

Covers true v2 payment acceptance via PAYMENT-SIGNATURE (with Bazaar
metadata forwarded to the facilitator — the catalog-refresh lever), v1
non-regression, cross-envelope replay, GET-on-paid-path 402s, and the
MPP evm charge seams (challenge present only when MPP_ENABLED,
credential round-trip with Payment-Receipt, binding/nonce/terms rejects,
fail-closed when disabled). Facilitator calls are faked via the
get_facilitator_client seam; the fake records the exact body
_facilitator_body would POST.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import doc_convert_mcp.x402 as x402_mod
from doc_convert_mcp import billing as billing_mod
from doc_convert_mcp.rest_app import create_app
from tests.test_converters import make_pdf_bytes

PAY_TO = "0xAbC1230000000000000000000000000000000001"
PAYER = "0xPayer000000000000000000000000000000000002"
SOL_PAY_TO = "So1anaPayToTest1111111111111111111111111111"
FEE_PAYER = "FeePayerTestSo1ana111111111111111111111111"
AMOUNT = "8000"  # pdf_to_markdown: 0.008 USDC


@pytest.fixture(autouse=True)
def _isolated_billing_db(monkeypatch, tmp_path):
    """Replay claims + MPP challenge bindings persist — scratch DB per test."""
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "billing.db"))


@pytest.fixture(autouse=True)
def _no_network_discovery(monkeypatch):
    async def _stub_resolve():
        return None

    monkeypatch.setattr(x402_mod, "resolve_solana_fee_payer", _stub_resolve)
    monkeypatch.setattr(x402_mod, "_solana_fee_payer_cache", None)


def _enable_x402(monkeypatch, **over):
    env = {
        "X402_ENABLED": "true",
        "X402_PAY_TO": PAY_TO,
        "X402_FACILITATOR_URL": "https://x402.test/facilitator",
        "FREE_TIER_ENABLED": "false",
    }
    env.update(over)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def _enable_mpp(monkeypatch, **over):
    _enable_x402(monkeypatch, MPP_ENABLED="true", **over)


class _CapturingFacilitator:
    """Fake facilitator recording the exact bodies that would be POSTed."""

    def __init__(self):
        self.verify_bodies: list[dict] = []
        self.settle_bodies: list[dict] = []

    async def verify(self, payment_payload, payment_requirements):
        self.verify_bodies.append(x402_mod._facilitator_body(payment_payload, payment_requirements))
        return {"isValid": True, "payer": PAYER}

    async def settle(self, payment_payload, payment_requirements):
        self.settle_bodies.append(x402_mod._facilitator_body(payment_payload, payment_requirements))
        return {
            "success": True,
            "transaction": "0xTxHash123",
            "network": "base",
            "payer": PAYER,
        }


@pytest.fixture()
def facilitator(monkeypatch):
    fake = _CapturingFacilitator()
    monkeypatch.setattr(x402_mod, "get_facilitator_client", lambda: fake)
    return fake


def _post_pdf(xc, headers=None):
    return xc.post(
        "/convert/pdf",
        files={"file": ("t.pdf", make_pdf_bytes("Hi"), "application/pdf")},
        headers=headers or {},
    )


def _auth(**over):
    now = int(time.time())
    auth = {
        "from": PAYER,
        "to": PAY_TO,
        "value": AMOUNT,
        "validAfter": str(now - 60),
        "validBefore": str(now + 240),
        "nonce": "0x" + secrets.token_hex(32),
    }
    auth.update(over)
    return auth


def _v1_payload(signature=None, **auth_over):
    return {
        "x402Version": 1,
        "scheme": "exact",
        "network": "base",
        "payload": {
            "signature": signature or ("0x" + secrets.token_hex(32)),
            "authorization": _auth(**auth_over),
        },
    }


def _v2_payload(signature=None, accepted_over=None, **auth_over):
    accepted = {
        "scheme": "exact",
        "network": "eip155:8453",
        "amount": AMOUNT,
        "asset": x402_mod.USDC_BASE_ADDRESS,
        "payTo": PAY_TO,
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


def _b64_json(payload) -> str:
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _parse_payment_challenge(header_value: str) -> dict:
    return dict(re.findall(r'(\w+)="([^"]*)"', header_value))


def _mpp_challenge_from(resp) -> dict:
    for value in resp.headers.get_list("www-authenticate"):
        if value.startswith("Payment "):
            return _parse_payment_challenge(value)
    raise AssertionError("no MPP Payment challenge in WWW-Authenticate headers")


def _mpp_credential(challenge: dict, **payload_over) -> str:
    expires_at = x402_mod._parse_rfc3339(challenge["expires"])
    nonce = "0x" + x402_mod._keccak256((challenge["id"] + challenge["realm"]).encode()).hex()
    payload = {
        "type": "authorization",
        "from": PAYER,
        "to": PAY_TO,
        "value": AMOUNT,
        "validAfter": "0",
        "validBefore": str(int(expires_at)),
        "nonce": nonce,
        "signature": "0x" + secrets.token_hex(65),
    }
    payload.update(payload_over)
    credential = {
        "challenge": {
            "id": challenge["id"],
            "realm": challenge["realm"],
            "method": challenge["method"],
            "intent": challenge["intent"],
            "request": challenge["request"],
            "expires": challenge["expires"],
        },
        "payload": payload,
    }
    token = base64.urlsafe_b64encode(json.dumps(credential).encode()).decode().rstrip("=")
    return f"Payment {token}"


# --------------------------------------------------------------- keccak


def test_keccak256_vectors():
    assert (
        x402_mod._keccak256(b"").hex()
        == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    )
    assert (
        x402_mod._keccak256(b"abc").hex()
        == "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"
    )
    import hashlib

    assert x402_mod._keccak256(b"") != hashlib.sha3_256(b"").digest()


# --------------------------------------------------------------- v2 challenge


def test_v2_challenge_shape_and_headers(monkeypatch):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_pdf(xc)
    assert resp.status_code == 402
    body = resp.json()
    assert body["x402Version"] == 2
    assert body["resource"]["url"].startswith("https://")
    assert body["resource"]["url"].endswith("/convert/pdf")
    assert body["accepts"][0]["network"] == "eip155:8453"
    assert body["accepts"][0]["amount"] == AMOUNT
    assert body["paymentRequirements"]["maxAmountRequired"] == AMOUNT
    assert body["paymentRequirements"]["network"] == "base"
    assert "bazaar" in body["extensions"]

    required = json.loads(base64.b64decode(resp.headers["payment-required"]))
    assert required["x402Version"] == 2
    assert required["accepts"][0]["network"] == "eip155:8453"
    assert required["accepts"][0]["amount"] == AMOUNT
    assert required["resource"]["url"].endswith("/convert/pdf")
    assert "bazaar" in required["extensions"]
    assert resp.headers["www-authenticate"] == "x402"
    # MPP off by default: no Payment challenge.
    assert len(resp.headers.get_list("www-authenticate")) == 1


# --------------------------------------------------------------- v2 acceptance


def test_v2_payment_signature_end_to_end(monkeypatch, facilitator):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_pdf(xc, {"PAYMENT-SIGNATURE": _b64_json(_v2_payload())})
    assert resp.status_code == 200

    # The facilitator saw a TRUE v2 body, enriched with resource +
    # extensions.bazaar even though the client omitted both (the Bazaar
    # refresh lever: CDP's cataloger reads only true-v2 payloads).
    verify_body = facilitator.verify_bodies[0]
    assert verify_body["x402Version"] == 2
    assert verify_body["paymentRequirements"]["network"] == "eip155:8453"
    assert verify_body["paymentRequirements"]["amount"] == AMOUNT
    sent_payload = verify_body["paymentPayload"]
    assert sent_payload["resource"]["url"].endswith("/convert/pdf")
    assert "bazaar" in sent_payload["extensions"]
    assert sent_payload["accepted"]["network"] == "eip155:8453"
    assert facilitator.settle_bodies[0]["x402Version"] == 2

    receipt = json.loads(base64.b64decode(resp.headers["payment-response"]))
    assert receipt["success"] is True
    assert receipt["transaction"] == "0xTxHash123"
    assert receipt["network"] == "eip155:8453"
    assert receipt["payer"] == PAYER


def test_v2_payload_via_x_payment_header(monkeypatch, facilitator):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_pdf(xc, {"X-Payment": _b64_json(_v2_payload())})
    assert resp.status_code == 200
    assert "payment-response" in resp.headers


def test_payment_signature_requires_v2(monkeypatch, facilitator):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_pdf(xc, {"PAYMENT-SIGNATURE": _b64_json(_v1_payload())})
    assert resp.status_code == 402
    assert resp.json()["reason"] == "PAYMENT-SIGNATURE requires x402Version 2"
    assert facilitator.verify_bodies == []


def test_v2_accepted_terms_mismatch_rejected(monkeypatch, facilitator):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_pdf(
        xc, {"PAYMENT-SIGNATURE": _b64_json(_v2_payload(accepted_over={"amount": "7999"}))}
    )
    assert resp.status_code == 402
    assert resp.json()["reason"] == "accepted amount mismatch"
    assert facilitator.verify_bodies == []

    payload = _v2_payload()
    del payload["accepted"]
    resp = _post_pdf(xc, {"PAYMENT-SIGNATURE": _b64_json(payload)})
    assert resp.status_code == 402
    assert resp.json()["reason"] == "missing accepted terms"
    assert facilitator.verify_bodies == []


def test_v1_payment_still_accepted_no_receipt(monkeypatch, facilitator):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_pdf(xc, {"X-Payment": _b64_json(_v1_payload())})
    assert resp.status_code == 200
    assert facilitator.verify_bodies[0]["x402Version"] == 1
    assert facilitator.verify_bodies[0]["paymentRequirements"]["maxAmountRequired"] == AMOUNT
    assert "payment-response" not in resp.headers


def test_facilitator_body_enrichment_never_overwrites_client_metadata():
    requirements = x402_mod.build_payment_requirements(
        Decimal("0.008"), "https://x.test/convert/pdf", "desc"
    )
    payload = _v2_payload()
    payload["resource"] = {"url": "https://client.example/custom"}
    payload["extensions"] = {"bazaar": {"client": True}}
    body = x402_mod._facilitator_body(payload, requirements)
    assert body["paymentPayload"]["resource"] == {"url": "https://client.example/custom"}
    assert body["paymentPayload"]["extensions"]["bazaar"] == {"client": True}
    v1 = _v1_payload()
    body_v1 = x402_mod._facilitator_body(v1, requirements)
    assert body_v1 == {
        "x402Version": 1,
        "paymentPayload": v1,
        "paymentRequirements": requirements,
    }


# --------------------------------------------------------------- cross-envelope replay


def test_cross_envelope_replay_v1_then_v2(monkeypatch, facilitator):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    signature = "0x" + secrets.token_hex(32)
    nonce = "0x" + secrets.token_hex(32)

    resp = _post_pdf(xc, {"X-Payment": _b64_json(_v1_payload(signature=signature, nonce=nonce))})
    assert resp.status_code == 200

    resp = _post_pdf(
        xc, {"PAYMENT-SIGNATURE": _b64_json(_v2_payload(signature=signature, nonce=nonce))}
    )
    assert resp.status_code == 402
    assert resp.json()["error"] == "duplicate_payment"


def test_cross_envelope_replay_mpp_then_x402(monkeypatch, facilitator):
    _enable_mpp(monkeypatch)
    xc = TestClient(create_app())

    challenge = _mpp_challenge_from(_post_pdf(xc))
    signature = "0x" + secrets.token_hex(65)
    resp = _post_pdf(xc, {"Authorization": _mpp_credential(challenge, signature=signature)})
    assert resp.status_code == 200

    # The same authorization (signer + MPP-bound nonce) via X-Payment:
    # the (signer, nonce) replay pair collides even with a fresh window.
    nonce = "0x" + x402_mod._keccak256((challenge["id"] + challenge["realm"]).encode()).hex()
    resp = _post_pdf(xc, {"X-Payment": _b64_json(_v1_payload(signature=signature, nonce=nonce))})
    assert resp.status_code == 402
    assert resp.json()["error"] == "duplicate_payment"


# --------------------------------------------------------------- GET -> 402


def test_get_paid_path_returns_402(monkeypatch):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = xc.get("/convert/pdf")
    assert resp.status_code == 402
    assert resp.json()["error"] == "payment_required"
    assert "payment-required" in resp.headers


def test_get_with_credential_falls_through_to_405(monkeypatch, facilitator):
    _enable_x402(monkeypatch)
    xc = TestClient(create_app())
    resp = xc.get("/convert/pdf", headers={"X-Payment": _b64_json(_v1_payload())})
    assert resp.status_code == 405


# --------------------------------------------------------------- MPP


def test_mpp_challenge_present_when_enabled(monkeypatch):
    _enable_mpp(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_pdf(xc)
    assert resp.status_code == 402
    values = resp.headers.get_list("www-authenticate")
    assert len(values) == 2
    assert values[0] == "x402"

    challenge = _mpp_challenge_from(resp)
    assert challenge["method"] == "evm"
    assert challenge["intent"] == "charge"
    assert x402_mod._parse_rfc3339(challenge["expires"]) > time.time()
    request = json.loads(
        base64.urlsafe_b64decode(challenge["request"] + "=" * (-len(challenge["request"]) % 4))
    )
    assert request["amount"] == AMOUNT
    assert request["currency"] == x402_mod.USDC_BASE_ADDRESS
    assert request["recipient"] == PAY_TO
    details = request["methodDetails"]
    assert details["chainId"] == 8453
    assert details["permit2Address"] == x402_mod.PERMIT2_ADDRESS
    assert details["credentialTypes"] == ["authorization"]
    assert details["decimals"] == 6


def test_mpp_credential_round_trip(monkeypatch, facilitator):
    _enable_mpp(monkeypatch)
    xc = TestClient(create_app())
    challenge = _mpp_challenge_from(_post_pdf(xc))
    resp = _post_pdf(xc, {"Authorization": _mpp_credential(challenge)})
    assert resp.status_code == 200

    verify_body = facilitator.verify_bodies[0]
    assert verify_body["x402Version"] == 2
    assert "bazaar" in verify_body["paymentPayload"]["extensions"]
    auth = verify_body["paymentPayload"]["payload"]["authorization"]
    assert auth["value"] == AMOUNT
    assert auth["validAfter"] == "0"

    receipt_raw = resp.headers["payment-receipt"]
    receipt = json.loads(base64.urlsafe_b64decode(receipt_raw + "=" * (-len(receipt_raw) % 4)))
    assert receipt["method"] == "evm"
    assert receipt["challengeId"] == challenge["id"]
    assert receipt["reference"] == "0xTxHash123"
    assert receipt["status"] == "success"
    assert receipt["chainId"] == 8453
    assert "payment-response" not in resp.headers

    # The challenge is single-use: replaying the credential is rejected.
    resp = _post_pdf(xc, {"Authorization": _mpp_credential(challenge)})
    assert resp.status_code == 402


def test_mpp_rejects_wrong_nonce_and_tampered_echo(monkeypatch, facilitator):
    _enable_mpp(monkeypatch)
    xc = TestClient(create_app())
    challenge = _mpp_challenge_from(_post_pdf(xc))

    resp = _post_pdf(
        xc, {"Authorization": _mpp_credential(challenge, nonce="0x" + secrets.token_hex(32))}
    )
    assert resp.status_code == 402
    assert resp.json()["reason"] == "MPP nonce mismatch"

    tampered = dict(challenge, realm="evil.example")
    resp = _post_pdf(xc, {"Authorization": _mpp_credential(tampered)})
    assert resp.status_code == 402
    assert resp.json()["reason"] in ("MPP challenge echo mismatch", "unknown MPP challenge")
    assert facilitator.verify_bodies == []


def test_mpp_terms_parity_rejects(monkeypatch, facilitator):
    _enable_mpp(monkeypatch)
    xc = TestClient(create_app())
    challenge = _mpp_challenge_from(_post_pdf(xc))

    resp = _post_pdf(
        xc,
        {
            "Authorization": _mpp_credential(
                challenge, to="0xEvil000000000000000000000000000000000001"
            )
        },
    )
    assert resp.status_code == 402
    assert resp.json()["reason"] == "authorization recipient mismatch"

    resp = _post_pdf(xc, {"Authorization": _mpp_credential(challenge, value="7999")})
    assert resp.status_code == 402
    assert resp.json()["reason"] == "authorization value mismatch"

    expires_at = x402_mod._parse_rfc3339(challenge["expires"])
    resp = _post_pdf(
        xc,
        {"Authorization": _mpp_credential(challenge, validBefore=str(int(expires_at) + 3600))},
    )
    assert resp.status_code == 402
    assert resp.json()["reason"] == "authorization validity exceeds challenge expiry"
    assert facilitator.verify_bodies == []


def test_mpp_expired_challenge_rejected(monkeypatch, facilitator):
    _enable_mpp(monkeypatch)
    xc = TestClient(create_app())
    challenge = _mpp_challenge_from(_post_pdf(xc))
    record = billing_mod.get_mpp_challenge(challenge["id"])
    assert record is not None
    record["expires_at"] = time.time() - 10
    record["expires"] = x402_mod._rfc3339(record["expires_at"])
    billing_mod.consume_mpp_challenge(challenge["id"])
    billing_mod.store_mpp_challenge(record)
    challenge = dict(challenge, expires=record["expires"])

    resp = _post_pdf(xc, {"Authorization": _mpp_credential(challenge)})
    assert resp.status_code == 402
    assert resp.json()["reason"] in ("unknown MPP challenge", "MPP challenge expired")
    assert facilitator.verify_bodies == []


def test_mpp_credential_ignored_when_disabled(monkeypatch, facilitator):
    _enable_x402(monkeypatch)  # MPP_ENABLED unset
    xc = TestClient(create_app())
    resp = _post_pdf(xc)
    assert len(resp.headers.get_list("www-authenticate")) == 1

    fake_challenge = {
        "id": "x",
        "realm": "testserver",
        "method": "evm",
        "intent": "charge",
        "request": "e30",
        "expires": x402_mod._rfc3339(time.time() + 300),
    }
    resp = _post_pdf(xc, {"Authorization": _mpp_credential(fake_challenge)})
    assert resp.status_code == 402
    assert resp.json()["error"] == "payment_required"
    assert "reason" not in resp.json()
    assert facilitator.verify_bodies == []


def test_mpp_fail_closed_without_valid_base_leg(monkeypatch):
    monkeypatch.setenv("MPP_ENABLED", "true")
    monkeypatch.delenv("X402_ENABLED", raising=False)
    assert x402_mod.mpp_effective_enabled() is False
    _enable_mpp(monkeypatch, X402_NETWORKS="solana", X402_PAY_TO_SOLANA=SOL_PAY_TO)
    assert x402_mod.mpp_effective_enabled() is False


def test_bearer_authorization_is_not_a_payment_credential(monkeypatch, facilitator):
    _enable_mpp(monkeypatch)
    xc = TestClient(create_app())
    resp = _post_pdf(xc, {"Authorization": "Bearer abc123"})
    assert resp.status_code == 402
    assert resp.json()["error"] == "payment_required"
    assert facilitator.verify_bodies == []


# --------------------------------------------------------------- Solana v2


def test_solana_v2_payload_accepted(monkeypatch, facilitator):
    _enable_x402(
        monkeypatch,
        X402_NETWORKS="base,solana",
        X402_PAY_TO_SOLANA=SOL_PAY_TO,
        X402_SOLANA_FEE_PAYER=FEE_PAYER,
    )
    xc = TestClient(create_app())
    payload = {
        "x402Version": 2,
        "accepted": {
            "scheme": "exact",
            "network": x402_mod.SOLANA_CAIP2,
            "amount": AMOUNT,
            "asset": x402_mod.USDC_SOLANA_MINT,
            "payTo": SOL_PAY_TO,
            "maxTimeoutSeconds": 300,
            "extra": {"feePayer": FEE_PAYER},
        },
        "payload": {"transaction": base64.b64encode(b"\x01\x02\x03test").decode()},
    }
    resp = _post_pdf(xc, {"PAYMENT-SIGNATURE": _b64_json(payload)})
    assert resp.status_code == 200
    verify_body = facilitator.verify_bodies[0]
    assert verify_body["x402Version"] == 2
    assert verify_body["paymentRequirements"]["network"] == x402_mod.SOLANA_CAIP2
    assert verify_body["paymentRequirements"]["extra"]["feePayer"] == FEE_PAYER
    receipt = json.loads(base64.b64decode(resp.headers["payment-response"]))
    assert receipt["network"] == x402_mod.SOLANA_CAIP2
