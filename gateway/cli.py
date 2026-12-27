"""x402-mcp-gateway CLI: serve paid MCP tools, sign receipts, inspect audit log."""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

from gateway.facilitator import (
    FacilitatorError,
    build_facilitator,
    decode_payment_required,
    encode_payment_signature,
    load_clients,
)
from gateway.ledger import Ledger
from gateway.payer import pay_quote
from gateway.pricing import PaymentError, get_secret
from gateway.server import Gateway
from gateway.tools import load_catalog
from gateway.transport import serve_http, serve_stdio

load_dotenv()

ROOT = Path(__file__).resolve().parent.parent


def build_gateway(args: argparse.Namespace) -> Gateway:
    specs = load_catalog(ROOT / args.tools)
    ledger = Ledger(ROOT / args.db, ROOT / args.audit)
    clients = load_clients(ROOT / args.clients) if args.clients else None
    secret = get_secret()
    facilitator = build_facilitator(
        args.facilitator,
        secret=secret,
        clients=clients,
        url=args.facilitator_url,
        api_key=args.facilitator_key,
    )
    return Gateway(
        specs,
        secret=secret,
        ledger=ledger,
        budget=Decimal(str(args.budget)),
        payer=args.payer,
        facilitator=facilitator,
    )


def _parse_quote(raw: str) -> dict:
    """Accept a quote JSON, a 402 tool-result block, or a base64 PAYMENT-REQUIRED header."""
    raw = raw.strip()
    if not raw.startswith("{"):
        return decode_payment_required(raw)
    quote = json.loads(raw)
    # Accept a full 402 tool-result content block as well.
    if "content" in quote and isinstance(quote["content"], list):
        text = quote["content"][0]["text"]
        quote = json.loads(text.splitlines()[1])
    return quote


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="x402-mcp-gateway — pay-per-tool MCP server")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="start the MCP server")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    serve.add_argument("--sse", action="store_true", help="respond with SSE frames on POST /mcp")
    serve.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=int(os.getenv("PORT", "3002")))
    serve.add_argument("--tools", default="config/tools.json")
    serve.add_argument("--db", default="data/redeemed.db")
    serve.add_argument("--audit", default="data/audit.jsonl")
    serve.add_argument("--budget", default=os.getenv("X402_BUDGET", "10"))
    serve.add_argument("--payer", default="dev-client")
    serve.add_argument(
        "--facilitator", choices=["dev", "client-keys", "remote"],
        default=os.getenv("X402_FACILITATOR", "dev"),
    )
    serve.add_argument("--clients", default=os.getenv("X402_CLIENTS"))
    serve.add_argument("--facilitator-url", default=os.getenv("X402_FACILITATOR_URL"))
    serve.add_argument("--facilitator-key", default=os.getenv("X402_FACILITATOR_KEY"))

    pay = sub.add_parser("pay", help="sign a 402 quote into an HMAC receipt")
    pay.add_argument("quote", help="quote JSON, base64 PAYMENT-REQUIRED header, or '-' for stdin")
    pay.add_argument("--payer", default="dev-client")
    pay.add_argument("--client-id", default=None)
    pay.add_argument("--client-secret", default=None)
    pay.add_argument("--clients", default=None, help="client key config JSON (for client-keys mode)")
    pay.add_argument("--header", action="store_true", help="print a PAYMENT-SIGNATURE header value")

    audit = sub.add_parser("audit", help="print recent JSONL audit entries")
    audit.add_argument("--limit", type=int, default=50)
    audit.add_argument("--audit", default="data/audit.jsonl")

    args = parser.parse_args(argv)

    try:
        if args.command == "serve":
            gateway = build_gateway(args)
            if args.transport == "stdio":
                serve_stdio(gateway)
            else:
                server = serve_http(gateway, args.host, args.port, sse=args.sse)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    server.server_close()
                    gateway.ledger.close()
                    gateway.reservations.close()
            return 0

        if args.command == "pay":
            raw = sys.stdin.read() if args.quote == "-" else args.quote
            quote = _parse_quote(raw)
            client_id = args.client_id or quote.get("client_id")
            if args.client_secret:
                secret = args.client_secret
            elif args.clients:
                secret = load_clients(ROOT / args.clients)[client_id]
            else:
                secret = get_secret()
            receipt = pay_quote(quote, secret=secret, payer=args.payer, client_id=client_id)
            print(encode_payment_signature(receipt) if args.header else json.dumps(receipt))
            return 0

        if args.command == "audit":
            path = ROOT / args.audit
            if not path.exists():
                print("(no audit entries yet)")
                return 0
            entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            for entry in entries[-args.limit:]:
                print(json.dumps(entry))
            return 0
    except (PaymentError, FacilitatorError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
