"""ASCII radar + aircraft table. Talks only to the HTTP API, so it runs on the Pi or on the Mac.

    RASPIRADIO_API=http://raspberrypi.local:8080 RASPIRADIO_TOKEN=... python -m raspiradio.tui
"""
import os
from datetime import datetime
from math import cos, radians, sin

import httpx
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Footer, Header, Static
from textual.widgets.data_table import RowDoesNotExist

API = os.environ.get("RASPIRADIO_API", "http://localhost:8080")
TOKEN = os.environ.get("RASPIRADIO_TOKEN") or os.environ.get("API_TOKEN", "")  # API_TOKEN: set inside the api container
RANGES = [10, 25, 50, 100, 200, 400]
ARROWS = "↑↗→↘↓↙←↖"


def alt_style(alt):
    if alt is None:
        return "white"
    if alt < 5000:
        return "yellow"
    if alt < 20000:
        return "green"
    return "cyan"


TYPE_WIDTH = 12


def trunc(s, n=TYPE_WIDTH):
    return s if len(s) <= n else s[: n - 1] + "…"


def type_str(p, fa=None):
    a = p.get("aircraft_info") or {}
    return trunc(a.get("type") or (fa or {}).get("aircraft_type") or a.get("icao_type") or "")


def route_str(p, fa=None):
    """FlightAware's confirmed route when looked up, else adsbdb's scheduled route."""
    if fa:
        code = lambda a: (a or {}).get("code_iata") or (a or {}).get("code_icao") or (a or {}).get("code") or "?"
        return f"{code(fa.get('origin'))}→{code(fa.get('destination'))}"
    r = p.get("route")
    if not r:
        return ""
    code = lambda a: a.get("iata_code") or a.get("icao_code") or "?"
    return f"{code(r['origin'])}→{code(r['destination'])}"


def hhmm(iso):
    return datetime.fromisoformat(iso).astimezone().strftime("%H:%M") if iso else "?"


def details_text(p, fa=None):
    """fa: FlightAware flight dict, False = looked up but nothing airborne, None = not looked up."""
    if not p:
        return Text("Select a plane with the arrow keys", "dim")
    a = p.get("aircraft_info") or {}
    t = Text.assemble(
        (p["flight"] or p["hex"], "bold"),
        f"  hex {p['hex']} · squawk {p['squawk'] or '-'} · {a.get('icao_type') or '?'} · {a.get('registration') or '?'}\n",
    )
    r = p.get("route")
    airline = ((r or {}).get("airline") or {}).get("name") or ""
    if fa:
        src, dst = route_str(p, fa).split("→")
        city = lambda x: (x or {}).get("city") or (x or {}).get("name") or ""
        t.append("✓ FlightAware  ", "bold green")
        t.append(f"{airline}  {city(fa.get('origin'))} ({src}) → {city(fa.get('destination'))} ({dst})\n")
    elif r:
        o, d = r["origin"], r["destination"]
        src, dst = route_str(p).split("→")
        t.append(f"{airline}  {o.get('municipality') or ''} ({src}) → {d.get('municipality') or ''} ({dst})")
        t.append("  scheduled, may be wrong" + ("" if fa is False else " · f: confirm") + "\n", "dim")
    else:
        t.append("route unknown" + ("" if fa is False or not p["flight"] else " · f: ask FlightAware") + "\n", "dim")
    if a:
        t.append(f"{a.get('manufacturer') or ''} {a.get('type') or ''} · {a.get('registered_owner') or ''}\n")
    else:
        t.append("aircraft unknown\n", "dim")
    if fa:
        delay = fa.get("arrival_delay")
        t.append(
            f"{fa.get('status') or ''} · dep {hhmm(fa.get('actual_off'))} · ETA {hhmm(fa.get('estimated_on'))}"
            f" · {fa.get('progress_percent') or 0}%"
            + (f" · delay {delay // 60:+d}m" if delay else "")
            + (f" · gates {fa.get('gate_origin') or '?'}→{fa.get('gate_destination') or '?'}" if fa.get("gate_origin") or fa.get("gate_destination") else "")
            + (f" · filed FL{fa['filed_altitude']}" if fa.get("filed_altitude") else ""),
            "cyan",
        )
    elif fa is False:
        t.append("FlightAware: no airborne flight found for this callsign", "dim")
    return t


