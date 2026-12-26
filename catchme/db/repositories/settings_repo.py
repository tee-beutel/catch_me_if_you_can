"""Repository for categorized settings stored in SQLite."""
from __future__ import annotations

import copy
import json
import sqlite3
import time

from catchme.config import DEFAULT_SETTINGS_MAP
from catchme.db.connection import db_session


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def get_setting(key: str, conn: sqlite3.Connection | None = None) -> dict:
    defaults = DEFAULT_SETTINGS_MAP[key]() if key in DEFAULT_SETTINGS_MAP else {}
    if conn is not None:
        row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return defaults
    try:
        stored = json.loads(row["value_json"])
    except (TypeError, ValueError):
        return defaults
    return _deep_merge(defaults, stored)


def save_setting(key: str, value: dict, conn: sqlite3.Connection | None = None) -> dict:
    now = time.time()
    payload = json.dumps(value)
    if conn is not None:
        conn.execute(
            """
            INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
            """,
            (key, payload, now),
        )
    else:
        with db_session(write=True) as c:
            c.execute(
                """
                INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, payload, now),
            )
    return get_setting(key, conn=conn)


def update_setting(key: str, patch: dict, conn: sqlite3.Connection | None = None) -> dict:
    if conn is not None:
        current = get_setting(key, conn=conn)
        merged = _deep_merge(current, patch)
        return save_setting(key, merged, conn=conn)
    with db_session(write=True) as c:
        current = get_setting(key, conn=c)
        merged = _deep_merge(current, patch)
        return save_setting(key, merged, conn=c)


def get_all_settings(conn: sqlite3.Connection | None = None) -> dict[str, dict]:
    return {key: get_setting(key, conn=conn) for key in DEFAULT_SETTINGS_MAP}


def get_admin_slug(conn: sqlite3.Connection | None = None) -> str:
    flags = get_setting("runtime_flags", conn=conn)
    return str(flags.get("admin_slug", ""))
