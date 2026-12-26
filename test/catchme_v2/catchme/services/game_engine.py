"""Kern-Spiellogik: Phasen, Rollenwechsel, Haltestellen, Fänge, Undo, Leaderboard & Replay."""
from __future__ import annotations

import random
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:
    import pytz

    def ZoneInfo(tz_str: str):
        return pytz.timezone(tz_str)

from catchme.config import merge_shop_config
from catchme.db.connection import get_db
from catchme.db.repository import (
    get_active_stops,
    get_all_teams,
    get_bonus_stops,
    get_config,
    get_flag,
    get_setting,
    get_stop_history,
    insert_action_log,
    replace_active_stops,
    save_config,
    set_flag,
    set_setting,
    set_team_role,
    trim_stop_history,
)
from catchme.services.geo import parse_iso_utc
from catchme.services.push_service import send_push_async
from catchme.services.score_service import (
    add_score_event,
    format_score_number,
    get_team_score_summaries,
    undo_score_events_by_reference,
)
from catchme.services.stops_service import (
    ensure_dataset_loaded,
    get_new_random_stop,
    get_stops_snapshot,
    select_random_stops,
)
from catchme.services.system_service import write_debug_log


def get_admin_traccar_slug(conn: sqlite3.Connection, config: dict) -> str:
    slug = str(config.get("admin_traccar_slug") or "").strip()
    if not slug:
        slug = f"admin_{uuid.uuid4().hex[:8]}"
        config["admin_traccar_slug"] = slug
        save_config(conn, config)
    return slug


def maintain_bonus_stops(conn: sqlite3.Connection, config: dict, now_iso: str | None = None) -> tuple[list[str], bool]:
    """Hält die Anzahl aktiver Bonushaltestellen konsistent mit config['num_bonus_stops']."""
    now_iso = now_iso or datetime.now(timezone.utc).isoformat()
    active = get_active_stops(conn)
    active_set = set(active)
    old_bonus = get_bonus_stops(conn)

    # Nicht mehr aktive entfernen
    cleaned = [s for s in old_bonus if s in active_set]
    try:
        target_num = max(0, int(config.get("num_bonus_stops", 1) or 0))
    except (ValueError, TypeError):
        target_num = 1

    if len(cleaned) > target_num:
        cleaned = cleaned[:target_num]
    elif len(cleaned) < target_num:
        candidates = [s for s in active if s not in set(cleaned)]
        needed = target_num - len(cleaned)
        if candidates and needed > 0:
            cleaned.extend(random.sample(candidates, min(needed, len(candidates))))

    changed = set(cleaned) != set(old_bonus)
    if changed:
        conn.execute("DELETE FROM bonus_stops")
        for s in cleaned:
            conn.execute("INSERT OR IGNORE INTO bonus_stops (stop_name, activated_at) VALUES (?, ?)", (s, now_iso))
    return sorted(cleaned), changed


def _parse_local_datetime(iso_str: str, tz) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
        if hasattr(tz, "localize"):
            return tz.localize(dt.replace(tzinfo=None))
        return dt.replace(tzinfo=tz)
    except ValueError:
        return None


