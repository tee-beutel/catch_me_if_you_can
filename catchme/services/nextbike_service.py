"""Nextbike API service: 12h cities cache + 35s live stations/bikes cache + metrics."""
from __future__ import annotations

import threading
import time
import requests

from catchme.db.repositories import settings_repo
from catchme.services import diagnostics_service, stops_service
from catchme.services.geo_service import haversine_m

CITIES_TTL_SEC = 12 * 3600.0
LIVE_TTL_SEC = 35.0

_cache_lock = threading.Lock()
_cities_cache = {
    "fetched_at": 0.0,
    "cities": [],
    "last_error": None,
    "latency_ms": None,
}
_live_cache: dict[str, dict] = {}


def fetch_cities(force: bool = False) -> list[dict]:
    now = time.time()
    with _cache_lock:
        if not force and _cities_cache["cities"] and (now - _cities_cache["fetched_at"]) < CITIES_TTL_SEC:
            return _cities_cache["cities"]

    t0 = time.time()
    try:
        resp = requests.get("https://api.nextbike.net/maps/nextbike-official.json?list_cities=1", timeout=12)
        resp.raise_for_status()
        data = resp.json()
        latency = round((time.time() - t0) * 1000, 1)
        cities = []
        seen = set()
        for country in data.get("countries", []):
            country_name = country.get("name") or country.get("country_name") or ""
            for city in country.get("cities", []):
                uid = str(city.get("uid") or "")
                if not uid or uid in seen:
                    continue
                seen.add(uid)
                lat = float(city.get("lat") or 0.0)
                lon = float(city.get("lng") or city.get("lon") or 0.0)
                cities.append(
                    {
                        "uid": uid,
                        "name": city.get("name") or f"City {uid}",
                        "country": country_name,
                        "lat": lat,
                        "lon": lon,
                        "num_places": int(city.get("num_places") or 0),
                    }
                )
        with _cache_lock:
            _cities_cache["fetched_at"] = time.time()
            _cities_cache["cities"] = cities
            _cities_cache["last_error"] = None
            _cities_cache["latency_ms"] = latency
        diagnostics_service.log_event("nextbike_api", f"Städteliste geladen ({len(cities)} Städte, {latency} ms)")
        return cities
    except Exception as exc:
        with _cache_lock:
            _cities_cache["last_error"] = {"ts": time.time(), "message": str(exc)}
        diagnostics_service.log_event("nextbike_api", f"Fehler beim Laden der Nextbike-Städte: {exc}", level="ERROR")
        return _cities_cache["cities"]


def search_cities_sorted(query: str = "", limit: int = 30) -> dict:
    cities = fetch_cities()
    centroid = stops_service.get_dataset_centroid()
    q = (query or "").strip().lower()
    enriched = []
    for c in cities:
        if q and q not in c["name"].lower() and q not in c["country"].lower():
            continue
        item = dict(c)
        if centroid and (c["lat"] != 0.0 or c["lon"] != 0.0):
            dist_km = round(haversine_m(centroid[0], centroid[1], c["lat"], c["lon"]) / 1000.0, 1)
            item["distance_km"] = dist_km
            item["distance_warning"] = dist_km > 250.0
        else:
            item["distance_km"] = None
            item["distance_warning"] = False
        enriched.append(item)
    if centroid:
        enriched.sort(key=lambda x: x["distance_km"] if x["distance_km"] is not None else 1e9)
    else:
        enriched.sort(key=lambda x: x["name"].lower())
    return {"centroid": centroid, "cities": enriched[:limit]}


def get_configured_cities(conn=None) -> list[dict]:
    notif = settings_repo.get_setting("notification_config", conn=conn)
    raw = notif.get("nextbike_cities") or []
    out = []
    for item in raw:
        if isinstance(item, dict) and item.get("uid"):
            out.append({"uid": str(item["uid"]), "name": str(item.get("name") or item["uid"])})
        elif item:
            out.append({"uid": str(item), "name": str(item)})
    return out


