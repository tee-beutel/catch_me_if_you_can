"""Application factory for Catch Me If You Can."""
from __future__ import annotations

import os
import secrets

from flask import Flask, jsonify, request

from catchme import config
from catchme.db.repositories import settings_repo
from catchme.db.schema import init_db
from catchme.middleware import DynamicPrefixMiddleware
from catchme.services import diagnostics_service, game_service, logo_service
from catchme.workers.manager import start_workers


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=os.path.join(config.BASE_DIR, "templates"),
        static_folder=os.path.join(config.BASE_DIR, "static"),
    )
    app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

    if test_config:
        app.config.update(test_config)

    db_path = app.config.get("DB_PATH") or config.DB_PATH
    app.config["DB_PATH"] = db_path
    init_db(db_path=db_path)

    # Wrap WSGI app with DynamicPrefixMiddleware for subpath routing & traffic tracking
    app.wsgi_app = DynamicPrefixMiddleware(
        app.wsgi_app,
        lambda: settings_repo.get_setting("url_routing_config"),
    )

    @app.context_processor
    def inject_global_template_context():
        branding = logo_service.resolve_branding_slots()
        game_cfg = settings_repo.get_setting("game_config")
        phase = game_service.get_phase_info()
        return {
            "branding": branding,
            "game_cfg": game_cfg,
            "phase_info": phase,
            "admin_slug": settings_repo.get_admin_slug(),
        }

    @app.after_request
    def log_http_requests(response):
        if request.path.startswith("/api/"):
            diagnostics_service.log_event(
                "requests",
                f"{request.method} {request.path} -> {response.status_code}",
            )
        return response

    @app.errorhandler(ValueError)
    def handle_value_error(err):
        if request.path.startswith("/api/"):
            return jsonify({"error": str(err)}), 400
        return str(err), 400

    # Register blueprints
    from catchme.routes.public import bp as public_bp
    from catchme.routes.team import bp as team_bp
    from catchme.routes.powerups import bp as powerups_bp
    from catchme.routes.admin import bp as admin_bp
    from catchme.routes.stops import bp as stops_bp
    from catchme.routes.integrations import bp as integrations_bp
    from catchme.routes.debug import bp as debug_bp

    app.register_blueprint(public_bp)
    app.register_blueprint(team_bp)
    app.register_blueprint(powerups_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(stops_bp)
    app.register_blueprint(integrations_bp)
    app.register_blueprint(debug_bp)

    if not app.config.get("TESTING"):
        start_workers()

    return app
