"""HTTP API (OpenAPI docs at /docs), bearer-token protected. Also starts the collector thread."""
import csv
import os
import pathlib
import secrets
import threading
from contextlib import asynccontextmanager

import httpx
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row

from . import collector, lookup
from .geo import bearing_deg, distance_km

# OurAirports (public domain), large + medium airports only
with open(pathlib.Path(__file__).parent / "airports.csv", newline="", encoding="utf-8") as f:
    AIRPORTS = [{**r, "lat": float(r["lat"]), "lon": float(r["lon"])} for r in csv.DictReader(f)]

# web radar basemap; behind the token because it may carry a CARTO key
MAP_STYLE_URL = os.environ.get("MAP_STYLE_URL") or "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json"
API_TOKEN = os.environ.get("API_TOKEN", "")
if len(API_TOKEN) < 16:
    raise RuntimeError("API_TOKEN must be set (16+ chars); refusing to serve an open API")


def require_token(creds: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))):
    if creds is None or not secrets.compare_digest(creds.credentials.encode(), API_TOKEN.encode()):
        raise HTTPException(401, "invalid or missing token", headers={"WWW-Authenticate": "Bearer"})


@asynccontextmanager
async def lifespan(app):
    threading.Thread(target=collector.run, daemon=True, name="collector").start()
    threading.Thread(target=lookup.run, daemon=True, name="lookup").start()
    yield


app = FastAPI(
    title="raspiradio", description="Live ADS-B aircraft and history from the Pi.",
    lifespan=lifespan, dependencies=[Depends(require_token)],
)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["Authorization"])


@app.exception_handler(psycopg.OperationalError)
async def db_down(request, exc):
    return JSONResponse({"detail": "database unavailable"}, status_code=503)


def query(sql, *params):
    with psycopg.connect(collector.DSN, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


@app.get("/api/receiver")
def receiver():
    return {"lat": collector.LAT, "lon": collector.LON, "map_style": MAP_STYLE_URL}


@app.get("/api/aircraft")
def aircraft():
    """Aircraft heard in the last 60 s, nearest first. Updated every second.

    `route` / `aircraft_info` come from adsbdb.com (null until looked up or if unknown).
    `flightaware` is a FlightAware answer some client already requested (never triggers a call):
    object, false = nothing airborne, null = not looked up.
    """
    planes = [
        {**p, "route": lookup.info.get(f"callsign/{p['flight']}"), "aircraft_info": lookup.info.get(f"aircraft/{p['hex']}"),
         "flightaware": lookup.cached_flightaware(p["flight"]) if p["flight"] else None}
        for p in collector.live["aircraft"]
    ]
    return {"now": collector.live["now"], "receiver": receiver(), "aircraft": planes}


@app.get("/api/aircraft/{hex}/flightaware")
def flightaware(hex: str):
    """FlightAware data for this aircraft's current flight (null if none airborne). Billable: cached per leg, daily-capped."""
    if not lookup.AEROAPI_KEY:
        raise HTTPException(503, "AEROAPI_KEY not set in .env")
    p = next((p for p in collector.live["aircraft"] if p["hex"] == hex.lower()), None)
    if not p or not p["flight"]:
        raise HTTPException(404, "aircraft not currently heard or has no callsign")
    try:
        return lookup.flightaware(p["flight"])
    except lookup.BudgetExceeded as e:
        raise HTTPException(429, str(e))
    except httpx.HTTPStatusError as e:
        raise HTTPException(502, f"FlightAware returned {e.response.status_code}")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"FlightAware unreachable: {e}")


@app.get("/api/airports")
def airports(radius_km: float = Query(200, gt=0, le=2000)):
    """Large and medium airports within `radius_km` of the receiver, nearest first."""
    near = []
    for a in AIRPORTS:
        d = distance_km(collector.LAT, collector.LON, a["lat"], a["lon"])
        if d <= radius_km:
            near.append({**a, "dist_km": round(d, 1), "bearing": round(bearing_deg(collector.LAT, collector.LON, a["lat"], a["lon"]))})
    return sorted(near, key=lambda a: a["dist_km"])


@app.get("/api/aircraft/{hex}/track")
def track(hex: str, minutes: int = Query(60, ge=1, le=10080)):
    return query(
        "SELECT ts, lat, lon, alt_ft, gs, track FROM positions"
        " WHERE hex = %s AND ts > now() - make_interval(mins => %s) ORDER BY ts",
        hex.lower(), minutes,
    )


@app.get("/api/tracks")
def tracks(minutes: int = Query(30, ge=1, le=240)):
    """Recent stored positions of every aircraft heard now: {hex: [[lat, lon, alt_ft], ...]}, oldest first."""
    out = {p["hex"]: [] for p in collector.live["aircraft"]}
    for r in query(
        "SELECT hex, lat, lon, alt_ft FROM positions"
        " WHERE hex = ANY(%s) AND ts > now() - make_interval(mins => %s) ORDER BY ts",
        list(out), minutes,
    ):
        out[r["hex"]].append([r["lat"], r["lon"], r["alt_ft"]])
    return out


@app.get("/api/history")
def history(hours: int = Query(24, ge=1, le=8760)):
    """One row per aircraft with a position in the last `hours`."""
    return query(
        "SELECT p.hex, max(p.flight) AS flight, l.data->>'icao_type' AS icao_type, l.data->>'type' AS type,"
        " l.data->>'registration' AS registration, min(p.ts) AS first_seen, max(p.ts) AS last_seen,"
        " min(p.dist_km) AS closest_km, max(p.alt_ft) AS max_alt_ft, count(*) AS positions"
        " FROM positions p LEFT JOIN lookups l ON l.key = 'aircraft/' || p.hex"
        " WHERE p.ts > now() - make_interval(hours => %s)"
        " GROUP BY p.hex, l.data ORDER BY last_seen DESC",
        hours,
    )


@app.get("/api/stats")
def stats():
    # shortcut: all-time max range is a full scan; fine for months of data, add a summary table if it gets slow
    row = query(
        "SELECT"
        " (SELECT count(*) FROM aircraft) AS total_aircraft,"
        " (SELECT count(*) FROM aircraft WHERE last_seen > now() - interval '24 hours') AS aircraft_24h,"
        " (SELECT max(dist_km) FROM positions WHERE ts > now() - interval '24 hours') AS max_range_km_24h,"
        " (SELECT max(dist_km) FROM positions) AS max_range_km,"
        " (SELECT max(alt_ft) FROM positions WHERE ts > now() - interval '24 hours') AS max_alt_ft_24h"
    )[0]
    row["busiest_hours_7d"] = query(
        "SELECT extract(hour FROM ts)::int AS hour, count(DISTINCT hex) AS aircraft FROM positions"
        " WHERE ts > now() - interval '7 days' GROUP BY 1 ORDER BY 1"
    )
    return row


# Web radar at /. A mount gets no app dependencies, so the page itself is public; it holds no data and asks for the token.
app.mount("/", StaticFiles(directory=pathlib.Path(__file__).parent / "web", html=True), name="web")
