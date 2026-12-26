"""WSGI middleware for dynamic subpath routing (SCRIPT_NAME) and traffic accounting."""
from __future__ import annotations

import threading
import time
from typing import Callable


def normalize_prefix(prefix: str | None) -> str:
    """Normalize a URL subpath like '/catchme/' to '/catchme', or '' for root."""
    if not prefix:
        return ""
    cleaned = "/" + prefix.strip().strip("/")
    return "" if cleaned == "/" else cleaned


class TrafficTracker:
    """Thread-safe app HTTP request & byte counter for the debug console."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.total_requests = 0
        self.bytes_in = 0
        self.bytes_out = 0
        self.started_at = time.time()
        self.by_status: dict[str, int] = {}

    def record(self, status_code: int, req_bytes: int, resp_bytes: int) -> None:
        bucket = f"{status_code // 100}xx"
        with self._lock:
            self.total_requests += 1
            self.bytes_in += max(0, int(req_bytes))
            self.bytes_out += max(0, int(resp_bytes))
            self.by_status[bucket] = self.by_status.get(bucket, 0) + 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "total_requests": self.total_requests,
                "bytes_in": self.bytes_in,
                "bytes_out": self.bytes_out,
                "uptime_sec": round(time.time() - self.started_at, 1),
                "by_status": dict(self.by_status),
            }


traffic_tracker = TrafficTracker()


class DynamicPrefixMiddleware:
    """Set SCRIPT_NAME dynamically from DB routing config or X-Forwarded-Prefix and count traffic."""

    def __init__(self, wsgi_app: Callable, prefix_resolver: Callable[[], dict]) -> None:
        self.wsgi_app = wsgi_app
        self.prefix_resolver = prefix_resolver

    def __call__(self, environ, start_response):
        try:
            cfg = self.prefix_resolver() or {}
        except Exception:
            cfg = {}

        mode = cfg.get("subpath_mode", "auto")
        if mode == "manual":
            prefix = normalize_prefix(cfg.get("manual_subpath", ""))
        else:
            forwarded_prefix = environ.get("HTTP_X_FORWARDED_PREFIX", "")
            # Some proxies pass comma-separated values
            first_prefix = forwarded_prefix.split(",")[0].strip() if forwarded_prefix else ""
            prefix = normalize_prefix(first_prefix)

        if prefix:
            environ["SCRIPT_NAME"] = prefix
            path_info = environ.get("PATH_INFO", "")
            if path_info == prefix:
                environ["PATH_INFO"] = "/"
            elif path_info.startswith(prefix + "/"):
                environ["PATH_INFO"] = path_info[len(prefix):]

        req_bytes = 0
        try:
            req_bytes = int(environ.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            req_bytes = 0

        captured = {"status": 200, "bytes_out": 0}

        def custom_start_response(status, headers, exc_info=None):
            try:
                captured["status"] = int(str(status).split(" ", 1)[0])
            except (TypeError, ValueError):
                captured["status"] = 200
            for k, v in headers:
                if k.lower() == "content-length":
                    try:
                        captured["bytes_out"] = int(v)
                    except (TypeError, ValueError):
                        pass
            return start_response(status, headers, exc_info)

        chunks = self.wsgi_app(environ, custom_start_response)
        if captured["bytes_out"] == 0 and isinstance(chunks, (list, tuple)):
            captured["bytes_out"] = sum(len(c) for c in chunks)
        traffic_tracker.record(captured["status"], req_bytes, captured["bytes_out"])
        return chunks
