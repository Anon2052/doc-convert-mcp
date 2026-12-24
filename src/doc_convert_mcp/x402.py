"""x402 (USDC on Base; opt-in Solana leg) metering middleware.

Real facilitator-backed verification of EIP-3009 USDC authorizations.

Flow per paid request (when effectively enabled, see ``x402_effective_enabled``):

1. Resolve the price for the request (per-tool pricing, §5 of the payments spec).
2. Missing/invalid payment credential -> 402 challenge (true x402 v2
   PaymentRequired: PAYMENT-REQUIRED header, accepts[] array, resource
   object; v1 ``paymentRequirements`` retained alongside). Accepted
   credentials: PAYMENT-SIGNATURE (v2), X-Payment (v1 or v2), and — when
   MPP_ENABLED is set — Authorization: Payment (MPP evm charge,
   "authorization" type, settled through the same facilitator).
3. Base64-decode the payment payload and run local sanity checks.
4. Anti-replay: claim the signature + (signer, nonce) pair; reject
   already-seen authorizations across all envelopes.
5. ``POST {facilitator}/verify`` -> ``isValid`` must be true.
6. Serve the request.
7. ``POST {facilitator}/settle`` -> log the transaction hash. Settle failures
   are logged loudly but never fail the already-served request.

Fail-closed everywhere: facilitator unreachable -> 503, never serve paid
content without verification. Payments are OFF by default.

Free tier: before the step-2 challenge, anonymous callers (no subscriber
key, no X-Payment) draw from a monthly free credit bucket keyed by
client IP (``FREE_MONTHLY_CREDITS``, default 50 — Scott's call, aligned
across all three connectors 2026-10-21; kill switch
``FREE_TIER_ENABLED``). Same credit math as subscribers
(``credits_for_price`` on the single per-tool price map). Exhaustion ->
HTTP 402 ``free_tier_exhausted`` — 429 stays exclusive to the subscriber
cap. See ``billing.record_free_tier_usage``.
"""

from __future__ import annotations

import base64
import binascii
import copy
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import httpx
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from .billing import (
    claim_x402_signature,
    consume_mpp_challenge,
    free_tier_enabled,
    get_mpp_challenge,
    record_free_tier_usage,
    record_subscriber_credits,
    store_mpp_challenge,
    stripe_effective_enabled,
    subscriber_key_valid,
)

log = logging.getLogger("doc_convert_mcp.x402")

# --- x402 v1 "exact" scheme constants ---------------------------------------
X402_VERSION = 1
# x402 v2 (payment batch 2026-12-02): challenges are emitted in the true v2
# shape of the x402-foundation/x402 SDK (PaymentRequired: x402Version 2,
# resource object, accepts[] array) and v2 payments are accepted via the
# PAYMENT-SIGNATURE header. v1 payments keep working unchanged.
X402_V2_VERSION = 2
SUPPORTED_X402_VERSIONS = (X402_VERSION, X402_V2_VERSION)
# CAIP-2 identifier for Base mainnet, used by x402 v2 challenges
# (v1 uses the short name "base").
NETWORK_CAIP2 = "eip155:8453"
BASE_CHAIN_ID = 8453
# MPP (Machine Payments Protocol, evm charge intent) constants. The
# Permit2 address is the canonical deployment the MPP evm spec requires in
# methodDetails even though this server only accepts the "authorization"
# credential type (USDC implements EIP-3009).
PERMIT2_ADDRESS = "0x000000000022D473030F116dDEE9F6B43aC78BA3"
MPP_METHOD = "evm"
MPP_INTENT = "charge"
MPP_CREDENTIAL_TYPES = ("authorization",)
SCHEME = "exact"
NETWORK = "base"
#: Circle's canonical USDC contract on Base (6 decimals).
USDC_BASE_ADDRESS = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
#: Canonical name (Nov 21 normalization); USDC_BASE_ADDRESS is the alias.
USDC_BASE_CONTRACT = USDC_BASE_ADDRESS
USDC_DECIMALS = 6
MAX_TIMEOUT_SECONDS = 300
# PayAPI retest fix (2026-12-03): stock x402 exact clients do not set
# validAfter=now — v2 clients use 0 and v1 clients backdate ~600s — so the
# authorization sanity bound applies to the REMAINING lifetime
# (validBefore - now), never the total window. The skew allowance covers
# client clock drift + transit; the replay-claim TTL must always cover the
# longest remaining lifetime we accept.
CLOCK_SKEW_ALLOWANCE_SECONDS = 120
REPLAY_CLAIM_TTL_SECONDS = MAX_TIMEOUT_SECONDS + 180
MPP_CHALLENGE_TTL_SECONDS = MAX_TIMEOUT_SECONDS
FACILITATOR_TIMEOUT_SECONDS = 15.0
#: Backwards-compat alias (pre-normalization name).
FACILITATOR_TIMEOUT = FACILITATOR_TIMEOUT_SECONDS
#: Default facilitator. Base Sepolia (testnet) ONLY — not mainnet.
#: For Base mainnet Scott must set X402_FACILITATOR_URL to the Coinbase CDP
#: facilitator (https://api.cdp.coinbase.com/platform/v2/x402) with CDP creds.
DEFAULT_FACILITATOR_URL = "https://x402.org/facilitator"
CDP_FACILITATOR_URL = "https://api.cdp.coinbase.com/platform/v2/x402"

# Solana leg (opt-in via X402_NETWORKS). SOLANA_NETWORK is the x402 v1
# plain network name (SOLANA_PORT_PLAN §2); the CAIP-2 form is a v2
# identifier. Plan open question 1 — confirm the exact string against CDP
# /supported — stays open until the devnet round-trip (§4d); "solana" is
# the plan default for v1, SOLANA_CAIP2 the v2 form.
SOLANA_MAINNET = "solana"
SOLANA_DEVNET = "solana-devnet"
SOLANA_NETWORKS = (SOLANA_MAINNET, SOLANA_DEVNET)
# Card 45 session 3 (Dec 1, 2026) resolved plan Q1 against CDP /supported:
# v1 exact-SVM networks are "solana" (mainnet) and "solana-devnet" (devnet).
# The knob defaults to mainnet; a devnet deployment sets
# X402_SOLANA_NETWORK=solana-devnet AND names it in X402_NETWORKS.
# Any other value fails the leg closed in leg_config_problems().
SOLANA_NETWORK = (
    os.environ.get("X402_SOLANA_NETWORK", SOLANA_MAINNET).strip().lower() or SOLANA_MAINNET
)
# Circle's canonical USDC SPL mint on Solana mainnet (6 decimals).
USDC_SOLANA_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
# Circle's USDC SPL mint on Solana devnet (6 decimals).
USDC_SOLANA_DEVNET_MINT = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"
SOLANA_CAIP2 = (
    "solana:EtWTRABZaYq6iMfeYKouRu166VU2xqa1"
    if SOLANA_NETWORK == SOLANA_DEVNET
    else "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
)
# Arbitrum + Polygon legs (Card 57, spec 2026-12-05). Both settle the
# same EIP-3009 exact scheme as Base through the shared CDP facilitator;
# CDP offers no v1 kinds for these chains, so they are v2-only legs
# (v1 payloads asserting them are rejected locally, never forwarded).
# Assets are Circle native USDC (bridged USDC.e excluded by the asset
# pin); EIP-712 domains verified on-chain Dec 5, 2026: name "USD Coin",
# version "2" on both chains — identical extra to Base.
ARBITRUM_NETWORK = "arbitrum"
POLYGON_NETWORK = "polygon"
ARBITRUM_CAIP2 = "eip155:42161"
POLYGON_CAIP2 = "eip155:137"
ARBITRUM_CHAIN_ID = 42161
POLYGON_CHAIN_ID = 137
USDC_ARBITRUM_ADDRESS = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"
USDC_POLYGON_ADDRESS = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
# Testnet legs (test-env only; never named in a production
# X402_NETWORKS). CDP lists no testnet kinds for these chains, so the
# pre-mainnet proof runs against the UVD free testnet facilitator.
ARBITRUM_SEPOLIA_NETWORK = "arbitrum-sepolia"
POLYGON_AMOY_NETWORK = "polygon-amoy"
ARBITRUM_SEPOLIA_CAIP2 = "eip155:421614"
POLYGON_AMOY_CAIP2 = "eip155:80002"
ARBITRUM_SEPOLIA_CHAIN_ID = 421614
POLYGON_AMOY_CHAIN_ID = 80002
USDC_ARBITRUM_SEPOLIA_ADDRESS = "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d"
USDC_POLYGON_AMOY_ADDRESS = "0x41E94Eb019C0762f9Bfcf9Fb1E58725BfB0e7582"
TESTNET_NETWORKS = (ARBITRUM_SEPOLIA_NETWORK, POLYGON_AMOY_NETWORK)

# Static per-EVM-leg table: chain id, CAIP-2 id, native USDC asset,
# v1 capability (whether the facilitator settles v1 envelopes on the
# leg), and the human name used in challenge copy. Base keeps its
# dedicated constants above; this table is the single source the
# generic EVM paths (sanity gate, replay scoping, CAIP-2 labeling,
# challenge split) read for every EVM leg.
EVM_LEGS: dict[str, dict] = {
    NETWORK: {
        "chain_id": BASE_CHAIN_ID,
        "caip2": NETWORK_CAIP2,
        "asset": USDC_BASE_ADDRESS,
        "v1_capable": True,
        "display": "Base",
    },
    ARBITRUM_NETWORK: {
        "chain_id": ARBITRUM_CHAIN_ID,
        "caip2": ARBITRUM_CAIP2,
        "asset": USDC_ARBITRUM_ADDRESS,
        "v1_capable": False,
        "display": "Arbitrum",
    },
    POLYGON_NETWORK: {
        "chain_id": POLYGON_CHAIN_ID,
        "caip2": POLYGON_CAIP2,
        "asset": USDC_POLYGON_ADDRESS,
        "v1_capable": False,
        "display": "Polygon",
    },
    ARBITRUM_SEPOLIA_NETWORK: {
        "chain_id": ARBITRUM_SEPOLIA_CHAIN_ID,
        "caip2": ARBITRUM_SEPOLIA_CAIP2,
        "asset": USDC_ARBITRUM_SEPOLIA_ADDRESS,
        "v1_capable": False,
        "display": "Arbitrum Sepolia",
    },
    POLYGON_AMOY_NETWORK: {
        "chain_id": POLYGON_AMOY_CHAIN_ID,
        "caip2": POLYGON_AMOY_CAIP2,
        "asset": USDC_POLYGON_AMOY_ADDRESS,
        "v1_capable": False,
        "display": "Polygon Amoy",
        # Amoy testnet USDC's EIP-712 domain name is "USDC", not
        # "USD Coin" (verified on-chain Dec 5, 2026: name() = "USDC",
        # DOMAIN_SEPARATOR reconstructs with version "2").
        "domain_name": "USDC",
    },
}
EVM_NETWORKS = tuple(EVM_LEGS)

KNOWN_NETWORKS = (NETWORK, SOLANA_NETWORK, ARBITRUM_NETWORK, POLYGON_NETWORK, *TESTNET_NETWORKS)

# Paths that never require payment (health checks, docs, billing endpoints,
# legal documents).
EXEMPT_PREFIXES = (
    "/health",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/favicon.ico",
    "/favicon-32x32.png",
    "/billing",
    "/legal",
    "/support",
    "/demo-walkthrough.mp4",
    "/.well-known",
)

# JSON-RPC methods that are discovery, not paid tool calls.
DISCOVERY_METHODS = frozenset(
    {
        "initialize",
        "tools/list",
        "prompts/list",
        "resources/list",
        "resources/templates/list",
        "ping",
    }
)

# --- Pricing ----------------------------------------------------------------
#: Fallback price for any paid call without a per-tool default.
DEFAULT_PRICE_USDC = Decimal("0.008")
#: Per-tool price defaults, in USDC. Pricing is a business decision — Scott
#: adjusts these before enabling payments (env overrides, see below).
TOOL_PRICES_USDC: dict[str, Decimal] = {
    "pdf_to_markdown": Decimal("0.008"),
    "ocr_image": Decimal("0.008"),
    "parse_spreadsheet": Decimal("0.008"),
    "url_to_clean_text": Decimal("0.008"),
    "convert_document": Decimal("0.008"),
}
# Always-paid route prefix (2026-10-24 paid-route batch): POSTs under this
# prefix NEVER draw from the monthly free-credit bucket — without a valid
# X-Payment they fall through to the 402 challenge. Directory checkers
# (PayAPI preflight) and router dispatch (Agent402) must see a 402 to
# price a route, and the free tier answers them 200 instead. Normal
# routes keep the free tier unchanged; only /paid/* aliases skip it.
PAID_ROUTE_PREFIX = "/paid/"

#: REST route -> tool price mapping.
REST_TOOL_PRICES: dict[str, str] = {
    "/convert/pdf": "pdf_to_markdown",
    "/convert/ocr": "ocr_image",
    "/convert/spreadsheet": "parse_spreadsheet",
    "/convert/url": "url_to_clean_text",
    "/convert/file": "convert_document",
    # Always-paid aliases: same tools as the /convert/* mains, never
    # free-tiered (ocr/spreadsheet/url/file added 2026-11-18, alias
    # expansion round).
    "/paid/convert/pdf": "pdf_to_markdown",
    "/paid/convert/ocr": "ocr_image",
    "/paid/convert/spreadsheet": "parse_spreadsheet",
    "/paid/convert/url": "url_to_clean_text",
    "/paid/convert/file": "convert_document",
}


