"""Persistent, atomic quota reservations for a single TriForce host.

Concurrent processes sharing this database share the same daily allowance.
A crash or an unknown provider outcome retains the reservation until day end.
No network calls, API credentials or request contents are persisted.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import date
from pathlib import Path


class QuotaExceeded(Exception):
    pass


class QuotaLedger:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        con = sqlite3.connect(self.path, timeout=5.0)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            con.execute("""CREATE TABLE IF NOT EXISTS reservations (
                id TEXT PRIMARY KEY, subject TEXT NOT NULL, day TEXT NOT NULL,
                tokens INTEGER NOT NULL CHECK(tokens >= 0),
                pending INTEGER NOT NULL CHECK(pending IN (0, 1)))""")
            con.execute("CREATE INDEX IF NOT EXISTS quota_subject_day ON reservations(subject, day)")
            con.commit()
            return con
        except BaseException:
            con.close()
            raise

    @staticmethod
    def _subject(user_id: str | None) -> str:
        return hashlib.sha256((user_id or "anonymous").encode("utf-8")).hexdigest()

    @staticmethod
    def _day() -> str:
        return date.today().isoformat()

    def used(self, user_id: str | None) -> int:
        with closing(self._connect()) as con:
            return int(con.execute(
                "SELECT COALESCE(SUM(tokens),0) FROM reservations WHERE subject=? AND day=?",
                (self._subject(user_id), self._day()),
            ).fetchone()[0])

    def reserve(self, user_id: str | None, tokens: int, limit: int) -> str:
        if tokens <= 0 or limit <= 0:
            raise ValueError("Positive reservation and limit required")
        subject, day = self._subject(user_id), self._day()
        rid = uuid.uuid4().hex
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            # Expired reservations must not accumulate forever.
            con.execute("DELETE FROM reservations WHERE day < ?", (day,))
            used = con.execute(
                "SELECT COALESCE(SUM(tokens),0) FROM reservations WHERE subject=? AND day=?",
                (subject, day),
            ).fetchone()[0]
            if used + tokens > limit:
                raise QuotaExceeded
            con.execute("INSERT INTO reservations VALUES (?,?,?,?,1)", (rid, subject, day, tokens))
        return rid

    def settle(self, reservation: str, actual: int | None) -> None:
        # None means usage unknown. Retain the reserved amount on abort, timeout,
        # empty response or a provider without trustworthy token accounting.
        with closing(self._connect()) as con, con:
            if actual is None or actual < 0:
                con.execute("UPDATE reservations SET pending=0 WHERE id=? AND pending=1", (reservation,))
            else:
                con.execute("UPDATE reservations SET tokens=?, pending=0 WHERE id=? AND pending=1",
                            (int(actual), reservation))

    def reset(self, user_id: str | None) -> int:
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            key = (self._subject(user_id), self._day())
            old = con.execute(
                "SELECT COALESCE(SUM(tokens),0) FROM reservations WHERE subject=? AND day=?", key
            ).fetchone()[0]
            con.execute("DELETE FROM reservations WHERE subject=? AND day=?", key)
            return int(old)


def estimate_reservation(messages: list[dict], tools: list[dict] | None, output_limit: int) -> int:
    """Conservative text estimate (UTF-8 bytes plus framing and output budget).

    This is not a provider tokenizer. Multimodal data needs separate accounting.
    """
    if output_limit <= 0:
        raise ValueError("Positive max_tokens required")
    encoded = json.dumps({"messages": messages, "tools": tools or []}, ensure_ascii=False)
    return len(encoded.encode("utf-8")) + 32 * len(messages) + output_limit
