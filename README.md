# x402-mcp-gateway — Pay-per-tool MCP server

[![tests](https://github.com/kyrap-07/x402-mcp-gateway/actions/workflows/tests.yml/badge.svg)](https://github.com/kyrap-07/x402-mcp-gateway/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.14%2B-3776AB.svg)](https://www.python.org/)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

A learning project that connects the two threads of this workspace: **x402 agent
payments** (projects 1–5) and **MCP tools** (`cli-agent`, project 6).

It is an MCP server where every tool has a price. A client asks to run a tool,
gets an HTTP-402-style quote instead of the result, pays by returning a signed
receipt, and only then gets the tool output. Everything is hand-rolled: JSON-RPC
2.0, MCP negotiation, HMAC quote signing, replay protection, and both stdio and
Streamable HTTP transports — no MCP SDK, no agent framework, no web framework.

## The idea in plain language

Imagine an API where each tool call costs a few cents. Normally the server just
runs the call and trusts the caller to pay later. Here the gateway flips that:

1. **Quote** — the client calls `tools/call`. Instead of running the tool, the
   gateway returns a `402 PAYMENT REQUIRED` quote naming the price, the tool,
   a hash of the exact arguments, a one-time `quote_id`, and an expiry.
2. **Pay** — the client signs those fields with a shared dev secret (HMAC-SHA256)
   and sends back a receipt. (In a real x402 system, a wallet + facilitator
   would do this instead.)
3. **Verify & run** — the gateway checks the signature, expiry, tool/argument/
   amount/asset/payee binding, replay (`quote_id` already spent?), and session
   budget. Only if every check passes does it execute the tool and write an
   append-only audit entry.

For multi-step workflows, step 2 can *hold* a budget reservation instead of
executing immediately: `_meta["x402/reserve"]: true` locks the funds (with a
5-minute expiry), then `x402/settle` runs the exact bound tool call, or
`x402/cancel` releases the hold. Active reservations count against the session
budget, so two concurrent holds cannot overspend it.

```text
MCP client (cli-agent)                          x402-mcp-gateway
        |--- tools/call demo__sum {17,25} ---------->|
        |<-- 402 quote (price + args hash + nonce) --|
        |--- pay quote (HMAC receipt, client side) ->|
        |--- tools/call + receipt ------------------>|
        |            verify sig / expiry / binding   |
        |            redeem nonce / check budget     |
        |            execute demo__sum               |
        |<-- {"sum": 42} ----------------------------|
                                    ledger: SQLite nonces + JSONL audit
```

## Quickstart

```powershell
cd projects/x402-mcp-gateway
py -3.14 -m pip install -r requirements.txt
copy .env.example .env
py -3.14 -m pytest -q
py -3.14 tests/smoke_e2e.py
```

Start the gateway over Streamable HTTP:

```powershell
py -3.14 main.py serve --transport http --port 3002
# add --sse to return SSE frames (event: message / data: ...) when Accept includes text/event-stream
py -3.14 main.py serve --transport http --port 3002 --sse
# or as an MCP stdio server for any MCP client:
py -3.14 main.py serve --transport stdio
```

Built-in paid tools are configured in `config/tools.json`:

| Tool | Price | What it does |
|------|-------|--------------|
| `demo__echo` | 0.001 USDC | Echoes text |
| `demo__uppercase` | 0.0015 USDC | Uppercases text |
| `demo__sum` | 0.0025 USDC | Sums a list of numbers |
| `web__fetch` | 0.01 USDC | HTTPS GET of an allowlisted host |

### Try the full loop with `cli-agent`

Project 6 already has an `x402-gateway` entry in its `config/mcp.json`:

```powershell
# terminal 1
py -3.14 main.py serve --transport http --port 3002

# terminal 2 (cli-agent)
py -3.14 main.py
# you> /mcp connect x402-gateway
# you> /mcp call demo__sum {"numbers":[17,25]}
# ... returns a 402 quote ...

# terminal 1: sign the quote with the dev payer, then paste the receipt back
py -3.14 main.py pay '<quote-json>'
```

Or run the automated cross-project demo (needs the HTTP gateway running):

```powershell
py -3.14 examples/cross_project_demo.py
# CROSS-PROJECT DEMO OK (cli-agent -> x402-mcp-gateway -> 42)
```

## Protocol details

- **MCP**: dual-era negotiation, same as `cli-agent` — modern `2026-07-28`
  (`server/discover`, `_meta` envelope, `MCP-Protocol-Version` / `Mcp-Method` /
  `Mcp-Name` headers) with legacy `initialize` fallback. `tools/list` exposes
  prices in each tool description.
- **Response formats**: JSON by default; `--sse` emits Streamable HTTP SSE frames
  (`event: message`, `data: <json-rpc>`) when the client sends
  `Accept: text/event-stream`. Notifications always return `202` with an empty body.
- **Payment / reservation control**: `params._meta["x402/receipt"]`,
  `x402/reserve`, `x402/settle`, `x402/cancel` — or the equivalent plain
  arguments `_x402_receipt`, `_x402_reserve`, `_x402_settle`, `_x402_cancel` so
  an LLM can drive the flow without setting `_meta`.
- **Signing payload**: `quote_id|tool|arguments_hash|amount|asset|payee|expires_at`
  where `arguments_hash = sha256(canonical_json({tool, arguments}))`. This binds
  the payment to one exact tool call and prevents price or argument substitution.
- **Replay protection**: SQLite table `redeemed` with `quote_id` as PRIMARY KEY;
  redemption happens atomically before tool execution. A separate
  `data/reservations.db` tracks active holds with a 5-minute TTL and exact
  Decimal accounting; settling checks tool + arguments hash before consuming a hold.
- **Audit log**: append-only `data/audit.jsonl` with `quote`, `receipt_rejected`,
  `replay_rejected`, `budget_exceeded`, `reservation_created`,
  `reservation_canceled`, `tool_paid`, and `tool_error` events.

## Project layout

```text
main.py                   root entry point (delegates to gateway.cli)
gateway/cli.py            CLI: serve / pay / audit
gateway/pricing.py        ToolSpec, canonical hashes, quotes, HMAC receipt verification
gateway/payer.py          dev-mode client-side quote signer
gateway/ledger.py         SQLite replay store + JSONL audit log
gateway/reservations.py   SQLite budget holds (create/get/settle/cancel/expire)
gateway/tools.py          catalog loader + paid tool implementations
gateway/server.py         MCP JSON-RPC dispatcher with x402 gate + reservations + budget
gateway/transport.py      stdio loop + ThreadingHTTPServer Streamable HTTP (JSON / SSE)
config/tools.json         priced tool catalog
examples/                 cross-project demo with cli-agent
tests/                    37 unit tests + 3 end-to-end smoke loops
```

## Roadmap

- [x] Phase 1 — hand-rolled MCP server (dual-era) + stdio/HTTP transports
- [x] Phase 2 — HMAC quotes, binding checks, replay protection, budget, audit
- [x] Phase 3 — paid demo + allowlisted web tools, dev payer CLI, CI
- [x] Phase 4 — Streamable HTTP SSE frames, reservations/settle/cancel flow
- [ ] Phase 5 — real x402 scheme + facilitator adapter, authenticated payers

## Safety note

`X402_DEV_SECRET` is shared between client and server for local learning only —
this is **not** a real payment system. See [SECURITY.md](SECURITY.md) for the
full threat model and production notes.

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md) for more.
