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
- Dev-mode client payer (`pay` command), `audit` command, 25+ tests, E2E smoke, CI