def fetch_live_for_city(city_uid: str, force: bool = False) -> dict:
    now = time.time()
    with _cache_lock:
        cached = _live_cache.get(city_uid)
        if not force and cached and (now - cached["fetched_at"]) < LIVE_TTL_SEC:
            return cached

    t0 = time.time()
    try:
        resp = requests.get(
            f"https://api.nextbike.net/maps/nextbike-live.json?city={city_uid}",
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        latency = round((time.time() - t0) * 1000, 1)

        stations = []
        free_bikes = []
        seen_places = set()
        for country in data.get("countries", []):
            for city in country.get("cities", []):
                for place in city.get("places", []):
                    pid = str(place.get("uid") or place.get("number") or "")
                    if not pid or pid in seen_places:
                        continue
                    seen_places.add(pid)
                    lat = float(place.get("lat") or 0.0)
                    lon = float(place.get("lng") or place.get("lon") or 0.0)
                    bikes = int(place.get("bikes") or 0)
                    is_spot = bool(place.get("spot", True)) and not bool(place.get("bike", False))
                    entry = {
                        "uid": pid,
                        "name": place.get("name") or f"Station {pid}",
                        "lat": lat,
                        "lon": lon,
                        "bikes": bikes,
                        "bike_racks": int(place.get("bike_racks") or 0),
                        "free_racks": int(place.get("free_racks") or 0),
                        "is_station": is_spot,
                    }
                    if is_spot:
                        stations.append(entry)
                    else:
                        free_bikes.append(entry)

        entry_cache = {
            "city_uid": city_uid,
            "fetched_at": time.time(),
            "latency_ms": latency,
            "stations": stations,
            "free_bikes": free_bikes,
            "last_error": None,
        }
        with _cache_lock:
            _live_cache[city_uid] = entry_cache
        diagnostics_service.log_event(
            "nextbike_api",
            f"Live-Daten City {city_uid}: {len(stations)} Stationen, {len(free_bikes)} Free-Bikes ({latency} ms)",
        )
        return entry_cache
    except Exception as exc:
        with _cache_lock:
            prev = _live_cache.get(city_uid) or {
                "city_uid": city_uid,
                "fetched_at": 0.0,
                "latency_ms": None,
                "stations": [],
                "free_bikes": [],
            }
            prev = dict(prev)
            prev["last_error"] = {"ts": time.time(), "message": str(exc)}
            _live_cache[city_uid] = prev
        diagnostics_service.log_event("nextbike_api", f"Fehler Live-Abruf City {city_uid}: {exc}", level="ERROR")
        return prev


def get_all_live_data(force: bool = False) -> dict:
    cities = get_configured_cities()
    stations = []
    free_bikes = []
    seen_uids = set()
    for c in cities:
        data = fetch_live_for_city(c["uid"], force=force)
        for st in data.get("stations", []):
            if st["uid"] not in seen_uids:
                seen_uids.add(st["uid"])
                stations.append(st)
        for fb in data.get("free_bikes", []):
            if fb["uid"] not in seen_uids:
                seen_uids.add(fb["uid"])
                free_bikes.append(fb)
    return {"cities": cities, "stations": stations, "free_bikes": free_bikes}


def get_monitor_status(force_refresh: bool = False) -> dict:
    if force_refresh:
        fetch_cities(force=True)
    cities = get_configured_cities()
    city_details = []
    for c in cities:
        data = fetch_live_for_city(c["uid"], force=force_refresh)
        age = round(time.time() - data["fetched_at"], 1) if data.get("fetched_at") else None
        city_details.append(
            {
                "uid": c["uid"],
                "name": c["name"],
                "age_sec": age,
                "ttl_sec": LIVE_TTL_SEC,
                "stations_count": len(data.get("stations", [])),
                "free_bikes_count": len(data.get("free_bikes", [])),
                "latency_ms": data.get("latency_ms"),
                "last_error": data.get("last_error"),
            }
        )
    with _cache_lock:
        c_age = round(time.time() - _cities_cache["fetched_at"], 1) if _cities_cache["fetched_at"] else None
        c_status = {
            "count": len(_cities_cache["cities"]),
            "age_sec": c_age,
            "ttl_sec": CITIES_TTL_SEC,
            "latency_ms": _cities_cache["latency_ms"],
            "last_error": _cities_cache["last_error"],
        }
    return {"configured_cities": city_details, "cities_cache": c_status}
