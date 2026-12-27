"""Quote signing, receipt verification, and resource binding."""

import pytest

from gateway.payer import pay_quote
from gateway.pricing import (
    PaymentError,
    ToolSpec,
    make_quote,
    resource_hash,
    verify_receipt,
)

SECRET = "test-secret"
SPEC = ToolSpec(
    name="demo__sum",
    description="Sum numbers",
    price="0.0025",
    input_schema={"type": "object"},
)


def test_resource_hash_binds_arguments():
    assert resource_hash("demo__sum", {"numbers": [17, 25]}) == resource_hash(
        "demo__sum", {"numbers": [17, 25]}
    )
    assert resource_hash("demo__sum", {"numbers": [17, 25]}) != resource_hash(
        "demo__sum", {"numbers": [17, 26]}
    )
    assert resource_hash("demo__sum", {}) != resource_hash("demo__echo", {})


def test_quote_pay_verify_roundtrip():
    args = {"numbers": [17, 25]}
    quote = make_quote(SPEC, args, secret=SECRET)
    assert quote["status"] == 402
    assert quote["x402"] == "1.0"
    assert quote["amount"] == "0.0025"
    receipt = pay_quote(quote, secret=SECRET, payer="alice")
    assert receipt["payer"] == "alice"
    assert verify_receipt(receipt, spec=SPEC, arguments=args, secret=SECRET) == receipt


def test_pay_quote_refuses_tampered_quote():
    quote = make_quote(SPEC, {"numbers": [1, 2]}, secret=SECRET)
    quote["amount"] = "0.0001"
    with pytest.raises(PaymentError, match="invalid quote signature"):
        pay_quote(quote, secret=SECRET)


@pytest.mark.parametrize(
    "field,value,match",
    [
        ("amount", "0.0001", "amount"),
        ("tool", "demo__echo", "different tool"),
        ("arguments_hash", "0" * 64, "different arguments"),
        ("asset", "ETH", "asset/payee"),
        ("payee", "attacker", "asset/payee"),
        ("expires_at", "2000-01-01T00:00:00Z", "expired"),
        ("signature", "deadbeef", "invalid HMAC"),
    ],
)
def test_verify_receipt_rejects_tampering(field, value, match):
    args = {"numbers": [17, 25]}
    receipt = pay_quote(make_quote(SPEC, args, secret=SECRET), secret=SECRET)
    receipt[field] = value
    with pytest.raises(PaymentError, match=match):
        verify_receipt(receipt, spec=SPEC, arguments=args, secret=SECRET)


def test_verify_receipt_rejects_different_arguments():
    args = {"numbers": [17, 25]}
    receipt = pay_quote(make_quote(SPEC, args, secret=SECRET), secret=SECRET)
    with pytest.raises(PaymentError, match="different arguments"):
        verify_receipt(receipt, spec=SPEC, arguments={"numbers": [1, 2]}, secret=SECRET)


def test_verify_receipt_rejects_missing_fields():
    with pytest.raises(PaymentError, match="missing fields"):
        verify_receipt({"quote_id": "x"}, spec=SPEC, arguments={}, secret=SECRET)


def test_wrong_secret_fails_signature():
    args = {"numbers": [1, 2]}
    receipt = pay_quote(make_quote(SPEC, args, secret=SECRET), secret=SECRET)
    with pytest.raises(PaymentError, match="invalid HMAC"):
        verify_receipt(receipt, spec=SPEC, arguments=args, secret="other-secret")