def _env_flag(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def x402_pay_to() -> str:
    return os.environ.get("X402_PAY_TO", "").strip()


def x402_pay_to_solana() -> str:
    return os.environ.get("X402_PAY_TO_SOLANA", "").strip()


def x402_pay_to_evm(network: str) -> str:
    """Pay-to for an EVM leg: per-chain override, else shared X402_PAY_TO.

    EVM addresses are chain-agnostic, so one payTo receives native USDC
    on every EVM leg; X402_PAY_TO_<CHAIN> exists only for future
    treasury separation and is unset at launch (Card 57 spec §5).
    """
    override = os.environ.get(f"X402_PAY_TO_{network.upper().replace('-', '_')}", "").strip()
    return override or x402_pay_to()


def facilitator_url() -> str:
    return os.environ.get("X402_FACILITATOR_URL", DEFAULT_FACILITATOR_URL).strip()


def solana_facilitator_url() -> str:
    """Facilitator for the Solana leg: dedicated override, else the shared one."""
    return os.environ.get("X402_FACILITATOR_URL_SOLANA", "").strip() or facilitator_url()


def x402_asset_solana() -> str:
    default = USDC_SOLANA_DEVNET_MINT if SOLANA_NETWORK == SOLANA_DEVNET else USDC_SOLANA_MINT
    return os.environ.get("X402_ASSET_SOLANA", default).strip() or default


def requested_networks() -> list[str]:
    """Networks named by X402_NETWORKS. Unset = ["base"] (today's behavior)."""
    raw = os.environ.get("X402_NETWORKS", "").strip()
    if not raw:
        return [NETWORK]
    names = [part.strip().lower() for part in raw.split(",") if part.strip()]
    return names or [NETWORK]


# Cached facilitator Solana fee payer, filled lazily by
# resolve_solana_fee_payer() from GET {facilitator}/supported (plan §3b).
_solana_fee_payer_cache: str | None = None


def solana_fee_payer() -> str | None:
    """The facilitator's Solana fee-payer key: X402_SOLANA_FEE_PAYER env
    override, else the /supported-discovered value. None = unresolved."""
    override = os.environ.get("X402_SOLANA_FEE_PAYER", "").strip()
    if override:
        return override
    return _solana_fee_payer_cache


def x402_public_host() -> str:
    """Canonical public host for 402 resources, if configured.

    Set X402_PUBLIC_HOST=convert.ioconnex.dev on the convert Render
    service. Accepts a bare host or a full URL; only the host is kept,
    lower-cased, with any port stripped only if it is the default
    (no port is expected for the public host).
    Unset/empty = today's behaviour (use request.url host verbatim).
    """
    raw = os.environ.get("X402_PUBLIC_HOST", "").strip()
    if not raw:
        return ""
    if "://" in raw:
        raw = urllib.parse.urlsplit(raw).netloc or raw
    return raw.split("/")[0].strip().lower()


def canonical_resource_url(resource: str) -> str:
    """Rewrite a 402 resource URL to the canonical public host, if set.

    Scheme and path/query are preserved exactly; only the host is
    replaced. This is what makes a CDP catalog entry land under
    convert.ioconnex.dev even when the proxy/origin sends the app
    doc-convert-mcp.onrender.com as Host.
    """
    host = x402_public_host()
    if not host or not resource:
        return resource
    parts = urllib.parse.urlsplit(resource)
    if not parts.netloc:
        return resource
    return urllib.parse.urlunsplit(parts._replace(netloc=host))


def x402_facilitator_url() -> str:
    return facilitator_url()


def x402_effective_enabled() -> bool:
    """True only when x402 is fully and VALIDLY configured. Fail closed otherwise."""
    if not _env_flag("X402_ENABLED"):
        return False
    problems = x402_config_problems()
    if problems:
        for problem in problems:
            log.error(
                "x402 misconfigured: %s — x402 DISABLED (fail closed).",
                problem,
            )
        return False
    return True


def mpp_enabled_flag() -> bool:
    """The operator's MPP switch: MPP_ENABLED (default off)."""
    return _env_flag("MPP_ENABLED")


def mpp_effective_enabled() -> bool:
    """True only when MPP-evm acceptance is validly configured.

    MPP settles the same EIP-3009 USDC-on-Base authorization as the x402
    Base leg, so it requires x402 effective-enabled AND a valid Base leg.
    Fail closed: flag on but Base leg invalid = MPP off, ERROR logged.
    """
    if not mpp_enabled_flag():
        return False
    if not x402_effective_enabled():
        log.error("MPP_ENABLED set but x402 not effective-enabled — MPP DISABLED (fail closed).")
        return False
    if NETWORK not in valid_networks():
        log.error("MPP_ENABLED set but the Base leg is invalid — MPP DISABLED (fail closed).")
        return False
    return True


_PAY_TO_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def _https_url_problem(label: str, url: str) -> str | None:
    if not url:
        return f"{label} is empty"
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        parts = None
    if parts is None or parts.scheme != "https" or not parts.hostname:
        return (
            f"{label}={url!r} must be an https URL "
            "(http would leak facilitator credentials in cleartext)"
        )
    return None


def leg_config_problems(network: str) -> list[str]:
    """Config problems for ONE network leg. Empty list = leg is servable."""
    problems: list[str] = []
    if network in EVM_LEGS:
        pay_to = x402_pay_to_evm(network)
        if not pay_to:
            problems.append("X402_PAY_TO is empty")
        elif not _PAY_TO_RE.match(pay_to):
            problems.append(f"X402_PAY_TO={pay_to!r} is not a valid 0x Ethereum address")
        problem = _https_url_problem("X402_FACILITATOR_URL", facilitator_url())
        if problem:
            problems.append(problem)
    elif network == SOLANA_NETWORK:
        if SOLANA_NETWORK not in SOLANA_NETWORKS:
            problems.append(
                f"X402_SOLANA_NETWORK={SOLANA_NETWORK!r} must be "
                f"{SOLANA_MAINNET!r} or {SOLANA_DEVNET!r}"
            )
        pay_to = x402_pay_to_solana()
        if not pay_to:
            problems.append("X402_PAY_TO_SOLANA is empty")
        elif not _BASE58_RE.match(pay_to):
            problems.append(f"X402_PAY_TO_SOLANA={pay_to!r} is not a valid base58 Solana address")
        override = os.environ.get("X402_FACILITATOR_URL_SOLANA", "").strip()
        if override:
            problem = _https_url_problem("X402_FACILITATOR_URL_SOLANA", override)
            if problem:
                problems.append(problem)
    else:
        problems.append(f"unknown x402 network {network!r} in X402_NETWORKS")
    return problems


def valid_networks() -> list[str]:
    """Requested networks whose leg config is complete.

    Per-leg fail-closed (plan §4b.5): a leg with incomplete config is
    dropped with an ERROR log; the remaining legs keep working.
    """
    valid: list[str] = []
    for name in requested_networks():
        problems = leg_config_problems(name)
        if problems:
            for problem in problems:
                log.error("x402 %s leg dropped: %s", name, problem)
        else:
            valid.append(name)
    return valid


def x402_config_problems() -> list[str]:
    """Fail-closed config validation (M-5). Empty list = safe to enable.

    A typo'd X402_PAY_TO would otherwise verify-and-settle real USDC to a
    dead address (service delivered, revenue burned, no error ever raised),
    and an http:// facilitator URL would send facilitator credentials in
    cleartext. Validation is per-leg: one bad leg disables x402 entirely
    only when NO valid leg remains (in which case every leg's problems are
    surfaced so the operator sees exactly what to fix).
    """
    problems: list[str] = []
    if not _env_flag("X402_ENABLED"):
        return problems  # disabled by flag: nothing to validate
    if not valid_networks():
        for name in requested_networks():
            problems.extend(leg_config_problems(name))
        if not problems:
            problems.append("no x402 network legs configured")
    return problems


def network_configs() -> dict[str, dict]:
    """Per-network config table for every currently servable leg (§4b.1)."""
    configs: dict[str, dict] = {}
    for name in valid_networks():
        if name in EVM_LEGS:
            leg = EVM_LEGS[name]
            configs[name] = {
                "network_id": name,
                "asset": leg["asset"],
                "pay_to": x402_pay_to_evm(name),
                "decimals": USDC_DECIMALS,
                "extra": {"name": leg.get("domain_name", "USD Coin"), "version": "2"},
                "chain_id": leg["chain_id"],
                "v1_capable": leg["v1_capable"],
            }
        elif name == SOLANA_NETWORK:
            fee_payer = solana_fee_payer()
            if not fee_payer:
                # §4b.5: without a fee payer the client cannot build the
                # transaction — the leg is unservable, drop it loudly.
                log.error(
                    "x402 solana leg dropped: fee payer unresolved (set "
                    "X402_SOLANA_FEE_PAYER or make the facilitator "
                    "/supported endpoint reachable)"
                )
                continue
            configs[name] = {
                "network_id": SOLANA_NETWORK,
                "asset": x402_asset_solana(),
                "pay_to": x402_pay_to_solana(),
                "decimals": USDC_DECIMALS,
                "extra": {"feePayer": fee_payer},
                "chain_id": None,
                "v1_capable": True,
            }
    return configs


def _parse_price(raw: str | None, default: Decimal, label: str) -> Decimal:
    """Parse a USDC price env var; invalid/non-positive -> default (never zero)."""
    if raw is None:
        return default
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, AttributeError):
        log.warning("Invalid %s=%r; falling back to default %s USDC.", label, raw, default)
        return default
    if value <= 0:
        log.warning("Non-positive %s=%r; falling back to default %s USDC.", label, raw, default)
        return default
    return value


def x402_price_usdc() -> Decimal:
    """Generic default price for any paid call."""
    return _parse_price(os.environ.get("X402_PRICE_USDC"), DEFAULT_PRICE_USDC, "X402_PRICE_USDC")


def tool_price_usdc(tool_name: str | None) -> Decimal:
    """Resolve the USDC price for a tool (env override wins, else code default)."""
    default = TOOL_PRICES_USDC.get(tool_name or "", DEFAULT_PRICE_USDC)
    if tool_name:
        env_name = "X402_PRICE_" + re.sub(r"[^A-Z0-9]", "_", tool_name.upper()) + "_USDC"
        return _parse_price(os.environ.get(env_name), default, env_name)
    return x402_price_usdc()


def usdc_to_atomic_units(price: Decimal) -> int:
    return int((price * (10**USDC_DECIMALS)).to_integral_value(rounding="ROUND_DOWN"))


# --- Subscriber credits ------------------------------------------------------
#: 1 credit = $0.01 of x402 list price. The credit cost of a call derives
#: from the SAME per-tool price map the x402 middleware uses (see
#: ``tool_price_usdc`` / ``X402PaymentMiddleware._resolve_price``) — this is
#: the only place the conversion lives, never a duplicated price table.
def credits_for_price(price_usdc: Decimal) -> float:
    """Credit cost of one call at the given x402 list price.

    $0.03 -> 3.0, $0.02 -> 2.0, $0.01 -> 1.0, $0.015 (default) -> 1.5.
    """
    return round(float(price_usdc) / 0.01, 1)


# --- CDP JWT minting ----------------------------------------------------------
def _load_ed25519_private_key(secret: str):
    """Load an Ed25519 private key from PEM or a raw base64/hex seed."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    s = secret.strip()
    if "PRIVATE KEY" in s:
        key = serialization.load_pem_private_key(s.encode("utf-8"), password=None)
    else:
        raw = _decode_seed(s)
        if raw is None:
            raise ValueError("CDP_API_KEY_SECRET is not PEM, base64, or hex")
        if len(raw) == 64:
            raw = raw[:32]  # seed || pubkey form -> seed
        key = Ed25519PrivateKey.from_private_bytes(raw)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("CDP_API_KEY_SECRET is not an Ed25519 private key")
    return key


def _decode_seed(s: str) -> bytes | None:
    """Decode a raw Ed25519 seed, base64 (padded or not) or hex.

    Tries base64 first, but only accepts it when it yields a plausible seed
    length — a hex seed is also valid base64 alphabet and would otherwise
    mis-decode to the wrong length.
    """
    try:
        padded = s + "=" * (-len(s) % 4)
        raw = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) not in (32, 64):
        try:
            raw = bytes.fromhex(s)
        except ValueError:
            return None
    return raw if len(raw) in (32, 64) else None


def mint_cdp_jwt(
    key_id: str, key_secret: str, now: int | None = None, uris: list[str] | None = None
) -> str:
    """Mint a CDP EdDSA JWT for facilitator auth.

    Claim set verified live against the CDP facilitator 2026-10-20: CDP
    requires the ``uris`` claim scoping the token to the exact endpoints
    (``POST <host><path>/verify`` etc.) — without it the API returns 401.
    """
    key = _load_ed25519_private_key(key_secret)
    now = now if now is not None else int(time.time())
    header = {"alg": "EdDSA", "typ": "JWT", "kid": key_id, "nonce": secrets.token_hex(16)}
    claims = {"sub": key_id, "iss": "coinbase-cloud", "nbf": now - 30, "exp": now + 120}
    if uris:
        claims["uris"] = list(uris)

    def b64u(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    signing_input = (
        b64u(json.dumps(header, separators=(",", ":")).encode("ascii"))
        + "."
        + b64u(json.dumps(claims, separators=(",", ":")).encode("ascii"))
    )
    signature = key.sign(signing_input.encode("ascii"))
    return signing_input + "." + b64u(signature)


# --- Facilitator client -------------------------------------------------------
def _facilitator_auth_headers(base_url: str, include_supported: bool = False) -> dict[str, str]:
    """Auth headers for a facilitator base URL (CDP JWTs are scoped via the
    ``uris`` claim to the exact base being called)."""
    api_key = os.environ.get("X402_FACILITATOR_API_KEY", "").strip()
    if api_key:
        return {"X-API-Key": api_key}
    key_id = os.environ.get("CDP_API_KEY_ID", "").strip()
    key_secret = os.environ.get("CDP_API_KEY_SECRET", "").strip()
    if key_id and key_secret:
        stripped = base_url.split("://", 1)[-1].rstrip("/")
        uris = [f"POST {stripped}/verify", f"POST {stripped}/settle"]
        if include_supported:
            # CDP scopes tokens per endpoint: verify/settle tokens 401 on
            # GET /supported (Card 45 session 3, F3).
            uris.append(f"GET {stripped}/supported")
        return {"Authorization": "Bearer " + mint_cdp_jwt(key_id, key_secret, uris=uris)}
    return {}


async def resolve_solana_fee_payer() -> str | None:
    """Best-effort feePayer discovery from GET {facilitator}/supported (§3b).

    Cached on success. Any failure returns None (the Solana leg then drops
    with an ERROR log) — discovery must never crash a request.
    """
    global _solana_fee_payer_cache
    known = solana_fee_payer()
    if known:
        return known
    url = solana_facilitator_url().rstrip("/") + "/supported"
    try:
        async with httpx.AsyncClient(timeout=FACILITATOR_TIMEOUT_SECONDS) as client:
            headers = _facilitator_auth_headers(solana_facilitator_url(), include_supported=True)
            resp = await client.get(url, headers=headers)
        data = resp.json()
    except Exception:
        log.warning("x402 solana fee payer discovery failed: %s unreachable", url)
        return None
    kinds = data.get("kinds") if isinstance(data, dict) else None
    if isinstance(kinds, list):
        for kind in kinds:
            if not isinstance(kind, dict):
                continue
            if kind.get("scheme") != SCHEME:
                continue
            network = str(kind.get("network", ""))
            if not network.startswith(SOLANA_NETWORK):
                continue
            extra = kind.get("extra") or {}
            fee_payer = extra.get("feePayer")
            if isinstance(fee_payer, str) and fee_payer:
                _solana_fee_payer_cache = fee_payer
                return fee_payer
    log.warning("x402 facilitator /supported lists no Solana fee payer")
    return None


def _log_extension_responses(resp: httpx.Response, operation: str) -> None:
    """Surface the CDP facilitator's EXTENSION-RESPONSES header.

    CDP reports Bazaar discovery outcomes ONLY in this header (base64 JSON;
    the ``bazaar`` key carries status success / processing / rejected plus
    ``rejectedReason``) — never in the JSON body. Logging it turns every
    verify/settle into a cataloging diagnostic. Never raises: diagnostics
    must never break a payment.
    """
    try:
        raw = resp.headers.get("extension-responses")
        if not raw:
            return
        try:
            decoded = json.loads(base64.b64decode(raw))
        except Exception:  # noqa: BLE001 — diagnostics must never break payments
            log.warning("x402 %s: unparseable EXTENSION-RESPONSES header", operation)
            return
        bazaar = decoded.get("bazaar") if isinstance(decoded, dict) else None
        if isinstance(bazaar, dict):
            # WARNING on purpose, not INFO: production runs plain
            # ``uvicorn <pkg>.rest_app:app`` with no log config, so app
            # INFO never reaches the log stream (root stays at WARNING
            # with only the last-resort handler). Discovery verdicts are
            # the canary's evidence — they must be visible in Render logs.
            if bazaar.get("status") == "rejected":
                log.warning(
                    "x402 %s: bazaar discovery REJECTED: %s",
                    operation,
                    bazaar.get("rejectedReason"),
                )
            else:
                log.warning("x402 %s: bazaar discovery status=%s", operation, bazaar.get("status"))
    except Exception:  # noqa: BLE001 — belt and braces: never raise into payments
        log.warning("x402 %s: EXTENSION-RESPONSES logging failed", operation, exc_info=True)


def _resource_info(requirements: dict) -> dict:
    """The v2 ResourceInfo object for these requirements."""
    return {
        "url": _https_url(str(requirements.get("resource") or "")),
        "description": requirements.get("description") or "",
        "mimeType": requirements.get("mimeType", "application/json"),
    }


def _enrich_v2_payload(payment_payload: dict, requirements: dict) -> dict:
    """Return a v2 payload with resource/accepted/extensions.bazaar filled.

    The CDP Bazaar cataloger reads discovery metadata from the v2 payload's
    ``extensions.bazaar`` + ``resource`` at settlement; clients that omit
    them (or omit ``accepted``) still settle, but their settlements would
    not refresh the catalog. Fill ONLY what the client omitted — client
    values are never overwritten.
    """
    enriched = dict(payment_payload)
    if not isinstance(enriched.get("resource"), dict):
        enriched["resource"] = _resource_info(requirements)
    if not isinstance(enriched.get("accepted"), dict):
        enriched["accepted"] = v2_accepts_entry(requirements)
    extensions = enriched.get("extensions")
    extensions = dict(extensions) if isinstance(extensions, dict) else {}
    if "bazaar" not in extensions:
        extension = _bazaar_extension_for_requirements(requirements)
        if extension is not None:
            extensions["bazaar"] = extension
    if extensions:
        enriched["extensions"] = extensions
    return enriched


def _facilitator_body(payment_payload: dict, requirements: dict) -> dict:
    """Shape the facilitator /verify + /settle request body by envelope.

    v1 payloads forward unchanged (v1 requirements, v1 envelope). v2
    payloads forward as true v2: x402Version 2, v2-shaped requirements,
    and the payload enriched with resource/accepted/extensions.bazaar so
    the settlement carries the metadata the Bazaar cataloger reads.
    """
    if _payload_version(payment_payload) == X402_V2_VERSION:
        return {
            "x402Version": X402_V2_VERSION,
            "paymentPayload": _enrich_v2_payload(payment_payload, requirements),
            "paymentRequirements": v2_accepts_entry(requirements),
        }
    return {
        "x402Version": X402_VERSION,
        "paymentPayload": payment_payload,
        "paymentRequirements": requirements,
    }


class FacilitatorClient:
    """Thin async client for the x402 facilitator HTTP API (v1 + v2 'exact')."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = FACILITATOR_TIMEOUT,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url or x402_facilitator_url()).rstrip("/")
        self.timeout = timeout
        self._http_client = http_client
        self._owns_client = http_client is None

    def _auth_headers(self, base_url: str | None = None) -> dict[str, str]:
        return _facilitator_auth_headers(base_url or self.base_url)

    def _base_for(self, payment_requirements: dict | None) -> str:
        """Per-network facilitator routing (plan §4b.4): the Solana leg uses
        X402_FACILITATOR_URL_SOLANA when set, else the shared facilitator.
        Routing lives here (not in the factory) so the 0-arg
        ``get_facilitator_client()`` seam tests patch keeps working."""
        if (
            payment_requirements is not None
            and payment_requirements.get("network") == SOLANA_NETWORK
        ):
            return solana_facilitator_url().rstrip("/")
        return self.base_url

    async def _post(self, path: str, body: dict, payment_requirements: dict | None = None) -> dict:
        base = self._base_for(payment_requirements)
        client = self._http_client or httpx.AsyncClient(timeout=self.timeout)
        try:
            resp = await client.post(base + path, json=body, headers=self._auth_headers(base))
            _log_extension_responses(resp, path)
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {}
        finally:
            if self._owns_client:
                await client.aclose()

    async def verify(self, payment_payload: dict, payment_requirements: dict) -> dict:
        return await self._post(
            "/verify",
            _facilitator_body(payment_payload, payment_requirements),
            payment_requirements,
        )

    async def settle(self, payment_payload: dict, payment_requirements: dict) -> dict:
        return await self._post(
            "/settle",
            _facilitator_body(payment_payload, payment_requirements),
            payment_requirements,
        )


