"""Repository for Web Push subscriptions."""
from __future__ import annotations

import json
import sqlite3
import time

from catchme.config import PUSH_CATEGORIES
from catchme.db.connection import db_session


def default_preferences() -> dict[str, bool]:
    return {key: True for key, _ in PUSH_CATEGORIES}


def _hydrate(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["is_admin"] = bool(d.get("is_admin", 0))
    prefs = default_preferences()
    try:
        loaded = json.loads(d.get("preferences_json") or "{}")
        if isinstance(loaded, dict):
            for k in prefs:
                if k in loaded:
                    prefs[k] = bool(loaded[k])
    except (TypeError, ValueError):
        pass
    d["preferences"] = prefs
    return d


def upsert_subscription(
    endpoint: str,
    p256dh: str,
    auth: str,
    team_id: str | None = None,
    is_admin: bool = False,
    preferences: dict | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    now = time.time()
    prefs = default_preferences()
    if preferences:
        for k in prefs:
            if k in preferences:
                prefs[k] = bool(preferences[k])
    prefs_json = json.dumps(prefs)

    def _op(c: sqlite3.Connection) -> dict:
        c.execute(
            """
            INSERT INTO push_subscriptions (endpoint, team_id, is_admin, p256dh, auth, preferences_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                team_id = excluded.team_id,
                is_admin = excluded.is_admin,
                p256dh = excluded.p256dh,
                auth = excluded.auth,
                preferences_json = excluded.preferences_json,
                updated_at = excluded.updated_at
            """,
            (endpoint, team_id, 1 if is_admin else 0, p256dh, auth, prefs_json, now, now),
        )
        row = c.execute("SELECT * FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).fetchone()
        return _hydrate(row)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def update_preferences(endpoint: str, preferences: dict, conn: sqlite3.Connection | None = None) -> bool:
    prefs = default_preferences()
    for k in prefs:
        if k in (preferences or {}):
            prefs[k] = bool(preferences[k])
    now = time.time()
    sql = "UPDATE push_subscriptions SET preferences_json = ?, updated_at = ? WHERE endpoint = ?"
    if conn is not None:
        return conn.execute(sql, (json.dumps(prefs), now, endpoint)).rowcount > 0
    with db_session(write=True) as c:
        return c.execute(sql, (json.dumps(prefs), now, endpoint)).rowcount > 0


def delete_subscription(endpoint: str, conn: sqlite3.Connection | None = None) -> bool:
    if conn is not None:
        return conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).rowcount > 0
    with db_session(write=True) as c:
        return c.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).rowcount > 0


def list_subscriptions(team_id: str | None = None, is_admin: bool | None = None, conn: sqlite3.Connection | None = None) -> list[dict]:
    where = []
    params: list = []
    if team_id is not None:
        where.append("team_id = ?")
        params.append(team_id)
    if is_admin is not None:
        where.append("is_admin = ?")
        params.append(1 if is_admin else 0)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM push_subscriptions {where_sql} ORDER BY updated_at DESC"
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    return [_hydrate(r) for r in rows]
