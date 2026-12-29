"""Offline one-shot copy. Run as python -m scripts.migrate_dev_oauth."""

import argparse
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from app.services import dev_oauth_maria as maria


def migrate(source: Path):
    now = int(time.time())
    cipher = maria.cipher()
    with closing(
        sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    ) as old:
        old.execute("BEGIN")
        if old.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("SQLite integrity check failed")
        rows = old.execute(
            "SELECT key,kind,family,expires,data FROM grants WHERE expires>?", (now,)
        ).fetchall()

    with maria.connect() as db, db.cursor() as cur:
        db.begin()
        cur.execute("SELECT COUNT(*) FROM grants")
        if cur.fetchone()[0]:
            raise RuntimeError("Target must be empty")
        expected = {}
        for key, kind, family, expires, data in rows:
            if not isinstance(json.loads(data), dict):
                raise TypeError("Malformed grant")
            expected[key] = (kind, family, expires, data)
            cur.execute(
                "INSERT INTO grants (`key`,kind,family,expires,data) VALUES (%s,%s,%s,%s,%s)",
                (key, kind, family, expires, cipher.encrypt(data.encode())),
            )
        cur.execute("SELECT `key`,kind,family,expires,data FROM grants")
        actual = {
            k: (kind, fam, exp, cipher.decrypt(raw).decode())
            for k, kind, fam, exp, raw in cur.fetchall()
        }
        if actual != expected:
            raise RuntimeError("Grant verification failed")
        db.commit()
    return len(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, nargs="?")
    parser.add_argument("--print-schema", action="store_true")
    args = parser.parse_args()
    if args.print_schema:
        print(maria.SCHEMA + ";")
    elif args.source:
        print("Verified active records:", migrate(args.source))
    else:
        parser.error("Provide a read-only SQLite snapshot or --print-schema")
