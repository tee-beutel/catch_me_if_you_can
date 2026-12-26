"""Repository for powerup_purchases."""
from __future__ import annotations

import json
import sqlite3
import time

from catchme.db.connection import db_session


def _hydrate(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["payload"] = json.loads(d.get("payload_json") or "{}")
    return d


def create_purchase(
    buyer_team_id: str,
    powerup_type: str,
    cost: int,
    target_team_id: str | None = None,
    target_stop: str | None = None,
    payload: dict | None = None,
    created_at: float | None = None,
    active_from: float | None = None,
    expires_at: float | None = None,
    status: str = "active",
    conn: sqlite3.Connection | None = None,
) -> dict:
    now = created_at if created_at is not None else time.time()
    af = active_from if active_from is not None else now
    pjson = json.dumps(payload or {})

    def _op(c: sqlite3.Connection) -> dict:
        cur = c.execute(
            """
            INSERT INTO powerup_purchases (
                buyer_team_id, powerup_type, cost, target_team_id, target_stop,
                payload_json, created_at, active_from, expires_at, status, completed_at, acknowledged_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
            """,
            (buyer_team_id, powerup_type, int(cost), target_team_id, target_stop, pjson, now, af, expires_at, status),
        )
        return get_purchase(int(cur.lastrowid), conn=c)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def get_purchase(purchase_id: int, conn: sqlite3.Connection | None = None) -> dict | None:
    sql = "SELECT * FROM powerup_purchases WHERE id = ?"
    if conn is not None:
        row = conn.execute(sql, (purchase_id,)).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute(sql, (purchase_id,)).fetchone()
    return _hydrate(row)


def list_purchases(
    buyer_team_id: str | None = None,
    target_team_id: str | None = None,
    powerup_type: str | None = None,
    statuses: list[str] | None = None,
    since_ts: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    where = []
    params: list = []
    if buyer_team_id is not None:
        where.append("buyer_team_id = ?")
        params.append(buyer_team_id)
    if target_team_id is not None:
        where.append("target_team_id = ?")
        params.append(target_team_id)
    if powerup_type is not None:
        where.append("powerup_type = ?")
        params.append(powerup_type)
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        where.append(f"status IN ({placeholders})")
        params.extend(statuses)
    if since_ts is not None:
        where.append("created_at >= ?")
        params.append(float(since_ts))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM powerup_purchases {where_sql} ORDER BY created_at DESC, id DESC"
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    return [_hydrate(r) for r in rows]


def update_purchase(purchase_id: int, conn: sqlite3.Connection | None = None, **fields) -> dict | None:
    allowed = {"status", "expires_at", "completed_at", "acknowledged_at", "active_from", "target_stop"}
    sets = []
    params: list = []
    for k, v in fields.items():
        if k == "payload":
            sets.append("payload_json = ?")
            params.append(json.dumps(v or {}))
        elif k in allowed:
            sets.append(f"{k} = ?")
            params.append(v)
    if not sets:
        return get_purchase(purchase_id, conn=conn)
    params.append(purchase_id)
    sql = f"UPDATE powerup_purchases SET {', '.join(sets)} WHERE id = ?"
    if conn is not None:
        conn.execute(sql, params)
        return get_purchase(purchase_id, conn=conn)
    with db_session(write=True) as c:
        c.execute(sql, params)
        return get_purchase(purchase_id, conn=c)


def get_spent_tokens(team_id: str, conn: sqlite3.Connection | None = None) -> int:
    sql = "SELECT COALESCE(SUM(cost), 0) AS total FROM powerup_purchases WHERE buyer_team_id = ? AND status != 'undone'"
    if conn is not None:
        row = conn.execute(sql, (team_id,)).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute(sql, (team_id,)).fetchone()
    return int(row["total"] or 0)


def expire_due_purchases(now: float | None = None, conn: sqlite3.Connection | None = None) -> int:
    ts = now if now is not None else time.time()
    sql = """
        UPDATE powerup_purchases
        SET status = 'expired', completed_at = COALESCE(completed_at, ?)
        WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at <= ?
    """
    if conn is not None:
        return conn.execute(sql, (ts, ts)).rowcount
    with db_session(write=True) as c:
        return c.execute(sql, (ts, ts)).rowcount