def evaluate_and_advance_game_phase(conn: sqlite3.Connection, allow_mutations: bool = True) -> dict:
    """
    Berechnet die aktuelle Spielphase und führt (falls allow_mutations=True) zeitgesteuerte
    Übergänge aus: 30-Min.-Rollenzuweisung, Halbzeit-Rollentausch & Phasen-Pushes.
    """
    config = get_config(conn)
    dataset = get_setting(conn, "active_stops_dataset")
    ensure_dataset_loaded(dataset)

    tz = ZoneInfo(config.get("timezone", "Europe/Berlin"))
    now_local = datetime.now(tz)
    now_utc = datetime.now(timezone.utc)
    now_utc_iso = now_utc.isoformat()

    start_dt = _parse_local_datetime(config.get("start_time", ""), tz)
    end_dt = _parse_local_datetime(config.get("end_time", ""), tz)

    if not start_dt or not end_dt or end_dt <= start_dt:
        return {
            "phase": "inactive",
            "start_iso": None,
            "end_iso": None,
            "mid_iso": None,
            "now_iso": now_local.isoformat(),
            "roles_assigned": get_flag(conn, "roles_assigned", False),
            "roles_swapped": get_flag(conn, "roles_swapped", False),
            "pushes": [],
        }

    queued_pushes: list[dict] = []
    roles_assigned = get_flag(conn, "roles_assigned", False)
    roles_swapped = get_flag(conn, "roles_swapped", False)

    # 1. Automatische Rollenzuweisung 30 Min. vor Spielbeginn
    role_assign_dt = start_dt - timedelta(minutes=30)
    if allow_mutations and now_local >= role_assign_dt and not roles_assigned:
        teams = get_all_teams(conn, include_deactivated=False)
        active_ids = list(teams.keys())
        num_active = len(active_ids)
        if num_active > 0:
            ex_runners = sum(1 for tid in active_ids if teams[tid]["role"] == "läufer")
            ex_catchers = sum(1 for tid in active_ids if teams[tid]["role"] == "fänger")
            unassigned = [tid for tid in active_ids if teams[tid]["role"] not in ("läufer", "fänger")]

            if random.choice([True, False]):
                target_runners = (num_active + 1) // 2
                target_catchers = num_active - target_runners
            else:
                target_catchers = (num_active + 1) // 2
                target_runners = num_active - target_catchers

            need_r = max(0, target_runners - ex_runners)
            need_c = max(0, target_catchers - ex_catchers)
            if need_r + need_c != len(unassigned):
                need_r = min(need_r, len(unassigned))
                need_c = len(unassigned) - need_r

            pool = ["läufer"] * need_r + ["fänger"] * need_c
            random.shuffle(pool)

            for idx, tid in enumerate(unassigned):
                role_new = pool[idx]
                set_team_role(conn, tid, role_new, False, now_utc_iso)
                insert_action_log(
                    conn,
                    log_id=str(uuid.uuid4()),
                    log_type="role_change",
                    team_id=tid,
                    timestamp=now_utc_iso,
                    actual_timestamp=now_utc_iso,
                    description=role_new,
                    admin_only=True,
                )
                queued_pushes.append({
                    "targets": [tid],
                    "event_type": "phase_role_changes",
                    "title": "Rolle zugewiesen",
                    "body": f"Eure Rolle für das Spiel steht fest: Ihr startet als {role_new.upper()}!",
                })

            set_flag(conn, "roles_assigned", True)
            roles_assigned = True
            if unassigned:
                insert_action_log(
                    conn,
                    log_id=str(uuid.uuid4()),
                    log_type="system",
                    timestamp=now_utc_iso,
                    description="Die Rollen wurden automatisch zugewiesen!",
                )

    # 2. Halbzeit-Rollentausch
    mid_dt = None
    if config.get("enable_mid_game_swap", True):
        mid_dt = start_dt + (end_dt - start_dt) / 2
        if allow_mutations and now_local >= mid_dt and not roles_swapped:
            teams = get_all_teams(conn, include_deactivated=False)
            for tid, tdata in teams.items():
                cur_role = tdata["role"]
                new_role = "fänger" if cur_role == "läufer" else ("läufer" if cur_role == "fänger" else None)
                if new_role:
                    set_team_role(conn, tid, new_role, False, now_utc_iso)
                    insert_action_log(
                        conn,
                        log_id=str(uuid.uuid4()),
                        log_type="role_change",
                        team_id=tid,
                        timestamp=now_utc_iso,
                        actual_timestamp=now_utc_iso,
                        description=new_role,
                        admin_only=True,
                    )
                    queued_pushes.append({
                        "targets": [tid],
                        "event_type": "phase_role_changes",
                        "title": "Halbzeit-Rollentausch",
                        "body": f"Halbzeit! Eure neue Rolle lautet jetzt: {new_role.upper()}!",
                    })

            set_flag(conn, "roles_swapped", True)
            roles_swapped = True

            # Aktive Powerups zur Halbzeit beenden (Tokens bleiben bei 'freeze' erhalten)
            conn.execute("UPDATE powerup_purchases SET status = 'expired' WHERE status = 'active'")

            # Offene Stop-Anfragen von ehemaligen Läufern bereinigen
            conn.execute(
                """
                DELETE FROM pending_requests
                WHERE type = 'stop' AND is_catcher_mission = 0
                  AND team_id IN (SELECT id FROM teams WHERE role != 'läufer')
                """
            )

            if config.get("shuffle_stops_on_swap", True):
                new_stops = select_random_stops(int(config.get("target_stops", 12)))
                replace_active_stops(conn, new_stops, now_utc_iso, reset_history=True)
                maintain_bonus_stops(conn, config, now_utc_iso)
                desc = "HALBZEIT! Die Rollen wurden getauscht und die Haltestellen neu ausgewürfelt."
            else:
                desc = "HALBZEIT! Die Rollen aller aktiven Teams wurden getauscht."

            insert_action_log(
                conn,
                log_id=str(uuid.uuid4()),
                log_type="system",
                timestamp=now_utc_iso,
                description=desc,
            )

    # 3. Phasenberechnung
    pre_start = start_dt - timedelta(minutes=5)
    post_end = end_dt + timedelta(minutes=5)

    if now_local < pre_start:
        phase = "inactive"
    elif pre_start <= now_local < start_dt:
        phase = "pre_game"
    elif start_dt <= now_local <= end_dt:
        phase = "game"
    elif end_dt < now_local <= post_end:
        phase = "post_game"
    else:
        phase = "finished"

    # 4. Einmalige Phasenwechsel-Benachrichtigung
    if allow_mutations:
        last_notified = get_setting(conn, "last_notified_phase")
        if last_notified != phase:
            set_setting(conn, "last_notified_phase", phase)
            if last_notified is not None and phase in ("pre_game", "game", "post_game", "finished"):
                msgs = {
                    "pre_game": ("Pre-Game gestartet", "Noch 5 Minuten bis Spielbeginn!"),
                    "game": ("Das Spiel hat begonnen!", "Viel Erfolg – die Jagd ist eröffnet!"),
                    "post_game": ("Spielzeit abgelaufen", "Post-Game: Nachträge sind noch 5 Minuten möglich."),
                    "finished": ("Spiel beendet!", "Die Spielrunde ist vollständig abgeschlossen."),
                }
                title, body = msgs[phase]
                active_ids = list(get_all_teams(conn, include_deactivated=False).keys())
                if active_ids:
                    queued_pushes.append({
                        "targets": active_ids,
                        "event_type": "phase_role_changes",
                        "title": title,
                        "body": body,
                    })

    return {
        "phase": phase,
        "start_iso": start_dt.isoformat(),
        "end_iso": end_dt.isoformat(),
        "mid_iso": mid_dt.isoformat() if mid_dt else None,
        "now_iso": now_local.isoformat(),
        "roles_assigned": roles_assigned,
        "roles_swapped": roles_swapped,
        "pushes": queued_pushes,
    }


def dispatch_queued_pushes(pushes: list[dict]) -> None:
    for item in pushes or []:
        send_push_async(
            item.get("targets"),
            item.get("event_type", "info"),
            item.get("title", "Catch Me"),
            item.get("body", ""),
            url=item.get("url"),
            force=bool(item.get("force", False)),
            exclude_team_ids=item.get("exclude_team_ids"),
        )


