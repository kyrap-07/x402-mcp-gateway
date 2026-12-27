"""MCP dispatch, dual-era negotiation, and the x402 payment gate."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from gateway.ledger import Ledger
from gateway.payer import pay_quote
from gateway.pricing import make_quote
from gateway.server import Gateway, LEGACY_VERSION, META_PREFIX, MODERN_VERSION
from gateway.tools import load_catalog

ROOT = Path(__file__).resolve().parent.parent
SECRET = "test-secret"


def modern_meta() -> dict:
    return {
        f"{META_PREFIX}protocolVersion": MODERN_VERSION,
        f"{META_PREFIX}clientInfo": {"name": "test-client", "version": "1.0"},
        f"{META_PREFIX}clientCapabilities": {},
    }


@pytest.fixture
def gateway(tmp_path):
    specs = load_catalog(ROOT / "config" / "tools.json")
    ledger = Ledger(tmp_path / "redeemed.db", tmp_path / "audit.jsonl")
    gw = Gateway(specs, secret=SECRET, ledger=ledger, budget=Decimal("0.01"))
    yield gw
    ledger.close()


def call(gw, rid, method, params=None, headers=None):
    return gw.dispatch({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, headers=headers)


def modern_headers(method: str, name: str | None = None) -> dict[str, str]:
    h = {"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": method}
    if name:
        h["Mcp-Name"] = name
    return h


def test_modern_discover_and_tools_list(gateway):
    res = call(gateway, 1, "server/discover", {"_meta": modern_meta()}, modern_headers("server/discover"))["result"]
    assert res["supportedVersions"] == [MODERN_VERSION]
    assert res["_meta"][f"{META_PREFIX}serverInfo"]["name"] == "x402-mcp-gateway"

    tools = call(gateway, 2, "tools/list", {"_meta": modern_meta()}, modern_headers("tools/list"))["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"demo__echo", "demo__sum", "demo__uppercase", "web__fetch"} <= names
    assert "0.0025 USDC" in next(t["description"] for t in tools if t["name"] == "demo__sum")


def test_legacy_initialize_and_ping(gateway):
    res = call(gateway, 1, "initialize", {
        "protocolVersion": LEGACY_VERSION, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}
    })["result"]
    assert res["protocolVersion"] == LEGACY_VERSION
    assert call(gateway, 2, "ping")["result"] == {}
    assert call(gateway, None, "notifications/initialized") is None


def test_modern_requires_meta_envelope(gateway):
    resp = call(gateway, 1, "tools/list", {}, modern_headers("tools/list"))
    assert resp["error"]["code"] == -32020


def test_header_method_mismatch_rejected(gateway):
    resp = call(gateway, 1, "tools/list", {"_meta": modern_meta()}, modern_headers("tools/call"))
    assert resp["error"]["code"] == -32020


def test_header_name_mismatch_rejected(gateway):
    resp = call(
        gateway, 1, "tools/call", {"name": "demo__sum", "arguments": {"numbers": [1]}, "_meta": modern_meta()},
        modern_headers("tools/call", "demo__echo"),
    )
    assert resp["error"]["code"] == -32020


def test_unknown_method_and_unknown_tool(gateway):
    assert call(gateway, 1, "bogus/method")["error"]["code"] == -32601
    resp = call(gateway, 2, "tools/call", {"name": "nope", "arguments": {}})
    assert resp["error"]["code"] == -32602


def test_pay_per_tool_loop_via_meta(gateway):
    args = {"numbers": [17, 25]}
    first = call(gateway, 1, "tools/call", {"name": "demo__sum", "arguments": args})
    assert "error" not in first
    result = first["result"]
    assert result["isError"] is True
    quote = json.loads(result["content"][0]["text"].splitlines()[1])
    assert quote["status"] == 402
    assert result["_meta"]["x402/quote"] == quote

    receipt = pay_quote(quote, secret=SECRET)
    second = call(
        gateway, 2, "tools/call",
        {"name": "demo__sum", "arguments": args, "_meta": {"x402/receipt": receipt}},
    )
    assert second["result"]["content"][0]["text"] == '{"sum": 42}'
    events = [e["event"] for e in gateway.ledger.entries()]
    assert events == ["quote", "tool_paid"]


def test_pay_per_tool_loop_via_argument(gateway):
    args = {"text": "hello"}
    quote = json.loads(
        call(gateway, 1, "tools/call", {"name": "demo__echo", "arguments": args})["result"]["content"][0]["text"]
        .splitlines()[1]
    )
    receipt = pay_quote(quote, secret=SECRET)
    result = call(
        gateway, 2, "tools/call",
        {"name": "demo__echo", "arguments": {**args, "_x402_receipt": json.dumps(receipt)}},
    )["result"]
    assert "error" not in result
    assert result["content"][0]["text"] == "hello"


def test_tampered_receipt_rejected(gateway):
    args = {"text": "hello"}
    quote = json.loads(
        call(gateway, 1, "tools/call", {"name": "demo__echo", "arguments": args})["result"]["content"][0]["text"]
        .splitlines()[1]
    )
    receipt = pay_quote(quote, secret=SECRET)
    receipt["amount"] = "0.0001"
    result = call(
        gateway, 2, "tools/call",
        {"name": "demo__echo", "arguments": args, "_meta": {"x402/receipt": receipt}},
    )["result"]
    assert result["isError"] is True
    assert "PAYMENT REJECTED" in result["content"][0]["text"]


def test_replay_rejected(gateway):
    args = {"text": "hi"}
    quote = json.loads(
        call(gateway, 1, "tools/call", {"name": "demo__echo", "arguments": args})["result"]["content"][0]["text"]
        .splitlines()[1]
    )
    receipt = pay_quote(quote, secret=SECRET)
    params = {"name": "demo__echo", "arguments": args, "_meta": {"x402/receipt": receipt}}
    assert "error" not in call(gateway, 2, "tools/call", params)
    replay = call(gateway, 3, "tools/call", params)["result"]
    assert replay["isError"] is True
    assert "already redeemed" in replay["content"][0]["text"]


def test_budget_exceeded(gateway):
    args = {"text": "hi"}
    # 4 * 0.001 = 0.004 <= 0.01, 5th exceeds budget? no — use web__fetch priced 0.01
    quote = json.loads(
        call(gateway, 1, "tools/call", {"name": "web__fetch", "arguments": {"url": "https://example.com"}})
        ["result"]["content"][0]["text"].splitlines()[1]
    )
    # Spend 0.001 first so 0.01 total exceeds the 0.01 cap
    q2 = json.loads(
        call(gateway, 2, "tools/call", {"name": "demo__echo", "arguments": args})
        ["result"]["content"][0]["text"].splitlines()[1]
    )
    call(gateway, 3, "tools/call", {"name": "demo__echo", "arguments": args,
                                   "_meta": {"x402/receipt": pay_quote(q2, secret=SECRET)}})
    res = call(gateway, 4, "tools/call", {"name": "web__fetch", "arguments": {"url": "https://example.com"},
                                          "_meta": {"x402/receipt": pay_quote(quote, secret=SECRET)}})["result"]
    assert res["isError"] is True
    assert "budget exceeded" in res["content"][0]["text"]


def test_tool_validation_error(gateway):
    args = {"numbers": ["not-a-number"]}
    quote = json.loads(
        call(gateway, 1, "tools/call", {"name": "demo__sum", "arguments": args})["result"]["content"][0]["text"]
        .splitlines()[1]
    )
    res = call(gateway, 2, "tools/call", {"name": "demo__sum", "arguments": args,
                                          "_meta": {"x402/receipt": pay_quote(quote, secret=SECRET)}})["result"]
    assert res["isError"] is True
    assert "tool failed" in res["content"][0]["text"]


def test_invalid_receipt_json_argument(gateway):
    res = call(gateway, 1, "tools/call", {"name": "demo__echo", "arguments": {"text": "x", "_x402_receipt": "{bad"}})
    assert "invalid x402 receipt JSON" in res["result"]["content"][0]["text"]
