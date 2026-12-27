"""x402-mcp-gateway CLI: serve paid MCP tools, sign dev receipts, inspect audit log."""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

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
    return Gateway(
        specs,
        secret=get_secret(),
        ledger=ledger,
        budget=Decimal(str(args.budget)),
        payer=args.payer,
    )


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

    pay = sub.add_parser("pay", help="dev-mode: sign a quote into an HMAC receipt")
    pay.add_argument("quote", help="quote JSON string, or '-' to read from stdin")
    pay.add_argument("--payer", default="dev-client")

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
            quote = json.loads(raw)
            # Accept either the raw quote object or a 402 tool-result content block.
            if "content" in quote and isinstance(quote["content"], list):
                text = quote["content"][0]["text"]
                quote = json.loads(text.splitlines()[1])
            receipt = pay_quote(quote, secret=get_secret(), payer=args.payer)
            print(json.dumps(receipt))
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
    except (PaymentError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
