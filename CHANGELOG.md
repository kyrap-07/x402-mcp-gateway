# Changelog

All notable changes to this project are documented here.

## [0.1.0] - 2026-12-27

### Added
- Hand-rolled MCP JSON-RPC 2.0 server with modern (`2026-07-28` `server/discover`)
  and legacy (`initialize`) negotiation
- x402-style pay-per-tool gate: HMAC-signed quotes, receipt signature/expiry/
  tool/argument/amount/asset/payee binding checks
- SQLite replay protection (`quote_id` primary key) and append-only JSONL audit log
- Per-session spending budget
- Paid demo tools (`demo__echo`, `demo__sum`, `demo__uppercase`) and allowlisted
  `web__fetch` configured in `config/tools.json`
- Stdio and Streamable HTTP (POST `/mcp`) transports
- Dev-mode client payer (`pay` command), `audit` command, CI

## [0.2.0] - 2026-12-27

### Added
- Streamable HTTP SSE response frames (`--sse`: `event: message` / `data: <json-rpc>`)
  negotiated via `Accept: text/event-stream`; JSON remains the default
- Budget reservations (`x402/reserve`, `x402/settle`, `x402/cancel`) backed by
  `data/reservations.db` with 5-minute TTL and exact Decimal accounting
- Settling verifies the reservation is bound to the same tool and arguments hash
  before consuming the hold; active holds count against the session budget
- Reservation control keys also work as plain tool arguments
  (`_x402_reserve`, `_x402_settle`, `_x402_cancel`)
- 37 unit tests and 3 end-to-end smoke loops (stdio, HTTP + CLI payer, SSE + reservations)

## [0.3.0] - 2026-12-27

### Added
- x402 wire headers on Streamable HTTP: `PAYMENT-REQUIRED` (base64 `x402Version: 1`
  requirements + quote) on 402 tool results, `PAYMENT-SIGNATURE`
  (`<base64 receipt>.<hex signature>`) on retry, and `PAYMENT-RESPONSE` on settlement
- Pluggable `PaymentFacilitator` abstraction (`gateway/facilitator.py`) with three modes:
  `dev` (shared HMAC secret), `client-keys` (authenticated payers, each with its own
  key and `client_id`-bound quotes/receipts), and `remote` (hand-rolled HTTP `POST`
  to `/verify` and `/settle` with optional Bearer API key, fail-closed)
- `X-Client-Id` header / `x402/client_id` meta binding, with header-vs-body mismatch checks
- `--facilitator`, `--clients`, `--facilitator-url`, `--facilitator-key` serve options;
  `pay` accepts a `PAYMENT-REQUIRED` header directly and supports `--client-id`,
  `--client-secret`, `--clients`, `--header`
- `config/clients.example.json`, 12 new tests, 4th end-to-end smoke loop (headers + authenticated payer)
