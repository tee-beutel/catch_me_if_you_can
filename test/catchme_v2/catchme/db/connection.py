"""SQLite-Verbindungsverwaltung mit WAL-Modus, Foreign Keys und Transaktionskontext."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from catchme.config import DB_FILE

_current_db_path: Path = DB_FILE


def set_db_path(path: Path | str) -> None:
    global _current_db_path
    _current_db_path = Path(path)


def get_db_path() -> Path:
    return _current_db_path


@contextmanager
def get_db(write: bool = False):
    """Öffnet eine SQLite-Verbindung mit Row-Factory und sauberer Transaktionssteuerung."""
    isolation = "IMMEDIATE" if write else None
    conn = sqlite3.connect(str(_current_db_path), timeout=15, isolation_level=isolation)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        yield conn
        if write:
            conn.commit()
    except Exception:
        if write:
            conn.rollback()
        raise
    finally:
        conn.close()
