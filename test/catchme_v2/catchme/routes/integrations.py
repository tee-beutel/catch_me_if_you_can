"""Externe Integrationen: Traccar-Webhook, Nextbike-Proxy und Web-Push-Endpunkte."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from flask import Blueprint, jsonify, request

from catchme.db.connection import get_db
from catchme.db.repository import get_config, get_team_by_slug
from catchme.security import extract_admin_slug_from_request, is_valid_admin_slug
from catchme.services.game_engine import evaluate_and_advance_game_phase
from catchme.services.geo import haversine_meters
from catchme.services.nextbike_service import (
    fetch_nextbike_cities,
    fetch_nextbike_live_for_cities,
)
from catchme.services.push_service import (
    dispatch_web_push,
    get_vapid_keys,
    normalize_push_preferences,
)
from catchme.services.stops_service import get_stops_snapshot, read_dataset_raw
from catchme.services.traccar_service import ingest_traccar_webhook

integrations_bp = Blueprint("integrations", __name__)


@integrations_bp.route("/api/traccar", methods=["GET", "POST"])
def api_traccar_webhook():
    payload = request.get_json(silent=True) or {}
    resp, code = ingest_traccar_webhook(
        args=request.args.to_dict(),
        form=request.form.to_dict(),
        payload=payload if isinstance(payload, dict) else {},
        method=request.method,
    )
    return jsonify(resp), code


@integrations_bp.route("/api/nextbike/cities")
def api_nextbike_cities():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    dataset_name = request.args.get("dataset")
    coords: list[tuple[float, float]] = []
    if dataset_name:
        raw_ds = read_dataset_raw(dataset_name)
        if isinstance(raw_ds, dict):
            for k, v in raw_ds.items():
                if not str(k).startswith("_") and isinstance(v, dict) and v.get("lat") is not None and v.get("lon") is not None:
                    coords.append((float(v["lat"]), float(v["lon"])))

    if not coords:
        for info in get_stops_snapshot()["stops_data"].values():
            coords.append((float(info["lat"]), float(info["lon"])))

    avg_lat = sum(c[0] for c in coords) / len(coords) if coords else 52.268874
    avg_lon = sum(c[1] for c in coords) / len(coords) if coords else 10.526770

    cities = fetch_nextbike_cities()
    enriched = []
    for city in cities:
        item = dict(city)
        item["distance_km"] = round(haversine_meters(avg_lat, avg_lon, city["lat"], city["lng"]) / 1000.0, 2)
        enriched.append(item)
    enriched.sort(key=lambda x: x["distance_km"])

    return jsonify({
        "success": True,
        "centroid": {"lat": round(avg_lat, 6), "lon": round(avg_lon, 6)},
        "cities": enriched,
    })


@integrations_bp.route("/api/nextbike/live")
def api_nextbike_live():
    admin_slug = request.args.get("admin_slug")
    slug = request.args.get("slug")

    with get_db(write=False) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=False)
        config = get_config(conn)
        allowed = False
        if is_valid_admin_slug(admin_slug):
            allowed = True
        elif slug:
            team = get_team_by_slug(conn, slug)
            if team and not team["deactivated"] and phase_info["phase"] != "finished":
                allowed = True

    if not allowed:
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    configured = config.get("nextbike_cities") or []
    if not configured:
        return jsonify({"success": True, "enabled": False, "places": []})

    uids = [c.get("uid") for c in configured if isinstance(c, dict) and c.get("uid") is not None]
    places = fetch_nextbike_live_for_cities(uids)
    return jsonify({
        "success": True,
        "enabled": True,
        "places": places,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })


def _resolve_push_actor(conn, data: dict) -> tuple[bool | None, str | None]:
    if is_valid_admin_slug(data.get("admin_slug")):
        return True, None
    slug = data.get("slug")
    if slug:
        team = get_team_by_slug(conn, slug)
        if team:
            return False, team["id"]
    return None, None


@integrations_bp.route("/api/push/public_key")
def api_push_public_key():
    pub, _, _ = get_vapid_keys()
    return jsonify({"success": True, "public_key": pub})


@integrations_bp.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    data = request.get_json(silent=True) or {}
    sub = data.get("subscription") or {}
    keys = sub.get("keys") or {}
    endpoint = str(sub.get("endpoint") or data.get("endpoint") or "").strip()
    p256dh = str(keys.get("p256dh") or data.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or data.get("auth") or "").strip()

    if not endpoint or not p256dh or not auth:
        return jsonify({"success": False, "error": "Ungültige Push-Subscription."}), 400

    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db(write=True) as conn:
        is_admin, team_id = _resolve_push_actor(conn, data)
        if is_admin is None:
            return jsonify({"success": False, "error": "Zugriff verweigert."}), 403

        raw_prefs = data.get("preferences")
        if raw_prefs is None and not is_admin:
            row = conn.execute(
                "SELECT preferences_json FROM push_subscriptions WHERE team_id = ? ORDER BY updated_at DESC LIMIT 1",
                (team_id,),
            ).fetchone()
            if row:
                raw_prefs = row["preferences_json"]
        prefs = normalize_push_preferences(raw_prefs)

        conn.execute(
            """
            INSERT INTO push_subscriptions (team_id, is_admin, endpoint, p256dh, auth, preferences_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                team_id = excluded.team_id,
                is_admin = excluded.is_admin,
                p256dh = excluded.p256dh,
                auth = excluded.auth,
                preferences_json = excluded.preferences_json,
                updated_at = excluded.updated_at
            """,
            (None if is_admin else team_id, 1 if is_admin else 0, endpoint, p256dh, auth, json.dumps(prefs, ensure_ascii=False), now_iso, now_iso),
        )
    return jsonify({"success": True, "preferences": prefs})


@integrations_bp.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "").strip()
    with get_db(write=True) as conn:
        is_admin, team_id = _resolve_push_actor(conn, data)
        if is_admin is None:
            return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
        if endpoint:
            if is_admin:
                conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ? AND is_admin = 1", (endpoint,))
            else:
                conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ? AND team_id = ?", (endpoint, team_id))
        else:
            if is_admin:
                conn.execute("DELETE FROM push_subscriptions WHERE is_admin = 1")
            else:
                conn.execute("DELETE FROM push_subscriptions WHERE team_id = ?", (team_id,))
    return jsonify({"success": True})


@integrations_bp.route("/api/push/preferences", methods=["GET", "POST"])
def api_push_preferences():
    if request.method == "GET":
        with get_db(write=False) as conn:
            is_admin, team_id = _resolve_push_actor(conn, request.args.to_dict())
            if is_admin is None:
                return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
            if is_admin:
                row = conn.execute("SELECT preferences_json FROM push_subscriptions WHERE is_admin = 1 ORDER BY updated_at DESC LIMIT 1").fetchone()
            else:
                row = conn.execute("SELECT preferences_json FROM push_subscriptions WHERE team_id = ? ORDER BY updated_at DESC LIMIT 1", (team_id,)).fetchone()
            return jsonify({"success": True, "preferences": normalize_push_preferences(row["preferences_json"] if row else None)})

    data = request.get_json(silent=True) or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db(write=True) as conn:
        is_admin, team_id = _resolve_push_actor(conn, data)
        if is_admin is None:
            return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
        prefs = normalize_push_preferences(data.get("preferences"))
        pj = json.dumps(prefs, ensure_ascii=False)
        if is_admin:
            cur = conn.execute("UPDATE push_subscriptions SET preferences_json = ?, updated_at = ? WHERE is_admin = 1", (pj, now_iso))
        else:
            cur = conn.execute("UPDATE push_subscriptions SET preferences_json = ?, updated_at = ? WHERE team_id = ?", (pj, now_iso, team_id))
        updated = cur.rowcount
    return jsonify({"success": True, "preferences": prefs, "updated": updated})


@integrations_bp.route("/api/push/test", methods=["POST"])
def api_push_test():
    data = request.get_json(silent=True) or {}
    only_ep = str(data.get("endpoint") or "").strip() or None
    with get_db(write=False) as conn:
        is_admin, team_id = _resolve_push_actor(conn, data)
        if is_admin is None:
            return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
        if only_ep:
            cnt = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE endpoint = ?", (only_ep,)).fetchone()[0]
        elif is_admin:
            cnt = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE is_admin = 1").fetchone()[0]
        else:
            cnt = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE team_id = ?", (team_id,)).fetchone()[0]
        if cnt == 0:
            return jsonify({"success": False, "error": "Kein aktives Push-Abo für dieses Gerät/Team gefunden."}), 400

    targets = ["__admin__"] if is_admin else [team_id]
    sent, errors = dispatch_web_push(
        targets, "test", "Testbenachrichtigung", "Catch Me Push funktioniert!", force=True, only_endpoint=only_ep
    )
    if sent == 0 and errors:
        return jsonify({"success": False, "sent": 0, "error": errors[0], "errors": errors}), 500
    return jsonify({"success": True, "sent": sent, "errors": errors})
