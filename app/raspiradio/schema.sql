CREATE TABLE IF NOT EXISTS aircraft (
    hex        text PRIMARY KEY,
    flight     text,
    category   text,
    first_seen timestamptz NOT NULL,
    last_seen  timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id      bigserial PRIMARY KEY,
    ts      timestamptz NOT NULL,
    hex     text NOT NULL,
    flight  text,
    lat     double precision NOT NULL,
    lon     double precision NOT NULL,
    alt_ft  integer,
    gs      real,
    track   real,
    dist_km real,
    rssi    real
);

-- adsbdb.com cache; key is "callsign/SWA174" or "aircraft/a0a7e2", data NULL means unknown
CREATE TABLE IF NOT EXISTS lookups (
    key        text PRIMARY KEY,
    data       jsonb,
    fetched_at timestamptz NOT NULL
);

-- billable API calls, for the daily budget cap
CREATE TABLE IF NOT EXISTS api_calls (
    ts      timestamptz NOT NULL DEFAULT now(),
    service text NOT NULL,
    key     text
);

CREATE INDEX IF NOT EXISTS positions_hex_ts ON positions (hex, ts);
CREATE INDEX IF NOT EXISTS positions_ts ON positions (ts);