def get_facilitator_client() -> FacilitatorClient:
    """Factory indirection so tests can inject a fake facilitator."""
    return FacilitatorClient()


# --- Discovery manifest (/.well-known/x402[.json]) -----------------------------

#: Human-readable per-tool descriptions for the discovery manifest, in the
#: sibling services' "<tool>: <summary>" style. Summaries mirror the MCP
#: tool docstrings in mcp_server.py.
TOOL_DESCRIPTIONS: dict[str, str] = {
    "pdf_to_markdown": "pdf_to_markdown: convert a PDF to Markdown, one section per page",
    "ocr_image": "ocr_image: run OCR on an image and return the recognized text",
    "parse_spreadsheet": (
        "parse_spreadsheet: parse a CSV or XLSX spreadsheet into Markdown tables"
    ),
    "url_to_clean_text": (
        "url_to_clean_text: fetch a URL and return its main text content as clean text"
    ),
    "convert_document": (
        "convert_document: convert a document of any common format "
        "(PDF, DOCX, PPTX, spreadsheets, images, RTF, EPUB, TXT, HTML, "
        "JSON, XML) to Markdown"
    ),
}


def build_discovery_manifest() -> dict:
    """Public x402 discovery manifest.

    HONESTY CONTRACT (shared with the sibling services): x402 is
    implemented but DISABLED until the business entity / Stripe go-live,
    so this manifest NEVER claims payments are live. ``x402_status`` is
    ``"implemented_but_disabled"`` whenever ``x402_effective_enabled()``
    is False. Every price is derived from ``TOOL_PRICES_USDC`` via
    ``tool_price_usdc()`` — there is deliberately NO duplicated price
    table here. ``pay_to`` is the live ``X402_PAY_TO`` value or None
    (never an invented address).
    """
    live = x402_effective_enabled()
    # Absolute URLs beside every path: DNS-discovery / x402-conformance
    # P10 clients read resources[].url and find 0 routes in a path-only
    # manifest. Host is the canonical public host (X402_PUBLIC_HOST in
    # production), defaulting to this service's public host so the
    # manifest is never path-only.
    base_url = f"https://{x402_public_host() or 'convert.ioconnex.dev'}"
    tools: dict[str, dict] = {}
    for tool in TOOL_PRICES_USDC:
        rest_path = next((p for p, t in REST_TOOL_PRICES.items() if t == tool), None)
        tools[tool] = {
            "price_usdc": str(tool_price_usdc(tool)),
            "rest_path": rest_path,
            "rest_url": f"{base_url}{rest_path}" if rest_path else None,
            "description": TOOL_DESCRIPTIONS.get(tool, tool),
        }
    networks: list[dict] = []
    for name in requested_networks():
        if name in EVM_LEGS:
            networks.append(
                {
                    "network": name,
                    "asset": "USDC",
                    "asset_contract": EVM_LEGS[name]["asset"],
                    "asset_decimals": USDC_DECIMALS,
                    "pay_to": x402_pay_to_evm(name) or None,
                    "x402_versions": [1, 2] if EVM_LEGS[name]["v1_capable"] else [2],
                }
            )
        elif name == SOLANA_NETWORK:
            networks.append(
                {
                    "network": SOLANA_NETWORK,
                    "asset": "USDC",
                    "asset_contract": x402_asset_solana(),
                    "asset_decimals": USDC_DECIMALS,
                    "pay_to": x402_pay_to_solana() or None,
                    "x402_versions": [1, 2],
                }
            )
    resources: list[dict] = [
        {
            "type": "http",
            "path": rest_path,
            "url": f"{base_url}{rest_path}",
            "method": "POST",
            "tool": tool,
            "price_usdc": str(tool_price_usdc(tool)),
        }
        for rest_path, tool in REST_TOOL_PRICES.items()
    ]
    return {
        "x402_status": "accepting_payments" if live else "implemented_but_disabled",
        "status_note": (
            "x402 payments are enabled: per-call USDC micropayments on Base "
            "are verified against the configured facilitator."
            if live
            else "x402 payments go live after business entity setup; currently disabled."
        ),
        "service": "doc-convert-mcp",
        "icon": "https://ioconnex.dev/ioconnex-connector-icon.png",
        "version": X402_V2_VERSION,
        # Challenges are emitted as true x402 v2 (PAYMENT-REQUIRED header);
        # v1 payments via X-Payment remain accepted.
        "x402_versions": list(SUPPORTED_X402_VERSIONS),
        "payment_headers": ["PAYMENT-SIGNATURE", "X-Payment"],
        "mpp": {
            "enabled": mpp_effective_enabled(),
            "methods": [MPP_METHOD],
            "intents": [MPP_INTENT],
            "credential_types": list(MPP_CREDENTIAL_TYPES),
            "challenge_header": "WWW-Authenticate: Payment",
            "credential_header": "Authorization: Payment",
        },
        "payment": {
            "scheme": SCHEME,
            "network": NETWORK,
            "asset": "USDC",
            "asset_address": USDC_BASE_CONTRACT,
            "asset_decimals": USDC_DECIMALS,
            "pay_to": x402_pay_to() or None,
        },
        "tools": tools,
        "networks": networks,
        "resources": resources,
        "legal": {
            "terms": "/legal/terms",
            "privacy": "/legal/privacy",
            "refunds": "/legal/refunds",
        },
    }


# ---------------------------------------------------------------------------
# Bazaar discovery metadata (x402 v1 outputSchema + v2 extensions.bazaar).
# ---------------------------------------------------------------------------
# Two cataloging surfaces fed by the single set of tables below:
#
# * x402 v1 (the protocol these servers speak): the facilitator's bazaar
#   extractor reads discovery metadata from ``outputSchema`` INSIDE each
#   paymentRequirements object — ``input`` must carry ``type: "http"`` and
#   the HTTP ``method``; for body endpoints the example request body rides
#   in ``bodyFields`` (reference: x402 Python SDK, x402/extensions/bazaar —
#   "V1 Support" — and the v1 facilitator extractor contract).
# * x402 v2: the same metadata as a top-level ``extensions.bazaar`` block on
#   the 402 body, emitted in the facilitator-facing form the SDK's
#   ``declare_discovery_extension`` / ``declare_mcp_discovery_extension``
#   produce after resource-server enrichment (``info.input`` carries the
#   real method and validates against the sibling JSON Schema; reference:
#   the same SDK's resource_service.py / types.py, mirrored field-for-field
#   below).
#
# Purely additive: existing x402 clients ignore both keys, and no existing
# field changes value.

_BAZAAR_SCHEMA_URL = "https://json-schema.org/draft/2020-12/schema"

# Example inputs below are sent VERBATIM by directory canary checkers
# (PayAPI et al.), which pay first and then execute the example: a
# truncated or filename-only example settles payment, fails conversion,
# and gets the listing rejected. Every payload is therefore a complete,
# executable tiny document, and tests/test_payapi_canary_examples.py
# executes each one against its handler. Payloads:
#   PDF  584 bytes, 1 page, text "Hello PDF" (hand-built, xref computed)
#   PNG  554 bytes, 360x120 bilevel, text "Hello OCR" (DejaVu Sans Bold)
#   CSV   24 bytes, "col1,col2\nvalue1,value2\n"
#   DOCX 909 bytes, minimal OOXML package ([Content_Types].xml,
#        _rels/.rels, word/document.xml), text "Hello DOCX"
_EXAMPLE_URL = "https://ioconnex.dev/trust"
_EXAMPLE_CSV_B64 = "Y29sMSxjb2wyCnZhbHVlMSx2YWx1ZTIK"
_EXAMPLE_PDF_B64 = (
    "JVBERi0xLjQKMSAwIG9iago8PCAvVHlwZSAvQ2F0YWxvZyAvUGFnZXMgMiAwIFIgPj4KZW5kb2JqCjIgMCBv"
    "YmoKPDwgL1R5cGUgL1BhZ2VzIC9LaWRzIFszIDAgUl0gL0NvdW50IDEgPj4KZW5kb2JqCjMgMCBvYmoKPDwg"
    "L1R5cGUgL1BhZ2UgL1BhcmVudCAyIDAgUiAvTWVkaWFCb3ggWzAgMCA2MTIgNzkyXSAvQ29udGVudHMgNCAw"
    "IFIgL1Jlc291cmNlcyA8PCAvRm9udCA8PCAvRjEgNSAwIFIgPj4gPj4gPj4KZW5kb2JqCjQgMCBvYmoKPDwg"
    "L0xlbmd0aCA0MSA+PgpzdHJlYW0KQlQgL0YxIDI0IFRmIDEwMCA3MDAgVGQgKEhlbGxvIFBERikgVGogRVQK"
    "ZW5kc3RyZWFtCmVuZG9iago1IDAgb2JqCjw8IC9UeXBlIC9Gb250IC9TdWJ0eXBlIC9UeXBlMSAvQmFzZUZv"
    "bnQgL0hlbHZldGljYSA+PgplbmRvYmoKeHJlZgowIDYKMDAwMDAwMDAwMCA2NTUzNSBmIAowMDAwMDAwMDA5"
    "IDAwMDAwIG4gCjAwMDAwMDAwNTggMDAwMDAgbiAKMDAwMDAwMDExNSAwMDAwMCBuIAowMDAwMDAwMjQxIDAw"
    "MDAwIG4gCjAwMDAwMDAzMzIgMDAwMDAgbiAKdHJhaWxlcgo8PCAvU2l6ZSA2IC9Sb290IDEgMCBSID4+CnN0"
    "YXJ0eHJlZgo0MDIKJSVFT0Y="
)
_EXAMPLE_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAWgAAAB4AQAAAAD3P1VXAAAB8UlEQVR42u2XTY7iMBBGn0NEZ4E0XvZiJHIE"
    "btA5CkepuQFH6KOEG3CEjMQBTIuFGyV4FnZ+SECB0WxGclZxeFWu+qrKCcrxwpUQ6UhHOtKRjvR/QjcJSv7O"
    "9ykB+KXHtCpQxYTeuQIa+eK3UrO+nXCAI06AfI6+wBkqKAEzR1u4QgjwPEcbcLhnNakAuYbFdY4uF5YS1tVz"
    "eq+WULP9CW/GzdGiFZVFFkA29X1Kw83eq5sjoEAgndK7JpSlOIJXw5ikE/GWdhKeX/BmBcXjrrrCoS1L34fp"
    "A7oG25albBV+6NsOylIBCLmtghpqSO8VmIWpfVnaJrrZd6zJKgu7/5iMj03GdKVDRrLZ2lv4W9+pfLso9CS/"
    "dEyXua/I3W/V94mc+9ZUvusxvX3pPPkc0h9zn8rmJd92lhaqLLcAb2U9Q9/8spk++3B3oq+fnGJKyvY2m85l"
    "N9xi09B1Wl/pbYZ0OyiqtxZwYS5l7Nu0E1AaADGOPEOau5nnlqMP5PCZAZwvkLI7AokPZ+j74vJwVAhA0WQU"
    "cMrv+tYu6RLQ4ciWpM2lGtFZF5InNag+5bHvrnm11yeDpJNPzIhOBpsIsIQV5N60GPtWwhKAJYuw3sB7eCX6"
    "JnT9ZdpFufZr5Zxzsu4JFf8xRjrSkY50pCP9j+k/4i+2GLtIyJ8AAAAASUVORK5CYII="
)
_EXAMPLE_DOCX_B64 = (
    "UEsDBBQAAAAIAAAAIQB5bjPX6AAAAK0BAAATAAAAW0NvbnRlbnRfVHlwZXNdLnhtbH1QyU7DMBD9FWuuKHHg"
    "gBCK0wPLETiUDxjZk8SqN3nc0v49Tlt6QIXjzFv1+tXeO7GjzDYGBbdtB4KCjsaGScHn+rV5AMEFg0EXAyk4"
    "EMNq6NeHRCyqNrCCuZT0KCXrmTxyGxOFiowxeyz1zJNMqDc4kbzrunupYygUSlMWDxj6Zxpx64p42df3qUcm"
    "xyCeTsQlSwGm5KzGUnG5C+ZXSnNOaKvyyOHZJr6pBJBXExbk74Cz7r0Ok60h8YG5vKGvLPkVs5Em6q2vyvZ/"
    "mys94zhaTRf94pZy1MRcF/euvSAebfjpL49zD99QSwMEFAAAAAgAAAAhAJv9N+qtAAAAKQEAAAsAAABfcmVs"
    "cy8ucmVsc43POw7CMAwG4KtE3mlaBoRQ0y4IqSsqB7ASN61oHkrCo7cnAwNFDIy2f3+W6/ZpZnanECdnBVRF"
    "CYysdGqyWsClP232wGJCq3B2lgQsFKFt6jPNmPJKHCcfWTZsFDCm5A+cRzmSwVg4TzZPBhcMplwGzT3KK2ri"
    "27Lc8fBpwNpknRIQOlUB6xdP/9huGCZJRydvhmz6ceIrkWUMmpKAhwuKq3e7yCzwpuarF5sXUEsDBBQAAAAI"
    "AAAAIQCKa4FooAAAANMAAAARAAAAd29yZC9kb2N1bWVudC54bWxFjjEPwiAQhf8KYbdUB2OaUgeNcXPRxBXh"
    "bJvAHQG09t8LdXD5Xl4u9+W1+4+z7A0hjoSSr6uaM0BNZsRe8tv1tNpxFpNCoywhSD5D5PuunRpD+uUAE8sC"
    "jM0k+ZCSb4SIegCnYkUeMN+eFJxKuYZeTBSMD6Qhxux3VmzqeiucGpEX5YPMXNIXhILUncFaYsfL4d6K0gvD"
    "Qr/w9yP+e7ovUEsBAhQDFAAAAAgAAAAhAHluM9foAAAArQEAABMAAAAAAAAAAAAAAIABAAAAAFtDb250ZW50"
    "X1R5cGVzXS54bWxQSwECFAMUAAAACAAAACEAm/036q0AAAApAQAACwAAAAAAAAAAAAAAgAEZAQAAX3JlbHMv"
    "LnJlbHNQSwECFAMUAAAACAAAACEAimuBaKAAAADTAAAAEQAAAAAAAAAAAAAAgAHvAQAAd29yZC9kb2N1bWVu"
    "dC54bWxQSwUGAAAAAAMAAwC5AAAAvgIAAAAA"
)

