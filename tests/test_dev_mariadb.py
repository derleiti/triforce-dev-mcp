"""Only run on an isolated socket with a disposable tf_test database."""

import os
import sqlite3
import time

import pytest
from fastapi import HTTPException

from app.services import dev_oauth as auth
from scripts.migrate_dev_oauth import migrate

pytestmark = pytest.mark.skipif(
    not os.environ.get("TF_OAUTH_DISPOSABLE_TEST_SOCKET"),
    reason="MariaDB fixture required",
)


def test_copy_verify_revoke(tmp_path):
    source = tmp_path / "source.sqlite3"
    with sqlite3.connect(source) as db:
        db.execute(
            "CREATE TABLE grants (key TEXT PRIMARY KEY,kind TEXT,family TEXT,expires INT,data TEXT)"
        )
        for kind, delta in (
            ("access", 90),
            ("refresh", 300),
            ("spent", 300),
            ("code", -1),
        ):
            db.execute(
                "INSERT INTO grants VALUES (?,?,?,?,?)",
                (
                    auth.digest(kind),
                    kind,
                    "family",
                    int(time.time()) + delta,
                    '{"ticket":"test-only"}',
                ),
            )
    assert migrate(source) == 3
    with pytest.raises(RuntimeError, match="empty"):
        migrate(source)
    with auth.transaction() as db:
        rows = db.execute("SELECT data FROM grants").fetchall()
        assert len(rows) == 3
        assert all(
            b"test-only" not in r[0] and auth.decode(r[0])["ticket"] == "test-only"
            for r in rows
        )
    auth.revoke("refresh")
    with auth.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM grants").fetchone()[0] == 0


def test_rollback_and_unavailable(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError), auth.transaction() as db:
        auth.save(db, "code", {}, 60)
        raise RuntimeError("abort")
    with auth.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM grants").fetchone()[0] == 0
    monkeypatch.setenv("TF_OAUTH_SOCKET", str(tmp_path / "missing.sock"))
    with pytest.raises(HTTPException) as error, auth.transaction():
        pytest.fail("No silent fallback allowed")
    assert error.value.status_code == 503