def execute_stop_catch(
    conn: sqlite3.Connection,
    *,
    stop_name: str,
    team_id: str | None,
    is_late: bool = False,
    submitted_ts: str | None = None,
    actual_ts: str | None = None,
    auto_approved: bool = False,
    is_catcher_mission: bool = False,
    powerup_purchase_id: str | None = None,
) -> tuple[str, list[dict]]:
    """
    Verbucht eine erreichte Haltestelle sauber im score_events-Ledger.
    Bonushaltestellen erhalten eine eigene 'stop_bonus'-Buchung (keine manuellen Punkte!).
    """
    config = get_config(conn)
    teams = get_all_teams(conn, include_deactivated=True)
    snap = get_stops_snapshot()
    stops_map = snap["stops_data"]

    now_iso = datetime.now(timezone.utc).isoformat()
    sub_iso = submitted_ts or now_iso
    action_id = str(uuid.uuid4())
    pushes: list[dict] = []

    is_neutral = not team_id
    display_name = teams[team_id]["display_name"] if (team_id and team_id in teams) else None
    base_pts = float(config.get("points_stop_reached", 2))
    bonus_extra = float(config.get("bonus_stop_extra_points", 2))

    active_stops = get_active_stops(conn)
    bonus_stops = get_bonus_stops(conn)
    is_bonus = (not is_catcher_mission) and (not is_neutral) and (stop_name in bonus_stops)

    awarded_main_pts = 0.0
    if not is_neutral and team_id in teams:
        if is_catcher_mission:
            awarded_main_pts = base_pts
            add_score_event(
                conn,
                team_id=team_id,
                category="catcher_mission",
                points=awarded_main_pts,
                reference_id=action_id,
                stop_name=stop_name,
                description=f"Fänger-Mission: {stop_name}",
                submitted_at=sub_iso,
                actual_timestamp=actual_ts,
                is_late=is_late,
            )
            if powerup_purchase_id:
                conn.execute(
                    "UPDATE powerup_purchases SET status = 'completed', completed_at = ? WHERE id = ?",
                    (now_iso, powerup_purchase_id),
                )
        else:
            factor = float(stops_map.get(stop_name, {}).get("factor", 1.0))
            awarded_main_pts = round(factor * base_pts, 2)
            add_score_event(
                conn,
                team_id=team_id,
                category="stop",
                points=awarded_main_pts,
                reference_id=action_id,
                stop_name=stop_name,
                description=f"Haltestelle erreicht: {stop_name} (Faktor {factor})",
                submitted_at=sub_iso,
                actual_timestamp=actual_ts,
                is_late=is_late,
            )

    new_stop = None
    if not is_catcher_mission and stop_name in active_stops:
        lifecycle_ts = actual_ts or sub_iso
        conn.execute("DELETE FROM active_stops WHERE stop_name = ?", (stop_name,))
        conn.execute(
            "UPDATE replay_stop_lifecycle SET active_until = ? WHERE stop_name = ? AND active_until IS NULL",
            (lifecycle_ts, stop_name),
        )
        max_hist = int(config.get("max_history", 30))
        remaining = [s for s in active_stops if s != stop_name]
        history = get_stop_history(conn, max_hist)
        new_stop = get_new_random_stop(remaining, history)
        if new_stop:
            conn.execute("INSERT OR IGNORE INTO active_stops (stop_name, activated_at) VALUES (?, ?)", (new_stop, lifecycle_ts))
            conn.execute("INSERT INTO stop_history (stop_name, recorded_at) VALUES (?, ?)", (new_stop, lifecycle_ts))
            conn.execute("INSERT INTO replay_stop_lifecycle (stop_name, active_from) VALUES (?, ?)", (new_stop, lifecycle_ts))
            trim_stop_history(conn, max_hist)

    new_bonus_list, bonus_changed = maintain_bonus_stops(conn, config, now_iso)

    if is_neutral:
        desc = f"Haltestelle '{stop_name}' wurde neutral ausgetauscht."
        admin_only = True
    elif is_catcher_mission:
        desc = f"{display_name} (Fänger-Mission) hat '{stop_name}' erreicht (+{format_score_number(awarded_main_pts)} Pkt.)."
        if is_late:
            desc += " (Nachtrag)"
        admin_only = False
    else:
        desc = f"{display_name} hat die Haltestelle '{stop_name}' erreicht (+{format_score_number(awarded_main_pts)} Pkt.)."
        if is_late:
            desc += " (Nachtrag)"
        admin_only = False

    insert_action_log(
        conn,
        log_id=action_id,
        log_type="stop",
        team_id=team_id if not is_neutral else None,
        stop_name=stop_name,
        points_delta=awarded_main_pts if not is_neutral else 0.0,
        timestamp=sub_iso,
        actual_timestamp=actual_ts,
        description=desc,
        is_late=is_late,
        admin_only=admin_only,
        auto_approved=auto_approved,
        metadata={"is_catcher_mission": is_catcher_mission, "is_bonus": is_bonus, "new_stop": new_stop},
    )

    # Saubere getrennte Buchung für Bonushaltestellen (KEINE manuelle Punktekorrektur!)
    if is_bonus and team_id in teams:
        add_score_event(
            conn,
            team_id=team_id,
            category="stop_bonus",
            points=bonus_extra,
            reference_id=action_id,
            stop_name=stop_name,
            description=f"Bonushaltestelle: {stop_name}",
            submitted_at=sub_iso,
            actual_timestamp=actual_ts,
            is_late=is_late,
        )
        insert_action_log(
            conn,
            log_id=str(uuid.uuid4()),
            log_type="bonus_points",
            team_id=team_id,
            stop_name=stop_name,
            points_delta=bonus_extra,
            timestamp=sub_iso,
            actual_timestamp=actual_ts,
            description=f"Bonus-Haltestelle '{stop_name}' erreicht: +{format_score_number(bonus_extra)} Extrapunkte für {display_name}!",
            is_late=is_late,
            admin_only=False,
            reference_id=action_id,
        )

    # Rollenabhängige Push-Benachrichtigungen
    if not is_catcher_mission:
        if is_neutral:
            runners = [tid for tid, td in teams.items() if not td["deactivated"] and td["role"] == "läufer"]
            if runners:
                msg = f"Haltestelle '{stop_name}' wurde neutral ausgetauscht."
                if new_stop:
                    msg += f" Neu aktiv: '{new_stop}'."
                pushes.append({"targets": runners, "event_type": "stop_events", "title": "Haltestelle ausgetauscht", "body": msg})
        else:
            for tid, td in teams.items():
                if td["deactivated"] or tid == team_id:
                    continue
                if td["role"] == "läufer":
                    msg = f"{display_name} hat '{stop_name}' erreicht."
                    if new_stop:
                        msg += f" Neu aktiv: '{new_stop}'."
                else:
                    msg = f"{display_name} hat '{stop_name}' erreicht."
                pushes.append({"targets": [tid], "event_type": "stop_events", "title": "Haltestelle erreicht", "body": msg})

        if bonus_changed and int(config.get("num_bonus_stops", 0) or 0) > 0:
            runners = [tid for tid, td in teams.items() if not td["deactivated"] and td["role"] == "läufer"]
            if runners:
                pushes.append({
                    "targets": runners,
                    "event_type": "bonus_stops",
                    "title": "Bonus-Haltestellen aktualisiert",
                    "body": f"Aktuelle Bonus-Haltestelle(n): {', '.join(new_bonus_list)}",
                })

    write_debug_log("game_actions", {
        "action": "stop_catch",
        "stop": stop_name,
        "team": team_id,
        "is_bonus": is_bonus,
        "is_catcher_mission": is_catcher_mission,
        "auto_approved": auto_approved,
        "points": awarded_main_pts,
    })
    return action_id, pushes


