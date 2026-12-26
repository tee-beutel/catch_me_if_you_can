"""Verwaltung der Haltestellen-Datensätze, Alternativ-Paare, Geofences und GTFS-Suche."""
from __future__ import annotations

import csv
import json
import math
import os
import random
import threading
import time

from catchme.config import GTFS_STOPS_FILE, STOPS_DIR
from catchme.security import sanitize_json_filename

_stops_lock = threading.RLock()
stops_data: dict[str, dict] = {}
all_main_stops: list[str] = []
alternative_pairs: dict[str, str] = {}
current_active_dataset: str | None = None
geofence_outer: list = []
geofence_exclusion: list = []

_gtfs_lock = threading.Lock()
_gtfs_cache: dict = {"data": None, "timestamp": 0.0}


def get_available_datasets() -> list[str]:
    STOPS_DIR.mkdir(parents=True, exist_ok=True)
    return [p.name for p in sorted(STOPS_DIR.iterdir(), key=lambda x: x.name.lower()) if p.is_file() and p.suffix == ".json"]


def load_active_stops_data(filename: str | None = None) -> dict[str, dict]:
    global current_active_dataset, geofence_outer, geofence_exclusion

    with _stops_lock:
        STOPS_DIR.mkdir(parents=True, exist_ok=True)
        available = get_available_datasets()

        safe_name = os.path.basename(filename) if filename else None
        if not safe_name or not (STOPS_DIR / safe_name).is_file():
            if "Braunschweig.json" in available:
                safe_name = "Braunschweig.json"
            elif available:
                safe_name = available[0]
            else:
                safe_name = "Braunschweig.json"

        filepath = STOPS_DIR / safe_name
        loaded: dict = {}
        if filepath.is_file():
            try:
                loaded = json.loads(filepath.read_text(encoding="utf-8"))
            except Exception:
                loaded = {}

        stops_data.clear()
        all_main_stops.clear()
        alternative_pairs.clear()

        geofence_outer = loaded.get("_geofence_outer") or []
        geofence_exclusion = loaded.get("_geofence_exclusion") or []

        for main_name, info in loaded.items():
            if str(main_name).startswith("_") or not isinstance(info, dict):
                continue
            if info.get("lat") is None or info.get("lon") is None:
                continue
            all_main_stops.append(main_name)
            stops_data[main_name] = {
                "lat": float(info["lat"]),
                "lon": float(info["lon"]),
                "factor": float(info.get("factor", 1) if info.get("factor") is not None else 1),
            }
            alt = info.get("alternative")
            if isinstance(alt, dict) and alt.get("name") and alt.get("lat") is not None and alt.get("lon") is not None:
                alt_name = str(alt["name"]).strip()
                if alt_name:
                    stops_data[alt_name] = {
                        "lat": float(alt["lat"]),
                        "lon": float(alt["lon"]),
                        "factor": float(alt.get("factor", 1) if alt.get("factor") is not None else 1),
                    }
                    alternative_pairs[main_name] = alt_name
                    alternative_pairs[alt_name] = main_name

        current_active_dataset = safe_name
        return stops_data


def ensure_dataset_loaded(expected_filename: str | None) -> None:
    with _stops_lock:
        if not stops_data or (expected_filename and current_active_dataset != expected_filename):
            load_active_stops_data(expected_filename)


def get_stops_snapshot() -> dict:
    with _stops_lock:
        return {
            "stops_data": dict(stops_data),
            "all_main_stops": list(all_main_stops),
            "alternative_pairs": dict(alternative_pairs),
            "dataset": current_active_dataset,
            "geofence_outer": list(geofence_outer),
            "geofence_exclusion": list(geofence_exclusion),
        }


def read_dataset_raw(filename: str) -> dict | None:
    safe_name = sanitize_json_filename(filename)
    if not safe_name:
        return None
    fp = STOPS_DIR / safe_name
    if not fp.is_file():
        return None
    return json.loads(fp.read_text(encoding="utf-8"))


def save_dataset_raw(filename: str, payload: dict) -> tuple[bool, str, int]:
    safe_name = sanitize_json_filename(filename)
    if not safe_name:
        return False, "Ungültiger Dateiname (.json erforderlich).", 0
    if not isinstance(payload, dict):
        return False, "Ungültiges Datensatz-Format.", 0
    STOPS_DIR.mkdir(parents=True, exist_ok=True)
    target = STOPS_DIR / safe_name
    target.write_text(json.dumps(payload, indent=4, ensure_ascii=False), encoding="utf-8")
    stop_count = sum(1 for k in payload.keys() if not str(k).startswith("_"))
    return True, safe_name, stop_count


