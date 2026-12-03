"""Route (by callsign) and aircraft (by hex) info from api.adsbdb.com, cached in Postgres.

ADS-B carries no origin/destination: routes are adsbdb's scheduled route for the callsign and can be wrong.
"""
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
from psycopg.types.json import Jsonb

from . import collector

log = logging.getLogger("uvicorn.error")
URL = "https://api.adsbdb.com/v0"
TTL = {"callsign": 7 * 86400, "aircraft": 30 * 86400}  # seconds before a DB-cached answer is refetched
# shortcut: in-memory answers never expire until restart; fine for a process that restarts with the Pi
info = {}  # "callsign/SWA174" -> flightroute dict, "aircraft/a0a7e2" -> aircraft dict, None = unknown,
          # "aeroapi/SWA174" -> (flight dict or None, fetched_at) or None if never looked up


AEROAPI_URL = "https://aeroapi.flightaware.com/aeroapi"
AEROAPI_KEY = os.environ.get("AEROAPI_KEY", "")
# $0.005 per call (one result set, max_pages=1). FlightAware has no spending cap, so these are the only guard:
# 900/month = $4.50, under the Personal tier's $5 free credit; the daily cap spreads it over the month.
AEROAPI_DAILY_LIMIT = int(os.environ.get("AEROAPI_DAILY_LIMIT", "30"))
AEROAPI_MONTHLY_LIMIT = int(os.environ.get("AEROAPI_MONTHLY_LIMIT", "900"))


class BudgetExceeded(Exception):
    pass


def pick_airborne(flights):
    """AeroAPI returns recent and scheduled legs for a callsign; the one in the air is ours."""
    return next((f for f in flights if f.get("actual_off") and not f.get("actual_on")), None)


def _fresh(data, fetched_at, now):
    if data is None:  # nothing airborne for this callsign: don't pay to ask again today
        return now - fetched_at < timedelta(hours=12)
    eta = data.get("estimated_on") or data.get("scheduled_on")
    # once the cached leg has landed, the same callsign may be flying its next leg
    return now - fetched_at < timedelta(hours=12) and (eta is None or datetime.fromisoformat(eta) > now - timedelta(minutes=30))


def flightaware(callsign):
    """Current airborne flight for `callsign` from FlightAware AeroAPI, cached per leg and daily-capped."""
    key = f"aeroapi/{callsign}"
    with psycopg.connect(collector.DSN, autocommit=True) as conn:
        # one lookup at a time (released when the connection closes): two clients pressing "f"
        # for the same flight can't both pay, and the budget check can't race
        conn.execute("SELECT pg_advisory_lock(1090)")
        row = conn.execute("SELECT data, fetched_at, now() FROM lookups WHERE key = %s", (key,)).fetchone()
        if row and _fresh(*row):
            info[key] = row[:2]
            return row[0]
        day, month = conn.execute(
            "SELECT count(*) FILTER (WHERE ts > date_trunc('day', now())),"
            " count(*) FILTER (WHERE ts >= date_trunc('month', now(), 'UTC'))"
            " FROM api_calls WHERE service = 'aeroapi'"
        ).fetchone()
        if month >= AEROAPI_MONTHLY_LIMIT:
            raise BudgetExceeded(f"monthly FlightAware limit of {AEROAPI_MONTHLY_LIMIT} lookups used")
        if day >= AEROAPI_DAILY_LIMIT:
            raise BudgetExceeded(f"daily FlightAware limit of {AEROAPI_DAILY_LIMIT} lookups used")
        # count the call before making it: failed calls may still be billed
        conn.execute("INSERT INTO api_calls (service, key) VALUES ('aeroapi', %s)", (key,))
        r = httpx.get(f"{AEROAPI_URL}/flights/{callsign}", params={"max_pages": 1},
                      headers={"x-apikey": AEROAPI_KEY}, timeout=15)
        r.raise_for_status()
        data = pick_airborne(r.json().get("flights", []))
        conn.execute(
            "INSERT INTO lookups (key, data, fetched_at) VALUES (%s, %s, now())"
            " ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data, fetched_at = now()",
            (key, Jsonb(data)),
        )
        info[key] = (data, datetime.now(timezone.utc))
        return data


def cached_flightaware(callsign):
    """FlightAware answer already paid for (by any client): dict, False = nothing airborne, None = not looked up or stale."""
    hit = info.get(f"aeroapi/{callsign}")
    if not hit or not _fresh(*hit, datetime.now(timezone.utc)):
        return None
    return hit[0] or False


def fetch(kind, key):
    r = httpx.get(f"{URL}/{kind}/{key}", timeout=10, headers={"User-Agent": "raspiradio"})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    resp = r.json()["response"]
    return resp.get("flightroute" if kind == "callsign" else "aircraft") if isinstance(resp, dict) else None


def wanted():
    for p in collector.live["aircraft"]:
        if p["flight"]:
            yield f"callsign/{p['flight']}"
            yield f"aeroapi/{p['flight']}"
        if not p["hex"].startswith("~"):  # "~" = non-ICAO address, nothing to look up
            yield f"aircraft/{p['hex']}"


def run():
    conn = None
    while True:
        key = next((k for k in wanted() if k not in info), None)
        if key is None:
            time.sleep(1)
            continue
        kind, ident = key.split("/", 1)
        try:
            conn = conn or psycopg.connect(collector.DSN, autocommit=True)
            if kind == "aeroapi":  # cache read only (e.g. after a restart); FlightAware is called only on request
                info[key] = conn.execute("SELECT data, fetched_at FROM lookups WHERE key = %s", (key,)).fetchone()
                continue
            row = conn.execute(
                "SELECT data FROM lookups WHERE key = %s AND fetched_at > now() - make_interval(secs => %s)",
                (key, TTL[kind]),
            ).fetchone()
            if row:
                info[key] = row[0]
                continue
            data = fetch(kind, ident)
            conn.execute(
                "INSERT INTO lookups (key, data, fetched_at) VALUES (%s, %s, now())"
                " ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data, fetched_at = now()",
                (key, Jsonb(data)),
            )
            info[key] = data
            time.sleep(1)  # be polite to the free API
        except psycopg.Error as e:
            log.warning("lookup cache unavailable: %s", e)
            if conn:
                conn.close()
            conn = None
            time.sleep(5)
        except (httpx.HTTPError, ValueError, KeyError) as e:
            log.warning("adsbdb lookup %s failed: %s", key, e)
            time.sleep(30)
