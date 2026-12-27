"""Reserve -> settle / cancel flow and budget accounting."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from gateway.ledger import Ledger
from gateway.payer import pay_quote
from gateway.reservations import ReservationStore
from gateway.server import Gateway
from gateway.tools import load_catalog

ROOT = Path(__file__).resolve().parent.parent
SECRET = "test-secret"


@pytest.fixture
def gw(tmp_path):
    ledger = Ledger(tmp_path / "db.sqlite", tmp_path / "audit.jsonl")
    reservations = ReservationStore(str(tmp_path / "reservations.db"))
    gateway = Gateway(
        load_catalog(ROOT / "config" / "tools.json"),
        secret=SECRET, ledger=ledger, reservations=reservations,
        budget=Decimal("0.005"),
    )
    yield gateway
    reservations.close()
    ledger.close()


def call(gw, rid, params):
    return gw.dispatch({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": params})


def get_quote(gw, name, args, rid=1):
    res = call(gw, rid, {"name": name, "arguments": args})["result"]
    return json.loads(res["content"][0]["text"].splitlines()[1])


def test_reserve_settle_runs_tool(gw):
    args = {"numbers": [17, 25]}
    quote = get_quote(gw, "demo__sum", args)
    receipt = pay_quote(quote, secret=SECRET)

    held = call(gw, 2, {"name": "demo__sum", "arguments": args,
                        "_meta": {"x402/receipt": receipt, "x402/reserve": True}})["result"]
    assert "RESERVATION HELD" in held["content"][0]["text"]
    rid = held["_meta"]["x402/reservation"]["reservation_id"]
    assert gw.reservations.reserved_total() == Decimal("0.0025")
    assert gw.spent == 0

    settled = call(gw, 3, {"name": "demo__sum", "arguments": args,
                           "_meta": {"x402/settle": rid}})["result"]
    assert settled["content"][0]["text"] == '{"sum": 42}'
    assert settled["_meta"]["x402/reservation"]["status"] == "settled"
    assert gw.spent == Decimal("0.0025")
    assert gw.reservations.reserved_total() == 0
    events = [e["event"] for e in gw.ledger.entries()]
    assert events == ["quote", "reservation_created", "tool_paid"]
    assert gw.ledger.entries()[-1]["reservation_id"] == rid


def test_reserve_cancel_releases_budget(gw):
    args = {"text": "cancel me"}
    receipt = pay_quote(get_quote(gw, "demo__echo", args), secret=SECRET)
    held = call(gw, 2, {"name": "demo__echo", "arguments": args,
                        "_meta": {"x402/receipt": receipt, "x402/reserve": True}})["result"]
    rid = held["_meta"]["x402/reservation"]["reservation_id"]
    assert gw.reservations.reserved_total() == Decimal("0.001")

    canceled = call(gw, 3, {"name": "demo__echo", "arguments": args,
                            "_meta": {"x402/cancel": rid}})["result"]
    assert "canceled" in canceled["content"][0]["text"]
    assert gw.reservations.reserved_total() == 0
    assert gw.spent == 0
    assert "reservation_canceled" in [e["event"] for e in gw.ledger.entries()]


def test_reservation_bound_to_tool_and_arguments(gw):
    args = {"text": "hello"}
    receipt = pay_quote(get_quote(gw, "demo__echo", args), secret=SECRET)
    held = call(gw, 2, {"name": "demo__echo", "arguments": args,
                        "_meta": {"x402/receipt": receipt, "x402/reserve": True}})["result"]
    rid = held["_meta"]["x402/reservation"]["reservation_id"]

    bad = call(gw, 3, {"name": "demo__echo", "arguments": {"text": "different"},
                       "_meta": {"x402/settle": rid}})["result"]
    assert bad["isError"] is True
    assert "different tool or arguments" in bad["content"][0]["text"]


def test_cannot_double_settle_or_replay_receipt(gw):
    args = {"text": "once"}
    receipt = pay_quote(get_quote(gw, "demo__echo", args), secret=SECRET)
    held = call(gw, 2, {"name": "demo__echo", "arguments": args,
                        "_meta": {"x402/receipt": receipt, "x402/reserve": True}})["result"]
    rid = held["_meta"]["x402/reservation"]["reservation_id"]
    call(gw, 3, {"name": "demo__echo", "arguments": args, "_meta": {"x402/settle": rid}})

    again = call(gw, 4, {"name": "demo__echo", "arguments": args, "_meta": {"x402/settle": rid}})["result"]
    assert again["isError"] is True and "settled" in again["content"][0]["text"]
    replay = call(gw, 5, {"name": "demo__echo", "arguments": args,
                          "_meta": {"x402/receipt": receipt, "x402/reserve": True}})["result"]
    assert replay["isError"] is True and "already redeemed" in replay["content"][0]["text"]


def test_reservations_count_against_budget(gw):
    # Budget is 0.005; two 0.0025 demo__sum reservations consume the whole cap.
    for rid_num, num in ((1, 1), (2, 2)):
        args = {"numbers": [num]}
        receipt = pay_quote(get_quote(gw, "demo__sum", args, rid_num), secret=SECRET)
        res = call(gw, rid_num + 10, {"name": "demo__sum", "arguments": args,
                                      "_meta": {"x402/receipt": receipt, "x402/reserve": True}})["result"]
        assert "error" not in res
    assert gw.reservations.reserved_total() == Decimal("0.005")

    args = {"text": "c"}
    receipt = pay_quote(get_quote(gw, "demo__echo", args, 3), secret=SECRET)
    res = call(gw, 30, {"name": "demo__echo", "arguments": args,
                        "_meta": {"x402/receipt": receipt}})["result"]
    assert res["isError"] is True and "budget exceeded" in res["content"][0]["text"]


def test_reservation_control_keys_via_arguments(gw):
    args = {"text": "via args"}
    receipt = pay_quote(get_quote(gw, "demo__echo", args), secret=SECRET)
    held = call(gw, 2, {"name": "demo__echo",
                        "arguments": {**args, "_x402_receipt": json.dumps(receipt), "_x402_reserve": True}})["result"]
    rid = held["_meta"]["x402/reservation"]["reservation_id"]
    settled = call(gw, 3, {"name": "demo__echo",
                           "arguments": {**args, "_x402_settle": rid}})["result"]
    assert settled["content"][0]["text"] == "via args"
