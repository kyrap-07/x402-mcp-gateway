"""Live demo: cli-agent (project 6) pays for a tool on x402-mcp-gateway (project 7).

Requires both services running:
  - x402-mcp-gateway: py -3.14 main.py serve --transport http --port 3002
  - Ollama: ollama serve  (not strictly needed for the /mcp call demo below)
  - cli-agent installed (or run its main.py from the sibling project)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
AGENT = ROOT.parent / "cli-agent"
SECRET = os.getenv("X402_DEV_SECRET", "dev-secret-change-me")
URL = os.getenv("GATEWAY_URL", "http://127.0.0.1:3002/mcp")
META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "cross-project-demo", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
HEADERS = {
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2026-07-28",
    "Mcp-Method": "tools/call",
    "Mcp-Name": "demo__sum",
}


def main() -> int:
    args = {"numbers": [17, 25]}
    with httpx.Client(timeout=15) as client:
        first = client.post(
            URL,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "demo__sum", "arguments": args, "_meta": META}},
            headers=HEADERS,
        ).json()
        quote = json.loads(first["result"]["content"][0]["text"].splitlines()[1])
        print(f"1. Gateway quoted {quote['amount']} {quote['asset']} (quote_id={quote['quote_id'][:12]}...)")

        pay = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "pay", json.dumps(quote)],
            capture_output=True, text=True, env=dict(os.environ, X402_DEV_SECRET=SECRET),
            cwd=ROOT, check=True,
        )
        receipt = json.loads(pay.stdout)
        print("2. Client signed the HMAC receipt")

        # Now let cli-agent (project 6) make the paid call through its own MCP client.
        call = (
            '/mcp connect x402-gateway\n'
            '/mcp call demo__sum '
            + json.dumps({**args, "_x402_receipt": json.dumps(receipt)})
            + '\n/exit\n'
        )
        agent = subprocess.run(
            [sys.executable, "main.py", "--log", "0"],
            input=call, capture_output=True, text=True, cwd=AGENT, check=True,
        )
        print("3. cli-agent paid call:")
        for line in agent.stdout.splitlines():
            if "sum" in line or "connected to x402-gateway" in line:
                print("  ", line)

        assert '"sum": 42' in agent.stdout, agent.stdout
        print("CROSS-PROJECT DEMO OK (cli-agent -> x402-mcp-gateway -> 42)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
