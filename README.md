# raspiradio

ADS-B plane tracker for a Raspberry Pi 5 + RTL-SDR (NESDR Mini R820T), run with rootless podman-compose.

```
decoder (readsb, built with RTL-SDR) --aircraft.json--> api (collector + FastAPI) --> Postgres
   |  ^ Beast 30005 out / 30104 MLAT in                   ^
   v  |                                    web radar / TUI radar / Mac apps (bearer token)
piaware (feeds FlightAware, returns MLAT positions)
```

## Use

### Web radar (any browser)

Open **http://raspberrypi.local:8080** and paste the API token when asked. It is saved in that browser's localStorage.

```sh
ssh pi@raspberrypi.local "grep ^API_TOKEN= ~/raspiradio/.env | cut -d= -f2"   # print the token
```

- Vector map (CARTO Dark Matter via MapLibre GL) centred on the antenna, with range rings at 25/50/100/200 km and airports within 300 km.
- Planes are arrows rotated to their heading, coloured by altitude (yellow < 5,000 ft, green < 20,000 ft, cyan above), labelled with callsign and altitude in hundreds of feet.
- Every plane leaves a faint trail of its last 30 min (`TRAIL_MINUTES` in the page), coloured by its current altitude.
- Click a plane (map or table), or use ↑/↓: its last 2 h of stored positions are drawn as a bold path coloured by altitude. Esc clears.
- Details box: hex, squawk, type, registration, scheduled route (adsbdb), and a **Confirm with FlightAware** button (one billable lookup, once per flight per page load).

The page is one file, `app/raspiradio/web/index.html`, served at `/` without a token. It holds no data; every `/api/*` call needs the token.
Basemap: set `MAP_STYLE_URL` in `~/raspiradio/.env` to any MapLibre style URL, then `systemctl --user restart raspiradio`.
CARTO styles: `dark-matter-gl-style` (default), `positron-gl-style` (light), `voyager-gl-style` (colour), e.g.
`https://basemaps.cartocdn.com/gl/voyager-gl-style/style.json?key=YOUR_CARTO_KEY`. The key is optional; CARTO passes it on to the tile,
font and sprite URLs. The page gets the URL from `/api/receiver`, so the key is only sent to browsers that have the API token.

### Terminal radar

```sh
ssh pi@raspberrypi.local
~/raspiradio/radar          # ASCII radar + table.  +/- zoom, arrows select, f FlightAware lookup, q quit
```

From the Mac (needs `pip install textual httpx`):

```sh
export RASPIRADIO_API=http://raspberrypi.local:8080
export RASPIRADIO_TOKEN=$(ssh pi@raspberrypi.local "grep ^API_TOKEN= ~/raspiradio/.env | cut -d= -f2")
cd app && python -m raspiradio.tui
```

## API

All `/api/*` calls need `Authorization: Bearer $RASPIRADIO_TOKEN`. Interactive docs: http://raspberrypi.local:8080/docs (click Authorize).

```sh
curl -H "Authorization: Bearer $RASPIRADIO_TOKEN" http://raspberrypi.local:8080/api/aircraft
```

| Endpoint | What |
|---|---|
| `GET /api/aircraft` | live aircraft (last 60 s), nearest first, with `dist_km` / `bearing`, plus `route` and `aircraft_info` from adsbdb.com |
| `GET /api/aircraft/{hex}/track?minutes=60` | stored track of one aircraft (a point every 10 s) |
| `GET /api/aircraft/{hex}/flightaware` | confirmed route, times, gates, delay from FlightAware AeroAPI. Billable: cached per flight leg, capped per day/month |
| `GET /api/airports?radius_km=200` | large/medium airports nearby (OurAirports data) |
| `GET /api/tracks?minutes=30` | stored tracks of every aircraft heard now, `{hex: [[lat, lon, alt_ft], ...]}` (one call for all trails) |
| `GET /api/history?hours=24` | one row per aircraft seen |
| `GET /api/stats` | counts, max range/altitude, busiest hours (local time) |
| `GET /api/receiver` | receiver lat/lon |

Routes in `/api/aircraft` come from adsbdb and are the airline's *scheduled* route for the callsign, often wrong for multi-leg flight numbers.
FlightAware is only queried when asked (`f` in the TUI, the button on the web page). The answer is cached per flight leg in
Postgres and returned to every client in `/api/aircraft` as `flightaware` (object, `false` = nothing airborne, `null` = not looked up),
so a lookup from the web page shows up in the TUI without a second call.

