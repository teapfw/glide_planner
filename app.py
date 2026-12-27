"""Glide Planner: a local web map showing OpenAIP aviation charts.

Run:  .venv\\Scripts\\python.exe app.py

The server proxies OpenAIP tiles so the API key never reaches the browser, and
caches them on disk because OpenAIP rate-limits its tile service.
"""

import argparse
import base64
import os
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

import requests
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

API_KEY = os.environ.get("OPENAIP_API_KEY", "").strip()
UPSTREAM = "https://api.tiles.openaip.net/api/data"
CACHE_DIR = ROOT / "tile_cache"
CACHE_SECONDS = 7 * 24 * 3600
LAYERS = {"openaip"}  # the API spec also lists "hotspots", but the server rejects it
MIN_ZOOM, MAX_ZOOM = 2, 17

# 1x1 transparent PNG, served where OpenAIP has nothing to draw (HTTP 204).
EMPTY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6"
    "kgAAAABJRU5ErkJggg=="
)

app = Flask(__name__)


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