def execute_team_catch(
    conn: sqlite3.Connection,
    *,
    hunter_id: str,
    prey_id: str,
    is_late: bool = False,
    submitted_ts: str | None = None,
    actual_ts: str | None = None,
) -> tuple[str | None, list[dict]]:
    """Verbucht einen Fang inkl. sauberer Kopfgeld-Prüfung (bounty_reward statt manual_points)."""
    config = get_config(conn)
    teams = get_all_teams(conn, include_deactivated=True)
    if hunter_id not in teams or prey_id not in teams or hunter_id == prey_id:
        return None, []

    now_iso = datetime.now(timezone.utc).isoformat()
    sub_iso = submitted_ts or now_iso
    eff_act_iso = actual_ts or sub_iso
    action_id = str(uuid.uuid4())
    pushes: list[dict] = []

    hunter_name = teams[hunter_id]["display_name"]
    prey_name = teams[prey_id]["display_name"]
    pts_hunter = float(config.get("points_caught_team", 5))
    pts_prey = float(config.get("points_was_caught", -3))

    add_score_event(
        conn,
        team_id=hunter_id,
        category="catch_hunter",
        points=pts_hunter,
        reference_id=action_id,
        other_team_id=prey_id,
        description=f"Fang: {prey_name}",
        submitted_at=sub_iso,
        actual_timestamp=actual_ts,
        is_late=is_late,
    )
    add_score_event(
        conn,
        team_id=prey_id,
        category="catch_prey",
        points=pts_prey,
        reference_id=action_id,
        other_team_id=hunter_id,
        description=f"Gefangen von {hunter_name}",
        submitted_at=sub_iso,
        actual_timestamp=actual_ts,
        is_late=is_late,
    )

    desc = f"{hunter_name} (Fänger) hat {prey_name} (Läufer) gefangen."
    if is_late:
        desc += " (Nachtrag)"

    insert_action_log(
        conn,
        log_id=action_id,
        log_type="catch",
        hunter_id=hunter_id,
        prey_id=prey_id,
        points_delta=pts_hunter,
        timestamp=sub_iso,
        actual_timestamp=actual_ts,
        description=desc,
        is_late=is_late,
        admin_only=False,
    )

    # Kopfgeld-Prüfung (sauber als bounty_reward gebucht!)
    catch_dt = parse_iso_utc(eff_act_iso)
    if catch_dt:
        shop_cfg = merge_shop_config(config.get("powerup_shop"))
        default_extra = int(shop_cfg["catalog"].get("bounty", {}).get("extra_points", 3) or 3)
        rows = conn.execute(
            """
            SELECT id, buyer_team_id, active_from, expires_at, payload_json
            FROM powerup_purchases
            WHERE powerup_type = 'bounty' AND target_team_id = ? AND status = 'active'
            """,
            (prey_id,),
        ).fetchall()
        for r in rows:
            if r["buyer_team_id"] != hunter_id:
                continue
            dt_from = parse_iso_utc(r["active_from"])
            dt_exp = parse_iso_utc(r["expires_at"])
            if dt_from and dt_exp and dt_from <= catch_dt <= dt_exp:
                import json as _json
                extra_pts = default_extra
                try:
                    pl = _json.loads(r["payload_json"] or "{}")
                    if pl.get("extra_points") is not None:
                        extra_pts = int(pl["extra_points"])
                except Exception:
                    pass
                add_score_event(
                    conn,
                    team_id=hunter_id,
                    category="bounty_reward",
                    points=float(extra_pts),
                    reference_id=action_id,
                    other_team_id=prey_id,
                    description=f"Kopfgeld auf {prey_name} kassiert",
                    submitted_at=sub_iso,
                    actual_timestamp=actual_ts,
                    is_late=is_late,
                )
                insert_action_log(
                    conn,
                    log_id=str(uuid.uuid4()),
                    log_type="bounty_reward",
                    team_id=hunter_id,
                    prey_id=prey_id,
                    points_delta=float(extra_pts),
                    timestamp=sub_iso,
                    actual_timestamp=actual_ts,
                    description=f"Kopfgeld kassiert: +{extra_pts} Extrapunkte für {hunter_name} (Fang von {prey_name})!",
                    is_late=is_late,
                    admin_only=False,
                    reference_id=action_id,
                )
                conn.execute(
                    "UPDATE powerup_purchases SET status = 'completed', completed_at = ? WHERE id = ?",
                    (eff_act_iso, r["id"]),
                )

    active_ids = [tid for tid, td in teams.items() if not td["deactivated"]]
    if active_ids:
        pushes.append({
            "targets": active_ids,
            "event_type": "catch_events",
            "title": "Fang gemeldet",
            "body": f"{hunter_name} hat {prey_name} gefangen.",
        })

    write_debug_log("game_actions", {
        "action": "team_catch",
        "hunter": hunter_id,
        "prey": prey_id,
        "is_late": is_late,
    })
    return action_id, pushes


