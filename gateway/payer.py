"""Dev-mode client-side payer: turns a gateway quote into a signed receipt.

In a real x402 flow this responsibility belongs to the client's wallet and the
payment facilitator. Here both sides share `X402_DEV_SECRET` so the full
quote -> pay -> verify loop can be tested locally without a blockchain or API key.
"""

from __future__ import annotations

import hmac
from typing import Any

from gateway.pricing import PaymentError, sign_quote

REQUIRED_QUOTE_FIELDS = {
    "quote_id", "tool", "arguments_hash", "amount",
    "asset", "payee", "expires_at", "signature",
}


def pay_quote(quote: dict[str, Any], *, secret: str, payer: str = "dev-client") -> dict[str, Any]:
    missing = REQUIRED_QUOTE_FIELDS - set(quote)
    if missing:
        raise PaymentError(f"quote missing fields: {', '.join(sorted(missing))}")
    # Verify the quote signature so a client never signs a tampered quote.
    expected = sign_quote(quote, secret)
    if not hmac.compare_digest(str(quote["signature"]), expected):
        raise PaymentError("invalid quote signature — do not pay")
    receipt = {k: quote[k] for k in sorted(REQUIRED_QUOTE_FIELDS - {"signature"})}
    receipt["payer"] = payer
    receipt["signature"] = sign_quote(receipt, secret)
    return receipt
