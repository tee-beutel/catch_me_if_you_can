"""Repository for teams and role lifecycle records."""
from __future__ import annotations

import sqlite3
import time

from catchme.db.connection import db_session
from catchme.security import generate_slug


def _row_to_team(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["deactivated"] = bool(d.get("deactivated", 0))
    return d


def list_teams(include_deactivated: bool = True, conn: sqlite3.Connection | None = None) -> list[dict]:
    sql = "SELECT * FROM teams"
    if not include_deactivated:
        sql += " WHERE deactivated = 0"
    sql += " ORDER BY created_at ASC, id ASC"
    if conn is not None:
        rows = conn.execute(sql).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql).fetchall()
    return [_row_to_team(r) for r in rows]


def get_team_by_id(team_id: str, conn: sqlite3.Connection | None = None) -> dict | None:
    if conn is not None:
        row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    return _row_to_team(row)


def get_team_by_slug(slug: str, conn: sqlite3.Connection | None = None) -> dict | None:
    if conn is not None:
        row = conn.execute("SELECT * FROM teams WHERE slug = ?", (slug,)).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute("SELECT * FROM teams WHERE slug = ?", (slug,)).fetchone()
    return _row_to_team(row)


def get_team_by_name_and_pin(display_name: str, pin: str, conn: sqlite3.Connection | None = None) -> dict | None:
    if conn is not None:
        row = conn.execute(
            "SELECT * FROM teams WHERE LOWER(TRIM(display_name)) = LOWER(TRIM(?)) AND pin = ? AND deactivated = 0",
            (display_name, pin),
        ).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute(
                "SELECT * FROM teams WHERE LOWER(TRIM(display_name)) = LOWER(TRIM(?)) AND pin = ? AND deactivated = 0",
                (display_name, pin),
            ).fetchone()
    return _row_to_team(row)


def create_team(
    display_name: str,
    pin: str,
    role: str = "",
    team_id: str | None = None,
    slug: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    tid = team_id or f"team_{generate_slug(5)}"
    tslug = slug or generate_slug(7)
    now = time.time()

    def _op(c: sqlite3.Connection) -> dict:
        c.execute(
            """
            INSERT INTO teams (id, display_name, pin, slug, role, next_role, deactivated, created_at)
            VALUES (?, ?, ?, ?, ?, '', 0, ?)
            """,
            (tid, display_name.strip(), str(pin).strip(), tslug, role, now),
        )
        if role:
            c.execute(
                "INSERT INTO role_lifecycle (team_id, role, started_at, ended_at) VALUES (?, ?, ?, NULL)",
                (tid, role, now),
            )
        return get_team_by_id(tid, conn=c)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def update_team(
    team_id: str,
    display_name: str | None = None,
    pin: str | None = None,
    deactivated: bool | None = None,
    next_role: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict | None:
    fields = []
    params: list = []
    if display_name is not None:
        fields.append("display_name = ?")
        params.append(display_name.strip())
    if pin is not None:
        fields.append("pin = ?")
        params.append(str(pin).strip())
    if deactivated is not None:
        fields.append("deactivated = ?")
        params.append(1 if deactivated else 0)
    if next_role is not None:
        fields.append("next_role = ?")
        params.append(next_role)
    if not fields:
        return get_team_by_id(team_id, conn=conn)
    params.append(team_id)

    def _op(c: sqlite3.Connection) -> dict | None:
        c.execute(f"UPDATE teams SET {', '.join(fields)} WHERE id = ?", params)
        return get_team_by_id(team_id, conn=c)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def set_team_role(
    team_id: str,
    new_role: str,
    at_ts: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict | None:
    ts = at_ts if at_ts is not None else time.time()

    def _op(c: sqlite3.Connection) -> dict | None:
        team = get_team_by_id(team_id, conn=c)
        if not team:
            return None
        if team["role"] == new_role:
            return team
        c.execute(
            "UPDATE role_lifecycle SET ended_at = ? WHERE team_id = ? AND ended_at IS NULL",
            (ts, team_id),
        )
        c.execute("UPDATE teams SET role = ? WHERE id = ?", (new_role, team_id))
        if new_role:
            c.execute(
                "INSERT INTO role_lifecycle (team_id, role, started_at, ended_at) VALUES (?, ?, ?, NULL)",
                (team_id, new_role, ts),
            )
        return get_team_by_id(team_id, conn=c)

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def regenerate_team_slug(team_id: str, conn: sqlite3.Connection | None = None) -> dict | None:
    new_slug = generate_slug(7)
    if conn is not None:
        conn.execute("UPDATE teams SET slug = ? WHERE id = ?", (new_slug, team_id))
        return get_team_by_id(team_id, conn=conn)
    with db_session(write=True) as c:
        c.execute("UPDATE teams SET slug = ? WHERE id = ?", (new_slug, team_id))
        return get_team_by_id(team_id, conn=c)


def delete_team(team_id: str, conn: sqlite3.Connection | None = None) -> bool:
    if conn is not None:
        cur = conn.execute("DELETE FROM teams WHERE id = ?", (team_id,))
        return cur.rowcount > 0
    with db_session(write=True) as c:
        cur = c.execute("DELETE FROM teams WHERE id = ?", (team_id,))
        return cur.rowcount > 0


def get_role_history(team_id: str | None = None, conn: sqlite3.Connection | None = None) -> list[dict]:
    sql = "SELECT * FROM role_lifecycle"
    params: tuple = ()
    if team_id is not None:
        sql += " WHERE team_id = ?"
        params = (team_id,)
    sql += " ORDER BY started_at ASC, id ASC"
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_current_role_started_at(team_id: str, conn: sqlite3.Connection | None = None) -> float | None:
    sql = "SELECT started_at FROM role_lifecycle WHERE team_id = ? AND ended_at IS NULL ORDER BY id DESC LIMIT 1"
    if conn is not None:
        row = conn.execute(sql, (team_id,)).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute(sql, (team_id,)).fetchone()
    return float(row["started_at"]) if row else None
