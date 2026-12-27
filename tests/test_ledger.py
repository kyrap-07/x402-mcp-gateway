"""Replay protection and JSONL audit log."""

import pytest

from gateway.ledger import Ledger, ReplayError


def test_replay_protection_and_audit(tmp_path):
    ledger = Ledger(tmp_path / "db.sqlite", tmp_path / "audit.jsonl")
    receipt = {"quote_id": "q-1", "tool": "demo__sum", "amount": "0.0025"}
    ledger.redeem(receipt, payer="alice")
    with pytest.raises(ReplayError, match="already redeemed"):
        ledger.redeem(receipt, payer="bob")
    assert ledger.total_redeemed() == "1"

    ledger.record("quote", tool="demo__sum", amount="0.0025", quote_id="q-1")
    ledger.record("tool_paid", tool="demo__sum", amount="0.0025", payer="alice")
    entries = ledger.entries()
    assert [e["event"] for e in entries] == ["quote", "tool_paid"]
    assert entries[1]["payer"] == "alice"
    assert entries[0]["ts"].endswith("Z")
    ledger.close()
