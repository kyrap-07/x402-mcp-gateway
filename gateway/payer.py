"""Client-side payer: turns a gateway quote into a signed receipt.

In a real x402 flow this responsibility belongs to the client's wallet and the
payment facilitator. Here both sides can use a shared dev secret, or each
registered client can have its own key (authenticated mode).
"""

from __future__ import annotations

import hmac
from typing import Any

from gateway.pricing import PaymentError, signing_fields, sign_quote

REQUIRED_QUOTE_FIELDS = {
    "quote_id", "tool", "arguments_hash", "amount",
    "asset", "payee", "expires_at", "signature",
}


def pay_quote(
    quote: dict[str, Any],
    *,
    secret: str,
    payer: str = "dev-client",
    client_id: str | None = None,
) -> dict[str, Any]:
    """Sign a quote with the dev secret or a client-specific key.

    `secret` must be the server's dev secret for unauthenticated quotes, or the
    client's own key when `client_id` is present (authenticated mode).
    """
    missing = REQUIRED_QUOTE_FIELDS - set(quote)
    if missing:
        raise PaymentError(f"quote missing fields: {', '.join(sorted(missing))}")
    if quote.get("client_id") and quote["client_id"] != client_id:
        raise PaymentError("quote is bound to a different client_id")
    # Verify the quote signature so a client never signs a tampered quote.
    expected = sign_quote(quote, secret)
    if not hmac.compare_digest(str(quote["signature"]), expected):
        raise PaymentError("invalid quote signature — do not pay")
    receipt = {k: quote[k] for k in sorted(signing_fields(quote))}
    if client_id:
        receipt["client_id"] = client_id
    receipt["payer"] = payer
    receipt["signature"] = sign_quote(receipt, secret)
    return receipt
