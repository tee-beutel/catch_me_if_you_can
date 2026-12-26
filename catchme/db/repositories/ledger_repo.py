"""Repository for score_events ledger and token_adjustments ledger."""
from __future__ import annotations

import sqlite3
import time

from catchme.config import EVENT_TYPES
from catchme.db.connection import db_session


def add_score_event(
    team_id: str,
    event_type: str,
    points: float,
    description: str,
    submitted_at: float,
    actual_at: float,
    parent_action_id: int | None = None,
    reference_id: str = "",
    is_late: bool = False,
    conn: sqlite3.Connection | None = None,
) -> int:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unsupported score event_type: {event_type}")

    def _op(c: sqlite3.Connection) -> int:
        cur = c.execute(
            """
            INSERT INTO score_events (
                team_id, event_type, points, parent_action_id, reference_id,
                description, submitted_at, actual_at, is_late, is_undone, undone_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)
            """,
            (
                team_id,
                event_type,
                float(points),
                parent_action_id,
                str(reference_id or ""),
                description,
                float(submitted_at),
                float(actual_at),
                1 if is_late else 0,
            ),
        )
        return int(cur.lastrowid)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def get_team_score(team_id: str, up_to_ts: float | None = None, conn: sqlite3.Connection | None = None) -> float:
    if up_to_ts is not None:
        sql = """
            SELECT COALESCE(SUM(points), 0.0) AS total
            FROM score_events
            WHERE team_id = ? AND is_undone = 0 AND COALESCE(actual_at, submitted_at) <= ?
        """
        params = (team_id, float(up_to_ts))
    else:
        sql = """
            SELECT COALESCE(SUM(points), 0.0) AS total
            FROM score_events
            WHERE team_id = ? AND is_undone = 0
        """
        params = (team_id,)
    if conn is not None:
        row = conn.execute(sql, params).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute(sql, params).fetchone()
    return round(float(row["total"] or 0.0), 2)


def get_all_team_scores(up_to_ts: float | None = None, conn: sqlite3.Connection | None = None) -> dict[str, float]:
    if up_to_ts is not None:
        sql = """
            SELECT team_id, COALESCE(SUM(points), 0.0) AS total
            FROM score_events
            WHERE is_undone = 0 AND COALESCE(actual_at, submitted_at) <= ?
            GROUP BY team_id
        """
        params = (float(up_to_ts),)
    else:
        sql = """
            SELECT team_id, COALESCE(SUM(points), 0.0) AS total
            FROM score_events
            WHERE is_undone = 0
            GROUP BY team_id
        """
        params = ()
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    return {r["team_id"]: round(float(r["total"] or 0.0), 2) for r in rows}


def list_score_events(
    team_id: str | None = None,
    include_undone: bool = False,
    parent_action_id: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    where = []
    params: list = []
    if team_id is not None:
        where.append("team_id = ?")
        params.append(team_id)
    if not include_undone:
        where.append("is_undone = 0")
    if parent_action_id is not None:
        where.append("parent_action_id = ?")
        params.append(parent_action_id)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM score_events {where_sql} ORDER BY actual_at ASC, id ASC"
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["is_late"] = bool(d.get("is_late", 0))
        d["is_undone"] = bool(d.get("is_undone", 0))
        out.append(d)
    return out


def undo_score_events_by_action(action_id: int, undone_at: float | None = None, conn: sqlite3.Connection | None = None) -> int:
    ts = undone_at if undone_at is not None else time.time()
    sql = "UPDATE score_events SET is_undone = 1, undone_at = ? WHERE parent_action_id = ? AND is_undone = 0"
    if conn is not None:
        return conn.execute(sql, (ts, action_id)).rowcount
    with db_session(write=True) as c:
        return c.execute(sql, (ts, action_id)).rowcount


def add_token_adjustment(
    team_id: str,
    amount: int,
    reason: str = "",
    created_at: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    ts = created_at if created_at is not None else time.time()

    def _op(c: sqlite3.Connection) -> int:
        cur = c.execute(
            "INSERT INTO token_adjustments (team_id, amount, reason, created_at, is_undone) VALUES (?, ?, ?, ?, 0)",
            (team_id, int(amount), reason, ts),
        )
        return int(cur.lastrowid)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def get_token_adjustment_sum(team_id: str, conn: sqlite3.Connection | None = None) -> int:
    sql = "SELECT COALESCE(SUM(amount), 0) AS total FROM token_adjustments WHERE team_id = ? AND is_undone = 0"
    if conn is not None:
        row = conn.execute(sql, (team_id,)).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute(sql, (team_id,)).fetchone()
    return int(row["total"] or 0)
