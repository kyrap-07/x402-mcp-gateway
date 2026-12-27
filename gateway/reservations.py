"""Budget reservations for multi-step paid tool calls.

A reservation holds funds from the session budget before a tool runs, so a client
can confirm a quote and settle (or cancel) it later without paying twice or
exceeding the cap while other reservations are pending.
"""

from __future__ import annotations

import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from gateway.pricing import canonical_json

RESERVATION_TTL_SECONDS = 300


class ReservationError(Exception):
    pass


class ReservationStore:
    def __init__(self, db_path: str) -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS reservations ("
            "reservation_id TEXT PRIMARY KEY, "
            "quote_id TEXT UNIQUE NOT NULL, "
            "tool TEXT NOT NULL, "
            "arguments_hash TEXT NOT NULL, "
            "amount TEXT NOT NULL, "
            "receipt_json TEXT NOT NULL, "
            "status TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "expires_at TEXT NOT NULL)"
        )
        self._conn.commit()
        self._lock = threading.Lock()

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _iso(self, dt: datetime) -> str:
        return dt.isoformat().replace("+00:00", "Z")

    def create(self, receipt: dict[str, Any]) -> dict[str, Any]:
        rid = "res_" + secrets.token_hex(12)
        now = self._now()
        expires = now + timedelta(seconds=RESERVATION_TTL_SECONDS)
        with self._lock:
            self.expire_stale_locked(now)
            try:
                self._conn.execute(
                    "INSERT INTO reservations "
                    "(reservation_id, quote_id, tool, arguments_hash, amount, receipt_json, "
                    "status, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                    (rid, str(receipt["quote_id"]), str(receipt["tool"]),
                     str(receipt["arguments_hash"]), str(receipt["amount"]),
                     canonical_json(receipt), self._iso(now), self._iso(expires)),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ReservationError("quote already reserved") from exc
        return {
            "reservation_id": rid,
            "quote_id": str(receipt["quote_id"]),
            "tool": str(receipt["tool"]),
            "amount": str(receipt["amount"]),
            "expires_at": self._iso(expires),
            "status": "active",
        }

    def get_active(self, reservation_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)
            ).fetchone()
        if row is None:
            raise ReservationError(f"unknown reservation: {reservation_id}")
        data = dict(row)
        if data["status"] != "active":
            raise ReservationError(f"reservation is {data['status']}")
        expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
        if expires < self._now():
            with self._lock:
                self._conn.execute(
                    "UPDATE reservations SET status = 'expired' WHERE reservation_id = ? AND status = 'active'",
                    (reservation_id,),
                )
                self._conn.commit()
            raise ReservationError("reservation expired")
        return data

    def settle(self, reservation_id: str) -> dict[str, Any]:
        row = self.get_active(reservation_id)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE reservations SET status = 'settled' WHERE reservation_id = ? AND status = 'active'",
                (reservation_id,),
            )
            self._conn.commit()
            if cur.rowcount != 1:
                raise ReservationError("reservation already settled")
        return row

    def cancel(self, reservation_id: str) -> dict[str, Any]:
        row = self.get_active(reservation_id)
        with self._lock:
            self._conn.execute(
                "UPDATE reservations SET status = 'canceled' WHERE reservation_id = ? AND status = 'active'",
                (reservation_id,),
            )
            self._conn.commit()
        return row

    def reserved_total(self) -> Decimal:
        with self._lock:
            self.expire_stale_locked(self._now())
            rows = self._conn.execute(
                "SELECT amount FROM reservations WHERE status = 'active'"
            ).fetchall()
        # Sum Decimals, not SQL REAL — money math must stay exact.
        return sum((Decimal(str(r["amount"])) for r in rows), Decimal("0"))

    def expire_stale_locked(self, now: datetime) -> None:
        self._conn.execute(
            "UPDATE reservations SET status = 'expired' WHERE status = 'active' AND expires_at < ?",
            (self._iso(now),),
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
