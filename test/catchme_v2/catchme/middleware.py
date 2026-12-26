"""Subpfad-Routing (/catchme oder Root), Traccar-Positions-URL und Traffic-Zähler."""
from __future__ import annotations

import json
import threading
from flask import request
from werkzeug.middleware.proxy_fix import ProxyFix

from catchme.config import DEFAULT_URL_ROUTING_CONFIG
from catchme.db.connection import get_db

_url_routing_lock = threading.Lock()
_url_routing_cache: dict | None = None

_traffic_lock = threading.Lock()
_traffic_rx = 0
_traffic_tx = 0


def add_rx_bytes(count: int) -> None:
    global _traffic_rx
    with _traffic_lock:
        _traffic_rx += max(0, int(count))


def add_tx_bytes(count: int) -> None:
    global _traffic_tx
    with _traffic_lock:
        _traffic_tx += max(0, int(count))


def get_app_traffic_bytes() -> tuple[int, int]:
    with _traffic_lock:
        return _traffic_rx, _traffic_tx


def normalize_base_path(raw_path: str | None) -> str:
    p = str(raw_path or "").strip()
    if not p or p == "/":
        return ""
    if not p.startswith("/"):
        p = "/" + p
    return p.rstrip("/")


def invalidate_url_routing_cache() -> None:
    global _url_routing_cache
    with _url_routing_lock:
        _url_routing_cache = None


def get_url_routing_config() -> dict:
    global _url_routing_cache
    with _url_routing_lock:
        if _url_routing_cache is not None:
            return dict(_url_routing_cache)

        cfg = dict(DEFAULT_URL_ROUTING_CONFIG)
        try:
            with get_db(write=False) as conn:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key = 'url_routing_config'"
                ).fetchone()
                if row and row["value"]:
                    loaded = json.loads(row["value"])
                    if isinstance(loaded, dict):
                        cfg.update(loaded)
        except Exception:
            pass

        cfg["base_path_mode"] = "manual" if cfg.get("base_path_mode") == "manual" else "auto"
        cfg["base_path"] = normalize_base_path(cfg.get("base_path", ""))
        cfg["position_mode"] = "manual" if cfg.get("position_mode") == "manual" else "auto"
        cfg["position_target"] = str(cfg.get("position_target") or "").strip()
        _url_routing_cache = cfg
        return dict(cfg)


def save_url_routing_config(new_cfg: dict) -> dict:
    global _url_routing_cache
    cfg = get_url_routing_config()
    if "base_path_mode" in new_cfg:
        cfg["base_path_mode"] = "manual" if new_cfg["base_path_mode"] == "manual" else "auto"
    if "base_path" in new_cfg:
        cfg["base_path"] = normalize_base_path(new_cfg["base_path"])
    if "position_mode" in new_cfg:
        cfg["position_mode"] = "manual" if new_cfg["position_mode"] == "manual" else "auto"
    if "position_target" in new_cfg:
        cfg["position_target"] = str(new_cfg["position_target"] or "").strip()

    with _url_routing_lock:
        with get_db(write=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('url_routing_config', ?)",
                (json.dumps(cfg, ensure_ascii=False),),
            )
        _url_routing_cache = dict(cfg)
    return dict(cfg)


def get_effective_base_path() -> str:
    cfg = get_url_routing_config()
    if cfg["base_path_mode"] == "manual":
        return cfg["base_path"]
    header_prefix = request.headers.get("X-Forwarded-Prefix", "") or request.script_root or ""
    if "," in header_prefix:
        header_prefix = header_prefix.split(",")[0]
    return normalize_base_path(header_prefix)


def get_external_origin() -> str:
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",")[0].strip()
    return f"{proto}://{host}".rstrip("/")


def get_public_base_url() -> str:
    return f"{get_external_origin()}{get_effective_base_path()}"


def get_traccar_position_url() -> str:
    cfg = get_url_routing_config()
    origin = get_external_origin()
    prefix = get_effective_base_path()

    if cfg["position_mode"] == "manual" and cfg["position_target"]:
        target = cfg["position_target"]
        if target.startswith(("http://", "https://")):
            return target.rstrip("/")
        if target.startswith(":"):
            host_only = (
                (request.headers.get("X-Forwarded-Host") or request.host or "")
                .split(",")[0]
                .strip()
                .split(":")[0]
            )
            return f"http://{host_only}{target}"
        if not target.startswith("/"):
            target = "/" + target
        return f"{origin}{target}"

    return f"{origin}{prefix}/position"


class DynamicPrefixMiddleware:
    """Setzt SCRIPT_NAME aus Debug-Config oder X-Forwarded-Prefix und strippt den Prefix bei Bedarf."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        cfg = get_url_routing_config()
        if cfg["base_path_mode"] == "manual":
            prefix = cfg["base_path"]
        else:
            raw_hdr = environ.get("HTTP_X_FORWARDED_PREFIX", "")
            prefix = normalize_base_path(raw_hdr.split(",")[0] if raw_hdr else "")

        if prefix:
            environ["SCRIPT_NAME"] = prefix
            path_info = environ.get("PATH_INFO", "")
            if path_info == prefix:
                environ["PATH_INFO"] = "/"
            elif path_info.startswith(prefix + "/"):
                environ["PATH_INFO"] = path_info[len(prefix) :]

        return self.wsgi_app(environ, start_response)


def install_middleware(app) -> None:
    app.wsgi_app = DynamicPrefixMiddleware(
        ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=0)
    )
