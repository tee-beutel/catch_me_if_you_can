"""Admin-Konsole, Einstellungen (inkl. dynamischer Logo-Auswahl), Manuelle Eingriffe & Undo."""
from __future__ import annotations

import random
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from flask import Blueprint, jsonify, render_template, request

from catchme.config import ADMIN_SLUG, merge_shop_config
from catchme.db.connection import get_db
from catchme.db.repository import (
    compute_next_role,
    get_action_logs,
    get_active_stops,
    get_all_teams,
    get_bonus_stops,
    get_config,
    get_pending_requests,
    get_setting,
    insert_action_log,
    replace_active_stops,
    save_config,
    set_flag,
    set_setting,
    set_team_role,
)
from catchme.middleware import get_effective_base_path, get_public_base_url
from catchme.security import (
    extract_admin_slug_from_request,
    generate_team_slug,
    is_valid_admin_slug,
    mask_secret_string,
    sanitize_display_text,
)
from catchme.services.game_engine import (
    add_manual_point_adjustment,
    build_admin_leaderboard,
    dispatch_queued_pushes,
    evaluate_and_advance_game_phase,
    execute_admin_catch_reward,
    execute_stop_catch,
    execute_team_catch,
    get_admin_traccar_slug,
    maintain_bonus_stops,
    reset_game_data,
    undo_logged_action,
)
from catchme.services.geo import find_closest_teams_approach, parse_iso_utc
from catchme.services.logo_service import (
    delete_logo_file,
    list_available_logos,
    resolve_logos_for_templates,
    save_uploaded_logo,
)
from catchme.services.push_service import (
    clean_vapid_email_display,
    is_invalid_vapid_subject,
    normalize_vapid_subject,
    resolve_vapid_subject,
)
from catchme.services.stops_service import (
    apply_auto_calculate_stops,
    get_available_datasets,
    get_new_random_stop,
    get_stops_snapshot,
    load_active_stops_data,
    select_random_stops,
)
from catchme.services.telegram_service import parse_telegram_chats
from catchme.services.traccar_service import trigger_traccar_sync_async
from catchme.workers.background import check_game_gps_rules

admin_bp = Blueprint("admin", __name__)


