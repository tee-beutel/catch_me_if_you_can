"""Catch Me If You Can (v2) – Flask Application Factory."""
from __future__ import annotations

from flask import Flask, request

try:
    from zoneinfo import ZoneInfo
except ImportError:
    import pytz

    def ZoneInfo(tz_str: str):
        return pytz.timezone(tz_str)

from catchme.config import BASE_DIR
from catchme.db.connection import get_db
from catchme.db.repository import get_config
from catchme.db.schema import init_db
from catchme.middleware import (
    add_rx_bytes,
    add_tx_bytes,
    get_effective_base_path,
    get_traccar_position_url,
    install_middleware,
)
from catchme.services.geo import parse_iso_utc
from catchme.services.logo_service import resolve_logos_for_templates
from catchme.services.system_service import LOG_SETTINGS, init_debug_logs, write_debug_log
from catchme.workers.background import start_background_workers


def create_app(start_workers: bool = True) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(BASE_DIR / "templates"),
        static_folder=str(BASE_DIR / "static"),
    )

    install_middleware(app)
    init_debug_logs()
    init_db()

    @app.before_request
    def _track_incoming():
        add_rx_bytes((request.content_length or 0) + 300)
        if LOG_SETTINGS.get("requests", False):
            write_debug_log("requests", {
                "method": request.method,
                "path": request.path,
                "remote_addr": request.remote_addr,
            })

    @app.after_request
    def _track_outgoing(response):
        try:
            if not response.direct_passthrough:
                add_tx_bytes(len(response.get_data()) + 200)
        except Exception:
            pass
        return response

    @app.template_filter("iso_time")
    def _format_iso_time(iso_str):
        if not iso_str:
            return ""
        try:
            dt = parse_iso_utc(iso_str)
            if not dt:
                return str(iso_str)
            return dt.astimezone(ZoneInfo("Europe/Berlin")).strftime("%H:%M:%S Uhr")
        except Exception:
            return str(iso_str)

    @app.context_processor
    def _inject_globals():
        prefix = get_effective_base_path()
        try:
            with get_db(write=False) as conn:
                cfg = get_config(conn)
        except Exception:
            cfg = {}
        return {
            "app_base_path": prefix,
            "traccar_position_url": get_traccar_position_url(),
            "logos": resolve_logos_for_templates(cfg, prefix=prefix),
            "branding": cfg.get("branding") or {
                "organization_name": "VCD Kreisverband Braunschweig",
                "contact_name": "Tim Beutling",
                "contact_email": "tim.beutling@vcd-bs.de",
            },
        }

    from catchme.routes.admin import admin_bp
    from catchme.routes.auth import auth_bp
    from catchme.routes.debug import debug_bp
    from catchme.routes.integrations import integrations_bp
    from catchme.routes.powerups import powerups_bp
    from catchme.routes.public import public_bp
    from catchme.routes.stops_api import stops_bp
    from catchme.routes.team import team_bp

    for bp in (public_bp, auth_bp, team_bp, powerups_bp, admin_bp, stops_bp, integrations_bp, debug_bp):
        app.register_blueprint(bp)

    if start_workers:
        start_background_workers()

    return app