The API is plain HTTP, so the token crosses the network unencrypted. Fine on the home LAN; for remote access use a VPN such as Tailscale, never a router port-forward.

### FlightAware budget

Each AeroAPI lookup is $0.005 (`max_pages=1`) and FlightAware offers no spending cap, so the API enforces
`AEROAPI_DAILY_LIMIT` and `AEROAPI_MONTHLY_LIMIT` (UTC calendar month), counted in table `api_calls` before each call.
Defaults 30/day and 900/month fit the $5 free credit; with the $10 feeder credit use 60 and 1900.

### Feeding FlightAware

The `piaware` container sends decoded positions to FlightAware (about 50 KB/hour at local traffic levels) using
`PIAWARE_FEEDER_ID`. MLAT needs the site claimed (https://flightaware.com/adsb/piaware/claim) and its location and antenna height set on the FlightAware stats page.

## Database

```sh
ssh -t pi@raspberrypi.local podman exec -it raspiradio_db_1 psql -U raspiradio
```

| Table | What |
|---|---|
| `aircraft` | one row per plane: hex, flight, category, first_seen, last_seen |
| `positions` | track points every 10 s: lat, lon, alt_ft, gs, track, dist_km, rssi |
| `lookups` | cached adsbdb / FlightAware answers (jsonb; NULL = unknown) |
| `api_calls` | one row per billable FlightAware call (the budget counter) |

Port 5432 is not published; use the command above (or an SSH tunnel after binding the port to the Pi's localhost).

### Useful queries

Aircraft details come from the adsbdb cache: `lookups` rows keyed `aircraft/<hex>` hold `manufacturer`, `type`, `icao_type`, `registration`, `registered_owner`. Planes adsbdb doesn't know have no type and are filtered out.

Most common types:
```sql
SELECT l.data->>'manufacturer' AS make, l.data->>'icao_type' AS type, count(*) AS planes
FROM aircraft a JOIN lookups l ON l.key = 'aircraft/' || a.hex
WHERE l.data->>'icao_type' IS NOT NULL
GROUP BY 1, 2 ORDER BY planes DESC LIMIT 20;
```

Top owners/operators:
```sql
SELECT l.data->>'registered_owner' AS owner, count(*)
FROM aircraft a JOIN lookups l ON l.key = 'aircraft/' || a.hex
WHERE l.data->>'registered_owner' IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 20;
```

Rare types (seen at most twice):
```sql
SELECT l.data->>'type' AS model, l.data->>'registration' AS reg, a.flight, a.first_seen
FROM aircraft a JOIN lookups l ON l.key = 'aircraft/' || a.hex
WHERE l.data->>'icao_type' IN (
  SELECT data->>'icao_type' FROM lookups WHERE key LIKE 'aircraft/%'
  GROUP BY 1 HAVING count(*) <= 2)
ORDER BY a.first_seen DESC;
```

Closest and lowest passes, last 24 h:
```sql
SELECT hex, flight, min(dist_km) AS closest_km, min(alt_ft) AS lowest_ft
FROM positions WHERE ts > now() - interval '24 hours'
GROUP BY hex, flight ORDER BY closest_km LIMIT 20;
```

Planes by hour of day:
```sql
SELECT extract(hour FROM first_seen) AS hour, count(*) FROM aircraft GROUP BY 1 ORDER BY 1;
```

One-off from the Mac:
```sh
ssh pi@raspberrypi.local "podman exec raspiradio_db_1 psql -U raspiradio -c 'SELECT count(*) FROM aircraft'"
```

## Operate (on the Pi)

```sh
cd ~/raspiradio
systemctl --user restart raspiradio      # starts on boot (linger enabled)
podman logs -f raspiradio_decoder_1      # also raspiradio_api_1, raspiradio_piaware_1
```

Config lives in `~/raspiradio/.env`; every key in `.env.example` must be present (podman-compose 1.3 does not apply `${VAR:-default}` for unset variables). Deploy changes from the Mac:

```sh
rsync -a --exclude .env --exclude __pycache__ ./ pi@raspberrypi.local:raspiradio/
ssh pi@raspberrypi.local 'cd raspiradio && podman-compose build && systemctl --user restart raspiradio'
```

Host setup already done: `/etc/modprobe.d/blacklist-rtl-sdr.conf` (frees the dongle from the DVB-T driver), `rtl-sdr` udev rule (plugdev access), `loginctl enable-linger $USER`, user unit `deploy/raspiradio.service`.
