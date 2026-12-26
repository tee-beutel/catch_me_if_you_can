"""Repository for team_locations, location_history, gps_outages, and geofence_violations."""
from __future__ import annotations

import sqlite3
import time

from catchme.db.connection import db_session


def get_location(team_id: str, conn: sqlite3.Connection | None = None) -> dict | None:
    sql = "SELECT * FROM team_locations WHERE team_id = ?"
    if conn is not None:
        row = conn.execute(sql, (team_id,)).fetchone()
    else:
        with db_session(write=False) as c:
            row = c.execute(sql, (team_id,)).fetchone()
    return dict(row) if row else None


def get_all_locations(conn: sqlite3.Connection | None = None) -> dict[str, dict]:
    sql = "SELECT * FROM team_locations"
    if conn is not None:
        rows = conn.execute(sql).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql).fetchall()
    return {r["team_id"]: dict(r) for r in rows}


def upsert_location(
    team_id: str,
    lat: float,
    lon: float,
    timestamp: float,
    speed: float = 0.0,
    course: float = 0.0,
    altitude: float = 0.0,
    accuracy: float = 0.0,
    battery_level: float | None = None,
    charge: bool | None = None,
    motion: bool | None = None,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """Update team_locations only if timestamp is newer, and throttle location_history to > 1s gaps."""
    now = time.time()
    charge_val = None if charge is None else (1 if charge else 0)
    motion_val = None if motion is None else (1 if motion else 0)

    def _op(c: sqlite3.Connection) -> bool:
        existing = c.execute("SELECT timestamp FROM team_locations WHERE team_id = ?", (team_id,)).fetchone()
        updated_live = False
        if existing is None or float(timestamp) >= float(existing["timestamp"]):
            c.execute(
                """
                INSERT INTO team_locations (
                    team_id, lat, lon, timestamp, speed, course, altitude, accuracy,
                    battery_level, charge, motion, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(team_id) DO UPDATE SET
                    lat = excluded.lat,
                    lon = excluded.lon,
                    timestamp = excluded.timestamp,
                    speed = excluded.speed,
                    course = excluded.course,
                    altitude = excluded.altitude,
                    accuracy = excluded.accuracy,
                    battery_level = excluded.battery_level,
                    charge = excluded.charge,
                    motion = excluded.motion,
                    updated_at = excluded.updated_at
                """,
                (
                    team_id,
                    lat,
                    lon,
                    timestamp,
                    speed,
                    course,
                    altitude,
                    accuracy,
                    battery_level,
                    charge_val,
                    motion_val,
                    now,
                ),
            )
            updated_live = True

        last_hist = c.execute(
            "SELECT timestamp FROM location_history WHERE team_id = ? ORDER BY timestamp DESC LIMIT 1",
            (team_id,),
        ).fetchone()
        if last_hist is None or abs(float(timestamp) - float(last_hist["timestamp"])) > 1.0:
            c.execute(
                """
                INSERT INTO location_history (
                    team_id, lat, lon, timestamp, speed, course, altitude, accuracy,
                    battery_level, charge, motion
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (team_id, lat, lon, timestamp, speed, course, altitude, accuracy, battery_level, charge_val, motion_val),
            )
        return updated_live

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def get_location_history(
    team_id: str,
    since_ts: float | None = None,
    until_ts: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    where = ["team_id = ?"]
    params: list = [team_id]
    if since_ts is not None:
        where.append("timestamp >= ?")
        params.append(float(since_ts))
    if until_ts is not None:
        where.append("timestamp <= ?")
        params.append(float(until_ts))
    sql = f"SELECT * FROM location_history WHERE {' AND '.join(where)} ORDER BY timestamp ASC"
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_all_location_history(since_ts: float | None = None, until_ts: float | None = None, conn: sqlite3.Connection | None = None) -> list[dict]:
    where = []
    params: list = []
    if since_ts is not None:
        where.append("timestamp >= ?")
        params.append(float(since_ts))
    if until_ts is not None:
        where.append("timestamp <= ?")
        params.append(float(until_ts))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM location_history {where_sql} ORDER BY timestamp ASC"
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def open_gps_outage(team_id: str, started_at: float, conn: sqlite3.Connection | None = None) -> bool:
    def _op(c: sqlite3.Connection) -> bool:
        existing = c.execute(
            "SELECT id FROM gps_outages WHERE team_id = ? AND ended_at IS NULL",
            (team_id,),
        ).fetchone()
        if existing:
            return False
        c.execute(
            "INSERT INTO gps_outages (team_id, started_at, ended_at) VALUES (?, ?, NULL)",
            (team_id, float(started_at)),
        )
        return True

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def close_gps_outage(team_id: str, ended_at: float, conn: sqlite3.Connection | None = None) -> bool:
    sql = "UPDATE gps_outages SET ended_at = ? WHERE team_id = ? AND ended_at IS NULL"
    if conn is not None:
        return conn.execute(sql, (float(ended_at), team_id)).rowcount > 0
    with db_session(write=True) as c:
        return c.execute(sql, (float(ended_at), team_id)).rowcount > 0


def list_gps_outages(team_id: str | None = None, only_open: bool = False, conn: sqlite3.Connection | None = None) -> list[dict]:
    where = []
    params: list = []
    if team_id is not None:
        where.append("team_id = ?")
        params.append(team_id)
    if only_open:
        where.append("ended_at IS NULL")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM gps_outages {where_sql} ORDER BY started_at DESC"
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def open_geofence_violation(
    team_id: str,
    violation_type: str,
    zone_name: str,
    started_at: float,
    conn: sqlite3.Connection | None = None,
) -> bool:
    def _op(c: sqlite3.Connection) -> bool:
        existing = c.execute(
            "SELECT id FROM geofence_violations WHERE team_id = ? AND violation_type = ? AND zone_name = ? AND ended_at IS NULL",
            (team_id, violation_type, zone_name),
        ).fetchone()
        if existing:
            return False
        c.execute(
            "INSERT INTO geofence_violations (team_id, violation_type, zone_name, started_at, ended_at) VALUES (?, ?, ?, ?, NULL)",
            (team_id, violation_type, zone_name, float(started_at)),
        )
        return True

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def close_geofence_violations(team_id: str, ended_at: float, keep_keys: set[tuple[str, str]] | None = None, conn: sqlite3.Connection | None = None) -> int:
    def _op(c: sqlite3.Connection) -> int:
        open_rows = c.execute(
            "SELECT id, violation_type, zone_name FROM geofence_violations WHERE team_id = ? AND ended_at IS NULL",
            (team_id,),
        ).fetchall()
        closed = 0
        for row in open_rows:
            key = (row["violation_type"], row["zone_name"])
            if keep_keys is None or key not in keep_keys:
                c.execute("UPDATE geofence_violations SET ended_at = ? WHERE id = ?", (float(ended_at), row["id"]))
                closed += 1
        return closed

    if conn is not None:
        return _op(conn)
    with db_session(write=True) as c:
        return _op(c)


def list_geofence_violations(team_id: str | None = None, only_open: bool = False, conn: sqlite3.Connection | None = None) -> list[dict]:
    where = []
    params: list = []
    if team_id is not None:
        where.append("team_id = ?")
        params.append(team_id)
    if only_open:
        where.append("ended_at IS NULL")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM geofence_violations {where_sql} ORDER BY started_at DESC"
    if conn is not None:
        rows = conn.execute(sql, params).fetchall()
    else:
        with db_session(write=False) as c:
            rows = c.execute(sql, params).fetchall()
    return [dict(r) for r in rows]
