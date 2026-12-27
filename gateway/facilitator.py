"""Payment schemes, x402 wire headers, and facilitator adapters.

Three modes share the same quote -> receipt -> settlement flow:
  - `dev`: shared `X402_DEV_SECRET` HMAC (learning default, backward compatible)
  - `client-keys`: each authenticated client has its own key; quotes and receipts
    are bound to `client_id`, so one client cannot redeem another client's payment
  - `remote`: hand-rolled HTTP calls to an external x402 facilitator's
    `/verify` and `/settle` endpoints (no x402 SDK)

The HTTP wire format matches the rest of the learning series:
  - `PAYMENT-REQUIRED`: base64 JSON with `x402Version: 1` and an `accepts` array
  - `PAYMENT-SIGNATURE`: `<base64 JSON receipt>.<hex signature>`
"""

from __future__ import annotations

import base64
import hmac
import json
from pathlib import Path
from typing import Any, Protocol

import httpx

from gateway.pricing import (
    DEFAULT_ASSET,
    PaymentError,
    canonical_json,
    resource_hash,
    verify_receipt,
)

X402_VERSION = 1
DEMO_NETWORK = "eip155:84532"


class FacilitatorError(Exception):
    """Verification or settlement failed."""


class PaymentFacilitator(Protocol):
    scheme: str

    def quote_secret(self, client_id: str | None = None) -> str: ...

    def verify(
        self,
        receipt: dict[str, Any],
        *,
        spec: Any,
        arguments: dict[str, Any],
        client_id: str | None = None,
    ) -> dict[str, Any]: ...

    def settle(self, receipt: dict[str, Any]) -> dict[str, Any]: ...


def encode_payment_required(quote: dict[str, Any]) -> str:
    """Wrap a gateway quote in the x402 PAYMENT-REQUIRED header format."""
    body = {
        "x402Version": X402_VERSION,
        "error": "Payment required",
        "accepts": [{
            "scheme": "exact",
            "network": DEMO_NETWORK,
            "maxAmountRequired": quote["amount"],
            "resource": quote["arguments_hash"],
            "description": f"MCP tool call: {quote['tool']}",
            "payTo": quote["payee"],
            "asset": quote["asset"],
        }],
        "quote": quote,
    }
    return base64.b64encode(canonical_json(body).encode("utf-8")).decode("ascii")


def decode_payment_required(header: str) -> dict[str, Any]:
    try:
        body = json.loads(base64.b64decode(header, validate=True).decode("utf-8"))
        return body["quote"]
    except (ValueError, KeyError, TypeError) as exc:
        raise FacilitatorError("invalid PAYMENT-REQUIRED header") from exc


def encode_payment_signature(receipt: dict[str, Any]) -> str:
    """Encode a receipt as `<base64 JSON>.<hex signature>`."""
    payload = base64.b64encode(canonical_json(receipt).encode("utf-8")).decode("ascii")
    return f"{payload}.{receipt['signature']}"


def decode_payment_signature(header: str) -> dict[str, Any]:
    try:
        payload_b64, sig_hex = header.split(".", 1)
        receipt = json.loads(base64.b64decode(payload_b64, validate=True).decode("utf-8"))
        if not isinstance(receipt, dict) or not hmac.compare_digest(str(receipt.get("signature", "")), sig_hex):
            raise ValueError("signature mismatch")
        return receipt
    except (ValueError, TypeError) as exc:
        raise FacilitatorError("invalid PAYMENT-SIGNATURE header") from exc