def execute_admin_catch_reward(
    conn: sqlite3.Connection,
    *,
    hunter_id: str,
    powerup_purchase_id: str | None = None,
    is_late: bool = False,
) -> tuple[str | None, list[dict]]:
    """Verbucht Catch-the-Admin-Extrapunkte sauber als 'admin_catch_reward'."""
    config = get_config(conn)
    teams = get_all_teams(conn, include_deactivated=True)
    if hunter_id not in teams:
        return None, []

    shop_cfg = merge_shop_config(config.get("powerup_shop"))
    extra_pts = float(shop_cfg["catalog"].get("catch_admin", {}).get("extra_points", 3) or 3)
    now_iso = datetime.now(timezone.utc).isoformat()
    action_id = str(uuid.uuid4())
    h_name = teams[hunter_id]["display_name"]

    add_score_event(
        conn,
        team_id=hunter_id,
        category="admin_catch_reward",
        points=extra_pts,
        reference_id=action_id,
        description="Catch the Admin erfolgreich",
        submitted_at=now_iso,
        actual_timestamp=now_iso,
        is_late=is_late,
    )
    insert_action_log(
        conn,
        log_id=action_id,
        log_type="admin_catch",
        team_id=hunter_id,
        points_delta=extra_pts,
        timestamp=now_iso,
        actual_timestamp=now_iso,
        description=f"Admin gefangen! +{format_score_number(extra_pts)} Extrapunkte für {h_name}!",
        is_late=is_late,
        admin_only=False,
    )
    if powerup_purchase_id:
        conn.execute(
            "UPDATE powerup_purchases SET status = 'completed', completed_at = ? WHERE id = ?",
            (now_iso, powerup_purchase_id),
        )

    pushes = [{
        "targets": [hunter_id],
        "event_type": "powerup_alarms",
        "title": "Admin-Fang bestätigt!",
        "body": f"Glückwunsch! +{format_score_number(extra_pts)} Extrapunkte gutgeschrieben.",
    }]
    return action_id, pushes


def add_manual_point_adjustment(conn: sqlite3.Connection, team_id: str, points: float, reason: str = "") -> tuple[bool, str]:
    teams = get_all_teams(conn, include_deactivated=True)
    if team_id not in teams:
        return False, "Team nicht gefunden."
    if points == 0:
        return False, "Punktzahl muss ungleich 0 sein."

    now_iso = datetime.now(timezone.utc).isoformat()
    action_id = str(uuid.uuid4())
    t_name = teams[team_id]["display_name"]
    pts_fmt = format_score_number(points)
    sign_str = f"+{pts_fmt}" if points > 0 else f"{pts_fmt}"
    reason_clean = reason.strip()
    desc = f"Manuelle Punktekorrektur für {t_name}: {sign_str} Punkte"
    if reason_clean:
        desc += f" ({reason_clean})"

    add_score_event(
        conn,
        team_id=team_id,
        category="manual_adjustment",
        points=float(points),
        reference_id=action_id,
        description=reason_clean or "Manuelle Korrektur",
        submitted_at=now_iso,
        actual_timestamp=None,
    )
    insert_action_log(
        conn,
        log_id=action_id,
        log_type="manual_points",
        team_id=team_id,
        points_delta=float(points),
        timestamp=now_iso,
        description=desc,
        admin_only=False,
    )
    return True, action_id


def undo_logged_action(conn: sqlite3.Connection, action_id: str) -> tuple[bool, str]:
    """Macht eine Aktion inkl. aller verknüpften Score-Buchungen & Kind-Logs atomar rückgängig."""
    now_iso = datetime.now(timezone.utc).isoformat()
    log = conn.execute("SELECT * FROM action_logs WHERE id = ? AND undone_at IS NULL", (action_id,)).fetchone()
    if not log:
        pu = conn.execute("SELECT id FROM powerup_purchases WHERE id = ?", (action_id,)).fetchone()
        if pu:
            conn.execute("UPDATE powerup_purchases SET status = 'undone' WHERE id = ?", (action_id,))
            return True, "Powerup rückgängig gemacht."
        return False, "Aktion nicht gefunden oder bereits rückgängig gemacht."

    # Wenn Kind-Log (z. B. bonus_points) angeklickt wurde, nur eigene Buchung oder Parent behandeln
    target_ref = log["id"]
    undo_score_events_by_reference(conn, target_ref)
    conn.execute("UPDATE action_logs SET undone_at = ? WHERE id = ? OR reference_id = ?", (now_iso, target_ref, target_ref))

    if log["type"] == "stop" and log["stop_name"]:
        import json as _json
        meta = {}
        try:
            meta = _json.loads(log["metadata_json"] or "{}")
        except Exception:
            pass
        if not meta.get("is_catcher_mission"):
            conn.execute(
                "INSERT OR IGNORE INTO active_stops (stop_name, activated_at) VALUES (?, ?)",
                (log["stop_name"], now_iso),
            )
            conn.execute(
                "INSERT INTO replay_stop_lifecycle (stop_name, active_from) VALUES (?, ?)",
                (log["stop_name"], now_iso),
            )
    elif log["type"] == "powerup":
        conn.execute("UPDATE powerup_purchases SET status = 'undone' WHERE id = ?", (action_id,))

    write_debug_log("game_actions", {"action": "undo", "action_id": action_id, "type": log["type"]})
    return True, "Aktion rückgängig gemacht."


