"""Dynamic VCD & organization logo scanner, uploader, and slot resolver."""
from __future__ import annotations

import os
from werkzeug.datastructures import FileStorage

from catchme import config
from catchme.db.repositories import settings_repo
from catchme.security import sanitize_filename


def _is_valid_image(filename: str) -> bool:
    _, ext = os.path.splitext(filename)
    return ext.lower() in config.ALLOWED_LOGO_EXTENSIONS


def scan_logos() -> list[dict]:
    """Scan static/logos/ (and fallback static/ root) for valid logo images."""
    os.makedirs(config.LOGOS_DIR, exist_ok=True)
    items: list[dict] = []
    seen_names: set[str] = set()

    for fname in sorted(os.listdir(config.LOGOS_DIR)):
        fpath = os.path.join(config.LOGOS_DIR, fname)
        if os.path.isfile(fpath) and _is_valid_image(fname):
            seen_names.add(fname)
            items.append(
                {
                    "filename": fname,
                    "location": "logos",
                    "static_path": f"logos/{fname}",
                    "size_bytes": os.path.getsize(fpath),
                }
            )

    if os.path.isdir(config.STATIC_DIR):
        for fname in sorted(os.listdir(config.STATIC_DIR)):
            fpath = os.path.join(config.STATIC_DIR, fname)
            if os.path.isfile(fpath) and _is_valid_image(fname) and fname not in seen_names:
                items.append(
                    {
                        "filename": fname,
                        "location": "static_root",
                        "static_path": fname,
                        "size_bytes": os.path.getsize(fpath),
                    }
                )
    return items


def save_uploaded_logo(file_storage: FileStorage) -> dict:
    if not file_storage or not file_storage.filename:
        raise ValueError("Keine Datei ausgewählt.")
    safe_name = sanitize_filename(file_storage.filename, config.ALLOWED_LOGO_EXTENSIONS)
    if not safe_name:
        raise ValueError("Ungültiger Dateiname oder nicht erlaubte Dateiendung (.png, .svg, .webp, .jpg).")

    data = file_storage.read(config.MAX_LOGO_FILE_BYTES + 1)
    if len(data) == 0:
        raise ValueError("Die hochgeladene Datei ist leer.")
    if len(data) > config.MAX_LOGO_FILE_BYTES:
        raise ValueError("Logo überschreitet die maximale Größe von 2 MB.")

    os.makedirs(config.LOGOS_DIR, exist_ok=True)
    dest = os.path.join(config.LOGOS_DIR, safe_name)
    with open(dest, "wb") as fh:
        fh.write(data)
    return {
        "filename": safe_name,
        "location": "logos",
        "static_path": f"logos/{safe_name}",
        "size_bytes": len(data),
    }


def _pick_default(logos: list[dict], predicates) -> str:
    for pred in predicates:
        for item in logos:
            if pred(item["filename"].lower()):
                return item["static_path"]
    return logos[0]["static_path"] if logos else ""


def resolve_branding_slots(conn=None) -> dict:
    """Resolve all branding config values and concrete static_paths for the 4 logo slots."""
    cfg = settings_repo.get_setting("branding_config", conn=conn)
    logos = scan_logos()
    valid_paths = {item["static_path"] for item in logos}
    # Also accept bare filenames that match an item in logos/
    by_basename = {item["filename"]: item["static_path"] for item in logos}

    def resolve_slot(configured: str, fallback: str) -> str:
        if configured in valid_paths:
            return configured
        if configured in by_basename:
            return by_basename[configured]
        return fallback

    default_header = _pick_default(
        logos,
        [
            lambda n: "ohne_uz" in n and "rgb" in n,
            lambda n: "rgb" in n and "weiss" not in n,
            lambda n: "weiss" not in n,
        ],
    )
    default_hero = _pick_default(
        logos,
        [
            lambda n: "uz-unten" in n and "rgb" in n,
            lambda n: "uz" in n and "rgb" in n,
            lambda n: "rgb" in n,
        ],
    )
    default_dark = _pick_default(
        logos,
        [
            lambda n: "weiss" in n and "ohne_uz" not in n,
            lambda n: "weiss" in n,
        ],
    )
    default_icon = default_header or (logos[0]["static_path"] if logos else "")

    return {
        "organization_name": cfg.get("organization_name") or "VCD Kreisverband",
        "contact_name": cfg.get("contact_name") or "Spielleitung",
        "contact_email": cfg.get("contact_email") or "",
        "logo_header": resolve_slot(cfg.get("logo_header", ""), default_header),
        "logo_hero": resolve_slot(cfg.get("logo_hero", ""), default_hero),
        "logo_dark": resolve_slot(cfg.get("logo_dark", ""), default_dark),
        "logo_app_icon": resolve_slot(cfg.get("logo_app_icon", ""), default_icon),
        "available_logos": logos,
    }