@admin_bp.route("/adminconsole-<admin_slug>")
def admin_console(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403

    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        config = get_config(conn)
        leaderboard = build_admin_leaderboard(conn, phase_info)
        teams = get_all_teams(conn, include_deactivated=True)
        active_stops = get_active_stops(conn)
        bonus_stops = get_bonus_stops(conn)
        pending = get_pending_requests(conn)
        logs = get_action_logs(conn, include_admin_only=True, limit=400)

    dispatch_queued_pushes(phase_info["pushes"])

    base_url = get_public_base_url()
    team_urls = {td["display_name"]: f"{base_url}/team/{td['slug']}" for td in teams.values()}
    team_names_map = {tid: td["display_name"] for tid, td in teams.items()}
    teams_list = sorted(
        [{"id": tid, "name": td["display_name"]} for tid, td in teams.items()],
        key=lambda x: x["name"].lower(),
    )

    return render_template(
        "admin.html",
        active_stops=active_stops,
        bonus_stops=bonus_stops,
        teams=teams_list,
        leaderboard=leaderboard,
        admin_url=ADMIN_SLUG,
        team_urls=team_urls,
        pending_requests=pending,
        action_log=logs,
        phase=phase_info["phase"],
        start_time=phase_info["start_iso"],
        end_time=phase_info["end_iso"],
        mid_time=phase_info["mid_iso"],
        now_time=phase_info["now_iso"],
        team_names_map=team_names_map,
        enable_swap=bool(config.get("enable_mid_game_swap", True)),
        roles_swapped=phase_info["roles_swapped"],
        points_stop_reached=config.get("points_stop_reached", 2),
        nextbike_enabled=bool(config.get("nextbike_cities")),
        share_admin_location=bool(config.get("share_admin_location", False)),
    )


@admin_bp.route("/adminconsole-<admin_slug>/replay")
def admin_replay(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403
    with get_db(write=False) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=False)
        config = get_config(conn)
    return render_template(
        "replay.html",
        phase=phase_info["phase"],
        start_time=phase_info["start_iso"],
        end_time=phase_info["end_iso"],
        is_admin=True,
        admin_url=ADMIN_SLUG,
        points_stop_reached=config.get("points_stop_reached", 2),
    )


@admin_bp.route("/adminconsole-<admin_slug>/stop_config")
def admin_stop_config(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403
    with get_db(write=False) as conn:
        config = get_config(conn)
    return render_template(
        "stop_config.html",
        admin_url=ADMIN_SLUG,
        points_stop_reached=config.get("points_stop_reached", 2),
    )


@admin_bp.route("/api/admin_data/<admin_slug>")
def api_admin_data(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        config = get_config(conn)
        leaderboard = build_admin_leaderboard(conn, phase_info)
        teams = get_all_teams(conn, include_deactivated=True)
        snap = get_stops_snapshot()

        locs = conn.execute("SELECT * FROM team_locations").fetchall()
        team_locs = []
        admin_loc = None
        for loc in locs:
            tid = loc["team_id"]
            dt = parse_iso_utc(loc["updated_at"])
            ts_epoch = dt.timestamp() if dt else time.time()
            if tid == "__admin__":
                admin_loc = {
                    "id": "__admin__",
                    "name": "Admin",
                    "role": "admin",
                    "lat": loc["lat"],
                    "lon": loc["lon"],
                    "updated_at": ts_epoch,
                    "accuracy": loc["accuracy"],
                }
                continue
            td = teams.get(tid)
            if td and not td["deactivated"]:
                team_locs.append({
                    "id": tid,
                    "name": td["display_name"],
                    "role": td["role"],
                    "lat": loc["lat"],
                    "lon": loc["lon"],
                    "updated_at": ts_epoch,
                    "batteryLevel": loc["battery_level"],
                    "charge": bool(loc["charge"]) if loc["charge"] is not None else None,
                    "motion": bool(loc["motion"]) if loc["motion"] is not None else None,
                    "altitude": loc["altitude"],
                    "speed": loc["speed"],
                    "course": loc["course"],
                    "accuracy": loc["accuracy"],
                })

        active_stops = get_active_stops(conn)
        bonus_stops = get_bonus_stops(conn)
        pending = get_pending_requests(conn)
        logs = get_action_logs(conn, include_admin_only=True, limit=400)

    dispatch_queued_pushes(phase_info["pushes"])
    enable_gf = bool(config.get("enable_geofences", False))
    team_names_map = {tid: td["display_name"] for tid, td in teams.items()}

    return jsonify({
        "success": True,
        "pending_requests": pending,
        "action_log": logs,
        "phase": phase_info["phase"],
        "now_time": phase_info["now_iso"],
        "active_stops": active_stops,
        "bonus_stops": bonus_stops,
        "team_locations": team_locs,
        "admin_location": admin_loc if config.get("share_admin_location") else None,
        "geofence_outer": snap["geofence_outer"] if enable_gf else [],
        "geofence_exclusion": snap["geofence_exclusion"] if enable_gf else [],
        "leaderboard": leaderboard,
        "team_names_map": team_names_map,
        "enable_swap": bool(config.get("enable_mid_game_swap", True)),
        "roles_swapped": phase_info["roles_swapped"],
    })


@admin_bp.route("/adminconsole-<admin_slug>/settings", methods=["GET", "POST"])
def admin_settings(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403

    if request.method == "GET":
        with get_db(write=True) as conn:
            config = get_config(conn)
            teams = get_all_teams(conn, include_deactivated=True)
            active_dataset = get_setting(conn, "active_stops_dataset", "Braunschweig.json")
            admin_traccar_slug = get_admin_traccar_slug(conn, config)

            if not config.get("vapid_email") or str(config.get("vapid_email")).lower().endswith(".local"):
                config["vapid_email"] = clean_vapid_email_display(resolve_vapid_subject(conn))

            parsed_chats = parse_telegram_chats(config.get("telegram_chat_ids", []))
            if parsed_chats != config.get("telegram_chat_ids"):
                config["telegram_chat_ids"] = parsed_chats
                save_config(conn, config)

        available_datasets = get_available_datasets() or [active_dataset]
        available_logos = list_available_logos()
        resolved_logos = resolve_logos_for_templates(config, prefix=get_effective_base_path())

        raw_token = str(config.get("telegram_bot_token") or "").strip()
        masked_chats = [
            {"uid": c["uid"], "name": c["name"], "masked_id": mask_secret_string(c["chat_id"], 2, 3)}
            for c in parsed_chats
        ]

        sorted_teams = sorted(
            teams.items(),
            key=lambda kv: (kv[1]["sort_order"], int(re.sub(r"[^0-9]", "", kv[0]) or 999)),
        )

        return render_template(
            "settings.html",
            config=config,
            has_telegram_token=bool(raw_token),
            masked_telegram_token=mask_secret_string(raw_token, 4, 4) if raw_token else "",
            masked_telegram_chats=masked_chats,
            sorted_teams=sorted_teams,
            admin_url=ADMIN_SLUG,
            available_datasets=available_datasets,
            active_stops_dataset=active_dataset,
            available_logos=available_logos,
            resolved_logos=resolved_logos,
            admin_traccar_slug=admin_traccar_slug,
            powerup_shop=merge_shop_config(config.get("powerup_shop")),
            nextbike_cities=config.get("nextbike_cities", []),
        )

    # POST: Einstellungen speichern
    data = request.get_json(silent=True) or {}
    warning_msg = None

    with get_db(write=True) as conn:
        config = get_config(conn)
        old_start = config.get("start_time")
        old_end = config.get("end_time")
        old_swap = config.get("enable_mid_game_swap")

        config["start_time"] = str(data.get("start_time", config.get("start_time", ""))).strip()
        config["end_time"] = str(data.get("end_time", config.get("end_time", ""))).strip()
        config["timezone"] = str(data.get("timezone", config.get("timezone", "Europe/Berlin"))).strip() or "Europe/Berlin"
        config["enable_mid_game_swap"] = bool(data.get("enable_mid_game_swap", True))
        config["shuffle_stops_on_swap"] = bool(data.get("shuffle_stops_on_swap", True))
        config["auto_approve_stops"] = bool(data.get("auto_approve_stops", False))
        config["stop_radius_meters"] = max(5.0, float(data.get("stop_radius_meters", config.get("stop_radius_meters", 75))))
        config["enable_geofences"] = bool(data.get("enable_geofences", False))
        config["telegram_enabled"] = bool(data.get("telegram_enabled", False))
        config["auto_calculate_stops"] = bool(data.get("auto_calculate_stops", True))

        for int_key, default_v, min_v in [
            ("points_stop_reached", 2, -100),
            ("points_caught_team", 5, -100),
            ("points_was_caught", -3, -100),
            ("num_bonus_stops", 1, 0),
            ("bonus_stop_extra_points", 2, 0),
        ]:
            if int_key in data:
                try:
                    config[int_key] = max(min_v, int(data[int_key]))
                except (ValueError, TypeError):
                    config[int_key] = default_v

        # Dynamische Logos & Branding
        if isinstance(data.get("logos"), dict):
            avail_names = {item["filename"] for item in list_available_logos()}
            logos_cfg = dict(config.get("logos") or {})
            for slot in ("header", "header_dark", "startpage", "pwa_icon"):
                val = str(data["logos"].get(slot) or "").strip()
                if val and val in avail_names:
                    logos_cfg[slot] = val
            config["logos"] = logos_cfg

        if isinstance(data.get("branding"), dict):
            b_cfg = dict(config.get("branding") or {})
            for bk, max_l in [("organization_name", 100), ("contact_name", 80), ("contact_email", 120), ("game_area_hint", 120)]:
                if bk in data["branding"]:
                    b_cfg[bk] = sanitize_display_text(data["branding"][bk], max_len=max_l)
            config["branding"] = b_cfg

        # VAPID E-Mail validieren
        if "vapid_email" in data:
            raw_v = str(data.get("vapid_email") or "").strip()
            if raw_v:
                norm_sub = normalize_vapid_subject(raw_v)
                if is_invalid_vapid_subject(norm_sub):
                    return jsonify({
                        "success": False,
                        "error": "Ungültige Web-Push E-Mail-Adresse (echte Domain erforderlich, kein .local oder localhost).",
                    }), 400
                config["vapid_email"] = clean_vapid_email_display(raw_v) if not raw_v.startswith("https://") else raw_v
                set_setting(conn, "vapid_subject", norm_sub)
            else:
                config["vapid_email"] = ""

        # Nextbike-Städte
        if isinstance(data.get("nextbike_cities"), list):
            cleaned_nb = []
            seen_uids = set()
            for nb in data["nextbike_cities"]:
                if isinstance(nb, dict) and nb.get("uid") is not None:
                    try:
                        uid_v = int(nb["uid"])
                        if uid_v in seen_uids:
                            continue
                        seen_uids.add(uid_v)
                        cleaned_nb.append({
                            "uid": uid_v,
                            "name": sanitize_display_text(nb.get("name"), 80),
                            "system_name": sanitize_display_text(nb.get("system_name"), 80),
                            "domain": sanitize_display_text(nb.get("domain"), 40),
                            "lat": float(nb.get("lat", 0.0)),
                            "lon": float(nb.get("lon") if nb.get("lon") is not None else nb.get("lng", 0.0)),
                        })
                    except (ValueError, TypeError):
                        continue
            config["nextbike_cities"] = cleaned_nb

        # Admin-GPS
        if "share_admin_location" in data:
            config["share_admin_location"] = bool(data["share_admin_location"])
        if config.get("share_admin_location") and not config.get("admin_traccar_slug"):
            config["admin_traccar_slug"] = f"admin_{uuid.uuid4().hex[:8]}"

        # Powerup-Shop
        if isinstance(data.get("powerup_shop"), dict):
            inc = data["powerup_shop"]
            merged = merge_shop_config(config.get("powerup_shop"))
            if "enabled" in inc:
                merged["enabled"] = bool(inc["enabled"])
            for field, min_v in [("token_interval_sec", 5), ("start_offset_min", 0), ("starting_tokens", 0), ("endgame_lock_min", 0)]:
                if field in inc:
                    try:
                        merged[field] = max(min_v, int(inc[field]))
                    except (ValueError, TypeError):
                        pass
            if inc.get("halftime_behavior") in ("freeze", "reset"):
                merged["halftime_behavior"] = inc["halftime_behavior"]
            if inc.get("limit_scope") in ("per_phase", "per_game"):
                merged["limit_scope"] = inc["limit_scope"]
            if isinstance(inc.get("catalog"), dict):
                for p_key, p_cfg in merged["catalog"].items():
                    in_p = inc["catalog"].get(p_key)
                    if isinstance(in_p, dict):
                        if "enabled" in in_p:
                            p_cfg["enabled"] = bool(in_p["enabled"])
                        for nf, mv in [
                            ("cost", 0), ("min_cost", 1), ("max_cost", 1),
                            ("duration_min", 0), ("cooldown_min", 0), ("limit", 0),
                            ("endgame_lock_min", 0), ("extra_points", 0),
                        ]:
                            if nf in in_p:
                                try:
                                    p_cfg[nf] = max(mv, int(in_p[nf]))
                                except (ValueError, TypeError):
                                    pass
            config["powerup_shop"] = merged

        # Telegram Secrets
        if data.get("clear_telegram_token"):
            config["telegram_bot_token"] = ""
        else:
            new_tok = str(data.get("new_telegram_bot_token") or "").strip()
            if new_tok:
                config["telegram_bot_token"] = new_tok

        existing_chats = parse_telegram_chats(config.get("telegram_chat_ids", []))
        ex_by_uid = {c["uid"]: c for c in existing_chats}
        updated_chats = []
        if isinstance(data.get("kept_telegram_chats"), list):
            for item in data["kept_telegram_chats"]:
                if isinstance(item, dict) and item.get("uid") in ex_by_uid:
                    uid = item["uid"]
                    updated_chats.append({
                        "uid": uid,
                        "name": sanitize_display_text(item.get("name"), 60) or ex_by_uid[uid]["name"],
                        "chat_id": ex_by_uid[uid]["chat_id"],
                    })
        else:
            updated_chats = existing_chats

        if isinstance(data.get("new_telegram_chats"), list):
            for item in data["new_telegram_chats"]:
                if isinstance(item, dict):
                    cid = sanitize_display_text(item.get("chat_id"), 40)
                    if cid:
                        updated_chats.append({
                            "uid": uuid.uuid4().hex[:8],
                            "name": sanitize_display_text(item.get("name"), 60) or f"Empfänger {len(updated_chats) + 1}",
                            "chat_id": cid,
                        })
        config["telegram_chat_ids"] = updated_chats

        if old_start != config["start_time"] or old_end != config["end_time"] or old_swap != config["enable_mid_game_swap"]:
            set_flag(conn, "roles_swapped", False)

        # Teams synchronisieren
        now_iso = datetime.now(timezone.utc).isoformat()
        existing_teams = get_all_teams(conn, include_deactivated=True)
        incoming_teams = data.get("teams_list", [])
        keep_ids: set[str] = set()

        for idx, t in enumerate(incoming_teams, start=1):
            t_id = sanitize_display_text(t.get("team_id"), 40)
            if not t_id:
                continue
            keep_ids.add(t_id)
            disp = sanitize_display_text(t.get("new_name"), 40) or t_id
            role = t.get("role") if t.get("role") in ("keine", "läufer", "fänger") else "keine"
            pin = sanitize_display_text(t.get("pin"), 20) or f"{random.randint(1000, 9999)}"
            active = bool(t.get("active", True))
            deact = not active
            slug = generate_team_slug(t_id, pin)
            next_role = compute_next_role(role, deact)

            if t_id in existing_teams:
                conn.execute(
                    "UPDATE teams SET display_name = ?, pin = ?, slug = ?, deactivated = ?, next_role = ?, sort_order = ? WHERE id = ?",
                    (disp, pin, slug, 1 if deact else 0, next_role, idx, t_id),
                )
                if set_team_role(conn, t_id, role, deact, now_iso):
                    insert_action_log(
                        conn,
                        log_id=str(uuid.uuid4()),
                        log_type="role_change",
                        team_id=t_id,
                        timestamp=now_iso,
                        actual_timestamp=now_iso,
                        description=role,
                        admin_only=True,
                    )
            else:
                conn.execute(
                    """
                    INSERT INTO teams (id, display_name, pin, role, next_role, slug, deactivated, manual_tokens, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (t_id, disp, pin, role, next_role, slug, 1 if deact else 0, idx),
                )
                conn.execute(
                    "INSERT INTO replay_role_lifecycle (team_id, role, active_from) VALUES (?, ?, ?)",
                    (t_id, role, now_iso),
                )
                if role != "keine":
                    insert_action_log(
                        conn,
                        log_id=str(uuid.uuid4()),
                        log_type="role_change",
                        team_id=t_id,
                        timestamp=now_iso,
                        actual_timestamp=now_iso,
                        description=role,
                        admin_only=True,
                    )

        for old_id in set(existing_teams.keys()) - keep_ids:
            conn.execute("DELETE FROM teams WHERE id = ?", (old_id,))

        updated_teams = get_all_teams(conn, include_deactivated=True)
        active_teams_cnt = sum(1 for td in updated_teams.values() if not td["deactivated"])
        active_has_keine = any(td["role"] == "keine" for td in updated_teams.values() if not td["deactivated"])
        set_flag(conn, "roles_assigned", not active_has_keine)
        config["num_teams"] = len(updated_teams)

        # Haltestellen-Datensatz & Anzahl anpassen
        old_dataset = get_setting(conn, "active_stops_dataset", "Braunschweig.json")
        new_dataset = str(data.get("active_stops_dataset") or old_dataset).strip()

        if new_dataset != old_dataset:
            set_setting(conn, "active_stops_dataset", new_dataset)
            load_active_stops_data(new_dataset)
            if config["auto_calculate_stops"]:
                apply_auto_calculate_stops(config, active_teams_cnt)
            else:
                config["target_stops"] = max(1, int(data.get("target_stops", config["target_stops"])))
                config["max_history"] = max(0, int(data.get("max_history", config["max_history"])))
            new_stops = select_random_stops(config["target_stops"])
            replace_active_stops(conn, new_stops, now_iso, reset_history=True)
            insert_action_log(
                conn,
                log_id=str(uuid.uuid4()),
                log_type="system",
                timestamp=now_iso,
                description=f"Haltestellen-Datensatz geändert auf '{new_dataset}'. Haltestellen neu ausgewürfelt.",
                admin_only=True,
            )
        else:
            if config["auto_calculate_stops"]:
                apply_auto_calculate_stops(config, active_teams_cnt)
            else:
                config["target_stops"] = max(1, int(data.get("target_stops", config["target_stops"])))
                config["max_history"] = max(0, int(data.get("max_history", config["max_history"])))

            cur_stops = get_active_stops(conn)
            target = config["target_stops"]
            if len(cur_stops) < target:
                hist = [r["stop_name"] for r in conn.execute("SELECT stop_name FROM stop_history").fetchall()]
                new_list = list(cur_stops)
                for _ in range(target - len(cur_stops)):
                    ns = get_new_random_stop(new_list, hist)
                    if ns and ns not in new_list:
                        new_list.append(ns)
                        hist.append(ns)
                        conn.execute("INSERT INTO stop_history (stop_name, recorded_at) VALUES (?, ?)", (ns, now_iso))
                replace_active_stops(conn, new_list, now_iso, reset_history=False)
            elif len(cur_stops) > target:
                replace_active_stops(conn, cur_stops[:target], now_iso, reset_history=False)

        tot_hst = len(get_stops_snapshot()["all_main_stops"])
        if tot_hst > 0 and config["target_stops"] > tot_hst * 0.75:
            warning_msg = f"Achtung: Aktive Haltestellen ({config['target_stops']}) überschreiten 75 % aller Haltestellen ({tot_hst})."

        maintain_bonus_stops(conn, config, now_iso)
        save_config(conn, config)

    trigger_traccar_sync_async()
    threading.Thread(target=check_game_gps_rules, daemon=True).start()
    return jsonify({"success": True, "new_admin_url": ADMIN_SLUG, "warning": warning_msg})


@admin_bp.route("/api/logos", methods=["GET"])
def api_list_logos():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    with get_db(write=False) as conn:
        config = get_config(conn)
    prefix = get_effective_base_path()
    logos = list_available_logos()
    for item in logos:
        item["url"] = f"{prefix}{item['url_path']}"
    return jsonify({
        "success": True,
        "logos": logos,
        "selected": config.get("logos", {}),
        "resolved": resolve_logos_for_templates(config, prefix=prefix),
    })


@admin_bp.route("/api/logos/upload", methods=["POST"])
def api_upload_logo():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    file = request.files.get("file")
    ok, msg = save_uploaded_logo(file)
    if not ok:
        return jsonify({"success": False, "error": msg}), 400
    prefix = get_effective_base_path()
    logos = list_available_logos()
    for item in logos:
        item["url"] = f"{prefix}{item['url_path']}"
    return jsonify({"success": True, "filename": msg, "logos": logos})


@admin_bp.route("/api/logos/delete", methods=["POST"])
def api_delete_logo():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    data = request.get_json(silent=True) or {}
    ok, msg = delete_logo_file(data.get("filename", ""))
    if not ok:
        return jsonify({"success": False, "error": msg}), 400
    return jsonify({"success": True, "deleted": msg})


@admin_bp.route("/adminconsole-<admin_slug>/reset", methods=["POST"])
def admin_reset_game(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Verboten"}), 403
    with get_db(write=True) as conn:
        reset_game_data(conn)
    return jsonify({"success": True})


@admin_bp.route("/adminconsole-<admin_slug>/randomize_roles", methods=["POST"])
def admin_randomize_roles(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Verboten"}), 403
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db(write=True) as conn:
        teams = get_all_teams(conn, include_deactivated=False)
        active_ids = list(teams.keys())
        n = len(active_ids)
        if n > 0:
            n_run = (n + 1) // 2 if random.choice([True, False]) else n // 2
            roles = ["läufer"] * n_run + ["fänger"] * (n - n_run)
            random.shuffle(roles)
            for idx, tid in enumerate(active_ids):
                set_team_role(conn, tid, roles[idx], False, now_iso)
            set_flag(conn, "roles_assigned", True)
            insert_action_log(
                conn,
                log_id=str(uuid.uuid4()),
                log_type="system",
                timestamp=now_iso,
                description="Rollen wurden manuell neu ausgelost.",
                admin_only=True,
            )
    return jsonify({"success": True})


@admin_bp.route("/adminconsole-<admin_slug>/shuffle_stops", methods=["POST"])
def admin_shuffle_stops(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Verboten"}), 403
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db(write=True) as conn:
        cfg = get_config(conn)
        new_stops = select_random_stops(int(cfg.get("target_stops", 12)))
        replace_active_stops(conn, new_stops, now_iso, reset_history=True)
        maintain_bonus_stops(conn, cfg, now_iso)
        insert_action_log(
            conn,
            log_id=str(uuid.uuid4()),
            log_type="system",
            timestamp=now_iso,
            description="Haltestellen wurden manuell neu ausgewürfelt.",
            admin_only=True,
        )
    return jsonify({"success": True})


@admin_bp.route("/adminconsole-<admin_slug>/randomize_pins", methods=["POST"])
def admin_randomize_pins(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Verboten"}), 403
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db(write=True) as conn:
        teams = get_all_teams(conn, include_deactivated=True)
        used: set[str] = set()
        for tid in teams:
            while True:
                pin = f"{random.randint(1000, 9999)}"
                if pin not in used:
                    used.add(pin)
                    break
            conn.execute("UPDATE teams SET pin = ?, slug = ? WHERE id = ?", (pin, generate_team_slug(tid, pin), tid))
        insert_action_log(
            conn,
            log_id=str(uuid.uuid4()),
            log_type="system",
            timestamp=now_iso,
            description="Neue Team-PINs wurden manuell ausgewürfelt.",
            admin_only=True,
        )
    trigger_traccar_sync_async()
    return jsonify({"success": True})


@admin_bp.route("/api/resolve_request", methods=["POST"])
def api_resolve_request():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    data = request.get_json(silent=True) or {}
    req_id = data.get("id")
    action = data.get("action")
    pushes: list[dict] = []

    with get_db(write=True) as conn:
        req = conn.execute("SELECT * FROM pending_requests WHERE id = ?", (req_id,)).fetchone()
        if not req:
            return jsonify({"success": False, "error": "Anfrage nicht gefunden."}), 404
        conn.execute("DELETE FROM pending_requests WHERE id = ?", (req_id,))

        if action == "approve":
            is_late = bool(req["is_late"])
            sub_ts = req["created_at"]
            if req["type"] == "stop":
                is_cm = bool(req["is_catcher_mission"])
                if not is_cm:
                    conn.execute(
                        "DELETE FROM pending_requests WHERE type = 'stop' AND stop_name = ? AND is_catcher_mission = 0",
                        (req["stop_name"],),
                    )
                _, stop_pushes = execute_stop_catch(
                    conn,
                    stop_name=req["stop_name"],
                    team_id=req["team_id"],
                    is_late=is_late,
                    submitted_ts=sub_ts,
                    actual_ts=req["detected_actual_timestamp"],
                    auto_approved=False,
                    is_catcher_mission=is_cm,
                    powerup_purchase_id=req["powerup_purchase_id"],
                )
                pushes.extend(stop_pushes)
            elif req["type"] == "catch":
                conn.execute(
                    "DELETE FROM pending_requests WHERE type = 'catch' AND hunter_id = ? AND prey_id = ?",
                    (req["hunter_id"], req["prey_id"]),
                )
                ref_dt = parse_iso_utc(sub_ts) or datetime.now(timezone.utc)
                actual_ts = find_closest_teams_approach(conn, req["hunter_id"], req["prey_id"], ref_dt=ref_dt)
                _, catch_pushes = execute_team_catch(
                    conn,
                    hunter_id=req["hunter_id"],
                    prey_id=req["prey_id"],
                    is_late=is_late,
                    submitted_ts=sub_ts,
                    actual_ts=actual_ts,
                )
                pushes.extend(catch_pushes)
            elif req["type"] == "admin_catch":
                hunter = req["hunter_id"] or req["team_id"]
                if hunter:
                    _, adm_pushes = execute_admin_catch_reward(
                        conn,
                        hunter_id=hunter,
                        powerup_purchase_id=req["powerup_purchase_id"],
                        is_late=is_late,
                    )
                    pushes.extend(adm_pushes)

    dispatch_queued_pushes(pushes)
    return jsonify({"success": True})


@admin_bp.route("/api/undo_action", methods=["POST"])
def api_undo_action():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    data = request.get_json(silent=True) or {}
    action_id = data.get("id")
    if not action_id:
        return jsonify({"success": False, "error": "Action-ID fehlt."}), 400
    with get_db(write=True) as conn:
        ok, msg = undo_logged_action(conn, action_id)
    return jsonify({"success": ok, "message": msg}), (200 if ok else 404)


@admin_bp.route("/api/toggle", methods=["POST"])
def api_toggle_stop():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    data = request.get_json(silent=True) or {}
    stop_name = data.get("name")
    team_id = data.get("team_id") or None
    pushes: list[dict] = []

    with get_db(write=True) as conn:
        if stop_name not in set(get_active_stops(conn)):
            return jsonify({"success": False, "error": "Haltestelle ist nicht aktiv."}), 400
        _, pushes = execute_stop_catch(conn, stop_name=stop_name, team_id=team_id)

    dispatch_queued_pushes(pushes)
    return jsonify({"success": True})


@admin_bp.route("/api/catch_team", methods=["POST"])
def api_catch_team():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    data = request.get_json(silent=True) or {}
    hunter = data.get("hunter")
    prey = data.get("prey")
    if not hunter or not prey or hunter == prey:
        return jsonify({"success": False, "error": "Ungültige Team-Auswahl."}), 400

    with get_db(write=True) as conn:
        actual_ts = find_closest_teams_approach(conn, hunter, prey, ref_dt=datetime.now(timezone.utc))
        aid, pushes = execute_team_catch(conn, hunter_id=hunter, prey_id=prey, actual_ts=actual_ts)
        if not aid:
            return jsonify({"success": False, "error": "Teams nicht gefunden."}), 400

    dispatch_queued_pushes(pushes)
    return jsonify({"success": True})


@admin_bp.route("/api/add_manual_points", methods=["POST"])
def api_add_manual_points():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    data = request.get_json(silent=True) or {}
    team_id = data.get("team_id")
    reason = sanitize_display_text(data.get("reason", ""), max_len=120)
    try:
        points = float(data.get("points", 0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Ungültige Punktzahl."}), 400

    with get_db(write=True) as conn:
        ok, msg = add_manual_point_adjustment(conn, team_id, points, reason=reason)
    return jsonify({"success": ok, "error": None if ok else msg}), (200 if ok else 400)