def build_public_leaderboard(conn: sqlite3.Connection) -> list[dict]:
    teams = get_all_teams(conn, include_deactivated=False)
    scores = get_team_score_summaries(conn)
    board = []
    for tid, tdata in teams.items():
        s = scores.get(tid, {"total": 0, "breakdown": {}})
        board.append({
            "id": tid,
            "display_name": tdata["display_name"],
            "score": s["total"],
            "score_breakdown": s.get("breakdown", {}),
            "role": tdata["role"],
            "next_role": tdata["next_role"],
        })
    board.sort(key=lambda x: (-float(x["score"]), x["display_name"].lower()))
    return board


def build_admin_leaderboard(conn: sqlite3.Connection, phase_info: dict) -> list[dict]:
    from catchme.services.powerup_service import calculate_team_tokens, expire_outdated_powerups

    config = get_config(conn)
    tz = ZoneInfo(config.get("timezone", "Europe/Berlin"))
    now_utc = datetime.now(timezone.utc)
    expire_outdated_powerups(conn, now_utc)

    start_dt_utc = parse_iso_utc(phase_info.get("start_iso"))
    end_dt_utc = parse_iso_utc(phase_info.get("end_iso"))
    pre_start_utc = (start_dt_utc - timedelta(minutes=5)) if start_dt_utc else None

    teams = get_all_teams(conn, include_deactivated=True)
    scores = get_team_score_summaries(conn)
    shop_cfg = merge_shop_config(config.get("powerup_shop"))

    all_outages = conn.execute("SELECT team_id, offline_from, offline_until FROM gps_outages").fetchall()
    all_violations = conn.execute("SELECT team_id, violation_from, violation_until FROM geofence_violations").fetchall()
    locs = {
        r["team_id"]: dict(r)
        for r in conn.execute("SELECT * FROM team_locations").fetchall()
    }

    active_pu_by_team: dict[str, list[dict]] = {}
    for pr in conn.execute(
        "SELECT id, buyer_team_id, powerup_type, target_team_id, target_stop, expires_at FROM powerup_purchases WHERE status = 'active'"
    ).fetchall():
        pu_name = shop_cfg["catalog"].get(pr["powerup_type"], {}).get("name", pr["powerup_type"])
        active_pu_by_team.setdefault(pr["buyer_team_id"], []).append({
            "id": pr["id"],
            "type": pr["powerup_type"],
            "name": pu_name,
            "target_team_id": pr["target_team_id"],
            "target_stop": pr["target_stop"],
            "expires_at": pr["expires_at"],
        })

    board = []
    for tid, tdata in teams.items():
        s = scores.get(tid, {
            "total": 0,
            "breakdown": {
                "stops": 0, "stop_bonus": 0, "catcher_mission": 0,
                "catch_hunter": 0, "catch_prey": 0, "bounty_reward": 0,
                "admin_catch_reward": 0, "manual_adjustment": 0,
            },
            "stops": [], "caught": [], "caught_by": [],
        })
        tok = calculate_team_tokens(
            conn, config, tid, tdata, phase_info["phase"],
            phase_info.get("start_iso"), phase_info.get("end_iso"), now_dt=now_utc
        )

        # Offline-Intervalle
        off_sec = 0.0
        off_list = []
        for o in all_outages:
            if o["team_id"] != tid:
                continue
            o_s = parse_iso_utc(o["offline_from"])
            o_e = parse_iso_utc(o["offline_until"]) or (end_dt_utc if (end_dt_utc and now_utc > end_dt_utc) else now_utc)
            if not o_s or not o_e:
                continue
            if pre_start_utc and o_s < pre_start_utc:
                o_s = pre_start_utc
            if end_dt_utc and o_e > end_dt_utc:
                o_e = end_dt_utc
            if o_s < o_e:
                off_sec += (o_e - o_s).total_seconds()
                off_list.append({
                    "start_time_str": o_s.astimezone(tz).strftime("%H:%M"),
                    "end_time_str": o_e.astimezone(tz).strftime("%H:%M") if o["offline_until"] else None,
                })

        # Geofence-Verstöße
        viol_sec = 0.0
        viol_list = []
        for v in all_violations:
            if v["team_id"] != tid:
                continue
            v_s = parse_iso_utc(v["violation_from"])
            v_e = parse_iso_utc(v["violation_until"]) or (end_dt_utc if (end_dt_utc and now_utc > end_dt_utc) else now_utc)
            if not v_s or not v_e:
                continue
            if pre_start_utc and v_s < pre_start_utc:
                v_s = pre_start_utc
            if end_dt_utc and v_e > end_dt_utc:
                v_e = end_dt_utc
            if v_s < v_e:
                viol_sec += (v_e - v_s).total_seconds()
                viol_list.append({
                    "start_time_str": v_s.astimezone(tz).strftime("%H:%M"),
                    "end_time_str": v_e.astimezone(tz).strftime("%H:%M") if v["violation_until"] else None,
                })

        loc_row = locs.get(tid)
        telemetry = None
        if loc_row:
            telemetry = {
                "batteryLevel": loc_row.get("battery_level"),
                "charge": bool(loc_row["charge"]) if loc_row.get("charge") is not None else None,
                "motion": bool(loc_row["motion"]) if loc_row.get("motion") is not None else None,
                "altitude": loc_row.get("altitude"),
                "speed": loc_row.get("speed"),
                "course": loc_row.get("course"),
                "accuracy": loc_row.get("accuracy"),
                "updated_at": loc_row.get("updated_at"),
            }

        board.append({
            "id": tid,
            "display_name": tdata["display_name"],
            "score": s["total"],
            "score_breakdown": s["breakdown"],
            "role": tdata["role"],
            "next_role": tdata["next_role"],
            "stops": s["stops"],
            "caught": s["caught"],
            "caught_by": s["caught_by"],
            "deactivated": tdata["deactivated"],
            "manual_points": s["breakdown"]["manual_adjustment"],
            "bonus_points": format_score_number(
                float(s["breakdown"]["stop_bonus"])
                + float(s["breakdown"]["bounty_reward"])
                + float(s["breakdown"]["admin_catch_reward"])
            ),
            "tokens": tok["balance"],
            "active_powerups": active_pu_by_team.get(tid, []),
            "total_offline_seconds": off_sec,
            "offline_warnings": off_list,
            "total_violation_seconds": viol_sec,
            "geofence_violations": viol_list,
            "telemetry": telemetry,
        })

    board.sort(key=lambda x: (-float(x["score"]), x["display_name"].lower()))
    return board


