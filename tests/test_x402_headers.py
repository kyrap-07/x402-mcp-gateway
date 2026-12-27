"""PAYMENT-REQUIRED / PAYMENT-SIGNATURE headers and authenticated payers over HTTP."""

import base64
import json
import subprocess
import sys
import threading
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from gateway.facilitator import (
    ClientKeyFacilitator,
    decode_payment_required,
    decode_payment_signature,
    encode_payment_signature,
)
from gateway.ledger import Ledger
from gateway.payer import pay_quote
from gateway.server import Gateway, MODERN_VERSION
from gateway.tools import load_catalog
from gateway.transport import serve_http

ROOT = Path(__file__).resolve().parent.parent
SECRET = "test-secret"
CLIENTS = {"alice": "alice-key", "bob": "bob-key"}


def modern_meta():
    return {
        "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": "header-test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def post(client, rid, params, *, headers=None):
    base = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN_VERSION,
        "Mcp-Method": "tools/call",
        "Mcp-Name": params["name"],
    }
    body = {**params, "_meta": {**modern_meta(), **params.get("_meta", {})}}
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": body},
        headers={**base, **(headers or {})},
    )


@pytest.fixture
def http_gateway(tmp_path):
    ledger = Ledger(tmp_path / "db.sqlite", tmp_path / "audit.jsonl")
    gw = Gateway(load_catalog(ROOT / "config" / "tools.json"),
                 secret=SECRET, ledger=ledger, budget=Decimal("10"))
    server = serve_http(gw, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield gw, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        gw.reservations.close()
        ledger.close()


def test_quote_and_payment_signature_headers(http_gateway):
    gw, base = http_gateway
    args = {"numbers": [17, 25]}
    with httpx.Client(base_url=base, timeout=10) as client:
        first = post(client, 1, {"name": "demo__sum", "arguments": args})
        assert first.status_code == 200
        assert "PAYMENT-REQUIRED" in first.headers
        quote = decode_payment_required(first.headers["PAYMENT-REQUIRED"])
        assert quote["status"] == 402 and quote["amount"] == "0.0025"
        assert first.json()["result"]["_meta"]["x402/quote"] == quote

        # Feed the header straight into the shipped CLI payer (--header mode).
        pay = subprocess.run(
            [sys.executable, "main.py", "pay", first.headers["PAYMENT-REQUIRED"], "--header"],
            cwd=ROOT, capture_output=True, text=True,
            env={"X402_DEV_SECRET": SECRET, "PATH": __import__("os").environ["PATH"]}, timeout=15,
        )
        assert pay.returncode == 0, pay.stderr
        sig_header = pay.stdout.strip()
        assert decode_payment_signature(sig_header) == pay_quote(quote, secret=SECRET)

        second = post(client, 2, {"name": "demo__sum", "arguments": args},
                      headers={"PAYMENT-SIGNATURE": sig_header})
        result = second.json()["result"]
        assert result["content"][0]["text"] == '{"sum": 42}'
        assert "PAYMENT-RESPONSE" in second.headers
        settlement = json.loads(base64.b64decode(second.headers["PAYMENT-RESPONSE"]))
        assert settlement["scheme"] == "dev-hmac" and settlement["settled"] is True
        assert result["_meta"]["x402/settlement"] == settlement
        assert gw.ledger.entries()[-1]["scheme"] == "dev-hmac"


def test_malformed_payment_signature_header(http_gateway):
    _, base = http_gateway
    with httpx.Client(base_url=base, timeout=10) as client:
        res = post(client, 1, {"name": "demo__echo", "arguments": {"text": "x"}},
                   headers={"PAYMENT-SIGNATURE": "garbage"}).json()["result"]
        assert res["isError"] is True
        assert "invalid PAYMENT-SIGNATURE" in res["content"][0]["text"]


@pytest.fixture
def client_key_http(tmp_path):
    ledger = Ledger(tmp_path / "auth.sqlite", tmp_path / "auth.jsonl")
    fac = ClientKeyFacilitator(CLIENTS)
    gw = Gateway(load_catalog(ROOT / "config" / "tools.json"),
                 secret="unused", ledger=ledger, facilitator=fac)
    server = serve_http(gw, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield gw, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        gw.reservations.close()
        ledger.close()


def test_authenticated_payer_header_flow(client_key_http):
    gw, base = client_key_http
    args = {"text": "hi alice"}
    with httpx.Client(base_url=base, timeout=10) as client:
        # Anonymous quote is refused in client-keys mode.
        denied = post(client, 1, {"name": "demo__echo", "arguments": args}).json()["result"]
        assert denied["isError"] is True and "unknown or missing client_id" in denied["content"][0]["text"]

        first = post(client, 2, {"name": "demo__echo", "arguments": args},
                     headers={"X-Client-Id": "alice"})
        assert "PAYMENT-REQUIRED" in first.headers
        quote = decode_payment_required(first.headers["PAYMENT-REQUIRED"])
        assert quote["client_id"] == "alice"

        # Alice pays via CLI using her own key.
        pay = subprocess.run(
            [sys.executable, "main.py", "pay", first.headers["PAYMENT-REQUIRED"],
             "--client-id", "alice", "--client-secret", CLIENTS["alice"], "--header"],
            cwd=ROOT, capture_output=True, text=True, timeout=15,
        )
        assert pay.returncode == 0, pay.stderr

        ok = post(client, 3, {"name": "demo__echo", "arguments": args},
                  headers={"X-Client-Id": "alice", "PAYMENT-SIGNATURE": pay.stdout.strip()})
        assert ok.json()["result"]["content"][0]["text"] == "hi alice"
        assert gw.ledger.entries()[-1]["payer"] == "alice"

        # Bob replaying Alice's receipt fails the identity binding.
        replay = post(client, 4, {"name": "demo__echo", "arguments": args},
                      headers={"X-Client-Id": "bob", "PAYMENT-SIGNATURE": pay.stdout.strip()})
        assert replay.json()["result"]["isError"] is True


def test_client_id_header_and_meta_disagreement_rejected(client_key_http):
    _, base = client_key_http
    with httpx.Client(base_url=base, timeout=10) as client:
        res = post(client, 1, {"name": "demo__echo", "arguments": {"text": "x"},
                               "_meta": {"x402/client_id": "bob"}},
                   headers={"X-Client-Id": "alice"}).json()
        assert res["error"]["code"] == -32020
