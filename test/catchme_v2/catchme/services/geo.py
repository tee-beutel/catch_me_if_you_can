"""Geodätische Berechnungen, Geofencing (Ray-Casting) und GPS-Annäherungs-Analysen."""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone


def parse_iso_utc(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def point_in_polygon(lat: float, lon: float, polygon: list) -> bool:
    """Ray-Casting-Algorithmus zur Prüfung, ob (lat, lon) innerhalb eines Polygons liegt."""
    if not polygon or not isinstance(polygon, (list, tuple)):
        return False

    pts: list[tuple[float, float]] = []
    for pt in polygon:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            try:
                pts.append((float(pt[0]), float(pt[1])))
            except (ValueError, TypeError):
                continue
        elif isinstance(pt, dict):
            try:
                p_lat = float(pt.get("lat"))
                p_lon = float(pt.get("lon") if pt.get("lon") is not None else pt.get("lng"))
                pts.append((p_lat, p_lon))
            except (ValueError, TypeError):
                continue

    if len(pts) < 3:
        return False
    if pts[0] == pts[-1] and len(pts) > 3:
        pts = pts[:-1]

    n = len(pts)
    inside = False
    p1_lat, p1_lon = pts[0]
    for i in range(1, n + 1):
        p2_lat, p2_lon = pts[i % n]
        if min(p1_lat, p2_lat) < lat <= max(p1_lat, p2_lat):
            if p1_lat != p2_lat:
                x_inters = (lat - p1_lat) * (p2_lon - p1_lon) / (p2_lat - p1_lat) + p1_lon
                if lon <= x_inters:
                    inside = not inside
        p1_lat, p1_lon = p2_lat, p2_lon
    return inside


def find_closest_stop_approach(
    conn: sqlite3.Connection,
    stops_map: dict,
    team_id: str,
    stop_name: str,
    start_dt: datetime,
    end_dt: datetime,
) -> tuple[float | None, str | None]:
    if stop_name not in stops_map:
        return None, None
    stop_lat = float(stops_map[stop_name]["lat"])
    stop_lon = float(stops_map[stop_name]["lon"])

    rows = list(
        conn.execute(
            """
            SELECT lat, lon, timestamp
            FROM location_history
            WHERE team_id = ? AND timestamp >= ? AND timestamp <= ?
            ORDER BY timestamp ASC
            """,
            (team_id, start_dt.isoformat(), end_dt.isoformat()),
        ).fetchall()
    )
    live = conn.execute(
        """
        SELECT lat, lon, updated_at AS timestamp
        FROM team_locations
        WHERE team_id = ? AND updated_at >= ? AND updated_at <= ?
        """,
        (team_id, start_dt.isoformat(), end_dt.isoformat()),
    ).fetchone()
    if live:
        rows.append(live)

    if not rows:
        return None, None

    min_dist = None
    best_ts = None
    for r in rows:
        d = haversine_meters(float(r["lat"]), float(r["lon"]), stop_lat, stop_lon)
        if min_dist is None or d < min_dist:
            min_dist = d
            best_ts = r["timestamp"]
    return min_dist, best_ts


def get_stop_active_since(conn: sqlite3.Connection, stop_name: str, team_id: str | None = None) -> datetime | None:
    row = conn.execute(
        """
        SELECT active_from FROM replay_stop_lifecycle
        WHERE stop_name = ? AND active_until IS NULL
        ORDER BY id DESC LIMIT 1
        """,
        (stop_name,),
    ).fetchone()
    stop_active_from = parse_iso_utc(row["active_from"]) if row else None

    role_active_from = None
    if team_id:
        r_row = conn.execute(
            """
            SELECT active_from FROM replay_role_lifecycle
            WHERE team_id = ? AND role = 'läufer' AND active_until IS NULL
            ORDER BY id DESC LIMIT 1
            """,
            (team_id,),
        ).fetchone()
        if r_row:
            role_active_from = parse_iso_utc(r_row["active_from"])

    if stop_active_from and role_active_from:
        return max(stop_active_from, role_active_from)
    return stop_active_from or role_active_from


def find_last_historical_visit(
    conn: sqlite3.Connection,
    stops_map: dict,
    team_id: str,
    stop_name: str,
    start_dt: datetime,
    end_dt: datetime,
    radius_m: float,
) -> tuple[float | None, str | None]:
    if stop_name not in stops_map:
        return None, None
    stop_lat = float(stops_map[stop_name]["lat"])
    stop_lon = float(stops_map[stop_name]["lon"])

    rows = conn.execute(
        """
        SELECT lat, lon, timestamp
        FROM location_history
        WHERE team_id = ? AND timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp ASC
        """,
        (team_id, start_dt.isoformat(), end_dt.isoformat()),
    ).fetchall()
    if not rows:
        return None, None

    inside_points = []
    for r in rows:
        d = haversine_meters(float(r["lat"]), float(r["lon"]), stop_lat, stop_lon)
        if d <= radius_m:
            dt = parse_iso_utc(r["timestamp"])
            if dt:
                inside_points.append((d, r["timestamp"], dt))

    if not inside_points:
        return None, None

    last_cluster = [inside_points[-1]]
    for pt in reversed(inside_points[:-1]):
        if (last_cluster[-1][2] - pt[2]).total_seconds() <= 180:
            last_cluster.append(pt)
        else:
            break

    best_point = min(last_cluster, key=lambda x: x[0])
    return best_point[0], best_point[1]


def find_closest_teams_approach(
    conn: sqlite3.Connection,
    hunter_id: str,
    prey_id: str,
    ref_dt: datetime | None = None,
    window_minutes: int = 15,
    max_distance_meters: float = 250.0,
) -> str | None:
    if ref_dt is None:
        ref_dt = datetime.now(timezone.utc)
    start_dt = ref_dt - timedelta(minutes=window_minutes)
    end_dt = ref_dt + timedelta(minutes=2)

    def _fetch_pts(tid: str):
        rows = list(
            conn.execute(
                """
                SELECT lat, lon, timestamp FROM location_history
                WHERE team_id = ? AND timestamp >= ? AND timestamp <= ?
                ORDER BY timestamp ASC
                """,
                (tid, start_dt.isoformat(), end_dt.isoformat()),
            ).fetchall()
        )
        live = conn.execute(
            """
            SELECT lat, lon, updated_at AS timestamp FROM team_locations
            WHERE team_id = ? AND updated_at >= ? AND updated_at <= ?
            """,
            (tid, start_dt.isoformat(), end_dt.isoformat()),
        ).fetchone()
        if live:
            rows.append(live)
        pts = []
        for r in rows:
            dt = parse_iso_utc(r["timestamp"])
            if dt:
                pts.append((float(r["lat"]), float(r["lon"]), dt))
        return pts

    hunter_pts = _fetch_pts(hunter_id)
    prey_pts = _fetch_pts(prey_id)
    if not hunter_pts or not prey_pts:
        return None

    min_dist = None
    best_iso = None
    for h_lat, h_lon, h_dt in hunter_pts:
        closest_p = min(prey_pts, key=lambda p: abs((p[2] - h_dt).total_seconds()))
        p_lat, p_lon, p_dt = closest_p
        if abs((p_dt - h_dt).total_seconds()) <= 120:
            dist = haversine_meters(h_lat, h_lon, p_lat, p_lon)
            if dist < max_distance_meters and (min_dist is None or dist < min_dist):
                min_dist = dist
                mid_ts = (h_dt.timestamp() + p_dt.timestamp()) / 2.0
                best_iso = datetime.fromtimestamp(mid_ts, tz=timezone.utc).isoformat()
    return best_iso