def build_replay_payload(conn: sqlite3.Connection, is_admin: bool) -> dict:
    phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=False)
    config = get_config(conn)
    snap = get_stops_snapshot()
    stops_map = snap["stops_data"]

    if not phase_info["start_iso"] or not phase_info["end_iso"]:
        return {"error": "Keine Spielzeiten konfiguriert."}

    start_dt = parse_iso_utc(phase_info["start_iso"])
    end_dt = parse_iso_utc(phase_info["end_iso"])
    now_dt = parse_iso_utc(phase_info["now_iso"])
    mid_dt = parse_iso_utc(phase_info["mid_iso"]) if phase_info["mid_iso"] else None
    phase = phase_info["phase"]

    is_second_half = bool(mid_dt and now_dt >= mid_dt)
    replay_start = start_dt - timedelta(minutes=5)

    if not is_admin:
        if phase in ("inactive", "pre_game") or (phase == "game" and not is_second_half):
            return {
                "error": "Das Replay ist während der 1. Halbzeit gesperrt und wird zur Halbzeitpause für die erste Spielhälfte freigeschaltet."
            }
        replay_end = mid_dt if (phase == "game" and is_second_half) else (end_dt + timedelta(minutes=3))
    else:
        if phase in ("inactive", "pre_game"):
            replay_end = start_dt
        elif phase == "game":
            replay_end = min(now_dt - timedelta(seconds=30), end_dt)
        else:
            replay_end = end_dt + timedelta(minutes=3)

    if replay_end < replay_start:
        replay_end = replay_start

    teams = get_all_teams(conn, include_deactivated=True)
    locations: dict[str, list[dict]] = {tid: [] for tid in teams}

    sql_start = (replay_start - timedelta(minutes=1)).isoformat()
    sql_end = (replay_end + timedelta(minutes=1)).isoformat()
    for r in conn.execute(
        "SELECT team_id, lat, lon, timestamp FROM location_history WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp ASC",
        (sql_start, sql_end),
    ).fetchall():
        pt_dt = parse_iso_utc(r["timestamp"])
        if pt_dt and replay_start <= pt_dt <= replay_end:
            locations.setdefault(r["team_id"], []).append({
                "lat": r["lat"],
                "lon": r["lon"],
                "ts": int(pt_dt.timestamp() * 1000),
            })

    def _closest_coords(pts: list[dict], target_ms: int, max_diff_ms: int = 600_000):
        if not pts:
            return None, None
        c = min(pts, key=lambda p: abs(p["ts"] - target_ms))
        return (c["lat"], c["lon"]) if abs(c["ts"] - target_ms) <= max_diff_ms else (None, None)

    # Saubere Score-Events für sekundengenaue Punkterestaurierung im Replay
    score_timeline = []
    for r in conn.execute(
        """
        SELECT id, team_id, category, points, stop_name, submitted_at, actual_timestamp
        FROM score_events
        WHERE undone_at IS NULL
        ORDER BY COALESCE(actual_timestamp, submitted_at) ASC
        """
    ).fetchall():
        dt = parse_iso_utc(r["actual_timestamp"]) or parse_iso_utc(r["submitted_at"])
        if dt and replay_start <= dt <= replay_end:
            score_timeline.append({
                "id": r["id"],
                "team": r["team_id"],
                "category": r["category"],
                "points": float(r["points"]),
                "stop": r["stop_name"],
                "ts": int(dt.timestamp() * 1000),
            })

    # Visuelle Events (Toasts & Popups)
    events = []
    for r in conn.execute(
        "SELECT * FROM action_logs WHERE undone_at IS NULL ORDER BY COALESCE(actual_timestamp, timestamp) ASC"
    ).fetchall():
        if r["admin_only"] and r["type"] not in ("role_change", "powerup"):
            continue
        if r["type"] == "stop" and not r["team_id"]:
            continue
        act_dt = parse_iso_utc(r["actual_timestamp"]) or parse_iso_utc(r["timestamp"])
        if not act_dt or not (replay_start <= act_dt <= replay_end):
            continue
        act_ms = int(act_dt.timestamp() * 1000)
        lat = lon = None
        if r["type"] in ("stop", "bonus_points") and r["stop_name"] in stops_map:
            lat, lon = stops_map[r["stop_name"]]["lat"], stops_map[r["stop_name"]]["lon"]
        elif r["type"] == "catch":
            lat, lon = _closest_coords(locations.get(r["prey_id"], []), act_ms)
            if lat is None:
                lat, lon = _closest_coords(locations.get(r["hunter_id"], []), act_ms)
        elif r["type"] == "powerup":
            if r["stop_name"] and r["stop_name"] in stops_map:
                lat, lon = stops_map[r["stop_name"]]["lat"], stops_map[r["stop_name"]]["lon"]
            elif r["team_id"]:
                lat, lon = _closest_coords(locations.get(r["team_id"], []), act_ms)

        events.append({
            "id": r["id"],
            "type": r["type"],
            "ts": act_ms,
            "desc": r["description"],
            "team": r["team_id"],
            "stop": r["stop_name"],
            "hunter": r["hunter_id"],
            "prey": r["prey_id"],
            "points_delta": r["points_delta"],
            "lat": lat,
            "lon": lon,
        })

    replay_end_ms = int(replay_end.timestamp() * 1000)

    stop_lifecycle = []
    for r in conn.execute("SELECT stop_name, active_from, active_until FROM replay_stop_lifecycle").fetchall():
        f_dt = parse_iso_utc(r["active_from"])
        u_dt = parse_iso_utc(r["active_until"]) if r["active_until"] else None
        if not f_dt:
            continue
        from_ms = int(f_dt.timestamp() * 1000)
        if from_ms > replay_end_ms:
            continue
        until_ms = int(u_dt.timestamp() * 1000) if u_dt else None
        if until_ms is not None and until_ms > replay_end_ms:
            until_ms = None
        stop_lifecycle.append({"stop_name": r["stop_name"], "from": from_ms, "until": until_ms})

    role_lifecycle = []
    for r in conn.execute("SELECT team_id, role, active_from, active_until FROM replay_role_lifecycle").fetchall():
        f_dt = parse_iso_utc(r["active_from"])
        u_dt = parse_iso_utc(r["active_until"]) if r["active_until"] else None
        if not f_dt:
            continue
        from_ms = int(f_dt.timestamp() * 1000)
        if from_ms > replay_end_ms:
            continue
        until_ms = int(u_dt.timestamp() * 1000) if u_dt else None
        if until_ms is not None and until_ms > replay_end_ms:
            until_ms = None
        role_lifecycle.append({"team_id": r["team_id"], "role": r["role"], "from": from_ms, "until": until_ms})

    enable_gf = bool(config.get("enable_geofences", False))
    return {
        "start_ts": int(replay_start.timestamp() * 1000),
        "end_ts": replay_end_ms,
        "config": {
            "points_stop_reached": config.get("points_stop_reached", 2),
            "points_caught_team": config.get("points_caught_team", 5),
            "points_was_caught": config.get("points_was_caught", -3),
        },
        "teams": {
            tid: {"id": tid, "display_name": td["display_name"], "deactivated": td["deactivated"]}
            for tid, td in teams.items()
        },
        "locations": locations,
        "admin_tracking": bool(locations.get("__admin__")),
        "events": events,
        "score_timeline": score_timeline,
        "stop_lifecycle": stop_lifecycle,
        "role_lifecycle": role_lifecycle,
        "geofence_outer": snap["geofence_outer"] if enable_gf else [],
        "geofence_exclusion": snap["geofence_exclusion"] if enable_gf else [],
    }


