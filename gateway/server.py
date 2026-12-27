"""Hand-rolled MCP JSON-RPC dispatcher with an x402 payment gate.

Supports both protocol eras:
  - modern (2026-07-28): `server/discover` + per-request `_meta` envelope
  - legacy (2025-06-18): `initialize` + `notifications/initialized`

Every paid tool call follows the same loop:
  1. no receipt  -> return a 402 quote (as an MCP tool error result)
  2. receipt     -> facilitator verify + replay + budget, then settle + run tool
  3. optional    -> hold a reservation (`x402/reserve`) and later settle or cancel it

Payment schemes are pluggable via a `PaymentFacilitator`: shared-secret dev HMAC,
per-client keys (authenticated payers), or a remote facilitator over HTTP.
"""

from __future__ import annotations

import base64
import json
import threading
from decimal import Decimal
from typing import Any

from gateway.facilitator import (
    DevFacilitator,
    FacilitatorError,
    PaymentFacilitator,
    encode_payment_required,
    encode_payment_signature,
)
from gateway.ledger import Ledger, ReplayError
from gateway.reservations import ReservationError, ReservationStore
from gateway.pricing import (
    canonical_json,
    make_quote,
    parse_amount,
    quote_message,
    resource_hash,
)
from gateway.tools import execute_tool, mcp_tool_definitions

MODERN_VERSION = "2026-07-28"
LEGACY_VERSION = "2025-06-18"
META_PREFIX = "io.modelcontextprotocol/"
SERVER_INFO = {"name": "x402-mcp-gateway", "version": "0.3.0"}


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
        facilitator: PaymentFacilitator | None = None,
    ) -> None:
        self.specs = specs
        self.secret = secret
        self.ledger = ledger
        self.budget = budget
        self.payer = payer
        self.facilitator: PaymentFacilitator = facilitator or DevFacilitator(secret)
        self.reservations = reservations or ReservationStore(
            str(ledger.db_path.with_name("reservations.db"))
        )
        self.spent = Decimal("0")
        self._lock = threading.Lock()

    def dispatch(
        self,
        message: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        response_headers: dict[str, str] | None = None,
    ) -> dict | None:
        """Handle one JSON-RPC message. Returns None for notifications."""
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        response_headers = response_headers if response_headers is not None else {}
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
            result = self._route(method, params, headers, response_headers)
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
        client_header = headers.get("x-client-id")
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        client_meta = meta.get("x402/client_id")
        if client_header and client_meta and client_header != str(client_meta):
            raise RPCError(-32020, "Bad Request: X-Client-Id header disagrees with _meta client_id")

    def _route(
        self,
        method: str,
        params: dict[str, Any],
        headers: dict[str, str],
        response_headers: dict[str, str],
    ) -> dict[str, Any]:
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
            return self._call_tool(params, headers, response_headers)
        raise RPCError(-32601, f"Method not found: {method}")

    def _tool_error(self, text: str, **extra: Any) -> dict[str, Any]:
        return {
            "isError": True,
            "content": [{"type": "text", "text": text}],
            **extra,
        }

    def _call_tool(
        self,
        params: dict[str, Any],
        headers: dict[str, str],
        response_headers: dict[str, str],
    ) -> dict[str, Any]:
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
        client_id = control("client_id") or headers.get("x-client-id")
        raw_receipt = control("receipt")
        receipt: Any = raw_receipt
        if isinstance(receipt, str):
            if not receipt.lstrip().startswith("{"):
                from gateway.facilitator import decode_payment_signature
                try:
                    receipt = decode_payment_signature(receipt)
                except FacilitatorError as exc:
                    return self._tool_error(str(exc))
            else:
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
                receipt=json.loads(row["receipt_json"]),
                amount=row["amount"], asset=spec.asset,
                payer=self.payer, quote_id=row["quote_id"],
                reservation_id=settle_id, response_headers=response_headers,
            )
            return {
                "content": [{"type": "text", "text": output["content"][0]["text"]}],
                "_meta": {
                    "x402/reservation": {**row, "status": "settled"},
                    **output.get("_meta", {}),
                },
            } if "isError" not in output else output

        if receipt is None:
            try:
                quote_secret = self.facilitator.quote_secret(client_id)
            except FacilitatorError as exc:
                self.ledger.record("quote_rejected", tool=name, reason=str(exc))
                return self._tool_error(f"PAYMENT REJECTED: {exc}")
            quote = make_quote(spec, arguments, secret=quote_secret, client_id=client_id)
            self.ledger.record("quote", tool=name, amount=quote["amount"],
                               quote_id=quote["quote_id"], client_id=client_id or "anonymous")
            response_headers["PAYMENT-REQUIRED"] = encode_payment_required(quote)
            return self._tool_error(quote_message(quote), _meta={"x402/quote": quote})

        try:
            verified = self.facilitator.verify(
                receipt, spec=spec, arguments=arguments, client_id=client_id
            )
        except FacilitatorError as exc:
            self.ledger.record("receipt_rejected", tool=name, reason=str(exc))
            return self._tool_error(f"PAYMENT REJECTED: {exc}")

        amount = parse_amount(verified["amount"])
        with self._lock:
            available = self.budget - self.spent - self.reservations.reserved_total()
            if available < amount:
                self.ledger.record("budget_exceeded", tool=name, amount=verified["amount"])
                return self._tool_error("PAYMENT REJECTED: session budget exceeded")
        try:
            self.ledger.redeem(
                verified, payer=str(verified.get("client_id") or verified.get("payer") or self.payer)
            )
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
            receipt=verified,
            amount=verified["amount"], asset=verified["asset"],
            payer=str(verified.get("client_id") or verified.get("payer") or self.payer),
            quote_id=verified["quote_id"],
            response_headers=response_headers,
        )

    def _run_and_record(
        self, name: str, arguments: dict[str, Any], *,
        receipt: dict[str, Any],
        amount: str, asset: str, payer: str, quote_id: str,
        reservation_id: str | None = None,
        response_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        response_headers = response_headers if response_headers is not None else {}
        try:
            settlement = self.facilitator.settle(receipt)
        except FacilitatorError as exc:
            self.ledger.record("settlement_failed", tool=name, amount=amount, reason=str(exc))
            return self._tool_error(f"PAYMENT REJECTED: settlement failed: {exc}")
        with self._lock:
            self.spent += Decimal(str(amount))
        try:
            output = execute_tool(name, arguments)
        except Exception as exc:
            self.ledger.record("tool_error", tool=name, amount=amount, error=str(exc))
            return self._tool_error(f"tool failed: {exc}")
        response_headers["PAYMENT-RESPONSE"] = base64.b64encode(
            canonical_json(settlement).encode("utf-8")
        ).decode("ascii")
        self.ledger.record(
            "tool_paid",
            tool=name,
            amount=amount,
            asset=asset,
            payer=payer,
            quote_id=quote_id,
            scheme=self.facilitator.scheme,
            **({"reservation_id": reservation_id} if reservation_id else {}),
        )
        return {
            "content": [{"type": "text", "text": output}],
            "_meta": {"x402/settlement": settlement},
        }
