"""Replay protection (SQLite) and append-only receipt audit log (JSONL)."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class ReplayError(Exception):
    """A quote_id/receipt was already redeemed."""


class Ledger:
    def __init__(self, db_path: Path | str, audit_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.audit_path = Path(audit_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS redeemed ("
            "quote_id TEXT PRIMARY KEY, tool TEXT NOT NULL, amount TEXT NOT NULL, "
            "payer TEXT NOT NULL, redeemed_at TEXT NOT NULL)"
        )
        self._conn.commit()
        self._lock = threading.Lock()

    def redeem(self, receipt: dict[str, Any], *, payer: str = "anonymous") -> None:
        """Atomically claim a quote_id so the same receipt cannot be spent twice."""
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO redeemed (quote_id, tool, amount, payer, redeemed_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (str(receipt["quote_id"]), str(receipt["tool"]),
                     str(receipt["amount"]), payer, now),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ReplayError(f"quote already redeemed: {receipt['quote_id']}") from exc

    def record(self, event: str, **fields: Any) -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "event": event,
            **fields,
        }
        with self._lock:
            with self.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def entries(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines[-limit:] if line.strip()]

    def total_redeemed(self) -> str:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM redeemed").fetchone()
            return str(row[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()