def render_radar(planes, range_km, width, height, selected=None, airports=()):
    width, height = max(width, 11), max(height, 7)
    grid = [[" "] * width for _ in range(height)]
    style = [["grey37"] * width for _ in range(height)]
    cx, cy = width // 2, height // 2
    r = min(cx, cy * 2)  # radius in columns; a terminal cell is ~2x taller than wide

    def put(x, y, ch, st="grey37"):
        if 0 <= x < width and 0 <= y < height:
            grid[y][x], style[y][x] = ch, st

    def cell(dist, brg):
        f = dist / range_km * r
        return cx + round(f * sin(radians(brg))), cy - round(f * cos(radians(brg)) / 2)

    for frac in (0.5, 1):
        for deg in range(0, 360, 2):
            put(*cell(range_km * frac, deg), "·")
        for i, ch in enumerate(f"{range_km * frac:g}km"):
            put(cx + 2 + i, cy - round(r * frac / 2), ch)
    for ch, brg in zip("NESW", (0, 90, 180, 270)):
        put(*cell(range_km, brg), ch, "bold white")
    for a in airports:
        if a["dist_km"] <= range_km:
            x, y = cell(a["dist_km"], a["bearing"])
            put(x, y, "▲", "magenta")
            if 0 <= y < height and all(0 <= x + 1 + i < width and style[y][x + 1 + i] == "grey37" for i in range(len(a["ident"]))):
                for i, ch in enumerate(a["ident"]):
                    put(x + 1 + i, y, ch, "magenta")
    put(cx, cy, "◉", "bold red")

    for p in sorted(planes, key=lambda p: p["hex"] == selected):  # selected drawn last, on top
        if p.get("dist_km") is None or p["dist_km"] > range_km:
            continue
        x, y = cell(p["dist_km"], p["bearing"])
        st = alt_style(p.get("alt_ft")) + (" bold reverse" if p["hex"] == selected else "")
        put(x, y, ARROWS[round(p["track"] / 45) % 8] if p.get("track") is not None else "•", st)
        label = p.get("flight") or p["hex"]
        # labels may cover rings/ring labels (grey background) but never another plane
        if 0 <= y < height and all(0 <= x + 1 + i < width and style[y][x + 1 + i] == "grey37" for i in range(len(label))):
            for i, ch in enumerate(label):
                put(x + 1 + i, y, ch, st)

    text = Text()
    for y in range(height):
        for x in range(width):
            text.append(grid[y][x], style[y][x])
        if y < height - 1:
            text.append("\n")
    return text


def fmt(v, spec=".0f"):
    return "" if v is None else format(v, spec)


