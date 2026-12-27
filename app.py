"""Glide Planner: a local web map showing OpenAIP aviation charts.

Run:  .venv\\Scripts\\python.exe app.py

The server proxies OpenAIP tiles so the API key never reaches the browser, and
caches them on disk because OpenAIP rate-limits its tile service.
"""

import argparse
import base64
import json
import os
import tempfile
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import numpy as np
import requests
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request

import airports
import airspace
import flightplan
import glide
import roadmap
import winds

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

API_KEY = os.environ.get("OPENAIP_API_KEY", "").strip()
UPSTREAM = "https://api.tiles.openaip.net/api/data"
CORE_API = "https://api.core.openaip.net/api"
LOOKUP_FIELDS = "name,icaoCode,altIdentifier,identifier,type,country,geometry,magneticDeclination"
CACHE_DIR = ROOT / "tile_cache"
AIRPORT_CACHE = ROOT / "airport_cache.json"
AIRSPACE_CACHE = ROOT / "airspace_cache.json"
CACHE_SECONDS = 7 * 24 * 3600
LAYERS = {"openaip"}  # the API spec also lists "hotspots", but the server rejects it
MIN_ZOOM, MAX_ZOOM = 2, 17

# 1x1 transparent PNG, served where OpenAIP has nothing to draw (HTTP 204).
EMPTY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6"
    "kgAAAABJRU5ErkJggg=="
)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

http = requests.Session()  # reuses connections, which makes lookups much quicker
_idents: dict[str, list[flightplan.Point]] = {}  # identifiers already looked up


def png(data: bytes, stale: bool = False) -> Response:
    response = Response(data, mimetype="image/png")
    response.headers["Cache-Control"] = "no-store" if stale else "private, max-age=3600"
    return response


