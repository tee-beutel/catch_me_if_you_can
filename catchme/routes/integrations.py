"""Integration endpoints: Traccar webhook, Nextbike cities/live, Web Push subscriptions & tests."""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from catchme.db.repositories import push_repo, settings_repo
from catchme.services import nextbike_service, push_service, traccar_service

bp = Blueprint("integrations", __name__)


@bp.route("/api/traccar", methods=["GET", "POST"])
def api_traccar_webhook():
    payload = request.get_json(silent=True) or {}
    query_args = {k: v for k, v in request.args.items()}
    form_args = {k: v for k, v in request.form.items()}
    res = traccar_service.ingest_webhook(payload=payload, query_args=query_args, form_args=form_args)
    return jsonify(res), 200


@bp.route("/api/nextbike/cities")
def api_nextbike_cities():
    q = request.args.get("q", "")
    return jsonify(nextbike_service.search_cities_sorted(query=q, limit=40))


@bp.route("/api/nextbike/live")
def api_nextbike_live():
    return jsonify(nextbike_service.get_all_live_data())


@bp.route("/api/push/vapid_public_key")
def api_vapid_public_key():
    vapid = push_service.get_vapid_config()
    return jsonify({"public_key": vapid["public_key"], "subject_valid": vapid["subject_valid"]})


@bp.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    data = request.get_json(silent=True) or {}
    sub = data.get("subscription") or data
    endpoint = str(sub.get("endpoint") or "").strip()
    keys = sub.get("keys") or {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not endpoint or not p256dh or not auth:
        return jsonify({"error": "Ungültige Push-Subscription."}), 400

    team_id = data.get("team_id") or None
    is_admin = bool(data.get("is_admin", False))
    if is_admin:
        provided_slug = str(data.get("admin_slug") or "")
        if provided_slug != settings_repo.get_admin_slug():
            return jsonify({"error": "Ungültiger Admin-Slug für Push-Abo."}), 403
        team_id = None

    saved = push_repo.upsert_subscription(
        endpoint=endpoint,
        p256dh=p256dh,
        auth=auth,
        team_id=team_id,
        is_admin=is_admin,
        preferences=data.get("preferences"),
    )
    return jsonify({"ok": True, "preferences": saved["preferences"]})


@bp.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "").strip()
    if not endpoint:
        return jsonify({"ok": False}), 400
    deleted = push_repo.delete_subscription(endpoint)
    return jsonify({"ok": deleted})


@bp.route("/api/push/preferences", methods=["POST"])
def api_push_preferences():
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "").strip()
    prefs = data.get("preferences") or {}
    ok = push_repo.update_preferences(endpoint, prefs)
    return jsonify({"ok": ok})


@bp.route("/api/push/test", methods=["POST"])
def api_push_test():
    data = request.get_json(silent=True) or {}
    team_id = data.get("team_id") or None
    is_admin = bool(data.get("is_admin", False))
    res = push_service.send_test_push(team_id=team_id, is_admin=is_admin)
    return jsonify(res)
