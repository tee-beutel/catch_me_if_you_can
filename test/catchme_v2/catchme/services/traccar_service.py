"""Lokaler portabler Java-Traccar-Manager (v5.12), Geräte-Sync & Webhook-Verarbeitung."""
from __future__ import annotations

import atexit
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import zipfile
from collections import deque
from datetime import datetime, timezone

import requests
from requests.auth import HTTPBasicAuth

from catchme.config import (
    TRACCAR_API_URL,
    TRACCAR_BASE_URL,
    TRACCAR_DATA_DIR,
    TRACCAR_JAR_PATH,
    TRACCAR_LOGS_DIR,
    TRACCAR_PASS,
    TRACCAR_RUNTIME_DIR,
    TRACCAR_USER,
    TRACCAR_VERSION,
    TRACCAR_XML_PATH,
)
from catchme.db.connection import get_db
from catchme.db.repository import get_all_teams, get_config, get_setting
from catchme.services.geo import parse_iso_utc
from catchme.services.system_service import write_debug_log

traccar_lock = threading.RLock()
_install_lock = threading.Lock()
_traccar_session = requests.Session()
_traccar_process: subprocess.Popen | None = None
_traccar_ready = False
_traccar_last_error: str | None = "Initialisiere..."

recent_traccar_webhooks: deque = deque(maxlen=30)
debug_test_events: dict = {}


def is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) == 0


def get_java_executable() -> str | None:
    return shutil.which("java")


def ensure_traccar_xml() -> None:
    if TRACCAR_XML_PATH.exists():
        content = TRACCAR_XML_PATH.read_text(encoding="utf-8")
        updated = content.replace("host.docker.internal", "127.0.0.1")
        if "<entry key='database.user'>admin</entry>" in updated:
            updated = updated.replace("<entry key='database.user'>admin</entry>", "<entry key='database.user'>sa</entry>")
            updated = re.sub(r"<entry key='database\.password'>.*?</entry>", "<entry key='database.password'></entry>", updated)
        if updated != content:
            TRACCAR_XML_PATH.write_text(updated, encoding="utf-8")
        return

    xml = """<?xml version='1.0' encoding='UTF-8'?>
<!DOCTYPE properties SYSTEM 'http://java.sun.com/dtd/properties.dtd'>
<properties>
    <entry key='config.default'>./conf/default.xml</entry>
    <entry key='database.driver'>org.h2.Driver</entry>
    <entry key='database.url'>jdbc:h2:./data/database</entry>
    <entry key='database.user'>sa</entry>
    <entry key='database.password'></entry>
    <entry key='web.port'>8082</entry>
    <entry key='osmand.port'>5055</entry>
    <entry key='forward.enable'>true</entry>
    <entry key='forward.type'>json</entry>
    <entry key='forward.url'>http://127.0.0.1:5000/api/traccar</entry>
    <entry key='forward.retry.enable'>true</entry>
</properties>
"""
    TRACCAR_XML_PATH.write_text(xml, encoding="utf-8")


def ensure_traccar_installed() -> bool:
    with _install_lock:
        ensure_traccar_xml()
        TRACCAR_DATA_DIR.mkdir(parents=True, exist_ok=True)
        TRACCAR_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        if TRACCAR_JAR_PATH.is_file():
            return True

        url = f"https://github.com/traccar/traccar/releases/download/v{TRACCAR_VERSION}/traccar-other-{TRACCAR_VERSION}.zip"
        zip_path = TRACCAR_RUNTIME_DIR / f"traccar-other-{TRACCAR_VERSION}.zip"
        try:
            TRACCAR_RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            if zip_path.exists():
                zip_path.unlink()
            urllib.request.urlretrieve(url, str(zip_path))
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(str(TRACCAR_RUNTIME_DIR))
            if zip_path.exists():
                zip_path.unlink()
            return TRACCAR_JAR_PATH.is_file()
        except Exception:
            if zip_path.exists():
                try:
                    zip_path.unlink()
                except Exception:
                    pass
            return False


def stop_traccar_process() -> None:
    global _traccar_process
    if _traccar_process and _traccar_process.poll() is None:
        try:
            _traccar_process.terminate()
            _traccar_process.wait(timeout=5)
        except Exception:
            try:
                _traccar_process.kill()
            except Exception:
                pass
    _traccar_process = None


