"""x402 wire headers, authenticated client keys, and remote facilitator adapter."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from gateway.facilitator import (
    ClientKeyFacilitator,
    DevFacilitator,
    FacilitatorError,
    RemoteFacilitator,
    build_facilitator,
    decode_payment_required,
    decode_payment_signature,
    encode_payment_required,
    encode_payment_signature,
    load_clients,
)
from gateway.payer import pay_quote
from gateway.pricing import PaymentError, ToolSpec, make_quote

ROOT = Path(__file__).resolve().parent.parent
SECRET = "test-secret"
SPEC = ToolSpec(name="demo__sum", description="Sum", price="0.0025", input_schema={"type": "object"})
ARGS = {"numbers": [17, 25]}


def test_x402_header_roundtrip():
    quote = make_quote(SPEC, ARGS, secret=SECRET)
    header = encode_payment_required(quote)
    decoded = decode_payment_required(header)
    assert decoded == quote
    receipt = pay_quote(decoded, secret=SECRET)
    sig = encode_payment_signature(receipt)
    assert sig.endswith("." + receipt["signature"])
    assert decode_payment_signature(sig) == receipt


def test_tampered_headers_rejected():
    with pytest.raises(FacilitatorError, match="PAYMENT-REQUIRED"):
        decode_payment_required("not-base64!!!")
    quote = make_quote(SPEC, ARGS, secret=SECRET)
    receipt = pay_quote(quote, secret=SECRET)
    sig = encode_payment_signature(receipt)
    with pytest.raises(FacilitatorError, match="PAYMENT-SIGNATURE"):
        decode_payment_signature(sig[:-4] + "0000")


def test_dev_facilitator_verify_and_settle():
    fac = DevFacilitator(SECRET)
    quote = make_quote(SPEC, ARGS, secret=SECRET)
    receipt = pay_quote(quote, secret=SECRET)
    assert fac.verify(receipt, spec=SPEC, arguments=ARGS) == receipt
    settlement = fac.settle(receipt)
    assert settlement["scheme"] == "dev-hmac" and settlement["settled"] is True
    with pytest.raises(FacilitatorError, match="amount does not match"):
        fac.verify({**receipt, "amount": "0.0001"}, spec=SPEC, arguments=ARGS)
    with pytest.raises(FacilitatorError, match="invalid HMAC"):
        fac.verify({**receipt, "quote_id": "0" * 32}, spec=SPEC, arguments=ARGS)


def test_client_keys_bind_payer_identity():
    clients = {"alice": "alice-key", "bob": "bob-key"}
    fac = ClientKeyFacilitator(clients)
    assert build_facilitator("client-keys", secret="ignored", clients=clients).scheme == "client-key"

    # Server signs the quote with the requesting client's key.
    quote = make_quote(SPEC, ARGS, secret=fac.quote_secret("alice"), client_id="alice")
    receipt = pay_quote(quote, secret=clients["alice"], client_id="alice")
    assert fac.verify(receipt, spec=SPEC, arguments=ARGS, client_id="alice") == receipt
    assert fac.settle(receipt)["client_id"] == "alice"

    # Bob cannot redeem Alice's quote/receipt (different key + client_id binding).
    with pytest.raises(FacilitatorError):
        fac.verify(receipt, spec=SPEC, arguments=ARGS, client_id="bob")
    with pytest.raises(PaymentError, match="different client_id"):
        pay_quote(quote, secret=clients["bob"], client_id="bob")
    tampered = {**quote, "client_id": "bob"}
    with pytest.raises(PaymentError, match="invalid quote signature"):
        pay_quote(tampered, secret=clients["bob"], client_id="bob")
    with pytest.raises(FacilitatorError, match="unknown or missing client_id"):
        fac.verify(receipt, spec=SPEC, arguments=ARGS, client_id="unknown")
    with pytest.raises(FacilitatorError, match="unknown or missing client_id"):
        fac.quote_secret(None)


def test_load_clients_and_build_facilitator():
    clients = load_clients(ROOT / "config" / "clients.example.json")
    assert "alice" in clients and "bob" in clients
    assert build_facilitator("dev", secret=SECRET).scheme == "dev-hmac"
    remote = build_facilitator("remote", secret=SECRET, url="http://127.0.0.1:9999")
    assert remote.scheme == "remote-x402"
    with pytest.raises(FacilitatorError, match="unknown facilitator mode"):
        build_facilitator("bogus", secret=SECRET)
    with pytest.raises(FacilitatorError, match="facilitator-url"):
        build_facilitator("remote", secret=SECRET)


class MockFacilitatorServer:
    """Minimal x402 facilitator with /verify and /settle for testing the adapter."""

    def __init__(self, *, valid: bool = True, success: bool = True):
        self.valid = valid
        self.success = success
        self.calls: list[dict] = []
        self.auth_seen: list[str | None] = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_POST(self):  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.loads(raw)
                outer.calls.append({"path": self.path, "body": body})
                outer.auth_seen.append(self.headers.get("Authorization"))
                if self.path == "/verify":
                    payload = {"isValid": outer.valid, "invalidReason": "bad signature"}
                elif self.path == "/settle":
                    payload = {"success": outer.success, "transaction": "0xdeadbeef",
                               "network": "eip155:84532", "errorReason": "settlement failed"}
                else:
                    payload = {"error": "not found"}
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_remote_facilitator_success_and_bearer_auth():
    mock = MockFacilitatorServer()
    try:
        fac = RemoteFacilitator(mock.url, secret=SECRET, api_key="fac-key")
        quote = make_quote(SPEC, ARGS, secret=SECRET)
        receipt = pay_quote(quote, secret=SECRET)

        assert fac.verify(receipt, spec=SPEC, arguments=ARGS) == receipt
        settlement = fac.settle(receipt)
        assert settlement["scheme"] == "remote-x402"
        assert settlement["transaction"] == "0xdeadbeef"
        assert [c["path"] for c in mock.calls] == ["/verify", "/settle"]
        assert mock.auth_seen == ["Bearer fac-key", "Bearer fac-key"]
        assert mock.calls[0]["body"]["paymentRequirements"]["maxAmountRequired"] == "0.0025"
    finally:
        mock.close()


def test_remote_facilitator_fail_closed():
    mock = MockFacilitatorServer(valid=False, success=False)
    try:
        fac = RemoteFacilitator(mock.url, secret=SECRET)
        receipt = pay_quote(make_quote(SPEC, ARGS, secret=SECRET), secret=SECRET)
        with pytest.raises(FacilitatorError, match="facilitator rejected payment"):
            fac.verify(receipt, spec=SPEC, arguments=ARGS)
        with pytest.raises(FacilitatorError, match="settlement failed"):
            fac.settle(receipt)

        # Local binding checks run before calling the remote facilitator.
        with pytest.raises(FacilitatorError, match="different tool or arguments"):
            fac.verify(receipt, spec=SPEC, arguments={"numbers": [1, 2]})
        assert len(mock.calls) == 2  # only the first verify + settle calls reached remote
    finally:
        mock.close()


def test_remote_facilitator_network_error():
    fac = RemoteFacilitator("http://127.0.0.1:1", secret=SECRET, timeout=1.0)
    receipt = pay_quote(make_quote(SPEC, ARGS, secret=SECRET), secret=SECRET)
    with pytest.raises(FacilitatorError, match="facilitator /verify failed"):
        fac.verify(receipt, spec=SPEC, arguments=ARGS)
