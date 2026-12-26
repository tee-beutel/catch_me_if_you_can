"""SQLite connection & transaction context managers with WAL mode and foreign keys."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from flask import current_app, has_app_context

from catchme import config


def resolve_db_path() -> str:
    if has_app_context() and current_app.config.get("DB_PATH"):
        return current_app.config["DB_PATH"]
    return config.DB_PATH


def open_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or resolve_db_path()
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


@contextmanager
def db_session(write: bool = False, db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Transactional context manager. Uses IMMEDIATE for writes and DEFERRED for reads."""
    conn = open_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;" if write else "BEGIN DEFERRED;")
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()
