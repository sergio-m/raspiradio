"""Reads readsb's aircraft.json every second, keeps a live snapshot, stores history in Postgres."""
import json
import logging
import os
import pathlib
import time
from datetime import datetime, timezone

import psycopg

from .geo import bearing_deg, distance_km

log = logging.getLogger("uvicorn.error")

JSON_PATH = os.environ.get("READSB_JSON", "/run/readsb/aircraft.json")
DSN = os.environ.get("DATABASE_URL", "")
LAT = float(os.environ.get("LAT", "0"))
LON = float(os.environ.get("LON", "0"))
WRITE_EVERY = 10  # seconds per aircraft; 1 Hz raw would be ~10x more rows for little extra detail
SCHEMA = (pathlib.Path(__file__).parent / "schema.sql").read_text()

UPSERT_AIRCRAFT = """
INSERT INTO aircraft (hex, flight, category, first_seen, last_seen) VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (hex) DO UPDATE SET
    flight = COALESCE(EXCLUDED.flight, aircraft.flight),
    category = COALESCE(EXCLUDED.category, aircraft.category),
    last_seen = EXCLUDED.last_seen
"""
INSERT_POSITION = """
INSERT INTO positions (ts, hex, flight, lat, lon, alt_ft, gs, track, dist_km, rssi)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

live = {"now": 0.0, "aircraft": []}


def parse(raw):
    planes = []
    for a in raw.get("aircraft", []):
        if a.get("seen", 999) > 60:
            continue
        alt = a.get("alt_baro")
        p = {
            "hex": a["hex"],
            "flight": (a.get("flight") or "").strip() or None,
            "alt_ft": 0 if alt == "ground" else alt,
            "gs": a.get("gs"),
            "track": a.get("track"),
            "lat": a.get("lat"),
            "lon": a.get("lon"),
            "squawk": a.get("squawk"),
            "category": a.get("category"),
            "rssi": a.get("rssi"),
            "seen": a.get("seen"),
            "seen_pos": a.get("seen_pos"),
            "dist_km": None,
            "bearing": None,
        }
        if p["lat"] is not None and p["lon"] is not None:
            p["dist_km"] = round(distance_km(LAT, LON, p["lat"], p["lon"]), 1)
            p["bearing"] = round(bearing_deg(LAT, LON, p["lat"], p["lon"]))
        planes.append(p)
    planes.sort(key=lambda p: (p["dist_km"] is None, p["dist_km"] or 0))
    return planes


def store(conn, planes, last_write):
    now = time.time()
    due = [p for p in planes if now - last_write.get(p["hex"], 0) >= WRITE_EVERY]
    if not due:
        return
    ts = datetime.now(timezone.utc)
    fresh = [p for p in due if p["lat"] is not None and p["seen_pos"] is not None and p["seen_pos"] < 5]
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(UPSERT_AIRCRAFT, [(p["hex"], p["flight"], p["category"], ts, ts) for p in due])
        if fresh:
            cur.executemany(INSERT_POSITION, [
                (ts, p["hex"], p["flight"], p["lat"], p["lon"], p["alt_ft"], p["gs"], p["track"], p["dist_km"], p["rssi"])
                for p in fresh
            ])
    for p in due:
        last_write[p["hex"]] = now
    if len(last_write) > 5000:
        for h in [h for h, t in last_write.items() if now - t > 3600]:
            del last_write[h]


def run():
    conn, last_write, next_connect = None, {}, 0.0
    while True:
        started = time.monotonic()
        try:
            raw = json.loads(pathlib.Path(JSON_PATH).read_text())
            live["aircraft"] = parse(raw)
            live["now"] = raw.get("now", time.time())
        except (OSError, ValueError) as e:
            log.warning("cannot read %s: %s", JSON_PATH, e)
            live["aircraft"] = []

        if conn is None and started >= next_connect:
            try:
                conn = psycopg.connect(DSN, autocommit=True)
                conn.execute(SCHEMA)
                log.info("connected to postgres")
            except psycopg.Error as e:
                log.warning("postgres unavailable, retrying in 5s: %s", e)
                conn, next_connect = None, started + 5

        if conn is not None and live["aircraft"]:
            try:
                store(conn, live["aircraft"], last_write)
            except psycopg.Error as e:
                log.warning("postgres write failed, reconnecting: %s", e)
                conn.close()
                conn = None

        time.sleep(max(0.0, 1 - (time.monotonic() - started)))
