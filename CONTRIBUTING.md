# Contributing

Contributions are welcome — especially around x402 scheme verification, MCP
protocol features, pricing policies, and transport support.

## Local setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
pip install -e ".[test]"
copy .env.example .env   # Windows: copy; macOS/Linux: cp
pytest -q
python tests/smoke_e2e.py
```

## Guidelines

- Keep the protocol hand-rolled: JSON-RPC 2.0, MCP negotiation, and HMAC quote
  signatures are written directly (no MCP SDK, no agent framework).
- Add tests for any change to quote signing, receipt verification, replay
  protection, reservations, facilitator adapters, or MCP method handling.
- Never weaken the binding checks (tool, arguments, amount, asset, payee,
  expiry, client_id) — even when a remote facilitator is configured.
- Keep the remote facilitator adapter fail-closed on network/HTTP errors.
- Keep money arithmetic in `Decimal`; do not sum amounts as floats.
- Never commit `.env`, SQLite databases, or `data/audit.jsonl`.

## Good first issues

- Support Streamable HTTP SSE response frames in addition to JSON
- Per-tool pricing overrides in config
- Reservation/settle flow for multi-step purchases
- Real x402 facilitator adapter
- Budget persistence across server restarts
