# Security Policy

## Scope

`x402-mcp-gateway` is a learning project demonstrating an x402-style payment gate
in front of MCP tools. The default HMAC scheme with a shared `X402_DEV_SECRET` is
**for local development only** — both client and server know the secret, so it is
not a real payment system.

## Reporting a vulnerability

Please open a private security advisory on GitHub rather than a public issue. Include:

- what check is bypassed or weakened
- reproduction steps
- suggested fix (if you have one)

I'll try to respond within a few days.

## Safety model

- Quotes bind `tool`, a SHA-256 hash of the exact `arguments`, `amount`, `asset`,
  `payee`, `quote_id`, `expires_at`, and (in authenticated mode) `client_id` via
  HMAC-SHA256. Local binding checks run even when a remote facilitator is used.
- Receipts are verified with `hmac.compare_digest` before any tool executes; the
  `PAYMENT-SIGNATURE` header must match the embedded hex signature.
- Settlement happens before the tool runs; a failed remote `/settle` fails closed
  and never executes the paid tool.
- A SQLite `redeemed` table with a primary key on `quote_id` prevents replay.
- Budget reservations hold funds with a 5-minute TTL, count against the
  per-session cap while active, and verify tool + arguments hash binding before
  settling. Hold accounting uses `Decimal` sums rather than floating point.
- A per-session budget caps total paid spend; `web__fetch` only allows an
  explicit host allowlist over HTTPS (no redirects).

## Production notes

Before using any part of this in a real paid tool gateway:

- replace shared-secret HMAC with a real x402 facilitator (`--facilitator remote`)
  and settle on-chain / through your payment processor
- use a transactional shared store for nonce redemption and budgets
- authenticate clients and bind receipts to the payer identity (`client-keys` mode
  keeps `client_id` inside the signed payload, so receipts cannot be transferred)
- put rate limits, TLS, and egress controls around paid tools; the remote adapter
  fails closed on HTTP errors, invalid JSON, or timeouts