class DevFacilitator:
    """Shared-secret HMAC scheme used in the local learning setup."""

    scheme = "dev-hmac"

    def __init__(self, secret: str) -> None:
        self.secret = secret

    def quote_secret(self, client_id: str | None = None) -> str:
        return self.secret

    def verify(
        self,
        receipt: dict[str, Any],
        *,
        spec: Any,
        arguments: dict[str, Any],
        client_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            return verify_receipt(
                receipt, spec=spec, arguments=arguments,
                secret=self.secret, client_id=client_id,
            )
        except PaymentError as exc:
            raise FacilitatorError(str(exc)) from exc

    def settle(self, receipt: dict[str, Any]) -> dict[str, Any]:
        return {
            "scheme": self.scheme,
            "network": DEMO_NETWORK,
            "payer": receipt.get("payer", "dev-client"),
            "settled": True,
        }


class ClientKeyFacilitator(DevFacilitator):
    """Authenticated payers: each client_id maps to its own HMAC key."""

    scheme = "client-key"

    def __init__(self, clients: dict[str, str]) -> None:
        if not clients:
            raise FacilitatorError("no clients configured")
        self.clients = dict(clients)
        # `verify` uses the payer's own key, determined from client_id.
        super().__init__("")

    def key_for(self, client_id: str | None) -> str:
        if not client_id or client_id not in self.clients:
            raise FacilitatorError("unknown or missing client_id")
        return self.clients[client_id]

    def quote_secret(self, client_id: str | None = None) -> str:
        return self.key_for(client_id)

    def verify(
        self,
        receipt: dict[str, Any],
        *,
        spec: Any,
        arguments: dict[str, Any],
        client_id: str | None = None,
    ) -> dict[str, Any]:
        cid = client_id or receipt.get("client_id")
        secret = self.key_for(cid)
        try:
            return verify_receipt(
                receipt, spec=spec, arguments=arguments,
                secret=secret, client_id=cid,
            )
        except PaymentError as exc:
            raise FacilitatorError(str(exc)) from exc

    def settle(self, receipt: dict[str, Any]) -> dict[str, Any]:
        cid = receipt.get("client_id")
        return {
            "scheme": self.scheme,
            "network": DEMO_NETWORK,
            "client_id": cid,
            "payer": receipt.get("payer", cid),
            "settled": True,
        }


class RemoteFacilitator:
    """Hand-rolled HTTP adapter for a real x402 facilitator's /verify and /settle."""

    scheme = "remote-x402"

    def __init__(
        self,
        url: str,
        *,
        secret: str = "",
        api_key: str | None = None,
        timeout: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.quote_key = secret
        self.api_key = api_key
        self.timeout = timeout
        self._client = client

    def quote_secret(self, client_id: str | None = None) -> str:
        return self.quote_key

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            if self._client is not None:
                resp = self._client.post(self.url + path, json=body, headers=headers, timeout=self.timeout)
            else:
                resp = httpx.post(self.url + path, json=body, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise FacilitatorError(f"facilitator {path} failed: {exc}") from exc
        if not isinstance(data, dict):
            raise FacilitatorError(f"facilitator {path} returned a non-object")
        return data

    def _requirements(self, receipt: dict[str, Any]) -> dict[str, Any]:
        return {
            "x402Version": X402_VERSION,
            "scheme": "exact",
            "network": DEMO_NETWORK,
            "maxAmountRequired": receipt["amount"],
            "resource": receipt["arguments_hash"],
            "payTo": receipt["payee"],
            "asset": receipt.get("asset", DEFAULT_ASSET),
        }

    def verify(
        self,
        receipt: dict[str, Any],
        *,
        spec: Any,
        arguments: dict[str, Any],
        client_id: str | None = None,
    ) -> dict[str, Any]:
        # Local binding checks still apply — a remote facilitator cannot know
        # the MCP tool's canonical arguments hash or the session's tool price.
        if receipt.get("tool") != spec.name or receipt.get("arguments_hash") != resource_hash(spec.name, arguments):
            raise FacilitatorError("receipt is bound to a different tool or arguments")
        body = {
            "x402Version": X402_VERSION,
            "paymentPayload": receipt,
            "paymentRequirements": self._requirements(receipt),
        }
        data = self._post("/verify", body)
        if not data.get("isValid"):
            raise FacilitatorError(f"facilitator rejected payment: {data.get('invalidReason', 'unknown')}")
        return receipt

    def settle(self, receipt: dict[str, Any]) -> dict[str, Any]:
        body = {
            "x402Version": X402_VERSION,
            "paymentPayload": receipt,
            "paymentRequirements": self._requirements(receipt),
        }
        data = self._post("/settle", body)
        if not data.get("success"):
            raise FacilitatorError(f"facilitator settlement failed: {data.get('errorReason', 'unknown')}")
        return {
            "scheme": self.scheme,
            "network": data.get("network", DEMO_NETWORK),
            "transaction": data.get("transaction"),
            "settled": True,
        }


def load_clients(path: Path | str) -> dict[str, str]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    clients = data["clients"]
    if not isinstance(clients, dict) or not clients:
        raise FacilitatorError("clients config must be a non-empty object")
    return {str(k): str(v) for k, v in clients.items()}


def build_facilitator(
    mode: str = "dev",
    *,
    secret: str,
    clients: dict[str, str] | None = None,
    url: str | None = None,
    api_key: str | None = None,
) -> PaymentFacilitator:
    if mode == "dev":
        return DevFacilitator(secret)
    if mode == "client-keys":
        return ClientKeyFacilitator(clients or {})
    if mode == "remote":
        if not url:
            raise FacilitatorError("--facilitator-url is required for remote mode")
        return RemoteFacilitator(url, secret=secret, api_key=api_key)
    raise FacilitatorError(f"unknown facilitator mode: {mode}")