class RadarApp(App):
    TITLE = "raspiradio"
    CSS = """
    Horizontal { height: 1fr; }
    #radar { width: 1fr; height: 1fr; border: round $accent; }
    #right { width: 1fr; }
    #table { height: 1fr; }
    #details { height: 6; padding: 0 1; border: round $accent; }
    #status { height: 1; padding: 0 1; background: $panel; }
    """
    BINDINGS = [
        ("plus,equals_sign", "zoom(-1)", "Zoom in"),
        ("minus", "zoom(1)", "Zoom out"),
        ("f", "flightaware", "FlightAware"),
        ("q", "quit", "Quit"),
    ]

    def __init__(self):
        super().__init__()
        self.planes, self.stats, self.error, self.airports = [], {}, None, []
        self.fa = {}  # callsign -> FlightAware flight dict, or False when nothing airborne
        self.range_idx, self.selected = 2, None

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield Static(id="radar")
            with Vertical(id="right"):
                yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
                yield Static(id="details")
        yield Static(id="status")
        yield Footer()

    async def on_mount(self):
        self.query_one(DataTable).add_columns("Flight", "Route", "Type", "Alt ft", "Spd kt", "Dist km", "Brg", "Sqk", "Seen")
        self.client = httpx.AsyncClient(base_url=API, timeout=3, headers={"Authorization": f"Bearer {TOKEN}"})
        self.set_interval(1, self.refresh_live)
        self.set_interval(15, self.refresh_stats)
        await self.refresh_live()
        await self.refresh_stats()

    async def refresh_live(self):
        try:
            r = await self.client.get("/api/aircraft")
            r.raise_for_status()
            self.planes, self.error = r.json()["aircraft"], None
            for p in self.planes:  # FlightAware answers other clients (e.g. the web page) already paid for
                if p.get("flightaware") is not None:
                    self.fa[p["flight"]] = p["flightaware"]
        except (httpx.HTTPError, ValueError) as e:
            self.error = f"API {API} unreachable: {e}"
        if not self.airports and not self.error:
            try:
                r = await self.client.get("/api/airports", params={"radius_km": max(RANGES)})
                r.raise_for_status()
                self.airports = r.json()
            except (httpx.HTTPError, ValueError):
                pass  # retried on the next refresh
        self.fill_table()
        self.redraw()

    async def refresh_stats(self):
        try:
            r = await self.client.get("/api/stats")
            r.raise_for_status()
            self.stats = r.json()
        except (httpx.HTTPError, ValueError):
            pass  # live view still works without the DB; refresh_live reports API outages

    def fill_table(self):
        table, keep = self.query_one(DataTable), self.selected
        table.clear()
        for p in self.planes:
            fa = self.fa.get(p["flight"])
            table.add_row(
                p["flight"] or "", route_str(p, fa), type_str(p, fa), fmt(p["alt_ft"]), fmt(p["gs"]), fmt(p["dist_km"], ".1f"),
                fmt(p["bearing"], "03.0f"), p["squawk"] or "", fmt(p["seen"]) + "s", key=p["hex"],
            )
        if keep:
            try:
                table.move_cursor(row=table.get_row_index(keep))
            except RowDoesNotExist:
                pass

    def on_data_table_row_highlighted(self, event):
        self.selected = event.row_key.value
        self.redraw()

    async def action_flightaware(self):
        p = next((p for p in self.planes if p["hex"] == self.selected), None)
        if not p or not p["flight"]:
            self.notify("Select a plane with a callsign first", severity="warning")
            return
        if p["flight"] in self.fa:
            return
        self.notify(f"Asking FlightAware about {p['flight']}…")
        try:
            r = await self.client.get(f"/api/aircraft/{p['hex']}/flightaware", timeout=20)
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            self.notify(f"FlightAware lookup failed: {e}", severity="error")
            return
        if r.status_code != 200:
            self.notify(str(body.get("detail", body)), severity="warning")
            return
        self.fa[p["flight"]] = body or False
        self.fill_table()
        self.redraw()

    def on_resize(self):
        self.redraw()

    def action_zoom(self, step):
        self.range_idx = max(0, min(len(RANGES) - 1, self.range_idx + step))
        self.redraw()

    def redraw(self):
        if not self.screen.query("#radar"):  # highlight events can still arrive while the app shuts down
            return
        radar = self.query_one("#radar", Static)
        size = radar.content_size
        radar.update(render_radar(self.planes, RANGES[self.range_idx], size.width, size.height, self.selected, self.airports))
        sel = next((p for p in self.planes if p["hex"] == self.selected), None)
        self.query_one("#details", Static).update(details_text(sel, sel and self.fa.get(sel["flight"])))
        with_pos = sum(p["dist_km"] is not None for p in self.planes)
        s = self.stats
        self.query_one("#status", Static).update(self.error or (
            f"{len(self.planes)} aircraft ({with_pos} with position) │ range {RANGES[self.range_idx]} km"
            f" │ 24h: {s.get('aircraft_24h', '?')} aircraft, max {fmt(s.get('max_range_km_24h'))} km"
            f" │ all-time: {s.get('total_aircraft', '?')} aircraft, max {fmt(s.get('max_range_km'))} km"
        ))


if __name__ == "__main__":
    RadarApp().run()
