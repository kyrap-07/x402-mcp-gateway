"""Hand-rolled MCP JSON-RPC dispatcher with an x402 payment gate.

Supports both protocol eras:
  - modern (2026-07-28): `server/discover` + per-request `_meta` envelope
  - legacy (2025-06-18): `initialize` + `notifications/initialized`

Every paid tool call follows the same loop:
  1. no receipt  -> return a 402 quote (as an MCP tool error result)
  2. receipt     -> verify HMAC/expiry/binding + replay + budget, then run the tool
"""

from __future__ import annotations

import threading
from decimal import Decimal
from typing import Any

from gateway.ledger import Ledger, ReplayError
from gateway.pricing import (
    PaymentError,
    make_quote,
    parse_amount,
    quote_message,
    verify_receipt,
)
from gateway.tools import execute_tool, mcp_tool_definitions

MODERN_VERSION = "2026-07-28"
LEGACY_VERSION = "2025-06-18"
META_PREFIX = "io.modelcontextprotocol/"
SERVER_INFO = {"name": "x402-mcp-gateway", "version": "0.1.0"}


class RPCError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class BudgetExceeded(Exception):
    pass


class Gateway:
    def __init__(
        self,
        specs: dict[str, Any],
        *,
        secret: str,
        ledger: Ledger,
        budget: Decimal = Decimal("10"),
        payer: str = "dev-client",
    ) -> None:
        self.specs = specs
        self.secret = secret
        self.ledger = ledger
        self.budget = budget
        self.payer = payer
        self.spent = Decimal("0")
        self._lock = threading.Lock()

    def dispatch(self, message: dict[str, Any], *, headers: dict[str, str] | None = None) -> dict | None:
        """Handle one JSON-RPC message. Returns None for notifications."""
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        method = message.get("method", "")
        rid = message.get("id")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if rid is None:
            # Notifications (notifications/initialized, etc.) have no response.
            return None

        try:
            self._check_headers(method, params, headers)
            result = self._route(method, params, headers)
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        except RPCError as exc:
            error: dict[str, Any] = {"code": exc.code, "message": exc.message}
            if exc.data is not None:
                error["data"] = exc.data
            return {"jsonrpc": "2.0", "id": rid, "error": error}

    def _check_headers(
        self, method: str, params: dict[str, Any], headers: dict[str, str]
    ) -> None:
        method_header = headers.get("mcp-method")
        if method_header and method_header != method:
            raise RPCError(-32020, "Bad Request: Mcp-Method header disagrees with body method")
        name_header = headers.get("mcp-name")
        if name_header and params.get("name") and name_header != str(params["name"]):
            raise RPCError(-32020, "Bad Request: Mcp-Name header disagrees with body name")

    def _route(self, method: str, params: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        if method == "server/discover":
            meta = params.get("_meta", {})
            if (
                not isinstance(meta, dict)
                or f"{META_PREFIX}clientInfo" not in meta
                or f"{META_PREFIX}clientCapabilities" not in meta
            ):
                raise RPCError(-32020, "Bad Request: Invalid _meta envelope (missing clientInfo/clientCapabilities)")
            return {
                "supportedVersions": [MODERN_VERSION],
                "capabilities": {"tools": {}},
                "_meta": {f"{META_PREFIX}serverInfo": SERVER_INFO},
            }
        if method == "initialize":
            return {
                "protocolVersion": LEGACY_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            }
        if method == "ping":
            return {}

        if headers.get("mcp-protocol-version") == MODERN_VERSION:
            meta = params.get("_meta", {})
            if (
                not isinstance(meta, dict)
                or meta.get(f"{META_PREFIX}protocolVersion") != MODERN_VERSION
                or f"{META_PREFIX}clientCapabilities" not in meta
            ):
                raise RPCError(-32020, "Bad Request: Invalid _meta envelope for 2026-07-28")

        if method == "tools/list":
            return {"tools": mcp_tool_definitions(self.specs)}
        if method == "tools/call":
            return self._call_tool(params)
        raise RPCError(-32601, f"Method not found: {method}")

    def _tool_error(self, text: str, **extra: Any) -> dict[str, Any]:
        return {
            "isError": True,
            "content": [{"type": "text", "text": text}],
            **extra,
        }

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or name not in self.specs:
            raise RPCError(-32602, f"Unknown tool: {name}")
        if not isinstance(arguments, dict):
            raise RPCError(-32602, "arguments must be an object")

        spec = self.specs[name]
        params_meta = params.get("_meta") or {}
        receipt = params_meta.get("x402/receipt") if isinstance(params_meta, dict) else None
        if receipt is None and "_x402_receipt" in arguments:
            raw = arguments.pop("_x402_receipt")
            if isinstance(raw, str):
                import json
                try:
                    receipt = json.loads(raw)
                except ValueError:
                    return self._tool_error("invalid x402 receipt JSON")
            else:
                receipt = raw

        if receipt is None:
            quote = make_quote(spec, arguments, secret=self.secret)
            self.ledger.record("quote", tool=name, amount=quote["amount"], quote_id=quote["quote_id"])
            return self._tool_error(quote_message(quote), _meta={"x402/quote": quote})

        try:
            verified = verify_receipt(
                receipt, spec=spec, arguments=arguments, secret=self.secret
            )
        except PaymentError as exc:
            self.ledger.record("receipt_rejected", tool=name, reason=str(exc))
            return self._tool_error(f"PAYMENT REJECTED: {exc}")

        amount = parse_amount(verified["amount"])
        with self._lock:
            if self.spent + amount > self.budget:
                self.ledger.record("budget_exceeded", tool=name, amount=verified["amount"])
                return self._tool_error("PAYMENT REJECTED: session budget exceeded")
            self.spent += amount
        try:
            self.ledger.redeem(verified, payer=verified.get("payer", self.payer))
        except ReplayError as exc:
            with self._lock:
                self.spent -= amount
            self.ledger.record("replay_rejected", tool=name, reason=str(exc))
            return self._tool_error(f"PAYMENT REJECTED: {exc}")

        try:
            output = execute_tool(name, arguments)
        except Exception as exc:
            self.ledger.record("tool_error", tool=name, amount=verified["amount"], error=str(exc))
            return self._tool_error(f"tool failed: {exc}")
        self.ledger.record(
            "tool_paid",
            tool=name,
            amount=verified["amount"],
            asset=verified["asset"],
            payer=verified.get("payer", self.payer),
            quote_id=verified["quote_id"],
        )
        return {"content": [{"type": "text", "text": output}]}
