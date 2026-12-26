"""Gezielte Datenbank-Zugriffsfunktionen (Repository Pattern)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from catchme.config import merge_full_config


def get_setting(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))


def get_config(conn: sqlite3.Connection) -> dict:
    raw = get_setting(conn, "config")
    loaded = json.loads(raw) if raw else {}
    return merge_full_config(loaded)


def save_config(conn: sqlite3.Connection, config: dict) -> None:
    set_setting(conn, "config", json.dumps(config, ensure_ascii=False))


def get_flag(conn: sqlite3.Connection, key: str, default: bool = False) -> bool:
    raw = get_setting(conn, key)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes")


def set_flag(conn: sqlite3.Connection, key: str, value: bool) -> None:
    set_setting(conn, key, "1" if value else "0")


def get_all_teams(conn: sqlite3.Connection, include_deactivated: bool = True) -> dict[str, dict]:
    sql = "SELECT * FROM teams"
    if not include_deactivated:
        sql += " WHERE deactivated = 0"
    sql += " ORDER BY sort_order ASC, id ASC"
    rows = conn.execute(sql).fetchall()
    result: dict[str, dict] = {}
    for r in rows:
        result[r["id"]] = {
            "id": r["id"],
            "display_name": r["display_name"],
            "pin": r["pin"],
            "role": r["role"],
            "next_role": r["next_role"],
            "slug": r["slug"],
            "deactivated": bool(r["deactivated"]),
            "manual_tokens": int(r["manual_tokens"] or 0),
            "sort_order": int(r["sort_order"] or 0),
        }
    return result


def get_team_by_slug(conn: sqlite3.Connection, slug: str) -> dict | None:
    row = conn.execute("SELECT * FROM teams WHERE slug = ? LIMIT 1", (slug,)).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "display_name": row["display_name"],
        "pin": row["pin"],
        "role": row["role"],
        "next_role": row["next_role"],
        "slug": row["slug"],
        "deactivated": bool(row["deactivated"]),
        "manual_tokens": int(row["manual_tokens"] or 0),
        "sort_order": int(row["sort_order"] or 0),
    }


def get_team_by_id(conn: sqlite3.Connection, team_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM teams WHERE id = ? LIMIT 1", (team_id,)).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "display_name": row["display_name"],
        "pin": row["pin"],
        "role": row["role"],
        "next_role": row["next_role"],
        "slug": row["slug"],
        "deactivated": bool(row["deactivated"]),
        "manual_tokens": int(row["manual_tokens"] or 0),
        "sort_order": int(row["sort_order"] or 0),
    }


def compute_next_role(role: str, deactivated: bool) -> str:
    if deactivated:
        return role
    if role == "fänger":
        return "läufer"
    if role == "läufer":
        return "fänger"
    return "keine"


def set_team_role(conn: sqlite3.Connection, team_id: str, new_role: str, deactivated: bool, now_iso: str | None = None) -> bool:
    """Ändert die Rolle eines Teams und pflegt automatisch replay_role_lifecycle."""
    now_iso = now_iso or datetime.now(timezone.utc).isoformat()
    row = conn.execute("SELECT role FROM teams WHERE id = ?", (team_id,)).fetchone()
    old_role = row["role"] if row else None
    next_role = compute_next_role(new_role, deactivated)

    conn.execute(
        "UPDATE teams SET role = ?, next_role = ? WHERE id = ?",
        (new_role, next_role, team_id),
    )

    open_life = conn.execute(
        "SELECT id, role FROM replay_role_lifecycle WHERE team_id = ? AND active_until IS NULL ORDER BY id DESC LIMIT 1",
        (team_id,),
    ).fetchone()

    if open_life is None:
        conn.execute(
            "INSERT INTO replay_role_lifecycle (team_id, role, active_from) VALUES (?, ?, ?)",
            (team_id, new_role, now_iso),
        )
    elif open_life["role"] != new_role:
        conn.execute(
            "UPDATE replay_role_lifecycle SET active_until = ? WHERE id = ?",
            (now_iso, open_life["id"]),
        )
        conn.execute(
            "INSERT INTO replay_role_lifecycle (team_id, role, active_from) VALUES (?, ?, ?)",
            (team_id, new_role, now_iso),
        )
    return old_role != new_role


def get_active_stops(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT stop_name FROM active_stops ORDER BY stop_name ASC").fetchall()
    return [r["stop_name"] for r in rows]


def get_bonus_stops(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT stop_name FROM bonus_stops ORDER BY stop_name ASC").fetchall()
    return [r["stop_name"] for r in rows]


def get_stop_history(conn: sqlite3.Connection, max_history: int = 30) -> list[str]:
    rows = conn.execute("SELECT stop_name FROM stop_history ORDER BY id ASC").fetchall()
    hist = [r["stop_name"] for r in rows]
    if max_history > 0 and len(hist) > max_history:
        return hist[-max_history:]
    return hist


def replace_active_stops(conn: sqlite3.Connection, new_stops: list[str], now_iso: str | None = None, reset_history: bool = False) -> None:
    """Ersetzt alle aktiven Haltestellen und pflegt replay_stop_lifecycle exakt mit."""
    now_iso = now_iso or datetime.now(timezone.utc).isoformat()
    current_set = set(get_active_stops(conn))
    new_set = set(new_stops)

    for removed in current_set - new_set:
        conn.execute("DELETE FROM active_stops WHERE stop_name = ?", (removed,))
        conn.execute(
            "UPDATE replay_stop_lifecycle SET active_until = ? WHERE stop_name = ? AND active_until IS NULL",
            (now_iso, removed),
        )

    for added in new_set - current_set:
        conn.execute("INSERT OR IGNORE INTO active_stops (stop_name, activated_at) VALUES (?, ?)", (added, now_iso))
        conn.execute("INSERT INTO replay_stop_lifecycle (stop_name, active_from) VALUES (?, ?)", (added, now_iso))

    if reset_history:
        conn.execute("DELETE FROM stop_history")
        for s in new_stops:
            conn.execute("INSERT INTO stop_history (stop_name, recorded_at) VALUES (?, ?)", (s, now_iso))


def trim_stop_history(conn: sqlite3.Connection, max_history: int) -> None:
    if max_history <= 0:
        conn.execute("DELETE FROM stop_history")
        return
    rows = conn.execute("SELECT id FROM stop_history ORDER BY id DESC LIMIT -1 OFFSET ?", (max_history,)).fetchall()
    if rows:
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(f"DELETE FROM stop_history WHERE id IN ({placeholders})", tuple(ids))


def insert_action_log(
    conn: sqlite3.Connection,
    *,
    log_id: str,
    log_type: str,
    description: str,
    timestamp: str,
    actual_timestamp: str | None = None,
    team_id: str | None = None,
    stop_name: str | None = None,
    hunter_id: str | None = None,
    prey_id: str | None = None,
    points_delta: float | None = None,
    is_late: bool = False,
    admin_only: bool = False,
    auto_approved: bool = False,
    reference_id: str | None = None,
    metadata: dict | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO action_logs (
            id, type, team_id, stop_name, hunter_id, prey_id, points_delta,
            timestamp, actual_timestamp, description, is_late, admin_only,
            auto_approved, reference_id, metadata_json, undone_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        """,
        (
            log_id,
            log_type,
            team_id,
            stop_name,
            hunter_id,
            prey_id,
            points_delta,
            timestamp,
            actual_timestamp,
            description,
            1 if is_late else 0,
            1 if admin_only else 0,
            1 if auto_approved else 0,
            reference_id,
            json.dumps(metadata, ensure_ascii=False) if metadata else None,
        ),
    )


