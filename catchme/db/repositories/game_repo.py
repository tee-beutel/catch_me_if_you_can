"""Repository for active/bonus stops, stop history, stop lifecycle, action logs, and pending requests."""
from __future__ import annotations

import json
import sqlite3
import time

from catchme.db.connection import db_session


def get_active_stops(conn: sqlite3.Connection | None = None) -> list[dict]:
    sql = "SELECT stop_name, activated_at FROM active_stops ORDER BY activated_at ASC, stop_name ASC"
    rows = conn.execute(sql).fetchall() if conn else _fetch_all(sql)
    return [dict(r) for r in rows]


def get_bonus_stops(conn: sqlite3.Connection | None = None) -> list[dict]:
    sql = "SELECT stop_name, activated_at FROM bonus_stops ORDER BY activated_at ASC, stop_name ASC"
    rows = conn.execute(sql).fetchall() if conn else _fetch_all(sql)
    return [dict(r) for r in rows]


def get_stop_history(conn: sqlite3.Connection | None = None) -> list[dict]:
    sql = "SELECT id, stop_name, recorded_at FROM stop_history ORDER BY id ASC"
    rows = conn.execute(sql).fetchall() if conn else _fetch_all(sql)
    return [dict(r) for r in rows]


def _fetch_all(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with db_session(write=False) as c:
        return c.execute(sql, params).fetchall()


def set_active_and_bonus_stops(
    active_names: list[str],
    bonus_names: list[str],
    at_ts: float | None = None,
    reason: str = "draw",
    conn: sqlite3.Connection | None = None,
) -> None:
    ts = at_ts if at_ts is not None else time.time()

    def _op(c: sqlite3.Connection) -> None:
        old_active = {r["stop_name"] for r in c.execute("SELECT stop_name FROM active_stops").fetchall()}
        old_bonus = {r["stop_name"] for r in c.execute("SELECT stop_name FROM bonus_stops").fetchall()}

        new_active = set(active_names)
        new_bonus = set(bonus_names)

        # Close deactivated stop_lifecycle entries
        for name in old_active - new_active:
            c.execute(
                "UPDATE stop_lifecycle SET deactivated_at = ?, reason = ? WHERE stop_name = ? AND is_bonus = 0 AND deactivated_at IS NULL",
                (ts, reason, name),
            )
        for name in old_bonus - new_bonus:
            c.execute(
                "UPDATE stop_lifecycle SET deactivated_at = ?, reason = ? WHERE stop_name = ? AND is_bonus = 1 AND deactivated_at IS NULL",
                (ts, reason, name),
            )

        c.execute("DELETE FROM active_stops")
        for name in active_names:
            c.execute("INSERT INTO active_stops (stop_name, activated_at) VALUES (?, ?)", (name, ts))
            if name not in old_active:
                c.execute(
                    "INSERT INTO stop_lifecycle (stop_name, is_bonus, activated_at, deactivated_at, reason) VALUES (?, 0, ?, NULL, ?)",
                    (name, ts, reason),
                )

        c.execute("DELETE FROM bonus_stops")
        for name in bonus_names:
            c.execute("INSERT INTO bonus_stops (stop_name, activated_at) VALUES (?, ?)", (name, ts))
            if name not in old_bonus:
                c.execute(
                    "INSERT INTO stop_lifecycle (stop_name, is_bonus, activated_at, deactivated_at, reason) VALUES (?, 1, ?, NULL, ?)",
                    (name, ts, reason),
                )

    if conn is not None:
        _op(conn)
    else:
        with db_session(write=True) as c:
            _op(c)


def add_active_stop(stop_name: str, at_ts: float | None = None, reason: str = "added", conn: sqlite3.Connection | None = None) -> None:
    ts = at_ts if at_ts is not None else time.time()

    def _op(c: sqlite3.Connection) -> None:
        c.execute("INSERT OR IGNORE INTO active_stops (stop_name, activated_at) VALUES (?, ?)", (stop_name, ts))
        open_row = c.execute(
            "SELECT id FROM stop_lifecycle WHERE stop_name = ? AND is_bonus = 0 AND deactivated_at IS NULL",
            (stop_name,),
        ).fetchone()
        if not open_row:
            c.execute(
                "INSERT INTO stop_lifecycle (stop_name, is_bonus, activated_at, deactivated_at, reason) VALUES (?, 0, ?, NULL, ?)",
                (stop_name, ts, reason),
            )

    if conn is not None:
        _op(conn)
    else:
        with db_session(write=True) as c:
            _op(c)


def remove_active_stop(stop_name: str, at_ts: float | None = None, reason: str = "reached", conn: sqlite3.Connection | None = None) -> bool:
    ts = at_ts if at_ts is not None else time.time()

    def _op(c: sqlite3.Connection) -> bool:
        cur = c.execute("DELETE FROM active_stops WHERE stop_name = ?", (stop_name,))
        c.execute(
            "UPDATE stop_lifecycle SET deactivated_at = ?, reason = ? WHERE stop_name = ? AND is_bonus = 0 AND deactivated_at IS NULL",
            (ts, reason, stop_name),
        )
        return cur.rowcount > 0

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def remove_bonus_stop(stop_name: str, at_ts: float | None = None, reason: str = "reached", conn: sqlite3.Connection | None = None) -> bool:
    ts = at_ts if at_ts is not None else time.time()

    def _op(c: sqlite3.Connection) -> bool:
        cur = c.execute("DELETE FROM bonus_stops WHERE stop_name = ?", (stop_name,))
        c.execute(
            "UPDATE stop_lifecycle SET deactivated_at = ?, reason = ? WHERE stop_name = ? AND is_bonus = 1 AND deactivated_at IS NULL",
            (ts, reason, stop_name),
        )
        return cur.rowcount > 0

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def add_bonus_stop(stop_name: str, at_ts: float | None = None, reason: str = "restored", conn: sqlite3.Connection | None = None) -> None:
    ts = at_ts if at_ts is not None else time.time()

    def _op(c: sqlite3.Connection) -> None:
        c.execute("INSERT OR IGNORE INTO bonus_stops (stop_name, activated_at) VALUES (?, ?)", (stop_name, ts))
        open_row = c.execute(
            "SELECT id FROM stop_lifecycle WHERE stop_name = ? AND is_bonus = 1 AND deactivated_at IS NULL",
            (stop_name,),
        ).fetchone()
        if not open_row:
            c.execute(
                "INSERT INTO stop_lifecycle (stop_name, is_bonus, activated_at, deactivated_at, reason) VALUES (?, 1, ?, NULL, ?)",
                (stop_name, ts, reason),
            )

    if conn is not None:
        _op(conn)
    else:
        with db_session(write=True) as c:
            _op(c)


def append_stop_history(stop_name: str, at_ts: float | None = None, max_history: int = 12, conn: sqlite3.Connection | None = None) -> None:
    ts = at_ts if at_ts is not None else time.time()

    def _op(c: sqlite3.Connection) -> None:
        c.execute("INSERT INTO stop_history (stop_name, recorded_at) VALUES (?, ?)", (stop_name, ts))
        if max_history > 0:
            rows = c.execute("SELECT id FROM stop_history ORDER BY id DESC").fetchall()
            if len(rows) > max_history:
                drop_ids = [r["id"] for r in rows[max_history:]]
                placeholders = ",".join("?" for _ in drop_ids)
                c.execute(f"DELETE FROM stop_history WHERE id IN ({placeholders})", drop_ids)

    if conn is not None:
        _op(conn)
    else:
        with db_session(write=True) as c:
            _op(c)


def clear_stop_history(conn: sqlite3.Connection | None = None) -> None:
    if conn is not None:
        conn.execute("DELETE FROM stop_history")
    else:
        with db_session(write=True) as c:
            c.execute("DELETE FROM stop_history")


def get_stop_lifecycle(conn: sqlite3.Connection | None = None) -> list[dict]:
    sql = "SELECT * FROM stop_lifecycle ORDER BY activated_at ASC, id ASC"
    rows = conn.execute(sql).fetchall() if conn else _fetch_all(sql)
    return [dict(r) for r in rows]


def create_action_log(
    team_id: str,
    action_type: str,
    description: str,
    submitted_at: float,
    actual_at: float,
    visibility: str = "public",
    is_late: bool = False,
    metadata: dict | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    meta_json = json.dumps(metadata or {})

    def _op(c: sqlite3.Connection) -> int:
        cur = c.execute(
            """
            INSERT INTO action_logs (
                team_id, action_type, visibility, description,
                submitted_at, actual_at, is_late, metadata_json, is_undone, undone_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)
            """,
            (team_id, action_type, visibility, description, submitted_at, actual_at, 1 if is_late else 0, meta_json),
        )
        return int(cur.lastrowid)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def get_action_log(action_id: int, conn: sqlite3.Connection | None = None) -> dict | None:
    sql = "SELECT * FROM action_logs WHERE id = ?"
    row = conn.execute(sql, (action_id,)).fetchone() if conn else _fetch_one(sql, (action_id,))
    if row is None:
        return None
    d = dict(row)
    d["metadata"] = json.loads(d.get("metadata_json") or "{}")
    d["is_late"] = bool(d.get("is_late", 0))
    d["is_undone"] = bool(d.get("is_undone", 0))
    return d


def _fetch_one(sql: str, params: tuple = ()) -> sqlite3.Row | None:
    with db_session(write=False) as c:
        return c.execute(sql, params).fetchone()


def list_action_logs(
    visibility: str | None = None,
    include_undone: bool = False,
    limit: int = 50,
    offset: int = 0,
    conn: sqlite3.Connection | None = None,
) -> tuple[list[dict], int]:
    where = []
    params: list = []
    if visibility is not None:
        where.append("a.visibility = ?")
        params.append(visibility)
    if not include_undone:
        where.append("a.is_undone = 0")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    count_sql = f"SELECT COUNT(*) AS cnt FROM action_logs a {where_sql}"
    list_sql = f"""
        SELECT a.*, t.display_name AS team_name
        FROM action_logs a
        LEFT JOIN teams t ON t.id = a.team_id
        {where_sql}
        ORDER BY a.actual_at DESC, a.id DESC
        LIMIT ? OFFSET ?
    """
    if conn is not None:
        total = int(conn.execute(count_sql, params).fetchone()["cnt"])
        rows = conn.execute(list_sql, params + [limit, offset]).fetchall()
    else:
        with db_session(write=False) as c:
            total = int(c.execute(count_sql, params).fetchone()["cnt"])
            rows = c.execute(list_sql, params + [limit, offset]).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        d["metadata"] = json.loads(d.get("metadata_json") or "{}")
        d["is_late"] = bool(d.get("is_late", 0))
        d["is_undone"] = bool(d.get("is_undone", 0))
        items.append(d)
    return items, total


def create_pending_request(
    request_type: str,
    team_id: str,
    submitted_at: float | None = None,
    target_team_id: str | None = None,
    stop_name: str | None = None,
    gps_check_until: float | None = None,
    detected_actual_timestamp: float | None = None,
    detected_distance: float | None = None,
    gps_verified: bool = False,
    gps_note: str = "",
    powerup_purchase_id: int | None = None,
    notified_admin: bool = False,
    confirmed_by_target: bool = False,
    confirmed_by_requester: bool = True,
    payload: dict | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    ts = submitted_at if submitted_at is not None else time.time()
    payload_json = json.dumps(payload or {})

    def _op(c: sqlite3.Connection) -> int:
        cur = c.execute(
            """
            INSERT INTO pending_requests (
                request_type, team_id, target_team_id, stop_name, submitted_at,
                gps_check_until, detected_actual_timestamp, detected_distance,
                gps_verified, gps_note, powerup_purchase_id, notified_admin,
                confirmed_by_target, confirmed_by_requester, status, resolved_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?)
            """,
            (
                request_type,
                team_id,
                target_team_id,
                stop_name,
                ts,
                gps_check_until,
                detected_actual_timestamp,
                detected_distance,
                1 if gps_verified else 0,
                gps_note,
                powerup_purchase_id,
                1 if notified_admin else 0,
                1 if confirmed_by_target else 0,
                1 if confirmed_by_requester else 0,
                payload_json,
            ),
        )
        return int(cur.lastrowid)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def _hydrate_request(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["payload"] = json.loads(d.get("payload_json") or "{}")
    d["gps_verified"] = bool(d.get("gps_verified", 0))
    d["notified_admin"] = bool(d.get("notified_admin", 0))
    d["confirmed_by_target"] = bool(d.get("confirmed_by_target", 0))
    d["confirmed_by_requester"] = bool(d.get("confirmed_by_requester", 0))
    return d


def get_pending_request(req_id: int, conn: sqlite3.Connection | None = None) -> dict | None:
    sql = "SELECT * FROM pending_requests WHERE id = ?"
    row = conn.execute(sql, (req_id,)).fetchone() if conn else _fetch_one(sql, (req_id,))
    return _hydrate_request(row)


def list_pending_requests(
    status: str = "pending",
    team_id: str | None = None,
    target_team_id: str | None = None,
    request_type: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    where = []
    params: list = []
    if status:
        where.append("status = ?")
        params.append(status)
    if team_id:
        where.append("team_id = ?")
        params.append(team_id)
    if target_team_id:
        where.append("target_team_id = ?")
        params.append(target_team_id)
    if request_type:
        where.append("request_type = ?")
        params.append(request_type)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM pending_requests {where_sql} ORDER BY submitted_at ASC, id ASC"
    rows = conn.execute(sql, params).fetchall() if conn else _fetch_all(sql, tuple(params))
    return [_hydrate_request(r) for r in rows]


def update_pending_request(req_id: int, conn: sqlite3.Connection | None = None, **fields) -> dict | None:
    allowed = {
        "gps_check_until",
        "detected_actual_timestamp",
        "detected_distance",
        "gps_verified",
        "gps_note",
        "notified_admin",
        "confirmed_by_target",
        "confirmed_by_requester",
        "status",
        "resolved_at",
    }
    sets = []
    params: list = []
    for k, v in fields.items():
        if k == "payload":
            sets.append("payload_json = ?")
            params.append(json.dumps(v or {}))
        elif k in allowed:
            sets.append(f"{k} = ?")
            if isinstance(v, bool):
                params.append(1 if v else 0)
            else:
                params.append(v)
    if not sets:
        return get_pending_request(req_id, conn=conn)
    params.append(req_id)
    sql = f"UPDATE pending_requests SET {', '.join(sets)} WHERE id = ?"
    if conn is not None:
        conn.execute(sql, params)
        return get_pending_request(req_id, conn=conn)
    with db_session(write=True) as c:
        c.execute(sql, params)
        return get_pending_request(req_id, conn=c)
