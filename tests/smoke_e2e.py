"""End-to-end smoke: 402 quote -> dev payer -> verified paid tool call (stdio + HTTP)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("X402_DEV_SECRET", "smoke-secret")

from gateway.ledger import Ledger  # noqa: E402
from gateway.payer import pay_quote  # noqa: E402
from gateway.server import Gateway, MODERN_VERSION  # noqa: E402
from gateway.tools import load_catalog  # noqa: E402
from gateway.transport import serve_http  # noqa: E402

SECRET = os.environ["X402_DEV_SECRET"]


def modern_meta() -> dict:
    return {
        "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": "smoke", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def extract_quote(result: dict) -> dict:
    assert result["isError"] is True
    return json.loads(result["content"][0]["text"].splitlines()[1])


def test_stdio_loop(tmp: Path) -> None:
    env = dict(os.environ, X402_DEV_SECRET=SECRET)
    proc = subprocess.Popen(
        [sys.executable, "main.py", "serve", "--transport", "stdio",
         "--db", str(tmp / "stdio.db"), "--audit", str(tmp / "stdio.jsonl")],
        cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True, encoding="utf-8",
    )
    assert proc.stdin and proc.stdout

    def rpc(rid: int, method: str, params: dict | None = None) -> dict:
        payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    try:
        assert rpc(1, "initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]["name"] == "x402-mcp-gateway"
        tools = rpc(2, "tools/list")["result"]["tools"]
        assert any(t["name"] == "demo__sum" for t in tools)

        args = {"numbers": [17, 25]}
        quote = extract_quote(rpc(3, "tools/call", {"name": "demo__sum", "arguments": args})["result"])
        assert quote["status"] == 402 and quote["amount"] == "0.0025"
        receipt = pay_quote(quote, secret=SECRET)
        paid = rpc(4, "tools/call", {"name": "demo__sum", "arguments": args,
                                     "_meta": {"x402/receipt": receipt}})["result"]
        assert paid["content"][0]["text"] == '{"sum": 42}'

        # Replaying the same receipt must fail.
        replay = rpc(5, "tools/call", {"name": "demo__sum", "arguments": args,
                                       "_meta": {"x402/receipt": receipt}})["result"]
        assert replay["isError"] is True and "already redeemed" in replay["content"][0]["text"]
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)

    events = [json.loads(l)["event"] for l in (tmp / "stdio.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events == ["quote", "tool_paid", "replay_rejected"]


def test_http_and_cli_pay_loop(tmp: Path) -> None:
    ledger = Ledger(tmp / "http.db", tmp / "http.jsonl")
    gw = Gateway(load_catalog(ROOT / "config" / "tools.json"),
                 secret=SECRET, ledger=ledger, budget=Decimal("10"))
    server = serve_http(gw, "127.0.0.1", 0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            headers = {
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": MODERN_VERSION,
            }
            discover = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": modern_meta()}},
                headers={**headers, "Mcp-Method": "server/discover"},
            ).json()
            assert discover["result"]["supportedVersions"] == [MODERN_VERSION]

            args = {"text": "paid via http"}
            first = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                      "params": {"name": "demo__echo", "arguments": args, "_meta": modern_meta()}},
                headers={**headers, "Mcp-Method": "tools/call", "Mcp-Name": "demo__echo"},
            ).json()
            quote = extract_quote(first["result"])

            # Use the shipped CLI payer to turn the quote into a receipt.
            pay = subprocess.run(
                [sys.executable, "main.py", "pay", "-"],
                input=json.dumps(quote), text=True, capture_output=True,
                cwd=ROOT, env=dict(os.environ, X402_DEV_SECRET=SECRET), timeout=15,
            )
            assert pay.returncode == 0, pay.stderr
            receipt = json.loads(pay.stdout)

            second = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                      "params": {"name": "demo__echo", "arguments": args,
                                 "_meta": {**modern_meta(), "x402/receipt": receipt}}},
                headers={**headers, "Mcp-Method": "tools/call", "Mcp-Name": "demo__echo"},
            ).json()
            assert second["result"]["content"][0]["text"] == "paid via http"
    finally:
        server.shutdown()
        server.server_close()
        gw.reservations.close()
        ledger.close()

    events = [json.loads(l)["event"] for l in (tmp / "http.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events == ["quote", "tool_paid"]


def test_sse_and_reservation_loop(tmp: Path) -> None:
    ledger = Ledger(tmp / "sse.db", tmp / "sse.jsonl")
    gw = Gateway(load_catalog(ROOT / "config" / "tools.json"),
                 secret=SECRET, ledger=ledger, budget=Decimal("10"))
    server = serve_http(gw, "127.0.0.1", 0, sse=True)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def rpc(rid: int, method: str, params: dict, name: str | None = None) -> dict:
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MODERN_VERSION,
            "Mcp-Method": method,
        }
        if name:
            headers["Mcp-Name"] = name
        resp = httpx.post(
            f"http://127.0.0.1:{port}/mcp",
            json={"jsonrpc": "2.0", "id": rid, "method": method,
                  "params": {**params, "_meta": {**modern_meta(), **params.get("_meta", {})}}},
            headers=headers, timeout=10,
        )
        assert "text/event-stream" in resp.headers["content-type"]
        lines = resp.text.splitlines()
        assert lines[0] == "event: message"
        return json.loads(lines[1][len("data: "):])

    try:
        args = {"numbers": [17, 25]}
        quote = extract_quote(rpc(1, "tools/call", {"name": "demo__sum", "arguments": args}, "demo__sum")["result"])
        receipt = pay_quote(quote, secret=SECRET)

        held = rpc(2, "tools/call", {
            "name": "demo__sum", "arguments": args,
            "_meta": {"x402/receipt": receipt, "x402/reserve": True},
        }, "demo__sum")["result"]
        rid = held["_meta"]["x402/reservation"]["reservation_id"]
        assert gw.reservations.reserved_total() == Decimal("0.0025")

        settled = rpc(3, "tools/call", {
            "name": "demo__sum", "arguments": args,
            "_meta": {"x402/settle": rid},
        }, "demo__sum")["result"]
        assert settled["content"][0]["text"] == '{"sum": 42}'

        # Cancel path: hold another receipt, then release the budget.
        args2 = {"text": "cancel"}
        quote2 = extract_quote(rpc(4, "tools/call", {"name": "demo__echo", "arguments": args2}, "demo__echo")["result"])
        held2 = rpc(5, "tools/call", {
            "name": "demo__echo", "arguments": args2,
            "_meta": {"x402/receipt": pay_quote(quote2, secret=SECRET), "x402/reserve": True},
        }, "demo__echo")["result"]
        rid2 = held2["_meta"]["x402/reservation"]["reservation_id"]
        canceled = rpc(6, "tools/call", {
            "name": "demo__echo", "arguments": args2,
            "_meta": {"x402/cancel": rid2},
        }, "demo__echo")["result"]
        assert "canceled" in canceled["content"][0]["text"]
        assert gw.reservations.reserved_total() == 0
    finally:
        server.shutdown()
        server.server_close()
        gw.reservations.close()
        ledger.close()

    events = [json.loads(l)["event"] for l in (tmp / "sse.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events == ["quote", "reservation_created", "tool_paid", "quote",
                      "reservation_created", "reservation_canceled"]


def test_x402_headers_and_authenticated_payer(tmp: Path) -> None:
    """Full HTTP wire-format loop + authenticated client-keys facilitator."""
    from gateway.facilitator import ClientKeyFacilitator, decode_payment_required

    clients = {"alice": "alice-key", "bob": "bob-key"}
    ledger = Ledger(tmp / "headers.db", tmp / "headers.jsonl")
    gw = Gateway(load_catalog(ROOT / "config" / "tools.json"),
                 secret=SECRET, ledger=ledger,
                 facilitator=ClientKeyFacilitator(clients))
    server = serve_http(gw, "127.0.0.1", 0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    args = {"numbers": [17, 25]}
    base_headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN_VERSION,
        "Mcp-Method": "tools/call",
        "Mcp-Name": "demo__sum",
        "X-Client-Id": "alice",
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "demo__sum", "arguments": args, "_meta": modern_meta()}}
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            first = client.post("/mcp", json=body, headers=base_headers)
            assert "PAYMENT-REQUIRED" in first.headers
            quote = decode_payment_required(first.headers["PAYMENT-REQUIRED"])
            assert quote["client_id"] == "alice"

            pay = subprocess.run(
                [sys.executable, "main.py", "pay", first.headers["PAYMENT-REQUIRED"],
                 "--client-id", "alice", "--client-secret", clients["alice"], "--header"],
                cwd=ROOT, capture_output=True, text=True, timeout=15,
            )
            assert pay.returncode == 0, pay.stderr

            second = client.post(
                "/mcp", json={**body, "id": 2},
                headers={**base_headers, "PAYMENT-SIGNATURE": pay.stdout.strip()},
            )
            assert second.json()["result"]["content"][0]["text"] == '{"sum": 42}'
            assert "PAYMENT-RESPONSE" in second.headers
    finally:
        server.shutdown()
        server.server_close()
        gw.reservations.close()
        ledger.close()
    assert gw.ledger.entries()[-1]["payer"] == "alice"
    assert gw.ledger.entries()[-1]["scheme"] == "client-key"


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        test_stdio_loop(Path(d))
        test_http_and_cli_pay_loop(Path(d))
        test_sse_and_reservation_loop(Path(d))
        test_x402_headers_and_authenticated_payer(Path(d))
    print("E2E SMOKE OK (402 quote -> pay -> tool, reserve -> settle/cancel, "
          "stdio + HTTP + SSE, x402 headers + authenticated payer)")