#: Per-tool discovery metadata for the MCP surface. ``input_schema`` mirrors
#: the FastMCP-generated argument schema of each tool in mcp_server.py;
#: ``output_schema`` / ``output_example`` describe the tool's return value.
_BAZAAR_TOOLS: dict[str, dict] = {
    "pdf_to_markdown": {
        "description": "Convert a PDF to Markdown, one section per page.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pdf_base64": {"type": "string"},
                "max_pages": {"type": "integer", "default": 100},
            },
            "required": ["pdf_base64"],
        },
        "example_args": {"pdf_base64": _EXAMPLE_PDF_B64, "max_pages": 100},
        "output_schema": {"type": "string"},
        "output_example": "## Page 1\n\nHello PDF",
    },
    "ocr_image": {
        "description": "Run OCR on an image and return the recognized text.",
        "input_schema": {
            "type": "object",
            "properties": {
                "image_base64": {"type": "string"},
                "lang": {"type": "string", "default": "eng"},
            },
            "required": ["image_base64"],
        },
        "example_args": {"image_base64": _EXAMPLE_PNG_B64, "lang": "eng"},
        "output_schema": {"type": "string"},
        "output_example": "Hello OCR",
    },
    "parse_spreadsheet": {
        "description": "Parse a CSV or XLSX spreadsheet into Markdown tables.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_base64": {"type": "string"},
                "filename": {"type": "string"},
            },
            "required": ["file_base64", "filename"],
        },
        "example_args": {"file_base64": _EXAMPLE_CSV_B64, "filename": "data.csv"},
        "output_schema": {"type": "string"},
        "output_example": "## data.csv\n\n| col1 | col2 |\n| --- | --- |\n| value1 | value2 |",
    },
    "url_to_clean_text": {
        "description": "Fetch a public http(s) URL and return its main text content as plain text.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        "example_args": {"url": _EXAMPLE_URL},
        "output_schema": {"type": "string"},
        "output_example": "Example page text.",
    },
    "convert_document": {
        "description": (
            "Convert a document file of any common format (PDF, DOCX, PPTX, "
            "spreadsheets, images, RTF, EPUB, TXT, HTML, JSON, XML) to Markdown."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_base64": {"type": "string"},
                "filename": {"type": "string"},
            },
            "required": ["file_base64", "filename"],
        },
        "example_args": {"file_base64": _EXAMPLE_DOCX_B64, "filename": "report.docx"},
        "output_schema": {"type": "string"},
        "output_example": "Hello DOCX",
    },
}

#: Per-route discovery metadata for the REST surface. Declared as JSON
#: bodies carrying base64 payloads (the form canary checkers execute
#: verbatim); the conversion routes ALSO still accept multipart file
#: uploads (``file`` form field) for existing callers — see rest_app.py.
#: Output shapes mirror the route handlers' return values.
_BAZAAR_ROUTES: dict[str, dict] = {
    "/convert/pdf": {
        "tool": "pdf_to_markdown",
        "body_type": "json",
        "body_example": {"pdf_base64": _EXAMPLE_PDF_B64},
        "body_schema": {
            "type": "object",
            "properties": {
                "pdf_base64": {"type": "string"},
                "max_pages": {"type": "integer", "default": 100},
            },
            "required": ["pdf_base64"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"markdown": {"type": "string"}},
            "required": ["markdown"],
        },
        "output_example": {"markdown": "## Page 1\n\nHello PDF"},
    },
    "/convert/ocr": {
        "tool": "ocr_image",
        "body_type": "json",
        "body_example": {"image_base64": _EXAMPLE_PNG_B64, "lang": "eng"},
        "body_schema": {
            "type": "object",
            "properties": {
                "image_base64": {"type": "string"},
                "lang": {"type": "string", "default": "eng"},
            },
            "required": ["image_base64"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "output_example": {"text": "Hello OCR"},
    },
    "/convert/spreadsheet": {
        "tool": "parse_spreadsheet",
        "body_type": "json",
        "body_example": {"file_base64": _EXAMPLE_CSV_B64, "filename": "data.csv"},
        "body_schema": {
            "type": "object",
            "properties": {
                "file_base64": {"type": "string"},
                "filename": {"type": "string"},
            },
            "required": ["file_base64", "filename"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"markdown": {"type": "string"}},
            "required": ["markdown"],
        },
        "output_example": {
            "markdown": "## data.csv\n\n| col1 | col2 |\n| --- | --- |\n| value1 | value2 |"
        },
    },
    "/convert/file": {
        "tool": "convert_document",
        "body_type": "json",
        "body_example": {"file_base64": _EXAMPLE_DOCX_B64, "filename": "report.docx"},
        "body_schema": {
            "type": "object",
            "properties": {
                "file_base64": {"type": "string"},
                "filename": {"type": "string"},
            },
            "required": ["file_base64", "filename"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"markdown": {"type": "string"}},
            "required": ["markdown"],
        },
        "output_example": {"markdown": "Hello DOCX"},
    },
    "/convert/url": {
        "tool": "url_to_clean_text",
        "body_type": "json",
        "body_example": {"url": _EXAMPLE_URL},
        "body_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "output_example": {"text": "Example page text."},
    },
}


def _bazaar_target(resource: str, description: str) -> tuple[str, dict, str] | None:
    """Resolve a requirements resource to its bazaar metadata table entry.

    Returns ``(kind, meta, tool_name)`` — kind ``"rest"`` (meta from
    ``_BAZAAR_ROUTES``) or ``"mcp"`` (meta from ``_BAZAAR_TOOLS``) — or
    None when the resource is not a catalogable endpoint. The tool for a
    resource comes from the REST route map or from the requirements
    description (``_resolve_price`` embeds it as ``tool '<name>'`` for
    both REST and MCP calls).
    """
    path = urllib.parse.urlsplit(resource).path or resource
    # Paid aliases carry the same tool as their main route; strip the
    # /paid/ prefix so /paid/* 402s get the same bazaar metadata.
    if path.startswith("/paid/"):
        path = "/" + path[len("/paid/") :]
    route = _BAZAAR_ROUTES.get(path)
    if route is not None:
        return "rest", route, route["tool"]
    match = re.search(r"tool '([a-z0-9_]+)'", description)
    if match and match.group(1) in _BAZAAR_TOOLS:
        return "mcp", _BAZAAR_TOOLS[match.group(1)], match.group(1)
    return None


def _bazaar_output_schema(resource: str, description: str) -> dict | None:
    """x402 v1 ``outputSchema`` for one resource (None = not catalogable).

    For MCP tools/call resources the endpoint is HTTP, so the input is the
    http form whose ``bodyFields`` carry the JSON-RPC envelope example —
    exactly what the v1 bazaar extractor turns into a catalog entry.
    """
    target = _bazaar_target(resource, description)
    if target is None:
        return None
    kind, meta, name = target
    if kind == "rest":
        body: dict = copy.deepcopy(meta["body_example"])
    else:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": copy.deepcopy(meta["example_args"])},
        }
    return {
        "input": {
            "type": "http",
            "method": "POST",
            "discoverable": True,
            "bodyType": meta.get("body_type", "json"),
            "bodyFields": body,
        },
        "output": copy.deepcopy(meta["output_schema"]),
    }


def _bazaar_extension(resource: str, description: str) -> dict | None:
    """x402 v2 ``extensions.bazaar`` block for one resource (None = skip).

    Mirrors the x402 SDK's declare functions' output in its served
    (post-enrichment) state: ``info.input`` carries the real HTTP method /
    tool name and validates against the sibling ``schema``.
    """
    target = _bazaar_target(resource, description)
    if target is None:
        return None
    kind, meta, name = target
    if kind == "rest":
        info_input: dict = {
            "type": "http",
            "method": "POST",
            "bodyType": meta["body_type"],
            "body": copy.deepcopy(meta["body_example"]),
        }
        input_schema_block: dict = {
            "type": "object",
            "properties": {
                "type": {"type": "string", "const": "http"},
                "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                "body": copy.deepcopy(meta["body_schema"]),
            },
            "required": ["type", "method", "bodyType", "body"],
            "additionalProperties": False,
        }
        output_example_schema: dict = {"type": "object"}
    else:
        # Per-tool MCP resources are declared in the HTTP input form —
        # the same shape as the REST routes that DO catalog. The earlier
        # type:"mcp" declaration left CDP's validator no HTTP method to
        # check ("bazaar.info.input.method: Skipped: input type is not
        # http", verified against the live challenges 2026-11-21) and no
        # /paid/mcp resource has ever cataloged despite settled payments.
        # The declared body is the JSON-RPC tools/call envelope the route
        # actually accepts — identical to the v1 outputSchema bodyFields.
        info_input = {
            "type": "http",
            "method": "POST",
            "bodyType": meta.get("body_type", "json"),
            "body": {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": name,
                    "arguments": copy.deepcopy(meta["example_args"]),
                },
            },
        }
        input_schema_block = {
            "type": "object",
            "properties": {
                "type": {"type": "string", "const": "http"},
                "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                "body": {
                    "type": "object",
                    "properties": {
                        "jsonrpc": {"type": "string", "const": "2.0"},
                        "id": {"type": "integer"},
                        "method": {"type": "string", "const": "tools/call"},
                        "params": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "const": name},
                                "arguments": copy.deepcopy(meta["input_schema"]),
                            },
                            "required": ["name", "arguments"],
                        },
                    },
                    "required": ["jsonrpc", "method", "params"],
                },
            },
            "required": ["type", "method", "bodyType", "body"],
            "additionalProperties": False,
        }
        output_example_schema = {}
    return {
        "info": {
            "input": info_input,
            "output": {"type": "json", "example": copy.deepcopy(meta["output_example"])},
        },
        "schema": {
            "$schema": _BAZAAR_SCHEMA_URL,
            "type": "object",
            "properties": {
                "input": input_schema_block,
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": output_example_schema,
                    },
                    "required": ["type"],
                },
            },
            "required": ["input"],
        },
    }


def _bazaar_extension_for_requirements(requirements: dict) -> dict | None:
    """``extensions.bazaar`` for a challenge built from these requirements.

    Derived from the requirements' own resource + description, so every
    challenge variant (payment_required / payment_invalid /
    free_tier_exhausted) is covered without threading new parameters
    through the response helpers.
    """
    return _bazaar_extension(
        requirements.get("resource", ""),
        requirements.get("description", ""),
    )


# --- Payment payload handling -------------------------------------------------
def _requirements_for_config(config: dict, price: Decimal, resource: str, description: str) -> dict:
    requirements = {
        "x402Version": X402_VERSION,
        "scheme": SCHEME,
        "network": config["network_id"],
        "maxAmountRequired": str(usdc_to_atomic_units(price)),
        "resource": resource,
        "description": description,
        "payTo": config["pay_to"],
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "asset": config["asset"],
        # CDP facilitator schema-validates v1 requirements: mimeType is
        # REQUIRED (400 without it, verified live 2026-10-20); extra carries
        # the USDC EIP-712 domain on Base / the fee payer on Solana.
        "mimeType": "application/json",
        "extra": dict(config["extra"]),
    }
    # Bazaar discovery metadata (additive; see the bazaar block above).
    output_schema = _bazaar_output_schema(resource, description)
    if output_schema is not None:
        requirements["outputSchema"] = output_schema
    return requirements


def _base_config() -> dict:
    """The Base leg's config, built from env whether or not it is servable."""
    return {
        "network_id": NETWORK,
        "asset": USDC_BASE_ADDRESS,
        "pay_to": x402_pay_to(),
        "decimals": USDC_DECIMALS,
        "extra": {"name": "USD Coin", "version": "2"},
        "chain_id": BASE_CHAIN_ID,
        "v1_capable": True,
    }


def _chain_id_for(network: str) -> int | None:
    """EVM chain id for an internal network name (None for Solana)."""
    leg = EVM_LEGS.get(network)
    return leg["chain_id"] if leg else None


