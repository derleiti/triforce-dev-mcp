"""Private, socket-only MariaDB store for TriForce Dev OAuth."""

import os
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

import pymysql
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

SCHEMA = """CREATE TABLE IF NOT EXISTS grants (
    `key` CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    kind VARCHAR(16) NOT NULL,
    family VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    expires BIGINT NOT NULL,
    data MEDIUMBLOB NOT NULL,
    INDEX expiry(expires), INDEX by_family(family)
) ENGINE=InnoDB"""


@lru_cache(maxsize=1)
def cipher():
    try:
        return Fernet(Path(os.environ["TF_OAUTH_KEY_FILE"]).read_bytes().strip())
    except (OSError, KeyError, ValueError):
        raise HTTPException(503, "OAuth encryption key unavailable") from None


def decrypt(raw):
    try:
        return cipher().decrypt(raw)
    except InvalidToken:
        raise HTTPException(503, "OAuth grant unreadable") from None


def connect():
    socket = os.environ["TF_OAUTH_SOCKET"]
    if not os.path.isabs(socket):
        raise HTTPException(503, "An absolute MariaDB socket path is required")
    return pymysql.connect(
        unix_socket=socket,
        user=os.environ["TF_OAUTH_USER"],
        password=Path(os.environ["TF_OAUTH_PASSWORD_FILE"]).read_text().rstrip("\n"),
        database=os.environ["TF_OAUTH_DATABASE"],
        connect_timeout=3,
        read_timeout=5,
        write_timeout=5,
        init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
    )


class Store:
    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, query, args=()):
        # Only fixed SQL literals from dev_oauth, values always bound separately.
        self.cursor.execute(query.replace("?", "%s"), args)
        return self.cursor


@contextmanager
def transaction():
    try:
        with connect() as db, db.cursor() as cur:
            db.begin()
            yield Store(cur)
            db.commit()
    except (pymysql.MySQLError, OSError, KeyError):
        raise HTTPException(503, "OAuth storage unavailable") from None
