"""Stop dataset editor & GTFS search endpoints."""
from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request

from catchme.db.repositories import settings_repo
from catchme.security import require_admin_slug
from catchme.services import stops_service

bp = Blueprint("stops", __name__)
admin_only = require_admin_slug(settings_repo.get_admin_slug)


@bp.route("/adminconsole-<admin_slug>/stop_config")
@admin_only
def stop_config_page(admin_slug: str):
    game_cfg = settings_repo.get_setting("game_config")
    datasets = stops_service.list_datasets()
    return render_template(
        "stop_config.html",
        admin_slug=admin_slug,
        datasets=datasets,
        active_dataset=game_cfg.get("active_dataset"),
    )


@bp.route("/api/admin/<admin_slug>/datasets", methods=["GET"])
@admin_only
def api_list_datasets(admin_slug: str):
    return jsonify({"datasets": stops_service.list_datasets()})


@bp.route("/api/admin/<admin_slug>/datasets/<filename>", methods=["GET", "PUT"])
@admin_only
def api_dataset_item(admin_slug: str, filename: str):
    if request.method == "GET":
        raw = stops_service.load_raw_dataset(filename)
        return jsonify({"filename": filename, "data": raw})
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültiges JSON-Format für Datensatz."}), 400
    saved_name = stops_service.save_raw_dataset(filename, payload)
    return jsonify({"ok": True, "filename": saved_name})


@bp.route("/api/admin/<admin_slug>/gtfs/search")
@admin_only
def api_gtfs_search(admin_slug: str):
    q = request.args.get("q", "")
    lat = request.args.get("lat")
    lon = request.args.get("lon")
    results = stops_service.search_gtfs_stops(
        query=q,
        lat=float(lat) if lat else None,
        lon=float(lon) if lon else None,
        limit=30,
    )
    return jsonify({"stops": results, "cache": stops_service.get_gtfs_cache_status()})