def _v1_capable(network: str) -> bool:
    """Whether the facilitator settles v1 envelopes on this leg.

    Base and Solana settle v1+v2 via CDP; Arbitrum/Polygon (and their
    testnets) are v2-only — CDP lists no v1 kinds for those chains.
    Unknown networks fail closed as not v1-capable.
    """
    if network == SOLANA_NETWORK:
        return True
    leg = EVM_LEGS.get(network)
    return bool(leg and leg["v1_capable"])


def build_payment_requirements(price: Decimal, resource: str, description: str) -> dict:
    """Server-side payment requirements for the x402 v1 exact scheme (Base leg)."""
    return _requirements_for_config(_base_config(), price, resource, description)


def build_requirements_list(price: Decimal, resource: str, description: str) -> list[dict]:
    """One requirements entry per servable network leg (plan §4b.2)."""
    return [
        _requirements_for_config(config, price, resource, description)
        for config in network_configs().values()
    ]


# ---------------------------------------------------------------------------
# Canonical 402 challenge body.
# ---------------------------------------------------------------------------
# This exact shape is shared by all IOConnex MCP servers (search-mcp,
# doc-convert-mcp, price-tracker-mcp): the same ``error`` codes, the same
# v2 ``accepts`` entry, and ``reason`` on every payment rejection.
# ``accepts`` is derived from the x402 v1 ``paymentRequirements`` so the
# two can never drift apart. The v1 object is KEPT alongside for
# CDP-proven clients; only OUR extension fields are normalized here.

CHALLENGE_MESSAGE = (
    "This endpoint requires an x402 USDC micropayment on Base. "
    "Send a PAYMENT-SIGNATURE header (x402 v2) or an X-Payment header "
    "(x402 v1) with a base64-encoded signed EIP-3009 authorization "
    "('exact' scheme)."
)

CHALLENGE_MESSAGE_SOLANA = (
    "This endpoint requires an x402 USDC micropayment on Solana. "
    "Send an X-Payment header with a base64-encoded x402 v1 'exact' "
    "scheme payment: a partially-signed transaction with ComputeBudget "
    "SetComputeUnitLimit + SetComputeUnitPrice instructions followed by "
    "a TransferChecked instruction (3-6 instructions total)."
)

CHALLENGE_MESSAGE_MULTI = (
    "This endpoint requires an x402 USDC micropayment (Base or Solana). "
    "Send a PAYMENT-SIGNATURE header (x402 v2) or an X-Payment header "
    "(x402 v1) with a base64-encoded 'exact' scheme payment for one of "
    "the accepted networks."
)


def _network_display(network: str) -> str:
    """Human network name for challenge copy."""
    if network == SOLANA_NETWORK:
        return "Solana"
    leg = EVM_LEGS.get(network)
    return leg["display"] if leg else network


def _challenge_message(entries: list[dict]) -> str:
    """Default challenge copy for these requirements entries.

    Single-leg Base/Solana challenges keep their historical copy
    byte-identical; multi-leg copy names the accepted networks
    dynamically (Card 57 delta 8). With Base+Solana configured the
    dynamic text reproduces CHALLENGE_MESSAGE_MULTI exactly.
    """
    if len(entries) == 1:
        network = entries[0].get("network")
        if network == SOLANA_NETWORK:
            return CHALLENGE_MESSAGE_SOLANA
        if network == NETWORK:
            return CHALLENGE_MESSAGE
        return (
            f"This endpoint requires an x402 USDC micropayment on "
            f"{_network_display(str(network))}. Send a PAYMENT-SIGNATURE "
            "header (x402 v2) with a base64-encoded signed EIP-3009 "
            "authorization ('exact' scheme)."
        )
    names = [_network_display(str(entry.get("network"))) for entry in entries]
    joined = " or ".join(names) if len(names) == 2 else ", ".join(names[:-1]) + f" or {names[-1]}"
    return (
        f"This endpoint requires an x402 USDC micropayment ({joined}). "
        "Send a PAYMENT-SIGNATURE header (x402 v2) or an X-Payment header "
        "(x402 v1) with a base64-encoded 'exact' scheme payment for one of "
        "the accepted networks."
    )


FACILITATOR_DOWN_MESSAGE = "Payment verification is temporarily unavailable; try again."


def _https_url(url: str) -> str:
    """Canonical public URL for the v2 resource object (proxy sees http)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "http":
        parts = parts._replace(scheme="https")
    return urllib.parse.urlunsplit(parts)


def _network_caip2(network: str) -> str:
    """CAIP-2 identifier for a v1 network name (v2 accepts entries)."""
    if network == SOLANA_NETWORK:
        return SOLANA_CAIP2
    leg = EVM_LEGS.get(network)
    if leg is not None:
        return leg["caip2"]
    return network


def v2_accepts_entry(requirements: dict) -> dict:
    """The x402 v2 accepts entry for a v1 requirements object."""
    return {
        "scheme": requirements["scheme"],
        "network": _network_caip2(requirements["network"]),
        "amount": str(requirements["maxAmountRequired"]),
        "asset": requirements["asset"],
        "payTo": requirements["payTo"],
        "maxTimeoutSeconds": requirements.get("maxTimeoutSeconds", MAX_TIMEOUT_SECONDS),
        "extra": requirements.get("extra", {"name": "USD Coin", "version": "2"}),
    }


def challenge_headers(content: dict) -> dict:
    """x402 v2 delivery headers for a challenge body (both conventions).

    The header carries the canonical v2 object only. The v1
    ``paymentRequirements`` block stays in the JSON body (where v1
    clients read it; v1 has no PAYMENT-REQUIRED header) but is left
    out of the header: it duplicates every leg's terms plus the
    bazaar ``outputSchema`` example per v1 leg, which pushed the
    header to 9,748 bytes on POST /paid/convert/file (10,292 on
    /paid/mcp/convert_document) — over the 8,192-byte header budget
    common clients/proxies enforce. Every network/asset/scheme a
    payer needs remains in ``accepts``; ``extensions.bazaar`` stays
    so header-only discovery still catalogs the resource.
    """
    header_content = {k: v for k, v in content.items() if k != "paymentRequirements"}
    encoded = base64.b64encode(json.dumps(header_content, separators=(",", ":")).encode()).decode()
    return {"PAYMENT-REQUIRED": encoded, "WWW-Authenticate": "x402"}


def _base_requirements(requirements: dict | list[dict]) -> dict | None:
    """The Base-leg requirements from a dict-or-list, for the MPP challenge."""
    entries = requirements if isinstance(requirements, list) else [requirements]
    for entry in entries:
        if entry.get("network") == NETWORK:
            return entry
    return None


def _challenge_response(content: dict, requirements: dict | list[dict]) -> JSONResponse:
    """A 402 JSONResponse with v2 headers (+ MPP challenge when enabled)."""
    response = JSONResponse(
        status_code=402,
        content=content,
        headers=challenge_headers(content),
    )
    if mpp_effective_enabled():
        base = _base_requirements(requirements)
        if base is not None:
            # Second WWW-Authenticate value: the MPP Payment challenge,
            # alongside (never replacing) the x402 challenge.
            response.headers.append("www-authenticate", mpp_challenge_header(base))
    return response


def challenge_content(
    error: str,
    requirements: dict | list[dict],
    reason: str | None = None,
    message: str | None = None,
) -> dict:
    """Build the canonical 402 body for an x402 payment rejection.

    ``error`` is one of ``payment_required`` / ``payment_invalid`` /
    ``duplicate_payment`` (or a repo-specific 402 code like
    ``free_tier_exhausted``). ``reason`` carries the human/machine-readable
    detail when known; ``message`` overrides the default challenge text when
    the caller has something more specific to say.

    ``requirements`` is a single requirements dict (the original shape,
    unchanged) or a list of per-network dicts. A one-entry list collapses
    to the single shape; with more than one network, ``accepts`` becomes
    an ARRAY of per-network v2 entries and ``paymentRequirements`` the
    matching array of v1 dicts (plan §4b.3, adapted to the v2 challenge).
    """
    if isinstance(requirements, list):
        if len(requirements) == 1:
            requirements = requirements[0]
        else:
            # The v1 block lists only legs the facilitator settles in v1
            # (Base/Solana); v2-only legs (Arbitrum/Polygon) must never be
            # offered to v1 clients, who would build payments CDP cannot
            # settle. With only v1-capable legs configured this is exactly
            # the pre-Card-57 body.
            v1_entries = [entry for entry in requirements if _v1_capable(str(entry.get("network")))]
            content_multi: dict = {
                "x402Version": 2,
                "error": error,
                "message": message or _challenge_message(requirements),
                "resource": {
                    "url": _https_url(requirements[0].get("resource", "")),
                    "description": requirements[0].get("description", ""),
                    "mimeType": requirements[0].get("mimeType", "application/json"),
                },
                "accepts": [v2_accepts_entry(entry) for entry in requirements],
                # v1 clients (incl. CDP's current buyer path) read this.
                "paymentRequirements": v1_entries,
            }
            # Bazaar discovery metadata (additive; one block describes the
            # resource — identical across network legs).
            extension_multi = _bazaar_extension_for_requirements(requirements[0])
            if extension_multi is not None:
                content_multi["extensions"] = {"bazaar": extension_multi}
            if reason:
                content_multi["reason"] = reason
            return content_multi
    # Single-leg v1 block: the requirements dict itself when the leg is
    # v1-capable (the pre-Card-57 shape), else empty — a v2-only leg
    # (Arbitrum/Polygon) is never offered to v1 clients.
    v1_single = requirements if _v1_capable(str(requirements.get("network"))) else []
    content: dict = {
        "x402Version": 2,
        "error": error,
        "message": message or _challenge_message([requirements]),
        "resource": {
            "url": _https_url(requirements.get("resource", "")),
            "description": requirements.get("description", ""),
            "mimeType": requirements.get("mimeType", "application/json"),
        },
        "accepts": [v2_accepts_entry(requirements)],
        # v1 clients (incl. CDP's current buyer path) read this.
        "paymentRequirements": v1_single,
    }
    # Bazaar discovery metadata (additive; see the bazaar block above).
    extension = _bazaar_extension_for_requirements(requirements)
    if extension is not None:
        content["extensions"] = {"bazaar": extension}
    if reason:
        content["reason"] = reason
    return content


def _is_mcp_path(path: str) -> bool:
    return (
        path == "/mcp"
        or path.startswith("/mcp/")
        or path == "/paid/mcp"
        or path.startswith("/paid/mcp/")
    )


def _error_response(path: str, status_code: int, content: dict) -> JSONResponse:
    """REST error shape on REST paths; JSON-RPC envelope on /mcp.

    The 402 payment challenges deliberately keep the x402 wire shape on
    every path (the x402 protocol and the CDP Bazaar catalog depend on
    it); only the non-payment 429/503 errors are enveloped for MCP.
    """
    if _is_mcp_path(path):
        code = -32000 if status_code == 429 else -32603
        data = {k: v for k, v in content.items() if k != "message"}
        error: dict = {"code": code, "message": content.get("message", "Error")}
        if data:
            error["data"] = data
        return JSONResponse(
            status_code=status_code,
            content={"jsonrpc": "2.0", "id": None, "error": error},
        )
    return JSONResponse(status_code=status_code, content=content)


def payment_required_response(
    *,
    price: Decimal | None = None,
    resource: str | None = None,
    description: str | None = None,
    error: str = "payment_required",
    reason: str | None = None,
    requirements: dict | list[dict] | None = None,
) -> JSONResponse:
    """402 challenge response.

    Callers pass either the price/resource/description triple (the
    original form — a single Base requirements dict is rebuilt) or a
    ready-built ``requirements`` dict/list (the multi-network form, used
    by the middleware once the servable legs are known).
    """
    if requirements is None:
        assert price is not None and resource is not None and description is not None
        requirements = build_payment_requirements(price, resource, description)
    content = challenge_content(error, requirements, reason)
    return _challenge_response(content, requirements)


def subscriber_monthly_cap_exceeded_response(usage: dict, path: str = "") -> JSONResponse:
    """HTTP 429 for a subscriber over the monthly credit fair-use cap.

    The body is user-actionable: the credit cap, current credit usage, the
    period, the reset date (first of next month, UTC), and the per-call x402
    fallback — never silently served.
    """
    limit = usage["credit_limit"]
    return _error_response(
        path,
        429,
        {
            "error": "subscriber_monthly_cap_exceeded",
            "message": (
                f"Monthly fair-use cap reached: {usage['credits_used']}/{limit} "
                f"credits in {usage['month']} (UTC). Your Pro subscription "
                f"renews its allowance on {usage['resets_at']}. Until then, "
                "per-call x402 payment still works: resend this request WITHOUT "
                "the X-Subscriber-Key header and include a valid "
                "PAYMENT-SIGNATURE (v2) or X-Payment (v1) authorization."
            ),
            "credits_used": usage["credits_used"],
            "credit_limit": limit,
            "period": usage["month"],
            "resets_at": usage["resets_at"],
        },
    )


def free_tier_exhausted_response(usage: dict, requirements: dict | list[dict]) -> JSONResponse:
    """HTTP 402 when the monthly free credit bucket is exhausted.

    Deliberately 402, NOT 429: 429 stays exclusive to the subscriber
    fair-use cap (``subscriber_monthly_cap_exceeded``). The body carries
    the same canonical x402 payment challenge so the caller can pay per
    call immediately, plus the free-tier usage fields.
    """
    content = challenge_content(
        "free_tier_exhausted",
        requirements,
        message=(
            f"Free tier exhausted: {usage['credits_used']} of {usage['free_limit']} "
            f"free credits used this month (resets {usage['resets_at']}). "
            "Pay per call with x402 or subscribe for $9/mo ($10 of calls included)."
        ),
    )
    content.update(
        {
            "credits_used": usage["credits_used"],
            "free_limit": usage["free_limit"],
            "resets_at": usage["resets_at"],
        }
    )
    return _challenge_response(content, requirements)


# ---------------------------------------------------------------------------
# Envelope normalization (x402 v1 + v2).
#
# v1 payloads carry ``scheme``/``network`` at the top level; v2 payloads
# (foundation SDK PaymentPayload) carry them inside ``accepted`` (the
# PaymentRequirements the client selected). These helpers read either
# placement so the sanity checks, network selection, and replay keys treat
# both envelopes uniformly. Internal network names stay "base"/"solana";
# CAIP-2 ids from v2 payloads map back to them.
# ---------------------------------------------------------------------------


def _payload_accepted(payload: dict) -> dict | None:
    accepted = payload.get("accepted")
    return accepted if isinstance(accepted, dict) else None


def _payload_scheme(payload: dict) -> str | None:
    scheme = payload.get("scheme")
    if isinstance(scheme, str) and scheme:
        return scheme
    accepted = _payload_accepted(payload)
    if accepted is not None:
        scheme = accepted.get("scheme")
        if isinstance(scheme, str) and scheme:
            return scheme
    return None


def _payload_network_raw(payload: dict) -> str | None:
    network = payload.get("network")
    if isinstance(network, str) and network:
        return network
    accepted = _payload_accepted(payload)
    if accepted is not None:
        network = accepted.get("network")
        if isinstance(network, str) and network:
            return network
    return None


def _internal_network(raw_network: str | None) -> str | None:
    """Map a payload network id (plain or CAIP-2) to the internal name."""
    if raw_network == SOLANA_NETWORK or raw_network == SOLANA_CAIP2:
        return SOLANA_NETWORK
    for name, leg in EVM_LEGS.items():
        if raw_network == name or raw_network == leg["caip2"]:
            return name
    return None


def _payload_version(payload: dict) -> int | None:
    version = payload.get("x402Version")
    return version if isinstance(version, int) else None


def _v2_accepted_terms_problem(payload: dict, requirements: dict) -> str | None:
    """Validate a v2 payload's ``accepted`` terms against our requirements.

    A v2 client asserts the terms it accepted; they must match the terms
    we issued (scheme, network leg, amount, payTo, asset) or the payment
    is for different terms than this resource's price. Returns a problem
    string or None.
    """
    accepted = _payload_accepted(payload)
    if accepted is None:
        return "missing accepted terms"
    if accepted.get("scheme") != SCHEME:
        return "bad scheme"
    if _internal_network(accepted.get("network")) != requirements.get("network"):
        return "bad network"
    try:
        amount = int(str(accepted.get("amount", "")))
    except (TypeError, ValueError):
        return "bad accepted amount"
    if amount != int(requirements["maxAmountRequired"]):
        return "accepted amount mismatch"
    if str(accepted.get("payTo", "")).lower() != requirements["payTo"].lower():
        return "accepted payTo mismatch"
    if str(accepted.get("asset", "")).lower() != requirements["asset"].lower():
        return "accepted asset mismatch"
    return None


def decode_x_payment(raw: str) -> dict | None:
    """Base64-decode the X-Payment header into a payment payload dict (v1 or v2)."""
    try:
        text = raw.strip()
        padded = text + "=" * (-len(text) % 4)
        obj = json.loads(base64.b64decode(padded, validate=True))
    except (binascii.Error, ValueError, json.JSONDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def decode_payment_signature(raw: str) -> dict | None:
    """Base64-decode the x402 v2 PAYMENT-SIGNATURE header into a payload dict.

    Same contract as decode_x_payment: None on any malformation. The
    foundation SDK encodes with standard base64 (validate=True); the
    URL-safe alphabet is tolerated as a fallback.
    """
    text = raw.strip()
    padded = text + "=" * (-len(text) % 4)
    try:
        obj = json.loads(base64.b64decode(padded, validate=True))
    except (binascii.Error, ValueError, json.JSONDecodeError):
        try:
            obj = json.loads(base64.urlsafe_b64decode(padded))
        except (binascii.Error, ValueError, json.JSONDecodeError):
            return None
    return obj if isinstance(obj, dict) else None


def check_payment_sanity(payload: dict, requirements: dict) -> str | None:
    """Local checks before calling the facilitator. None = OK, else a reason.

    Accepts x402 v1 and v2 envelopes: scheme/network are read from the
    top level (v1) or from ``accepted`` (v2), and v2 payloads must assert
    accepted terms matching ours.
    """
    version = _payload_version(payload)
    if version not in SUPPORTED_X402_VERSIONS:
        return "bad x402Version"
    if not _v1_capable(requirements["network"]) and version != X402_V2_VERSION:
        # v2-only leg (Arbitrum/Polygon): CDP settles no v1 kinds there,
        # so reject locally — never forward a v1 payload to the
        # facilitator for a leg it cannot settle (Card 57 condition 3).
        return "network requires x402 v2"
    if version == X402_V2_VERSION:
        problem = _v2_accepted_terms_problem(payload, requirements)
        if problem:
            return problem
    if _payload_scheme(payload) != SCHEME:
        return "bad scheme"
    if _internal_network(_payload_network_raw(payload)) != requirements["network"]:
        return "bad network"
    inner = payload.get("payload")
    if not isinstance(inner, dict):
        return "missing payload"
    auth = inner.get("authorization")
    if not isinstance(auth, dict):
        return "missing authorization"
    # Recipient is the selected leg's payTo (per-chain override aware),
    # matching the v2 accepted-terms check above.
    if str(auth.get("to", "")).lower() != requirements["payTo"].lower():
        return "bad recipient"
    try:
        value = int(str(auth.get("value", "0")))
    except (ValueError, TypeError):
        return "bad value"
    if value < int(requirements["maxAmountRequired"]):
        return "insufficient value"
    now = int(time.time())
    try:
        valid_after = int(str(auth.get("validAfter", "0")))
        valid_before = int(str(auth.get("validBefore", "0")))
    except (ValueError, TypeError):
        return "bad validity window"
    if not valid_after <= now < valid_before:
        return "authorization not currently valid"
    # M-1 (revised 2026-12-03, PayAPI retest): bound the authorization's
    # REMAINING lifetime so the replay-claim TTL always covers it. A
    # total-window bound (validBefore - validAfter) rejects every stock
    # client — v2 sets validAfter=0, v1 backdates ~600s — while the replay
    # risk lives only in the remaining window: without a bound a payer
    # could submit an authorization valid for days while the claim evicts
    # after REPLAY_CLAIM_TTL_SECONDS, enabling pay-once/replay-for-free
    # (the facilitator only rejects the spent nonce at /settle, which
    # happens AFTER the response is served).
    remaining = valid_before - now
    if remaining > MAX_TIMEOUT_SECONDS + CLOCK_SKEW_ALLOWANCE_SECONDS:
        return "authorization validity window exceeds maximum"
    if not str(inner.get("signature", "")).startswith("0x"):
        return "missing signature"
    return None


def check_solana_payment_sanity(payload: dict, requirements: dict) -> str | None:
    """Local sanity checks for a Solana x402 payload (plan §3b).

    Deliberately light: the payload carries a partially-signed transaction,
    not EIP-3009 fields, and deserializing it locally would need a Solana
    codec (new dependency — deferred hardening follow-up). Recipient and
    amount validation is the facilitator's job here, same trust anchor as
    on Base; what we check locally is shape only.
    """
    version = _payload_version(payload)
    if version not in SUPPORTED_X402_VERSIONS:
        return "bad x402Version"
    if version == X402_V2_VERSION:
        problem = _v2_accepted_terms_problem(payload, requirements)
        if problem:
            return problem
    if _payload_scheme(payload) != SCHEME:
        return "bad scheme"
    if _internal_network(_payload_network_raw(payload)) != requirements.get("network"):
        return "bad network"
    inner = payload.get("payload")
    if not isinstance(inner, dict):
        return "missing payload"
    transaction = inner.get("transaction")
    if not isinstance(transaction, str) or not transaction.strip():
        return "missing transaction"
    try:
        # Standard base64 per spec; tolerate the URL-safe alphabet too.
        raw = base64.b64decode(transaction.strip(), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return "invalid transaction encoding"
    if not raw:
        return "invalid transaction encoding"
    return None


def check_payment_sanity_for_network(payload: dict, requirements: dict) -> str | None:
    """Dispatch the local sanity checks on the requirements' network."""
    if requirements.get("network") == SOLANA_NETWORK:
        return check_solana_payment_sanity(payload, requirements)
    return check_payment_sanity(payload, requirements)