def tile_error(message: str, status: int) -> Response:
    response = jsonify(error=message)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def write_atomic(path: Path, data: bytes) -> None:
    """Write via a temp file so concurrent requests never see a partial tile."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except OSError:
        # Caching is best effort (e.g. Windows may have the target file open).
        Path(tmp).unlink(missing_ok=True)


@app.get("/")
def index():
    return render_template(
        "index.html", has_key=bool(API_KEY), min_zoom=MIN_ZOOM, max_zoom=MAX_ZOOM
    )


@app.get("/tiles/<layer>/<int:z>/<int:x>/<int:y>.png")
def tile(layer: str, z: int, x: int, y: int):
    if layer not in LAYERS or not MIN_ZOOM <= z <= MAX_ZOOM or max(x, y) >= 2**z:
        return tile_error("No such tile.", 404)
    if not API_KEY:
        return tile_error("No OpenAIP API key is configured.", 401)

    cached = CACHE_DIR / layer / str(z) / str(x) / f"{y}.png"
    old = cached.read_bytes() if cached.exists() else None
    if old is not None and time.time() - cached.stat().st_mtime < CACHE_SECONDS:
        return png(old)

    try:
        upstream = requests.get(
            f"{UPSTREAM}/{layer}/{z}/{x}/{y}.png",
            headers={"x-openaip-api-key": API_KEY},
            timeout=20,
        )
    except requests.RequestException:
        if old is not None:
            return png(old, stale=True)
        return tile_error("Could not reach OpenAIP.", 502)

    if upstream.status_code == 204:
        data = EMPTY_PNG
    elif upstream.ok and upstream.headers.get("Content-Type", "").startswith("image/"):
        data = upstream.content
    elif upstream.status_code in (401, 403):
        return tile_error("OpenAIP rejected the API key. Check it in .env.", 403)
    elif old is not None:
        return png(old, stale=True)
    elif upstream.status_code == 429:
        return tile_error("OpenAIP rate limit reached. Wait a moment.", 429)
    else:
        return tile_error(f"OpenAIP returned HTTP {upstream.status_code}.", 502)

    write_atomic(cached, data)
    return png(data)


class LookupFailed(Exception):
    """OpenAIP could not be asked, which is different from it not knowing a waypoint."""


def search_openaip(path: str, ident: str) -> list[dict]:
    try:
        response = http.get(
            f"{CORE_API}/{path}",
            params={"search": ident, "limit": 1000, "fields": LOOKUP_FIELDS},
            headers={"x-openaip-api-key": API_KEY},
            timeout=20,
        )
        if response.status_code in (401, 403):
            raise LookupFailed("OpenAIP rejected the API key. Check it in .env.")
        if response.status_code == 429:
            raise LookupFailed("OpenAIP rate limit reached. Wait a moment and try again.")
        response.raise_for_status()
        return response.json()["items"]
    except (requests.RequestException, ValueError, KeyError) as error:
        raise LookupFailed("Could not look up waypoints: OpenAIP did not respond properly.") from error


def lookup(ident: str) -> list[flightplan.Point]:
    """Every airport, navaid and reporting point with exactly this identifier."""
    if ident in _idents:
        return _idents[ident]
    if not API_KEY:
        raise LookupFailed(
            "Looking up waypoint names needs an OpenAIP API key. Coordinates work without one."
        )

    with ThreadPoolExecutor(3) as pool:
        airports, navaids, fixes = pool.map(
            lambda path: search_openaip(path, ident), ("airports", "navaids", "reporting-points")
        )

    # The search is loose (it also matches names), so keep exact identifiers only.
    def same(value) -> bool:
        return "".join((value or "").upper().split()) == ident

    found = [(a, "airport") for a in airports if same(a.get("icaoCode")) or same(a.get("altIdentifier"))]
    found += [(n, "ndb" if n.get("type") == 2 else "vor") for n in navaids if same(n.get("identifier"))]
    found += [(r, "fix") for r in fixes if same(r.get("name"))]
    points = []
    for item, kind in found:
        lon, lat = item["geometry"]["coordinates"][:2]
        points.append(flightplan.Point(
            ident, lat, lon, kind=kind,
            name=item.get("name") or "", country=item.get("country") or "",
            declination=item.get("magneticDeclination") or 0,
        ))
    _idents[ident] = points
    return points


def prefetch(idents: list[str]) -> None:
    """Look several identifiers up at once, a few at a time to respect the rate limit."""
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lookup, idents))


@app.post("/api/flightplan")
def read_flightplan():
    body = request.get_json(silent=True)
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip():
        return jsonify(error="Enter a flight plan first."), 400
    try:
        return jsonify(flightplan.load_plan(text, lookup, prefetch))
    except flightplan.PlanError as error:
        return jsonify(error=str(error)), 400
    except LookupFailed as error:
        return jsonify(error=str(error)), 502


def fetch_airport_page(number: int) -> dict:
    return fetch_page("airports", number, fields=airports.FIELDS)


def fetch_class_b_page(number: int) -> dict:
    return fetch_page("airspaces", number, fields=airspace.FIELDS, icaoClass=airspace.CLASS_B)


def fetch_page(path: str, number: int, **params) -> dict:
    """One page of a whole OpenAIP list, retrying brief failures."""
    if not API_KEY:
        raise LookupFailed("Finding landing fields needs an OpenAIP API key in .env.")
    for attempt in range(3):
        try:
            response = http.get(
                f"{CORE_API}/{path}",
                params={"limit": 1000, "page": number, "sortBy": "_id", **params},
                headers={"x-openaip-api-key": API_KEY},
                timeout=60,
            )
            if response.status_code in (401, 403):
                raise LookupFailed("OpenAIP rejected the API key. Check it in .env.")
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError):
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    raise LookupFailed("Could not download the list of airports or airspace from OpenAIP. Try again in a moment.")


def read_number(body: dict, name: str, label: str, low: float, high: float) -> float:
    value = body.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise glide.GlideError(f"{label} must be between {low:g} and {high:g}.")
    return float(value)


def read_route(body) -> tuple[list[flightplan.Point], float]:
    """The waypoints and corridor width in a request. Raises GlideError with a message for the user."""
    if not isinstance(body, dict):
        raise glide.GlideError("The request could not be read.")
    try:
        points = [flightplan.Point(f"waypoint {i}", float(lat), float(lon))
                  for i, (lat, lon) in enumerate(body["points"], 1)]
    except (KeyError, TypeError, ValueError):
        points = []
    if (not 2 <= len(points) <= flightplan.MAX_TOKENS
            or not all(abs(p.lat) <= 90 and abs(p.lon) <= 180 for p in points)):
        raise glide.GlideError("Show a flight plan on the map first.")
    return points, read_number(body, "corridor_nm", "Corridor width", 2, 50)


def read_glide_request(body) -> tuple[list[flightplan.Point], glide.Aircraft, dict, bool, dict | None]:
    """Check a glide request. Raises GlideError with a message for the user."""
    points, width = read_route(body)

    def number(*limits) -> float:
        return read_number(body, *limits)

    aircraft = glide.Aircraft(
        glide_ratio=number("glide_ratio", "Glide ratio", 1, 100),
        landing_ft=number("landing_ft", "Minimum landing distance", 1, 20000),
        unpaved_ok=body.get("unpaved_ok") is True,
        safety_percent=number("safety_percent", "Safety factor", 0, 90),
    )
    search = {
        "width": width,
        "corrections": int(number("corrections", "Maximum course corrections", 0, 10)),
        "extra": number("extra_percent", "Maximum extra distance", 0, 100) / 100,
        "floor_ft": number("minimum_ft", "Minimum flight plan altitude", 0, glide.MAX_ALTITUDE_FT),
    }
    weather = body.get("weather")
    if weather is not None:
        if not isinstance(weather, dict):
            raise glide.GlideError("The request could not be read.")
        weather = {
            "departure": winds.parse_departure(weather.get("departure")),
            "cruise_kt": read_number(weather, "cruise_kt", "Cruise speed", 40, 600),
            "glide_kt": read_number(weather, "glide_kt", "Best glide speed", 20, 300),
        }
    return points, aircraft, search, body.get("avoid_class_b") is True, weather


def plan_flight(points: list[flightplan.Point], still: dict | None, search: dict, weather: dict) -> winds.Flight:
    """A flight in the forecast wind. `still` is the result in still air, if there is one."""
    samples = glide.sample_route(points)
    length = samples[-1][2] * (1 + search["extra"])
    end = weather["departure"] + timedelta(hours=winds.flight_hours(length, weather["cruise_kt"]))
    forecast = winds.Forecast.load(np.array([s[0] for s in samples]), np.array([s[1] for s in samples]),
                                   search["width"], weather["departure"], end)
    # The altitude is not known yet, and only matters for the ground speed.
    altitude = still["altitude_ft"] if still else max(10_000, search["floor_ft"])
    return winds.Flight(forecast, weather["departure"], weather["cruise_kt"], weather["glide_kt"], altitude)


@app.post("/api/corridor")
def corridor_shape():
    """The corridor's shape on the map, for the route and width in the dialog."""
    try:
        return jsonify(roadmap.corridor_shape(*read_route(request.get_json(silent=True))))
    except glide.GlideError as error:
        return jsonify(error=str(error)), 400


