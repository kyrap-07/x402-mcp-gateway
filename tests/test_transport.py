"""Stdio and Streamable HTTP transport tests."""

import io
import json
import threading
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from gateway.ledger import Ledger
from gateway.server import Gateway, MODERN_VERSION
from gateway.tools import load_catalog
from gateway.transport import handle_line, serve_http, serve_stdio

ROOT = Path(__file__).resolve().parent.parent
SECRET = "test-secret"


@pytest.fixture
def gateway(tmp_path):
    specs = load_catalog(ROOT / "config" / "tools.json")
    ledger = Ledger(tmp_path / "db.sqlite", tmp_path / "audit.jsonl")
    gw = Gateway(specs, secret=SECRET, ledger=ledger, budget=Decimal("10"))
    yield gw
    ledger.close()


def test_stdio_line_handling(gateway):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    resp = handle_line(gateway, (json.dumps(msg) + "\n").encode())
    assert resp["result"]["protocolVersion"] == "2025-06-18"
    assert handle_line(gateway, b"not json")["error"]["code"] == -32700
    assert handle_line(gateway, b"[]")["error"]["code"] == -32600


def test_serve_stdio_reads_lines(gateway):
    msg = {"jsonrpc": "2.0", "id": 7, "method": "ping"}
    stdin = io.BytesIO((json.dumps(msg) + "\n").encode())
    stdout = io.BytesIO()
    serve_stdio(gateway, stdin, stdout)
    assert json.loads(stdout.getvalue().decode())["id"] == 7


def test_http_transport_modern_and_legacy(gateway):
    server = serve_http(gateway, "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            assert client.get("/health").json()["status"] == "ok"
            assert client.get("/mcp").status_code == 405
            assert client.post("/other", json={}).status_code == 404

            meta = {
                "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }
            discover = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}},
                headers={"Accept": "application/json, text/event-stream",
                         "MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "server/discover"},
            )
            assert discover.status_code == 200
            assert discover.headers["MCP-Protocol-Version"] == MODERN_VERSION
            assert "Mcp-Session-Id" in discover.headers
            assert discover.json()["result"]["supportedVersions"] == [MODERN_VERSION]

            # Header mismatch rejected like the reference server.
            mismatch = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": meta}},
                headers={"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "ping"},
            )
            assert mismatch.json()["error"]["code"] == -32020

            # Notification returns 202 with no body.
            note = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            assert note.status_code == 202
    finally:
        server.shutdown()
        server.server_close()


def test_http_sse_frames(gateway):
    server = serve_http(gateway, "127.0.0.1", 0, sse=True)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            resp = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 9, "method": "ping"},
                headers={"Accept": "application/json, text/event-stream", "Mcp-Method": "ping"},
            )
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            assert resp.headers["cache-control"] == "no-cache"
            lines = resp.text.splitlines()
            assert lines[0] == "event: message"
            assert json.loads(lines[1][len("data: "):]) == {"jsonrpc": "2.0", "id": 9, "result": {}}

            # Without Accept: text/event-stream, the same server replies JSON.
            plain = client.post("/mcp", json={"jsonrpc": "2.0", "id": 10, "method": "ping"})
            assert "application/json" in plain.headers["content-type"]
            assert plain.json()["id"] == 10
    finally:
        server.shutdown()
        server.server_close()