def replay_keys_for(payload: dict, requirements: dict) -> list[str]:
    """Anti-replay claim keys for a payment, across ALL envelopes.

    EVM payments claim BOTH the signature AND the (signer, EIP-3009 nonce)
    pair. The pair key is what makes replay cross-envelope-proof: the same
    authorization presented via X-Payment (v1), PAYMENT-SIGNATURE (v2), or
    an MPP credential carries the same signature and the same nonce, so
    either key collides on the second presentation. The MPP evm spec names
    (signer, nonce) as its replay token for the authorization credential
    type; claiming it for every EVM envelope keeps one rule for all three.
    Solana claims the base64 transaction string itself (spec §3b), with a
    "solana:" prefix keeping the shared claim table collision-free.
    """
    inner = payload["payload"]
    if requirements.get("network") == SOLANA_NETWORK:
        return ["solana:" + inner["transaction"]]
    keys = [inner["signature"]]
    auth = inner.get("authorization") or {}
    signer = auth.get("from")
    nonce = auth.get("nonce")
    if isinstance(signer, str) and signer and isinstance(nonce, str) and nonce:
        # Chain-scoped: EIP-3009 nonces are per-contract, so the same
        # (signer, nonce) pair is legitimately reusable across EVM legs
        # and must not false-collide. Same-chain cross-envelope
        # collision (v1/v2/MPP on Base) is preserved.
        keys.append(
            f"evm3009:{_chain_id_for(requirements['network'])}:{signer.lower()}:{nonce.lower()}"
        )
    return keys


def replay_key_for(payload: dict, requirements: dict) -> str:
    """The primary anti-replay claim key (first of replay_keys_for)."""
    return replay_keys_for(payload, requirements)[0]


def claim_replay_keys(keys: list[str]) -> bool:
    """Claim every replay key; True when any was already claimed (replay).

    Claims are sequential and each is atomic; a duplicate verdict on any
    key rejects the payment even if an earlier key in the list was newly
    claimed by this call (the authorization is spent either way — the
    facilitator would reject its nonce at settle).
    """
    duplicate = False
    for key in keys:
        if signature_seen(key):
            duplicate = True
    return duplicate


# --- Anti-replay --------------------------------------------------------------
# M-1: claims persist in the billing SQLite DB — they survive restarts and
# are shared across workers, closing the in-memory cache's gaps. The claim
# is atomic (INSERT PRIMARY KEY), so the old check-then-mark split across
# the facilitator /verify await (a double-spend race) collapses to a single
# serve. signature_seen() performs the atomic claim; an in-memory dict is
# the fallback when the DB is unreachable.
_seen_signatures: dict[str, float] = {}
_replay_lock = threading.Lock()


def signature_seen(signature: str, ttl_seconds: int = REPLAY_CLAIM_TTL_SECONDS) -> bool:
    """True if this authorization signature was already used (replay).

    Atomically claims new signatures: the first caller wins, concurrent
    duplicates are rejected. Called BEFORE the facilitator /verify so the
    claim holds across the settle gap too.
    """
    try:
        return claim_x402_signature(signature, time.time() + ttl_seconds)
    except Exception:  # noqa: BLE001 — DB failure must not break payments
        log.warning("x402 replay-claim DB unavailable; using in-memory fallback")
    now = time.time()
    with _replay_lock:
        expired = [sig for sig, exp in _seen_signatures.items() if exp <= now]
        for sig in expired:
            del _seen_signatures[sig]
        if signature in _seen_signatures:
            return True
        _seen_signatures[signature] = now + ttl_seconds
        return False


def _settle_tx_hash(receipt: dict) -> str | None:
    for field in ("transaction", "txHash", "transactionHash", "hash"):
        value = receipt.get(field)
        if isinstance(value, str) and value:
            return value
    return None


def payment_response_header(settle_result: dict, requirements: dict) -> str:
    """The x402 v2 PAYMENT-RESPONSE header value for a settled payment.

    Standard base64 of the foundation SDK SettleResponse shape
    {success, transaction, network (CAIP-2), payer?}.
    """
    body: dict = {
        "success": True,
        "transaction": _settle_tx_hash(settle_result) or "",
        "network": _network_caip2(requirements["network"]),
    }
    payer = settle_result.get("payer")
    if isinstance(payer, str) and payer:
        body["payer"] = payer
    return base64.b64encode(json.dumps(body).encode()).decode()