def get_action_logs(conn: sqlite3.Connection, include_admin_only: bool = True, limit: int = 500) -> list[dict]:
    teams = get_all_teams(conn, include_deactivated=True)
    sql = "SELECT * FROM action_logs WHERE undone_at IS NULL"
    if not include_admin_only:
        sql += " AND admin_only = 0"
    sql += " ORDER BY COALESCE(actual_timestamp, timestamp) DESC LIMIT ?"
    rows = conn.execute(sql, (limit,)).fetchall()
    out = []
    for r in rows:
        t_id = r["team_id"]
        h_id = r["hunter_id"]
        p_id = r["prey_id"]
        meta = {}
        if r["metadata_json"]:
            try:
                meta = json.loads(r["metadata_json"])
            except Exception:
                meta = {}
        out.append({
            "id": r["id"],
            "type": r["type"],
            "team": t_id,
            "team_name": teams[t_id]["display_name"] if t_id and t_id in teams else None,
            "stop": r["stop_name"],
            "hunter": h_id,
            "hunter_name": teams[h_id]["display_name"] if h_id and h_id in teams else None,
            "prey": p_id,
            "prey_name": teams[p_id]["display_name"] if p_id and p_id in teams else None,
            "points_delta": r["points_delta"],
            "timestamp": r["timestamp"],
            "actual_timestamp": r["actual_timestamp"],
            "desc": r["description"],
            "is_late": bool(r["is_late"]),
            "admin_only": bool(r["admin_only"]),
            "auto_approved": bool(r["auto_approved"]),
            "reference_id": r["reference_id"],
            "metadata": meta,
        })
    return out


def get_pending_requests(conn: sqlite3.Connection) -> list[dict]:
    teams = get_all_teams(conn, include_deactivated=True)
    rows = conn.execute("SELECT * FROM pending_requests ORDER BY created_at ASC").fetchall()
    out = []
    for r in rows:
        t_id = r["team_id"]
        rep_id = r["reporter_id"]
        h_id = r["hunter_id"]
        p_id = r["prey_id"]
        out.append({
            "id": r["id"],
            "type": r["type"],
            "team": t_id,
            "team_name": teams[t_id]["display_name"] if t_id and t_id in teams else None,
            "stop": r["stop_name"],
            "reporter": rep_id,
            "reporter_name": teams[rep_id]["display_name"] if rep_id and rep_id in teams else None,
            "hunter": h_id,
            "hunter_name": teams[h_id]["display_name"] if h_id and h_id in teams else None,
            "prey": p_id,
            "prey_name": teams[p_id]["display_name"] if p_id and p_id in teams else None,
            "timestamp": r["created_at"],
            "is_late": bool(r["is_late"]),
            "gps_check_until": r["gps_check_until"],
            "notified_admin": bool(r["notified_admin"]),
            "detected_actual_timestamp": r["detected_actual_timestamp"],
            "detected_distance": r["detected_distance"],
            "is_catcher_mission": bool(r["is_catcher_mission"]),
            "powerup_purchase_id": r["powerup_purchase_id"],
        })
    return out
