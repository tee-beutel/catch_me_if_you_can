"""Security helpers: authentication, login rate limiting, HTML escaping, and path validation."""
from __future__ import annotations

import hmac
import html
import os
import re
import secrets
import threading
import time
from functools import wraps
from typing import Callable

from flask import abort, jsonify, request, session

from catchme.config import ADMIN_PASSWORD


class LoginRateLimiter:
    """In-memory sliding-window rate limiter: 5 failed attempts in 5 min -> 5 min lockout."""

    def __init__(self, max_attempts: int = 5, window_sec: int = 300, lock_sec: int = 300) -> None:
        self.max_attempts = max_attempts
        self.window_sec = window_sec
        self.lock_sec = lock_sec
        self._lock = threading.Lock()
        self._attempts: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def _prune(self, key: str, now: float) -> None:
        cutoff = now - self.window_sec
        attempts = [ts for ts in self._attempts.get(key, []) if ts > cutoff]
        if attempts:
            self._attempts[key] = attempts
        else:
            self._attempts.pop(key, None)
        if key in self._locked_until and self._locked_until[key] <= now:
            self._locked_until.pop(key, None)

    def check_blocked(self, key: str) -> tuple[bool, int]:
        now = time.time()
        with self._lock:
            self._prune(key, now)
            until = self._locked_until.get(key, 0.0)
            if until > now:
                return True, max(1, int(round(until - now)))
            return False, 0

    def record_failure(self, key: str) -> tuple[bool, int]:
        now = time.time()
        with self._lock:
            self._prune(key, now)
            lst = self._attempts.setdefault(key, [])
            lst.append(now)
            if len(lst) >= self.max_attempts:
                until = now + self.lock_sec
                self._locked_until[key] = until
                self._attempts.pop(key, None)
                return True, self.lock_sec
            return False, 0

    def record_success(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)
            self._locked_until.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._attempts.clear()
            self._locked_until.clear()


login_rate_limiter = LoginRateLimiter()


def client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def verify_admin_password(candidate: str) -> bool:
    if not candidate or not ADMIN_PASSWORD:
        return False
    return hmac.compare_digest(str(candidate), str(ADMIN_PASSWORD))


def generate_slug(length_bytes: int = 8) -> str:
    return secrets.token_urlsafe(length_bytes).replace("-", "").replace("_", "")[:12]


def sanitize_filename(filename: str, allowed_extensions: set[str] | None = None) -> str | None:
    """Strict basename + character check + extension whitelist against path traversal."""
    if not filename:
        return None
    base = os.path.basename(filename.strip())
    if not base or base in {".", ".."} or "/" in base or "\\" in base:
        return None
    # Keep safe filename characters
    if not re.match(r"^[A-Za-z0-9._+\- ]+$", base):
        return None
    if allowed_extensions is not None:
        _, ext = os.path.splitext(base)
        if ext.lower() not in allowed_extensions:
            return None
    return base


def escape_html(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def require_admin_slug(slug_resolver: Callable[[], str]):
    """Decorator enforcing that the route's <admin_slug> matches the active DB admin slug."""

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            expected = slug_resolver()
            provided = kwargs.get("admin_slug", "")
            if not expected or not provided or not hmac.compare_digest(str(provided), str(expected)):
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Ungültiger Admin-Zugang"}), 403
                abort(403)
            # Mark session as admin-authenticated when accessing valid secret admin URL
            session["is_admin"] = True
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def is_valid_contact_email(email: str) -> tuple[bool, str]:
    """Validate VAPID/contact email (Apple Push rejects .local / localhost)."""
    if not email:
        return False, "Keine Kontakt-E-Mail hinterlegt."
    email = email.strip()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return False, "Ungültiges E-Mail-Format."
    domain = email.rsplit("@", 1)[-1].lower()
    if domain == "localhost" or domain.endswith(".local") or domain.endswith(".internal"):
        return False, f"Domain '{domain}' wird von Apple/Web-Push abgelehnt (.local/.localhost nicht erlaubt)."
    return True, ""
