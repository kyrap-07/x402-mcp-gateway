"""Hand-rolled MCP JSON-RPC dispatcher with an x402 payment gate.

Supports both protocol eras:
  - modern (2026-07-28): `server/discover` + per-request `_meta` envelope
  - legacy (2025-06-18): `initialize` + `notifications/initialized`

Every paid tool call follows the same loop:
  1. no receipt  -> return a 402 quote (as an MCP tool error result)
  2. receipt     -> verify HMAC/expiry/binding + replay + budget, then run the tool
  3. optional    -> hold a reservation (`x402/reserve`) and later settle or cancel it
"""

from __future__ import annotations

import json
import threading
from decimal import Decimal
from typing import Any

from gateway.ledger import Ledger, ReplayError
from gateway.reservations import ReservationError, ReservationStore
from gateway.pricing import (
    PaymentError,
    make_quote,
    parse_amount,
    quote_message,
    resource_hash,
    verify_receipt,
)
from gateway.tools import execute_tool, mcp_tool_definitions

MODERN_VERSION = "2026-07-28"
LEGACY_VERSION = "2025-06-18"
META_PREFIX = "io.modelcontextprotocol/"
SERVER_INFO = {"name": "x402-mcp-gateway", "version": "0.2.0"}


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
        reservations: ReservationStore | None = None,
    ) -> None:
        self.specs = specs
        self.secret = secret
        self.ledger = ledger
        self.budget = budget
        self.payer = payer
        self.reservations = reservations or ReservationStore(
            str(ledger.db_path.with_name("reservations.db"))
        )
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
        if not isinstance(params_meta, dict):
            params_meta = {}

        def control(key: str) -> Any:
            value = params_meta.get(f"x402/{key}")
            arg_key = f"_x402_{key}"
            if value is None and arg_key in arguments:
                value = arguments.pop(arg_key)
            return value

        cancel_id = control("cancel")
        settle_id = control("settle")
        reserve = bool(control("reserve"))
        raw_receipt = control("receipt")
        receipt: Any = raw_receipt
        if isinstance(receipt, str):
            try:
                receipt = json.loads(receipt)
            except ValueError:
                return self._tool_error("invalid x402 receipt JSON")

        if cancel_id:
            try:
                row = self.reservations.cancel(str(cancel_id))
            except ReservationError as exc:
                return self._tool_error(f"RESERVATION ERROR: {exc}")
            self.ledger.record("reservation_canceled", tool=row["tool"], amount=row["amount"],
                               reservation_id=cancel_id)
            return {
                "content": [{"type": "text", "text": f"Reservation {cancel_id} canceled; budget released."}],
                "_meta": {"x402/reservation": {**row, "status": "canceled"}},
            }

        if settle_id:
            try:
                row = self.reservations.get_active(str(settle_id))
            except ReservationError as exc:
                return self._tool_error(f"RESERVATION ERROR: {exc}")
            # Check binding before consuming the reservation, so a bad settle
            # attempt cannot burn the held budget.
            if row["tool"] != name or row["arguments_hash"] != resource_hash(name, arguments):
                return self._tool_error("RESERVATION ERROR: bound to a different tool or arguments")
            self.reservations.settle(str(settle_id))
            output = self._run_and_record(
                name, arguments,
                amount=row["amount"], asset=spec.asset,
                payer=self.payer, quote_id=row["quote_id"],
                reservation_id=settle_id,
            )
            return {
                "content": [{"type": "text", "text": output["content"][0]["text"]}],
                "_meta": {"x402/reservation": {**row, "status": "settled"}},
            } if "error" not in output else output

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
            available = self.budget - self.spent - self.reservations.reserved_total()
            if available < amount:
                self.ledger.record("budget_exceeded", tool=name, amount=verified["amount"])
                return self._tool_error("PAYMENT REJECTED: session budget exceeded")
        try:
            self.ledger.redeem(verified, payer=verified.get("payer", self.payer))
        except ReplayError as exc:
            self.ledger.record("replay_rejected", tool=name, reason=str(exc))
            return self._tool_error(f"PAYMENT REJECTED: {exc}")

        if reserve:
            try:
                reservation = self.reservations.create(verified)
            except ReservationError as exc:
                self.ledger.record("reservation_rejected", tool=name, reason=str(exc))
                return self._tool_error(f"PAYMENT REJECTED: {exc}")
            self.ledger.record("reservation_created", tool=name, amount=verified["amount"],
                               quote_id=verified["quote_id"], reservation_id=reservation["reservation_id"])
            return {
                "content": [{"type": "text", "text":
                    f"RESERVATION HELD: {reservation['reservation_id']} for {verified['amount']} {verified['asset']}. "
                    "Retry the same tool call with _meta['x402/settle'] (or arguments['_x402_settle']) "
                    "to execute, or 'x402/cancel' to release the budget."}],
                "_meta": {"x402/reservation": reservation},
            }

        return self._run_and_record(
            name, arguments,
            amount=verified["amount"], asset=verified["asset"],
            payer=verified.get("payer", self.payer), quote_id=verified["quote_id"],
        )

    def _run_and_record(
        self, name: str, arguments: dict[str, Any], *,
        amount: str, asset: str, payer: str, quote_id: str,
        reservation_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.spent += Decimal(str(amount))
        try:
            output = execute_tool(name, arguments)
        except Exception as exc:
            self.ledger.record("tool_error", tool=name, amount=amount, error=str(exc))
            return self._tool_error(f"tool failed: {exc}")
        self.ledger.record(
            "tool_paid",
            tool=name,
            amount=amount,
            asset=asset,
            payer=payer,
            quote_id=quote_id,
            **({"reservation_id": reservation_id} if reservation_id else {}),
        )
        return {"content": [{"type": "text", "text": output}]}