def reset_game_data(conn: sqlite3.Connection) -> None:
    """Setzt Spielstände, GPS-Verläufe, Zeiten, Logs & Powerups zurück (Teams, Logos & Einstellungen bleiben)."""
    from catchme.services.traccar_service import (
        debug_test_events,
        ensure_traccar_credentials,
        recent_traccar_webhooks,
        reset_traccar_process_and_db,
        sync_traccar_devices,
    )

    recent_traccar_webhooks.clear()
    debug_test_events.clear()

    config = get_config(conn)
    config["start_time"] = ""
    config["end_time"] = ""
    save_config(conn, config)

    set_flag(conn, "roles_swapped", False)
    conn.execute("UPDATE teams SET manual_tokens = 0")

    for tbl in (
        "team_locations",
        "location_history",
        "geofence_violations",
        "gps_outages",
        "score_events",
        "replay_stop_lifecycle",
        "replay_role_lifecycle",
        "powerup_purchases",
        "pending_requests",
        "action_logs",
    ):
        conn.execute(f"DELETE FROM {tbl}")

    conn.execute("DELETE FROM settings WHERE key = 'last_notified_phase'")
    set_setting(conn, "last_reset_ts", str(time.time()))

    now_iso = datetime.now(timezone.utc).isoformat()
    for tid, td in get_all_teams(conn, include_deactivated=True).items():
        conn.execute(
            "INSERT INTO replay_role_lifecycle (team_id, role, active_from) VALUES (?, ?, ?)",
            (tid, td["role"], now_iso),
        )
    for stop_name in get_active_stops(conn):
        conn.execute(
            "INSERT INTO replay_stop_lifecycle (stop_name, active_from) VALUES (?, ?)",
            (stop_name, now_iso),
        )

    def _bg_reset_traccar():
        if reset_traccar_process_and_db():
            for _ in range(15):
                time.sleep(1)
                if ensure_traccar_credentials():
                    sync_traccar_devices()
                    break

    threading.Thread(target=_bg_reset_traccar, daemon=True, name="traccar-reset").start()