def apply_auto_calculate_stops(config: dict, active_teams_count: int) -> None:
    with _stops_lock:
        tot_hst = len(all_main_stops)
    if not config.get("auto_calculate_stops", True) or tot_hst <= 0:
        return

    t_cnt = max(1, int(active_teams_count))
    aktiv = math.ceil(min(tot_hst * 0.6, (tot_hst * 0.3) * max(math.sqrt(t_cnt) / 2.0, 1.0)))
    aktiv = max(2 * t_cnt, aktiv)
    aktiv = min(max(1, tot_hst - 6), aktiv)
    config["target_stops"] = max(1, aktiv)

    history = math.ceil(min(config["target_stops"] * 1.75, tot_hst * 0.8))
    history = max(config["target_stops"] + 3, history)
    history = min(max(1, tot_hst - 3), history)
    config["max_history"] = max(1, history)


def roll_stop_choice(base_stop: str) -> str:
    with _stops_lock:
        if base_stop in alternative_pairs and random.random() < 0.5:
            return alternative_pairs[base_stop]
        return base_stop


def select_random_stops(count: int) -> list[str]:
    with _stops_lock:
        if not all_main_stops:
            return []
        sample_size = min(max(0, int(count)), len(all_main_stops))
        return [roll_stop_choice(s) for s in random.sample(all_main_stops, sample_size)]


def get_new_random_stop(active_stops: list[str], history: list[str]) -> str:
    with _stops_lock:
        if not all_main_stops:
            return ""
        blocked = set(active_stops or []) | set(history or [])
        for s in list(blocked):
            if s in alternative_pairs:
                blocked.add(alternative_pairs[s])

        available = [s for s in all_main_stops if s not in blocked]
        if not available:
            blocked_active = set(active_stops or [])
            for s in list(blocked_active):
                if s in alternative_pairs:
                    blocked_active.add(alternative_pairs[s])
            available = [s for s in all_main_stops if s not in blocked_active]

        chosen = random.choice(available) if available else random.choice(all_main_stops)
        return roll_stop_choice(chosen)


def search_gtfs(stadt: str = "", stadtteil: str = "", name: str = "") -> tuple[list[dict] | None, str | None]:
    if not GTFS_STOPS_FILE.is_file():
        return None, "GTFS-Datei 'stops.txt' wurde im Ordner 'stops_data' nicht gefunden."

    q_name = name.strip().lower()
    q_stadt = stadt.strip().lower()
    q_stadtteil = stadtteil.strip().lower()
    if not q_name and not q_stadt and not q_stadtteil:
        return [], None

    now = time.time()
    with _gtfs_lock:
        if _gtfs_cache["data"] is None or (now - _gtfs_cache["timestamp"]) > 120:
            try:
                with open(GTFS_STOPS_FILE, "r", encoding="utf-8-sig", errors="replace") as f:
                    sample = f.read(4096)
                    f.seek(0)
                    delimiter = ";" if ";" in sample and sample.count(";") > sample.count(",") else ","
                    reader = csv.DictReader(f, delimiter=delimiter)
                    parsed = []
                    for row in reader:
                        s_name = row.get("stop_name") or row.get("STOP_NAME") or ""
                        s_desc = row.get("stop_desc") or row.get("STOP_DESC") or ""
                        s_lat = row.get("stop_lat") or row.get("STOP_LAT") or ""
                        s_lon = row.get("stop_lon") or row.get("STOP_LON") or ""
                        if not s_name or not s_lat or not s_lon:
                            continue
                        try:
                            lat = float(str(s_lat).replace(",", "."))
                            lon = float(str(s_lon).replace(",", "."))
                        except ValueError:
                            continue
                        parsed.append({
                            "name": s_name,
                            "lat": lat,
                            "lon": lon,
                            "combined": f"{s_name} {s_desc}".lower(),
                        })
                _gtfs_cache["data"] = parsed
                _gtfs_cache["timestamp"] = now
            except Exception as e:
                return None, f"Fehler beim Lesen der GTFS-Datei: {e}"
        cached = _gtfs_cache["data"]

    tokens_both = [t for t in f"{q_stadt} {q_name}".split() if t]
    tokens_name = [t for t in q_name.split() if t]

    cand_both = []
    cand_name = []
    for item in cached:
        comb = item["combined"]
        if tokens_both and all(t in comb for t in tokens_both):
            cand_both.append(item)
        elif tokens_name and all(t in comb for t in tokens_name):
            cand_name.append(item)

    chosen = cand_both if cand_both else cand_name
    if q_stadtteil:
        chosen.sort(key=lambda c: 0 if q_stadtteil in c["combined"] else 1)

    results = []
    seen = set()
    for item in chosen:
        key = (item["name"], round(item["lat"], 5), round(item["lon"], 5))
        if key in seen:
            continue
        seen.add(key)
        results.append({"name": item["name"], "lat": item["lat"], "lon": item["lon"]})
        if len(results) >= 100:
            break
    return results, None