def _b64url(data: bytes) -> str:
    """base64url without padding (MPP/JWT encoding)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# ---------------------------------------------------------------------------
# MPP (Machine Payments Protocol) — evm charge intent, authorization type.
#
# Specs: draft-httpauth-payment-01 (core) + draft-evm-charge-00 (evm
# method). The challenge rides in a ``WWW-Authenticate: Payment`` header
# alongside the canonical x402 402 body; the credential returns in
# ``Authorization: Payment <base64url JSON>``. Only the "authorization"
# credential type is accepted: it carries the same EIP-3009 USDC-on-Base
# authorization the x402 path settles, so verification and settlement reuse
# the CDP facilitator (the same trust anchor as x402) — signature
# recovery, balance, submission, and Transfer-log checks are the
# facilitator's, exactly as on the x402 path. "permit2"/"transaction"/
# "hash" credentials would need settlement infrastructure this server
# deliberately does not run, so they are not advertised or accepted.
#
# Challenge binding is stateful (the core spec allows implementation-
# defined mechanisms, including server-side storage): every issued
# challenge is stored with its full parameter set, and a credential must
# echo it exactly. No HMAC secret is needed, so MPP adds no new secret
# env. Challenges live MPP_CHALLENGE_TTL_SECONDS (300s, matching the
# replay-claim TTL) and are consumed on first successful verification.
# ---------------------------------------------------------------------------

_KECCAK_RC = (
    0x0000000000000001,
    0x0000000000008082,
    0x800000000000808A,
    0x8000000080008000,
    0x000000000000808B,
    0x0000000080000001,
    0x8000000080008081,
    0x8000000000008009,
    0x000000000000008A,
    0x0000000000000088,
    0x0000000080008009,
    0x000000008000000A,
    0x000000008000808B,
    0x800000000000008B,
    0x8000000000008089,
    0x8000000000008003,
    0x8000000000008002,
    0x8000000000000080,
    0x000000000000800A,
    0x800000008000000A,
    0x8000000080008081,
    0x8000000000008080,
    0x0000000080000001,
    0x8000000080008008,
)
# Rotation offsets r[x][y], lane index x + 5*y.
_KECCAK_RHO = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)
_MASK64 = (1 << 64) - 1


def _keccak_f1600(state: list[int]) -> None:
    """One Keccak-f[1600] permutation (24 rounds), in place."""

    def rot(value: int, shift: int) -> int:
        if shift == 0:
            return value
        return ((value << shift) | (value >> (64 - shift))) & _MASK64

    for rc in _KECCAK_RC:
        # Theta
        c = [
            state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20]
            for x in range(5)
        ]
        d = [c[(x - 1) % 5] ^ rot(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] ^= d[x]
        # Rho + Pi
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                b[y + 5 * ((2 * x + 3 * y) % 5)] = rot(state[x + 5 * y], _KECCAK_RHO[x][y])
        # Chi
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] = b[x + 5 * y] ^ (
                    (~b[((x + 1) % 5) + 5 * y] & _MASK64) & b[((x + 2) % 5) + 5 * y]
                )
        # Iota
        state[0] ^= rc


def _keccak256(data: bytes) -> bytes:
    """Keccak-256 (original Keccak padding, NOT FIPS SHA3-256).

    Hand-rolled because no Keccak implementation is available in the
    pinned dependency set (hashlib.sha3_256 is FIPS SHA-3, a different
    padding and different digests) and the MPP evm spec binds the EIP-3009
    nonce to keccak256(challenge.id || challenge.realm). The MPP spec
    requires this check, so it cannot be skipped; ~40 lines with test
    vectors beats a new dependency for one hash.
    """
    rate = 136  # 1088-bit rate for Keccak-256
    state = [0] * 25
    # Multi-rate padding pad10*1 with the Keccak 0x01 domain suffix.
    padded = bytearray(data)
    padded.append(0x01)
    while len(padded) % rate != 0:
        padded.append(0x00)
    padded[-1] |= 0x80
    for offset in range(0, len(padded), rate):
        block = padded[offset : offset + rate]
        for lane in range(rate // 8):
            state[lane] ^= int.from_bytes(block[lane * 8 : lane * 8 + 8], "little")
        _keccak_f1600(state)
    digest = bytearray()
    while len(digest) < 32:
        for lane in range(rate // 8):
            digest += state[lane].to_bytes(8, "little")
            if len(digest) >= 32:
                break
        if len(digest) < 32:
            _keccak_f1600(state)
    return bytes(digest[:32])


def _jcs_dumps(obj: dict) -> str:
    """JSON Canonicalization Scheme (RFC 8785) for our request objects.

    Our MPP request values are strings, small integers, and nested
    dicts/lists with ASCII keys, for which sorted-keys compact JSON is
    byte-identical to full JCS (key order by UTF-16 code units equals
    ASCII order; no floats, no non-ASCII). Keep values in that class.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _rfc3339(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_rfc3339(value: str) -> float | None:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return parsed.timestamp()


def _auth_param(value: str) -> str:
    """Quote an HTTP auth-param value (quoted-string, RFC 9110)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# In-memory fallback for MPP challenge bindings when the billing DB is
# unreachable (mirrors the replay-cache fallback: availability first,
# still correct within this process).
_mpp_challenges_memory: dict[str, dict] = {}
_mpp_challenges_lock = threading.Lock()


def _store_mpp_challenge(record: dict) -> None:
    try:
        store_mpp_challenge(record)
        return
    except Exception:  # noqa: BLE001 — DB failure must not break payments
        log.warning("MPP challenge-store DB unavailable; using in-memory fallback")
    now = time.time()
    with _mpp_challenges_lock:
        for cid, existing in list(_mpp_challenges_memory.items()):
            if existing["expires_at"] <= now:
                del _mpp_challenges_memory[cid]
        _mpp_challenges_memory[record["id"]] = record


def _get_mpp_challenge(challenge_id: str) -> dict | None:
    try:
        return get_mpp_challenge(challenge_id)
    except Exception:  # noqa: BLE001 — DB failure must not break payments
        log.warning("MPP challenge-store DB unavailable; using in-memory fallback")
    with _mpp_challenges_lock:
        return _mpp_challenges_memory.get(challenge_id)


def _consume_mpp_challenge(challenge_id: str) -> None:
    try:
        consume_mpp_challenge(challenge_id)
        return
    except Exception:  # noqa: BLE001 — DB failure must not break payments
        log.warning("MPP challenge-store DB unavailable; using in-memory fallback")
    with _mpp_challenges_lock:
        _mpp_challenges_memory.pop(challenge_id, None)


def mpp_request_object(requirements: dict) -> dict:
    """The MPP evm charge ``request`` object for these requirements."""
    return {
        "amount": requirements["maxAmountRequired"],
        "currency": requirements["asset"],
        "recipient": requirements["payTo"],
        "description": requirements.get("description") or "",
        "methodDetails": {
            "chainId": BASE_CHAIN_ID,
            "permit2Address": PERMIT2_ADDRESS,
            "credentialTypes": list(MPP_CREDENTIAL_TYPES),
            "decimals": USDC_DECIMALS,
        },
    }


def mpp_challenge_header(requirements: dict, now: float | None = None) -> str:
    """Build (and store the binding for) a WWW-Authenticate: Payment value."""
    now = now if now is not None else time.time()
    resource = _resource_info(requirements)
    realm = urllib.parse.urlparse(resource["url"]).hostname or resource["url"]
    request_b64 = _b64url(_jcs_dumps(mpp_request_object(requirements)).encode())
    expires_at = now + MPP_CHALLENGE_TTL_SECONDS
    expires = _rfc3339(expires_at)
    challenge_id = secrets.token_urlsafe(32)
    _store_mpp_challenge(
        {
            "id": challenge_id,
            "realm": realm,
            "method": MPP_METHOD,
            "intent": MPP_INTENT,
            "request_b64": request_b64,
            "expires": expires,
            "expires_at": expires_at,
            "resource": resource["url"],
            "amount": requirements["maxAmountRequired"],
            "recipient": requirements["payTo"],
            "currency": requirements["asset"],
            "chain_id": BASE_CHAIN_ID,
        }
    )
    description = requirements.get("description") or ""
    return (
        f"Payment id={_auth_param(challenge_id)}, realm={_auth_param(realm)}, "
        f"method={_auth_param(MPP_METHOD)}, intent={_auth_param(MPP_INTENT)}, "
        f"expires={_auth_param(expires)}, description={_auth_param(description)}, "
        f"request={_auth_param(request_b64)}"
    )


def _is_payment_authorization(raw: str) -> bool:
    """True when an Authorization header carries the MPP Payment scheme."""
    parts = raw.strip().split(None, 1)
    return len(parts) == 2 and parts[0].lower() == "payment"


def decode_mpp_credential(raw: str) -> dict:
    """Decode an ``Authorization: Payment ...`` credential.

    Raises ValueError on any malformation. Returns the credential dict
    with ``challenge`` and ``payload`` objects (shape-checked here; the
    binding/terms checks live in verify_mpp_credential).
    """
    parts = raw.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "payment":
        raise ValueError("Authorization is not a Payment credential")
    token = parts[1].strip()
    try:
        padded = token + "=" * (-len(token) % 4)
        data = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"MPP credential is not valid base64url: {exc}") from exc
    try:
        credential = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ValueError(f"MPP credential is not valid JSON: {exc}") from exc
    if not isinstance(credential, dict):
        raise ValueError("MPP credential must be a JSON object")
    if not isinstance(credential.get("challenge"), dict):
        raise ValueError("MPP credential missing challenge")
    if not isinstance(credential.get("payload"), dict):
        raise ValueError("MPP credential missing payload")
    return credential


def verify_mpp_credential(
    credential: dict, requirements: dict, now: float | None = None
) -> tuple[dict | None, str | None]:
    """Verify an MPP credential against its stored challenge + our terms.

    Returns (payload, None) on success — payload is the x402 v2-shaped
    payment payload the facilitator path consumes — or (None, reason).
    Implements the MPP evm spec's server-side MUSTs that are local:
    challenge binding + echo match, expiry, terms match (recipient,
    exact amount, currency, chainId), authorization nonce bound to
    keccak256(challenge.id || challenge.realm), validity window. The
    remaining MUSTs (signature recovery, balance, submission, receipt,
    Transfer log) are delegated to the facilitator, the same trust
    anchor as the x402 path. The challenge is NOT consumed here; the
    caller consumes it when the replay claim lands.
    """
    now = now if now is not None else time.time()
    challenge = credential["challenge"]
    challenge_id = challenge.get("id")
    if not isinstance(challenge_id, str) or not challenge_id:
        return None, "MPP challenge id missing"
    record = _get_mpp_challenge(challenge_id)
    if record is None:
        return None, "unknown MPP challenge"
    # Binding: the echoed challenge must match what we issued, exactly.
    if (
        challenge.get("realm") != record["realm"]
        or challenge.get("method") != record["method"]
        or challenge.get("intent") != record["intent"]
        or challenge.get("request") != record["request_b64"]
        or challenge.get("expires") != record["expires"]
    ):
        return None, "MPP challenge echo mismatch"
    if now >= float(record["expires_at"]):
        return None, "MPP challenge expired"
    # Terms: the stored challenge must still describe THIS request's price
    # (a challenge minted for a cheaper resource must not pay for this one).
    if (
        str(record["amount"]) != str(requirements["maxAmountRequired"])
        or str(record["recipient"]).lower() != requirements["payTo"].lower()
        or str(record["currency"]).lower() != requirements["asset"].lower()
        or int(record["chain_id"]) != BASE_CHAIN_ID
    ):
        return None, "MPP challenge terms mismatch"
    payload = credential["payload"]
    if payload.get("type") != "authorization":
        return None, "unsupported MPP credential type"
    if str(payload.get("to", "")).lower() != str(record["recipient"]).lower():
        return None, "authorization recipient mismatch"
    try:
        value = int(str(payload.get("value", "")))
        valid_after = int(str(payload.get("validAfter", "")))
        valid_before = int(str(payload.get("validBefore", "")))
    except (TypeError, ValueError):
        return None, "invalid authorization fields"
    # MPP charge is exact-amount: value MUST equal the requested amount.
    if value != int(str(record["amount"])):
        return None, "authorization value mismatch"
    if not (valid_after <= now < valid_before):
        return None, "authorization outside validity window"
    # The authorization must die with the challenge. This also bounds the
    # replay-claim coverage: expires <= issued+300 <= claim_time+300, so
    # the 300s claim TTL always outlives the authorization (M-1), even
    # though MPP clients set validAfter to "0".
    if valid_before > float(record["expires_at"]):
        return None, "authorization validity exceeds challenge expiry"
    nonce = payload.get("nonce")
    expected_nonce = "0x" + _keccak256((challenge_id + record["realm"]).encode()).hex()
    if not isinstance(nonce, str) or nonce.lower() != expected_nonce:
        return None, "MPP nonce mismatch"
    signature = payload.get("signature")
    if not isinstance(signature, str) or not signature.startswith("0x") or len(signature) != 132:
        return None, "missing signature"
    try:
        bytes.fromhex(signature[2:])
    except ValueError:
        return None, "missing signature"
    signer = payload.get("from")
    if not isinstance(signer, str) or not signer:
        return None, "missing authorization signer"
    internal: dict = {
        "x402Version": X402_V2_VERSION,
        "resource": _resource_info(requirements),
        "accepted": v2_accepts_entry(requirements),
        "payload": {
            "signature": signature,
            "authorization": {
                "from": signer,
                "to": payload["to"],
                "value": str(value),
                "validAfter": str(valid_after),
                "validBefore": str(valid_before),
                "nonce": nonce,
            },
        },
    }
    extension = _bazaar_extension_for_requirements(requirements)
    if extension is not None:
        internal["extensions"] = {"bazaar": extension}
    return internal, None


def mpp_receipt_header(challenge_id: str, tx_hash: str, now: float | None = None) -> str:
    """The MPP Payment-Receipt header value for a settled MPP payment."""
    receipt = {
        "method": MPP_METHOD,
        "challengeId": challenge_id,
        "reference": tx_hash,
        "status": "success",
        "timestamp": _rfc3339(now if now is not None else time.time()),
        "chainId": BASE_CHAIN_ID,
    }
    return _b64url(json.dumps(receipt).encode())


# --- Middleware ---------------------------------------------------------------
_CLOUDFLARE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        # IPv4
        "173.245.48.0/20",
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "141.101.64.0/18",
        "108.162.192.0/18",
        "190.93.240.0/20",
        "188.114.96.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "162.158.0.0/15",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "172.64.0.0/13",
        "131.0.72.0/22",
        # IPv6
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)


def _peer_is_cloudflare(peer: str) -> bool:
    """True when the direct TCP peer is a Cloudflare edge IP."""
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(addr in net for net in _CLOUDFLARE_NETWORKS)


def client_ip(request: Request) -> str:
    """Client IP for the monthly free credit bucket, proxy-aware (M-3).

    Mirrors ``rest_app._client_ip_from_scope`` (kept in step deliberately —
    the middleware cannot import the app module). Render terminates TLS at
    its proxy and appends the original client address to
    ``X-Forwarded-For``; the first entry is trusted ONLY when the direct
    TCP peer is a non-global address (i.e. we really are behind the
    proxy). A client connecting directly always has a global peer address,
    so a spoofed XFF from a direct connection is ignored — the bucket
    cannot be reset at will by rotating the header. An unparseable peer
    (the TestClient's ``"testclient"``) means a test harness, where XFF is
    trusted as before.

    When the domain is proxied through Cloudflare, the direct TCP peer is
    a Cloudflare edge IP and ``CF-Connecting-IP`` carries the real client
    address — trusted ONLY for verifiably Cloudflare peers, so spoofing
    from any other peer is impossible. The bucket stores only the SHA-256
    of this value, never the raw IP.
    """
    peer = request.client.host if request.client else ""
    if _peer_is_cloudflare(peer):
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            try:
                ipaddress.ip_address(cf_ip)
                return cf_ip
            except ValueError:
                pass  # garbage header: fall through to existing logic
    xff = request.headers.get("x-forwarded-for", "")
    try:
        behind_proxy = not ipaddress.ip_address(peer).is_global
    except ValueError:
        behind_proxy = True  # test harness (e.g. TestClient): no real peer
    if behind_proxy and xff:
        first = xff.split(",")[0].strip()
        if first:
            try:
                ipaddress.ip_address(first)
                return first
            except ValueError:
                pass  # garbage XFF value: fall through to the peer
    return peer or "unknown"


def _is_mcp_path(path: str) -> bool:
    """True for the MCP surface — canonical /mcp or the /paid/mcp alias.

    The /paid/mcp mount (2026-11-18 alias expansion) serves the same MCP
    app under the always-paid prefix so the Bazaar indexer — which only
    indexes resources whose unpaid probe is answered with a 402 — can
    catalog the tools. Pricing/discovery classification treats it exactly
    like /mcp; only the free-tier skip (keyed on PAID_ROUTE_PREFIX)
    differs.
    """
    if path.startswith(PAID_ROUTE_PREFIX):
        path = "/" + path[len(PAID_ROUTE_PREFIX) :]
    return path == "/mcp" or path.startswith("/mcp/")


#: MCP tools with their own per-tool paid URL (2026-11-21).
#: convert_document joined 2026-12-04: its /paid/mcp/convert_document
#: resource is cataloged in the Bazaar feed, but outside this set its
#: 402 resolved bazaar metadata only for tools/call-envelope bodies —
#: empty-body indexer probes got none and settled payments never
#: credited the resource (attribution gap). Path-authoritative pricing
#: and metadata now cover every cataloged convert tool.
PER_TOOL_MCP_TOOLS = frozenset(
    {
        "pdf_to_markdown",
        "ocr_image",
        "parse_spreadsheet",
        "url_to_clean_text",
        "convert_document",
    }
)

_PER_TOOL_PATH_RE = re.compile(r"^/paid/mcp/([a-z0-9_]+)$")


def _per_tool_name(path: str) -> str | None:
    """Tool name for a per-tool MCP URL (``/paid/mcp/<tool>``), else None.

    Per-tool URLs (2026-11-21) give every cataloged MCP tool its own paid
    resource URL so the Bazaar indexer can catalog tools individually —
    the shared aggregate /paid/mcp URL never indexed. The path is
    authoritative: the single-tool mount at that URL serves exactly this
    tool, so pricing and discovery metadata key off the path, not the
    request body (an empty-body probe still resolves the tool and its
    price, and the 402 challenge precedes any body validation).
    """
    match = _PER_TOOL_PATH_RE.match(path)
    if match and match.group(1) in PER_TOOL_MCP_TOOLS:
        return match.group(1)
    return None


class X402PaymentMiddleware(BaseHTTPMiddleware):
    """Require facilitator-verified x402 payment on paid paths when enabled."""

    async def dispatch(self, request: Request, call_next):  # noqa: ANN001, ANN202
        path = request.url.path
        if any(path == p or path.startswith(p + "/") for p in EXEMPT_PREFIXES):
            return await call_next(request)
        if (
            _is_mcp_path(path)
            and request.method == "GET"
            and not path.startswith(PAID_ROUTE_PREFIX)
        ):
            # MCP discovery/info GETs stay free on the free surface; tool
            # calls are POST. On the always-paid surface a GET is answered
            # with the 402 challenge instead (2026-11-21 challenge-ordering
            # fix: directory probes read paid listings 'offline' when a
            # paid URL answers anything but the challenge first).
            return await call_next(request)
        if not x402_effective_enabled():
            return await call_next(request)

        # Stripe subscriber bypass: a valid subscriber key skips per-call x402,
        # subject to the Pro monthly fair-use CREDIT cap. The credit cost of
        # this call derives from the same price map the x402 path below uses,
        # so expensive tools cost more credits than cheap ones.
        sub_key = request.headers.get("x-subscriber-key")
        if sub_key and stripe_effective_enabled() and subscriber_key_valid(sub_key):
            price, _, exempt = await self._resolve_price(request)
            if exempt:
                # Free discovery/info calls cost nothing and are never capped.
                return await call_next(request)
            credit_cost = credits_for_price(price)
            usage = record_subscriber_credits(sub_key, credit_cost)
            if usage["credits_used"] > usage["credit_limit"]:
                log.info(
                    "Subscriber fair-use credit cap exceeded: %s/%s credits in %s",
                    usage["credits_used"],
                    usage["credit_limit"],
                    usage["month"],
                )
                return subscriber_monthly_cap_exceeded_response(usage, path)
            return await call_next(request)

        price, description, exempt = await self._resolve_price(request)
        if exempt:
            return await call_next(request)

        resource = canonical_resource_url(str(request.url))
        # Solana fee payer discovery is lazy (plan §3b): resolve it before
        # building the challenge so the Solana leg can be offered at all.
        if SOLANA_NETWORK in requested_networks() and not solana_fee_payer():
            await resolve_solana_fee_payer()

        requirements_list = build_requirements_list(price, resource, description)
        if not requirements_list:
            # x402 is enabled but no leg is servable right now (e.g. the
            # Solana fee payer could not be resolved): fail closed rather
            # than serve a paid endpoint for free.
            log.error("x402 enabled but no servable network legs — failing closed")
            return _error_response(
                path,
                503,
                {
                    "error": "payment_verification_unavailable",
                    "message": FACILITATOR_DOWN_MESSAGE,
                },
            )
        requirements_by_network = {entry["network"]: entry for entry in requirements_list}
        # v2 (CAIP-2) network names map onto the same legs.
        for evm_name, evm_leg in EVM_LEGS.items():
            if evm_name in requirements_by_network:
                requirements_by_network[evm_leg["caip2"]] = requirements_by_network[evm_name]
        if SOLANA_NETWORK in requirements_by_network:
            requirements_by_network[SOLANA_CAIP2] = requirements_by_network[SOLANA_NETWORK]
        requirements = requirements_list[0]

        # Credential resolution: X-Payment (v1/v2) -> PAYMENT-SIGNATURE
        # (v2) -> Authorization: Payment (MPP, only when effective-enabled;
        # a Payment credential while MPP is off counts as NO credential,
        # fail-closed). A non-Payment Authorization (e.g. Bearer) is not a
        # payment credential and is ignored.
        raw_x_payment = request.headers.get("x-payment")
        raw_payment_signature = request.headers.get("payment-signature")
        raw_authorization = request.headers.get("authorization", "")
        mpp_on = mpp_effective_enabled()
        raw_mpp = (
            raw_authorization if (mpp_on and _is_payment_authorization(raw_authorization)) else None
        )
        has_credential = bool(raw_x_payment or raw_payment_signature or raw_mpp)

        if request.method != "POST" and path in REST_TOOL_PRICES and not has_credential:
            # A GET (or other non-POST) to a POST-only paid path can never
            # be served: answer the 402 challenge instead of letting the
            # caller draw free-tier credit for a call the router will 405.
            # With a payment credential present, fall through so a paid but
            # wrong-method call still 405s at the router, as before.
            return payment_required_response(requirements=requirements_list)

        if not has_credential:
            # Free tier: anonymous callers draw from the monthly per-IP
            # credit bucket before the 402 challenge (see billing.py).
            # Always-paid aliases skip the bucket and fall through to the
            # 402 challenge below, so directory checkers and router
            # dispatch see a price. Denied/exhausted calls never consume
            # credits; the deduction happens here, before serving, exactly
            # like the subscriber cap.
            if free_tier_enabled() and not path.startswith(PAID_ROUTE_PREFIX):
                verdict = record_free_tier_usage(client_ip(request), credits_for_price(price))
                if verdict["allowed"]:
                    return await call_next(request)
                return free_tier_exhausted_response(verdict, requirements_list)
            return payment_required_response(requirements=requirements_list)

        mpp_challenge_id: str | None = None
        if raw_mpp:
            try:
                credential = decode_mpp_credential(raw_mpp)
            except ValueError as exc:
                return payment_required_response(
                    requirements=requirements_list,
                    reason=str(exc),
                )
            leg = requirements_by_network.get(NETWORK)
            if leg is None:
                return payment_required_response(
                    requirements=requirements_list,
                    reason="unsupported network",
                )
            payload, mpp_reason = verify_mpp_credential(credential, leg)
            if mpp_reason or payload is None:
                log.info("MPP credential verification failed: %s", mpp_reason)
                return payment_required_response(
                    requirements=requirements_list,
                    reason=mpp_reason,
                )
            requirements = leg
            mpp_challenge_id = credential["challenge"]["id"]
        else:
            if raw_x_payment:
                payload = decode_x_payment(raw_x_payment)
                if payload is None:
                    return payment_required_response(
                        requirements=requirements_list,
                        reason="X-Payment header is not valid base64-encoded JSON",
                    )
            else:
                payload = decode_payment_signature(raw_payment_signature or "")
                if payload is None:
                    return payment_required_response(
                        requirements=requirements_list,
                        reason="PAYMENT-SIGNATURE header is not valid base64-encoded JSON",
                    )
                if _payload_version(payload) != X402_V2_VERSION:
                    return payment_required_response(
                        requirements=requirements_list,
                        reason="PAYMENT-SIGNATURE requires x402Version 2",
                    )
            # Select the requirements for the network the client actually
            # paid on (plan §4b.4); an unknown network is rejected outright.
            # v2 payloads assert the network inside ``accepted`` (CAIP-2);
            # requirements_by_network carries CAIP-2 aliases for every leg.
            network = _payload_network_raw(payload)
            leg = requirements_by_network.get(network) if network else None
            if leg is None and network is None:
                # No network asserted: fall back to the Base requirements so
                # the EVM sanity checks report the mismatch, as before.
                leg = requirements_by_network.get(NETWORK)
            if leg is None and len(requirements_list) == 1:
                # Single-network configs keep their exact pre-port behavior:
                # the one servable leg's sanity checks report the mismatch
                # (e.g. "bad network"), as before.
                leg = requirements_list[0]
            if leg is None:
                # This repo's contract: sanity failures surface as
                # payment_required with a reason (facilitator rejections are
                # the payment_invalid ones) — preserved for the multi-network
                # unknown-network case too.
                return payment_required_response(
                    requirements=requirements_list,
                    reason="unsupported network",
                )
            requirements = leg
            sanity_reason = check_payment_sanity_for_network(payload, requirements)
            if sanity_reason is not None:
                log.info("x402 local sanity check failed: %s", sanity_reason)
                return payment_required_response(
                    requirements=requirements_list,
                    reason=sanity_reason,
                )

        if claim_replay_keys(replay_keys_for(payload, requirements)):
            content = challenge_content(
                "duplicate_payment", requirements_list, "payment already used"
            )
            return _challenge_response(content, requirements_list)
        if mpp_challenge_id is not None:
            # The challenge is spent with the replay claim: a facilitator
            # rejection from here needs a fresh challenge (the 402 below
            # carries one), never a reuse of this binding.
            _consume_mpp_challenge(mpp_challenge_id)

        client = get_facilitator_client()
        try:
            verdict = await client.verify(payload, requirements)
        except Exception as exc:  # noqa: BLE001 — any transport failure fails closed
            log.error("x402 facilitator /verify unreachable: %r", exc)
            return _error_response(
                path,
                503,
                {
                    "error": "payment_verification_unavailable",
                    "message": FACILITATOR_DOWN_MESSAGE,
                },
            )
        if not isinstance(verdict, dict) or not verdict.get("isValid"):
            invalid_reason = (
                verdict.get("invalidReason", "unknown") if isinstance(verdict, dict) else "unknown"
            )
            log.info("x402 facilitator rejected payment: %s", invalid_reason)
            return payment_required_response(
                requirements=requirements_list,
                error="payment_invalid",
                reason=str(invalid_reason),
            )

        payer = verdict.get("payer") if isinstance(verdict, dict) else None

        response = await call_next(request)

        # Settle AFTER serving. Settle failure never fails the served request,
        # but it may mean money is unclaimed — log loudly.
        try:
            receipt = await client.settle(payload, requirements)
        except Exception as exc:  # noqa: BLE001
            log.error(
                "x402 SETTLE FAILED after serving %s (payer=%s amount=%s atomic): %r — "
                "authorization was verified but funds may be UNCLAIMED",
                resource,
                payer,
                requirements["maxAmountRequired"],
                exc,
            )
        else:
            tx_hash = _settle_tx_hash(receipt) if isinstance(receipt, dict) else None
            if isinstance(receipt, dict) and receipt.get("success") and tx_hash:
                log.info(
                    "x402 settled: tx=%s payer=%s amount=%s atomic",
                    tx_hash,
                    payer,
                    requirements["maxAmountRequired"],
                )
                # Receipts ride only on a successful settle: MPP payments
                # get Payment-Receipt, x402 v2 payments PAYMENT-RESPONSE.
                # v1 behavior is unchanged (no receipt header).
                if mpp_challenge_id is not None:
                    response.headers["Payment-Receipt"] = mpp_receipt_header(
                        mpp_challenge_id, tx_hash
                    )
                elif _payload_version(payload) == X402_V2_VERSION:
                    response.headers["PAYMENT-RESPONSE"] = payment_response_header(
                        receipt, requirements
                    )
            else:
                log.error(
                    "x402 SETTLE REPORTED FAILURE after serving %s (payer=%s amount=%s atomic): "
                    "%r — funds may be UNCLAIMED",
                    resource,
                    payer,
                    requirements["maxAmountRequired"],
                    receipt,
                )
        return response

    async def _resolve_price(self, request: Request) -> tuple[Decimal, str, bool]:
        """Return (price_usdc, description, exempt). Unparseable bodies get the
        default price, never a 500."""
        path = request.url.path
        method = request.method
        path_tool = _per_tool_name(path)
        if path_tool is not None:
            # Per-tool URL: the path fixes the tool and its price, whatever
            # the body carries (empty-body probes included). Discovery
            # methods on POST bodies still resolve free so initialize /
            # tools/list work pre-payment, as on /mcp.
            if method == "POST":
                try:
                    message = json.loads(await request.body())
                except (ValueError, json.JSONDecodeError):
                    message = None
                rpc_method = message.get("method") if isinstance(message, dict) else None
                if rpc_method in DISCOVERY_METHODS or (
                    isinstance(rpc_method, str) and rpc_method.startswith("notifications/")
                ):
                    return Decimal("0"), "", True  # discovery stays free
            return tool_price_usdc(path_tool), f"MCP tool '{path_tool}'", False
        if _is_mcp_path(path) and method == "POST":
            try:
                body = await request.body()
                message = json.loads(body)
            except (ValueError, json.JSONDecodeError):
                return x402_price_usdc(), "MCP request", False
            rpc_method = message.get("method") if isinstance(message, dict) else None
            if rpc_method in DISCOVERY_METHODS or (
                isinstance(rpc_method, str) and rpc_method.startswith("notifications/")
            ):
                return Decimal("0"), "", True  # discovery stays free
            if rpc_method == "tools/call":
                params = message.get("params") if isinstance(message, dict) else None
                tool = params.get("name") if isinstance(params, dict) else None
                if isinstance(tool, str) and tool in TOOL_PRICES_USDC:
                    return tool_price_usdc(tool), f"MCP tool '{tool}'", False
                return x402_price_usdc(), f"MCP tool '{tool}'", False
            return x402_price_usdc(), "MCP request", False
        if path in REST_TOOL_PRICES:
            tool = REST_TOOL_PRICES[path]
            return tool_price_usdc(tool), f"REST {path} (tool '{tool}')", False
        return x402_price_usdc(), f"{method} {path}", False


def warn_if_payments_misconfigured() -> None:
    """Startup safety rails: loud logs when payments are half-configured or live."""
    if _env_flag("X402_ENABLED") and not x402_effective_enabled():
        log.error(
            "X402_ENABLED=true but configuration is incomplete "
            "(need X402_PAY_TO and X402_FACILITATOR_URL) — x402 DISABLED (fail closed)."
        )
    elif x402_effective_enabled():
        servable = valid_networks()
        if NETWORK in servable:
            if facilitator_url() == DEFAULT_FACILITATOR_URL:
                log.warning(
                    "X402 payments LIVE against the DEFAULT facilitator "
                    "(https://x402.org/facilitator — Base Sepolia testnet ONLY, not mainnet). "
                    "For Base mainnet, set X402_FACILITATOR_URL to the CDP facilitator "
                    "with CDP keys."
                )
            else:
                log.warning(
                    "X402 payments LIVE — real USDC charges on Base. Confirm AZ LLC is formed."
                )
        for evm_name in (ARBITRUM_NETWORK, POLYGON_NETWORK, *TESTNET_NETWORKS):
            if evm_name in servable:
                if evm_name in TESTNET_NETWORKS:
                    log.warning(
                        "X402 %s leg LIVE on TESTNET — test USDC only, no real charges.",
                        _network_display(evm_name),
                    )
                else:
                    log.warning(
                        "X402 payments LIVE — real USDC charges on %s. Confirm AZ LLC is formed.",
                        _network_display(evm_name),
                    )
        if SOLANA_NETWORK in servable:
            if solana_facilitator_url() == DEFAULT_FACILITATOR_URL:
                log.warning(
                    "X402 Solana leg LIVE against %s — that default facilitator is "
                    "Base Sepolia only; Solana needs the CDP facilitator + keys.",
                    DEFAULT_FACILITATOR_URL,
                )
            else:
                if SOLANA_NETWORK == SOLANA_DEVNET:
                    log.warning("X402 Solana leg LIVE on DEVNET — test USDC only, no real charges.")
                else:
                    log.warning(
                        "X402 payments LIVE — real USDC charges on Solana. "
                        "Confirm AZ LLC is formed."
                    )
    if mpp_enabled_flag() and not mpp_effective_enabled():
        log.error(
            "MPP_ENABLED=true but the x402 Base leg is not valid — MPP-evm "
            "acceptance DISABLED (fail closed)."
        )
    if mpp_effective_enabled():
        log.warning(
            "MPP-evm acceptance LIVE — Authorization: Payment credentials "
            "accepted for Base USDC charges alongside x402."
        )
    if _env_flag("STRIPE_ENABLED") and not stripe_effective_enabled():
        log.error(
            "STRIPE_ENABLED=true but configuration is incomplete "
            "(need STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET, STRIPE_PRICE_ID) — "
            "Stripe DISABLED (fail closed)."
        )
