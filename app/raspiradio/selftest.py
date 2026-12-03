"""python -m raspiradio.selftest"""
from .geo import bearing_deg, distance_km
from datetime import datetime, timedelta, timezone

from . import lookup
from .lookup import _fresh, pick_airborne
from .tui import details_text, render_radar, route_str, type_str

assert abs(distance_km(51.5074, -0.1278, 48.8566, 2.3522) - 343.5) < 1  # London-Paris
assert abs(bearing_deg(0, 0, 1, 0)) < 0.01 and abs(bearing_deg(0, 0, 0, 1) - 90) < 0.01

# 41x21 radar, r=20: a plane 50 km north at 100 km range sits 5 rows above center, heading east
plane = {"hex": "abc123", "flight": "TEST1", "dist_km": 50, "bearing": 0, "track": 90, "alt_ft": 30000}
rows = render_radar([plane], 100, 41, 21).plain.split("\n")
assert rows[5][20] == "→" and "TEST1" in rows[5], rows
assert rows[10][20] == "◉"

# airport 50 km south: 5 rows below center, labelled; airports beyond range are not drawn
apts = [{"ident": "KSAT", "dist_km": 50, "bearing": 180}, {"ident": "KAUS", "dist_km": 150, "bearing": 45}]
rows = render_radar([], 100, 41, 21, airports=apts).plain.split("\n")
assert rows[15][20] == "▲" and "KSAT" in rows[15] and "KAUS" not in "".join(rows), rows

route = {"airline": None, "origin": {"iata_code": "IND", "municipality": "Indianapolis"},
         "destination": {"iata_code": None, "icao_code": "KMCO", "municipality": "Orlando"}}
p = {**plane, "squawk": None, "route": route, "aircraft_info": None}
assert route_str(p) == "IND→KMCO" and route_str({**p, "route": None}) == ""
assert "Indianapolis (IND) → Orlando (KMCO)" in details_text(p).plain

# type column is truncated; FlightAware route wins over adsbdb's scheduled one
assert type_str({"aircraft_info": {"type": "T-6A Texan II"}}) == "T-6A Texan …"
assert type_str({"aircraft_info": None}, {"aircraft_type": "B738"}) == "B738"
fa = {"origin": {"code_iata": "SAT", "city": "San Antonio"}, "destination": None, "status": "En Route",
      "actual_off": "2026-12-01T17:00:00Z", "estimated_on": "2026-12-01T19:00:00Z", "progress_percent": 40, "arrival_delay": 720}
assert route_str(p, fa) == "SAT→?"
text = details_text(p, fa).plain
assert "✓ FlightAware" in text and "San Antonio (SAT)" in text and "delay +12m" in text, text
assert "no airborne flight" in details_text(p, False).plain

# AeroAPI: pick the leg in the air; cache expires after 12 h for "none", or 30 min after the leg's ETA
legs = [{"actual_off": None}, {"actual_off": "x", "actual_on": "y"}, {"actual_off": "x", "actual_on": None, "ident": "me"}]
assert pick_airborne(legs)["ident"] == "me" and pick_airborne(legs[:2]) is None
now = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
assert _fresh(None, now - timedelta(hours=11), now) and not _fresh(None, now - timedelta(hours=13), now)
assert _fresh(fa, now - timedelta(hours=1), now)
assert not _fresh({**fa, "estimated_on": "2026-12-01T17:00:00Z"}, now - timedelta(hours=1), now)

# a FlightAware answer paid for by one client is shared with all, without a new call
lookup.info.clear()
assert lookup.cached_flightaware("SWA1") is None
lookup.info["aeroapi/SWA1"] = (None, datetime.now(timezone.utc))
assert lookup.cached_flightaware("SWA1") is False
lookup.info["aeroapi/SWA1"] = ({"estimated_on": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}, datetime.now(timezone.utc))
assert lookup.cached_flightaware("SWA1")["estimated_on"]
lookup.info["aeroapi/SWA1"] = ({"estimated_on": "2020-01-01T00:00:00+00:00"}, datetime.now(timezone.utc))
assert lookup.cached_flightaware("SWA1") is None  # landed leg: stale
print("selftest ok")
