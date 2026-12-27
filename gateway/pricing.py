"""Quotes, HMAC receipts, and resource binding for the x402 pay-per-tool gate.

This is the demo payment scheme used across the learning series: a quote names a
price and a canonical hash of the exact tool + arguments being bought; the client
signs those fields with a shared dev secret (HMAC-SHA256) and sends back a receipt.

A production gateway would replace this with real x402 scheme verification and a
facilitator check, but the *binding* rules are the same.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from dotenv import load_dotenv

load_dotenv()

DEFAULT_ASSET = "USDC"
DEFAULT_PAYEE = "x402-mcp-gateway"
QUOTE_TTL_SECONDS = 300


class PaymentError(Exception):
    """A quote or receipt failed verification."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    price: str
    input_schema: dict[str, Any]
    asset: str = DEFAULT_ASSET
    payee: str = DEFAULT_PAYEE

    @property
    def amount(self) -> Decimal:
        return parse_amount(self.price)


def parse_amount(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PaymentError("invalid amount") from exc
    if not amount.is_finite() or amount <= 0:
        raise PaymentError("amount must be positive and finite")
    return amount


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def resource_hash(tool: str, arguments: dict[str, Any]) -> str:
    """Bind a quote to one exact tool call (name + arguments)."""
    payload = canonical_json({"tool": tool, "arguments": arguments})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


SIGNING_FIELDS = (
    "quote_id", "tool", "arguments_hash", "amount",
    "asset", "payee", "expires_at",
)


def signing_fields(quote: dict[str, Any]) -> set[str]:
    """Fields that must be signed; includes client_id when the quote is bound to a payer."""
    fields = set(SIGNING_FIELDS)
    if quote.get("client_id"):
        fields.add("client_id")
    return fields


def signing_payload(quote: dict[str, Any]) -> bytes:
    """Fields that the client must sign. Binding prevents price/argument substitution."""
    fields = [quote[name] for name in SIGNING_FIELDS]
    if quote.get("client_id"):
        fields.append(quote["client_id"])
    return "|".join(str(f) for f in fields).encode("utf-8")


def sign_quote(quote: dict[str, Any], secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), signing_payload(quote), hashlib.sha256).hexdigest()


def make_quote(
    spec: ToolSpec,
    arguments: dict[str, Any],
    *,
    secret: str,
    client_id: str | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    quote: dict[str, Any] = {
        "x402": "1.0",
        "status": 402,
        "quote_id": secrets.token_hex(16),
        "tool": spec.name,
        "arguments_hash": resource_hash(spec.name, arguments),
        "amount": format(spec.amount, "f"),
        "asset": spec.asset,
        "payee": spec.payee,
        "expires_at": (now + timedelta(seconds=QUOTE_TTL_SECONDS))
        .isoformat()
        .replace("+00:00", "Z"),
    }
    if client_id:
        quote["client_id"] = client_id
    quote["resource"] = quote["arguments_hash"]
    quote["signature"] = sign_quote(quote, secret)
    return quote


def quote_message(quote: dict[str, Any]) -> str:
    """Human/LLM-readable 402 response returned in an MCP tool result content block."""
    return (
        "PAYMENT REQUIRED (HTTP 402 equivalent)\n"
        + canonical_json(quote)
        + "\nTo pay in demo mode: x402-mcp-gateway pay '<quote-json>' "
        "then retry the tool call with the returned receipt in "
        "params._meta['x402/receipt'], PAYMENT-SIGNATURE header, or "
        "arguments['_x402_receipt']."
    )


def verify_receipt(
    receipt: dict[str, Any],
    *,
    spec: ToolSpec,
    arguments: dict[str, Any],
    secret: str,
    now: float | None = None,
    client_id: str | None = None,
) -> dict[str, Any]:
    """Check signature, expiry, and tool/amount/argument binding.

    Raises PaymentError on any failure. Returns the validated receipt.
    """
    if not isinstance(receipt, dict):
        raise PaymentError("receipt must be an object")
    required = {
        "quote_id", "tool", "arguments_hash", "amount",
        "asset", "payee", "expires_at", "signature",
    }
    missing = required - set(receipt)
    if missing:
        raise PaymentError(f"receipt missing fields: {', '.join(sorted(missing))}")
    if receipt["tool"] != spec.name:
        raise PaymentError("receipt is bound to a different tool")
    if receipt["arguments_hash"] != resource_hash(spec.name, arguments):
        raise PaymentError("receipt is bound to different arguments")
    if parse_amount(receipt["amount"]) != spec.amount:
        raise PaymentError("receipt amount does not match tool price")
    if receipt["asset"] != spec.asset or receipt["payee"] != spec.payee:
        raise PaymentError("receipt asset/payee mismatch")
    try:
        expires = datetime.fromisoformat(str(receipt["expires_at"]).replace("Z", "+00:00"))
    except ValueError as exc:
        raise PaymentError("invalid expires_at") from exc
    if expires.tzinfo is None:
        raise PaymentError("expires_at must include a timezone")
    current = now if now is not None else time.time()
    if expires.timestamp() < current:
        raise PaymentError("quote expired")
    if client_id and receipt.get("client_id") != client_id:
        raise PaymentError("receipt is bound to a different client")
    expected = sign_quote(receipt, secret)
    if not hmac.compare_digest(str(receipt["signature"]), expected):
        raise PaymentError("invalid HMAC signature")
    return receipt


def get_secret(env: dict[str, str] | None = None) -> str:
    source = env if env is not None else os.environ
    secret = source.get("X402_DEV_SECRET", "")
    if not secret:
        raise PaymentError("X402_DEV_SECRET is not set")
    return secret
