"""Dynamische Logo-Verwaltung aus static/logos/ für verschiedene VCD-Kreisverbände."""
from __future__ import annotations

import os
from datetime import datetime, timezone

from catchme.config import (
    ALLOWED_LOGO_EXTENSIONS,
    DEFAULT_LOGOS_CONFIG,
    LOGOS_DIR,
    MAX_LOGO_UPLOAD_BYTES,
)
from catchme.security import sanitize_logo_filename


def list_available_logos() -> list[dict]:
    """Scannt static/logos/ live nach verfügbaren Bilddateien."""
    LOGOS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for entry in sorted(LOGOS_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in ALLOWED_LOGO_EXTENSIONS:
            continue
        stat = entry.stat()
        items.append({
            "filename": entry.name,
            "url_path": f"/static/logos/{entry.name}",
            "size_kb": round(stat.st_size / 1024.0, 1),
            "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        })
    return items


def resolve_logos_for_templates(config: dict, prefix: str = "") -> dict[str, str]:
    """Löst alle konfigurierten Logo-Slots (header, header_dark, startpage, pwa_icon) sicher auf."""
    available = [item["filename"] for item in list_available_logos()]
    available_set = set(available)
    fallback_any = available[0] if available else ""

    raw_logos = config.get("logos") if isinstance(config.get("logos"), dict) else {}
    resolved: dict[str, str] = {}

    for slot, default_file in DEFAULT_LOGOS_CONFIG.items():
        chosen = str(raw_logos.get(slot) or default_file or "").strip()
        if chosen in available_set:
            filename = chosen
        elif default_file in available_set:
            filename = default_file
        else:
            filename = fallback_any

        resolved[slot] = f"{prefix}/static/logos/{filename}" if filename else ""
        resolved[f"{slot}_filename"] = filename

    return resolved


def save_uploaded_logo(file_storage) -> tuple[bool, str]:
    """Speichert ein hochgeladenes Logo sicher in static/logos/."""
    if not file_storage or not file_storage.filename:
        return False, "Keine Datei ausgewählt."

    safe_name = sanitize_logo_filename(file_storage.filename)
    if not safe_name:
        return False, "Ungültiges Dateiformat. Erlaubt: PNG, SVG, JPG, WEBP."

    data = file_storage.read()
    if not data:
        return False, "Datei ist leer."
    if len(data) > MAX_LOGO_UPLOAD_BYTES:
        return False, "Datei ist größer als 5 MB."

    LOGOS_DIR.mkdir(parents=True, exist_ok=True)
    target = LOGOS_DIR / safe_name
    target.write_bytes(data)
    return True, safe_name


def delete_logo_file(filename: str) -> tuple[bool, str]:
    safe_name = sanitize_logo_filename(filename)
    if not safe_name:
        return False, "Ungültiger Dateiname."
    target = LOGOS_DIR / safe_name
    if not target.exists():
        return False, "Logo nicht gefunden."
    try:
        os.remove(target)
        return True, safe_name
    except Exception as e:
        return False, str(e)