atexit.register(stop_traccar_process)


def start_traccar_server() -> bool:
    global _traccar_process, _traccar_last_error
    if not ensure_traccar_installed():
        _traccar_last_error = "Traccar-Download in ./traccar_runtime fehlgeschlagen"
        return False
    if _traccar_process and _traccar_process.poll() is None:
        return True

    if is_port_in_use(8082):
        if ensure_traccar_credentials():
            return True
        subprocess.run(["fuser", "-k", "8082/tcp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(["fuser", "-k", "5055/tcp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(1)

    java_bin = get_java_executable()
    if not java_bin:
        _traccar_last_error = "Kein Java (JRE) gefunden! Bitte default-jre-headless installieren."
        return False

    log_file = open(TRACCAR_LOGS_DIR / "traccar-stdout.log", "a", encoding="utf-8")
    try:
        _traccar_process = subprocess.Popen(
            [java_bin, "-Dfile.encoding=UTF-8", "-jar", str(TRACCAR_JAR_PATH), str(TRACCAR_XML_PATH)],
            cwd=str(TRACCAR_RUNTIME_DIR),
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        return True
    except Exception as e:
        _traccar_last_error = f"Startfehler: {e}"
        return False


def reset_traccar_process_and_db() -> bool:
    global _traccar_ready, _traccar_last_error, _traccar_session
    with traccar_lock:
        _traccar_ready = False
        _traccar_last_error = "Datenbank wird zurückgesetzt..."
        _traccar_session = requests.Session()
        stop_traccar_process()
        subprocess.run(["fuser", "-k", "8082/tcp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(["fuser", "-k", "5055/tcp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(1)
        try:
            if TRACCAR_DATA_DIR.exists():
                shutil.rmtree(TRACCAR_DATA_DIR, ignore_errors=True)
            TRACCAR_DATA_DIR.mkdir(parents=True, exist_ok=True)
            return start_traccar_server()
        except Exception as e:
            _traccar_last_error = f"Reset-Fehler: {e}"
            return False


def ensure_traccar_credentials() -> bool:
    global _traccar_ready, _traccar_last_error
    with traccar_lock:
        try:
            resp = _traccar_session.post(
                f"{TRACCAR_BASE_URL}/session",
                data={"email": TRACCAR_USER, "password": TRACCAR_PASS},
                timeout=3,
            )
            if resp.status_code == 200:
                _traccar_session.auth = HTTPBasicAuth(TRACCAR_USER, TRACCAR_PASS)
                _traccar_ready = True
                _traccar_last_error = None
                return True

            reg_resp = requests.post(
                f"{TRACCAR_BASE_URL}/users",
                json={"name": TRACCAR_USER, "email": TRACCAR_USER, "password": TRACCAR_PASS},
                timeout=4,
            )
            if reg_resp.status_code in (200, 201):
                login_resp = _traccar_session.post(
                    f"{TRACCAR_BASE_URL}/session",
                    data={"email": TRACCAR_USER, "password": TRACCAR_PASS},
                    timeout=3,
                )
                if login_resp.status_code == 200:
                    _traccar_session.auth = HTTPBasicAuth(TRACCAR_USER, TRACCAR_PASS)
                    _traccar_ready = True
                    _traccar_last_error = None
                    return True

            resp_default = _traccar_session.post(
                f"{TRACCAR_BASE_URL}/session",
                data={"email": "admin", "password": "admin"},
                timeout=3,
            )
            if resp_default.status_code == 200:
                user_data = resp_default.json()
                uid = user_data.get("id")
                user_data["email"] = TRACCAR_USER
                user_data["name"] = TRACCAR_USER
                user_data["password"] = TRACCAR_PASS
                upd = _traccar_session.put(
                    f"{TRACCAR_BASE_URL}/users/{uid}",
                    json=user_data,
                    auth=HTTPBasicAuth("admin", "admin"),
                    timeout=5,
                )
                if upd.status_code == 200:
                    _traccar_session.post(
                        f"{TRACCAR_BASE_URL}/session",
                        data={"email": TRACCAR_USER, "password": TRACCAR_PASS},
                        timeout=3,
                    )
                    _traccar_session.auth = HTTPBasicAuth(TRACCAR_USER, TRACCAR_PASS)
                    _traccar_ready = True
                    _traccar_last_error = None
                    return True
                _traccar_last_error = f"Admin-Update fehlgeschlagen (HTTP {upd.status_code})"
            else:
                _traccar_last_error = f"Login abgelehnt (HTTP {resp.status_code})"
        except requests.exceptions.ConnectionError:
            _traccar_last_error = "Port 8082 bootet noch oder Traccar offline"
        except requests.exceptions.Timeout:
            _traccar_last_error = "Timeout auf Port 8082"
        except Exception as e:
            _traccar_last_error = str(e)

        _traccar_ready = False
        return False


def sync_traccar_devices() -> bool:
    with traccar_lock:
        if not _traccar_ready and not ensure_traccar_credentials():
            return False

        try:
            with get_db(write=False) as conn:
                teams = get_all_teams(conn, include_deactivated=False)
                cfg = get_config(conn)

            resp = _traccar_session.get(TRACCAR_API_URL, timeout=5)
            if resp.status_code == 401:
                if not ensure_traccar_credentials():
                    return False
                resp = _traccar_session.get(TRACCAR_API_URL, timeout=5)
            if resp.status_code != 200:
                return False

            existing_by_slug = {dev["uniqueId"]: dev for dev in resp.json() if "uniqueId" in dev}
            desired: dict[str, str] = {}
            for t_data in teams.values():
                if t_data.get("slug"):
                    desired[t_data["slug"]] = t_data["display_name"]

            if cfg.get("share_admin_location") and cfg.get("admin_traccar_slug"):
                desired[cfg["admin_traccar_slug"]] = "Admin (Spielleitung)"

            for slug, name in desired.items():
                if slug not in existing_by_slug:
                    _traccar_session.post(TRACCAR_API_URL, json={"name": name, "uniqueId": slug}, timeout=5)
                else:
                    dev = existing_by_slug[slug]
                    if dev.get("name") != name:
                        dev["name"] = name
                        _traccar_session.put(f"{TRACCAR_API_URL}/{dev['id']}", json=dev, timeout=5)

            for slug, dev in existing_by_slug.items():
                if slug.startswith("debug-"):
                    continue
                if slug not in desired:
                    _traccar_session.delete(f"{TRACCAR_API_URL}/{dev['id']}", timeout=5)
            return True
        except Exception:
            return False


def trigger_traccar_sync_async() -> None:
    threading.Thread(target=sync_traccar_devices, daemon=True, name="traccar-sync").start()


def get_traccar_diagnostics() -> dict:
    api_online = False
    api_error = None
    devices = []
    try:
        with traccar_lock:
            if ensure_traccar_credentials():
                resp = _traccar_session.get(TRACCAR_API_URL, timeout=4)
                if resp.status_code == 200:
                    api_online = True
                    devices = resp.json()
                else:
                    api_error = f"HTTP {resp.status_code}"
            else:
                api_error = _traccar_last_error
    except Exception as e:
        api_error = str(e)

    proc_running = _traccar_process is not None and _traccar_process.poll() is None
    return {
        "api_online": api_online,
        "api_error": api_error,
        "osmand_port_open": is_port_in_use(5055),
        "traccar_user": TRACCAR_USER,
        "devices": devices,
        "recent_webhooks": list(recent_traccar_webhooks),
        "process_running": proc_running,
        "process_pid": _traccar_process.pid if proc_running else None,
        "java_installed": bool(get_java_executable()),
        "jar_exists": TRACCAR_JAR_PATH.is_file(),
        "xml_exists": TRACCAR_XML_PATH.is_file(),
        "db_exists": (TRACCAR_DATA_DIR / "database.mv.db").is_file(),
    }


def get_traccar_process():
    return _traccar_process


def get_traccar_last_error() -> str | None:
    return _traccar_last_error


def _parse_bool_flag(raw) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return 1 if raw else 0
    if isinstance(raw, (int, float)):
        return 1 if int(raw) != 0 else 0
    if isinstance(raw, str):
        return 1 if raw.strip().lower() in ("true", "1", "yes") else 0
    return None


def _parse_float(raw) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw)
    except (ValueError, TypeError):
        return None


def ingest_traccar_webhook(args: dict, form: dict, payload: dict, method: str = "POST") -> tuple[dict, int]:
    """Verarbeitet eingehende Traccar-Webhooks (OsmAnd Query/Form oder JSON Forward)."""
    write_debug_log("traccar_api", {"method": method, "args": args, "form": form, "json": payload})

    device = payload.get("device") if isinstance(payload.get("device"), dict) else {}
    position = payload.get("position") if isinstance(payload.get("position"), dict) else {}
    pos_attrs = position.get("attributes") if isinstance(position.get("attributes"), dict) else {}
    payload_attrs = payload.get("attributes") if isinstance(payload.get("attributes"), dict) else {}

    identifier = (
        args.get("id") or args.get("deviceid") or args.get("deviceId") or args.get("uniqueId")
        or form.get("id") or form.get("deviceId") or form.get("uniqueId")
        or payload.get("uniqueId") or payload.get("deviceId") or payload.get("id")
        or device.get("uniqueId") or device.get("id") or device.get("deviceId")
    )
    lat = args.get("lat") or args.get("latitude") or form.get("lat") or form.get("latitude")
    lon = args.get("lon") or args.get("longitude") or form.get("lon") or form.get("longitude")
    if lat is None:
        lat = payload.get("latitude") if payload.get("latitude") is not None else payload.get("lat")
    if lon is None:
        lon = payload.get("longitude") if payload.get("longitude") is not None else payload.get("lon")
    if lat is None:
        lat = position.get("latitude")
    if lon is None:
        lon = position.get("longitude")

    raw_ts = (
        args.get("timestamp") or args.get("fixTime")
        or form.get("timestamp") or form.get("fixTime")
        or payload.get("fixTime") or payload.get("deviceTime") or payload.get("serverTime") or payload.get("timestamp")
        or position.get("fixTime") or position.get("deviceTime") or position.get("serverTime")
    )

    if identifier is None or lat is None or lon is None:
        return {"success": False, "error": "Fehlende Pflichtparameter (id, lat, lon)."}, 400

    try:
        lat_f = float(lat)
        lon_f = float(lon)
        if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
            raise ValueError("Out of bounds")
    except (ValueError, TypeError):
        return {"success": False, "error": "Ungültige Koordinaten."}, 400

    if lat_f == 0.0 and lon_f == 0.0:
        return {"success": True, "ignored": "GPS 0.0/0.0 ignoriert"}, 200

    packet_time = time.time()
    if raw_ts is not None and str(raw_ts).strip():
        try:
            s = str(raw_ts).strip()
            if s.replace(".", "", 1).isdigit():
                val = float(s)
                packet_time = val / 1000.0 if val > 10_000_000_000 else val
            else:
                dt = parse_iso_utc(s)
                if dt:
                    packet_time = dt.timestamp()
        except Exception:
            pass
    packet_time = min(packet_time, time.time() + 5.0)

    def _first(*vals):
        for v in vals:
            if v is not None:
                return v
        return None

    battery_level = _parse_float(_first(
        pos_attrs.get("batteryLevel"), pos_attrs.get("battery"),
        payload_attrs.get("batteryLevel"), payload.get("batteryLevel"),
        args.get("batteryLevel"), args.get("batt"), args.get("battery"),
        form.get("batteryLevel"), form.get("batt"),
    ))
    charge = _parse_bool_flag(_first(
        pos_attrs.get("charge"), pos_attrs.get("charging"),
        payload_attrs.get("charge"), payload.get("charge"),
        args.get("charge"), form.get("charge"),
    ))
    motion = _parse_bool_flag(_first(
        pos_attrs.get("motion"), payload_attrs.get("motion"), payload.get("motion"),
        args.get("motion"), form.get("motion"),
    ))
    altitude = _parse_float(_first(
        position.get("altitude"), payload.get("altitude"),
        args.get("altitude"), args.get("alt"), form.get("altitude"), form.get("alt"),
    ))
    raw_speed = _parse_float(_first(
        position.get("speed"), payload.get("speed"), args.get("speed"), form.get("speed"),
    ))
    # Traccar liefert Geschwindigkeit in Knoten -> m/s
    speed = (raw_speed * 0.514444) if raw_speed is not None else None
    course = _parse_float(_first(
        position.get("course"), payload.get("course"),
        args.get("course"), args.get("bearing"), form.get("course"), form.get("bearing"),
    ))
    accuracy = _parse_float(_first(
        position.get("accuracy"), payload.get("accuracy"),
        args.get("accuracy"), form.get("accuracy"),
    ))

    clean_id = str(identifier).strip()
    if not clean_id:
        return {"success": False, "error": "Leere Gerätekennung."}, 400

    if clean_id.startswith("debug-"):
        debug_test_events[clean_id] = {"lat": lat_f, "lon": lon_f, "timestamp": packet_time}
        return {"success": True, "debug_test": True}, 200

    packet_iso = datetime.fromtimestamp(packet_time, tz=timezone.utc).isoformat()
    time_str = datetime.now().strftime("%H:%M:%S")

    with get_db(write=True) as conn:
        last_reset_raw = get_setting(conn, "last_reset_ts")
        if last_reset_raw:
            try:
                if packet_time < float(last_reset_raw):
                    return {"success": True, "ignored": "Paket älter als letzter Reset"}, 200
            except ValueError:
                pass

        team_row = conn.execute("SELECT id, display_name FROM teams WHERE slug = ? LIMIT 1", (clean_id,)).fetchone()
        if team_row:
            resolved_id = team_row["id"]
            resolved_name = team_row["display_name"]
        else:
            cfg = get_config(conn)
            if cfg.get("share_admin_location") and cfg.get("admin_traccar_slug") == clean_id:
                resolved_id = "__admin__"
                resolved_name = "Admin (Spielleitung)"
            else:
                recent_traccar_webhooks.appendleft({
                    "time_str": time_str,
                    "identifier": clean_id,
                    "lat": lat_f,
                    "lon": lon_f,
                    "matched": False,
                    "status": "Unbekannte Kennung",
                })
                return {"success": True, "ignored": f"Unbekannte Kennung '{clean_id}'"}, 200

        last_hist = conn.execute(
            "SELECT timestamp FROM location_history WHERE team_id = ? ORDER BY timestamp DESC LIMIT 1",
            (resolved_id,),
        ).fetchone()
        save_hist = True
        if last_hist and last_hist["timestamp"]:
            last_dt = parse_iso_utc(last_hist["timestamp"])
            if last_dt and (packet_time - last_dt.timestamp()) <= 1.0:
                save_hist = False

        if save_hist:
            conn.execute(
                """
                INSERT INTO location_history
                    (team_id, lat, lon, timestamp, battery_level, charge, motion, altitude, speed, course, accuracy)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (resolved_id, lat_f, lon_f, packet_iso, battery_level, charge, motion, altitude, speed, course, accuracy),
            )

        existing = conn.execute("SELECT updated_at FROM team_locations WHERE team_id = ?", (resolved_id,)).fetchone()
        update_live = True
        if existing and existing["updated_at"]:
            ex_dt = parse_iso_utc(existing["updated_at"])
            if ex_dt and datetime.fromtimestamp(packet_time, tz=timezone.utc) < ex_dt:
                update_live = False

        if update_live:
            conn.execute(
                """
                INSERT INTO team_locations
                    (team_id, lat, lon, updated_at, battery_level, charge, motion, altitude, speed, course, accuracy)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(team_id) DO UPDATE SET
                    lat = excluded.lat,
                    lon = excluded.lon,
                    updated_at = excluded.updated_at,
                    battery_level = excluded.battery_level,
                    charge = excluded.charge,
                    motion = excluded.motion,
                    altitude = excluded.altitude,
                    speed = excluded.speed,
                    course = excluded.course,
                    accuracy = excluded.accuracy
                """,
                (resolved_id, lat_f, lon_f, packet_iso, battery_level, charge, motion, altitude, speed, course, accuracy),
            )

    recent_traccar_webhooks.appendleft({
        "time_str": time_str,
        "identifier": clean_id,
        "lat": lat_f,
        "lon": lon_f,
        "batteryLevel": battery_level,
        "charge": charge,
        "motion": motion,
        "altitude": altitude,
        "speed": speed,
        "course": course,
        "accuracy": accuracy,
        "matched": True,
        "status": f"OK ({resolved_name})",
    })
    return {
        "success": True,
        "team_id": resolved_id,
        "team_name": resolved_name,
        "history_saved": save_hist,
        "live_updated": update_live,
        "timestamp": packet_time,
    }, 200