@app.post("/api/glide")
def glide_options():
    """Stream one JSON object per line: progress, then either a result or an error."""
    try:
        points, aircraft, search, avoid_class_b, weather = read_glide_request(request.get_json(silent=True))
    except (glide.GlideError, winds.WeatherError) as error:
        return jsonify(error=str(error)), 400

    def lines():
        def relay(generator, label=None):
            while True:
                try:
                    step = next(generator)
                except StopIteration as stop:
                    return stop.value
                stage, done, total = (label, *step) if label else step
                yield json.dumps({"stage": stage, "done": done, "total": total}) + "\n"

        try:
            known = yield from relay(
                airports.load(AIRPORT_CACHE, CACHE_SECONDS, fetch_airport_page, write_atomic), "airports"
            )
            zones = []
            if avoid_class_b:
                zones = yield from relay(
                    airports.load(AIRSPACE_CACHE, CACHE_SECONDS, fetch_class_b_page, write_atomic,
                                  airspace.reduce_airspace, "airspace"), "airspace"
                )
            flight = None
            if weather:
                yield json.dumps({"stage": "weather", "done": 0, "total": 1}) + "\n"
                try:
                    still = yield from relay(glide.calculate(points, known, aircraft, search["floor_ft"]))
                except glide.GlideError:
                    still = None
                flight = plan_flight(points, still, search, weather)
            # Either path can fail alone, for example when only the nominal one has a gap.
            nominal = safe = None
            grid, notes = [], []
            try:
                nominal = yield from relay(glide.calculate(points, known, aircraft, search["floor_ft"], flight))
            except glide.GlideError as error:
                notes.append(f"Nominal path: {error}")
            try:
                path, nodes = yield from relay(roadmap.plan(points, known, aircraft, **search, avoid=zones, flight=flight))
                grid = nodes.round(6).tolist()
                safe = yield from relay(glide.calculate(path, known, aircraft, search["floor_ft"], flight))
            except glide.GlideError as error:
                notes.append(f"Safe path: {error}")
            if not nominal and not safe:
                raise glide.GlideError(" ".join(dict.fromkeys(note.split(": ", 1)[1] for note in notes)))
            if safe and nominal and flight:
                del nominal["wind"]["tables"]  # large, and the page only needs those of the path it follows
            yield json.dumps(
                {"result": {"nominal": nominal, "safe": safe, "grid": grid, "notes": notes}}
            ) + "\n"
        except (glide.GlideError, LookupFailed, winds.WeatherError) as error:
            yield json.dumps({"error": str(error)}) + "\n"
        except Exception:
            app.logger.exception("Glide calculation failed")
            yield json.dumps({"error": "The calculation failed. Details are in the app's terminal."}) + "\n"

    return Response(lines(), mimetype="application/x-ndjson", headers={"Cache-Control": "no-store"})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8050)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    url = f"http://localhost:{args.port}"
    print(f"Glide Planner: {url}  (Ctrl+C to stop)")
    if not API_KEY:
        print("No OPENAIP_API_KEY found: copy .env.example to .env and add your key.")
    if not args.no_browser:
        threading.Timer(1, webbrowser.open, [url]).start()
    app.run(host="127.0.0.1", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
