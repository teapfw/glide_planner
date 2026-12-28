"""Build Glide Planner in site/, as plain files that need no server of their own.

Run:  .venv\\Scripts\\python.exe build_site.py

Needs Rust with the wasm32-unknown-unknown target, and OPENAIP_API_KEY in .env to download data
that is over a week old. The key itself is never written to site/.
"""

import argparse
import gzip
import json
import re
import shutil
import subprocess
from pathlib import Path

import airports
import airspace
import openaip

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
AIRPORT_CACHE = ROOT / "airport_cache.json"
AIRSPACE_CACHE = ROOT / "airspace_cache.json"
WAYPOINT_CACHE = ROOT / "waypoint_cache.json"
CACHE_SECONDS = 7 * 24 * 3600
WASM = ROOT / "core" / "target" / "wasm32-unknown-unknown" / "release" / "glide_core.wasm"
KINDS = ["airport", "vor", "ndb", "fix"]
IDENT = re.compile(r"[A-Z0-9]{2,12}")  # as in web/plan.js


def build_core() -> None:
    cargo = shutil.which("cargo") or Path.home() / ".cargo" / "bin" / "cargo"
    subprocess.run([cargo, "build", "--release"], cwd=ROOT / "core", check=True)


def finish(generator, label: str):
    """The return value of a generator that yields its progress."""
    while True:
        try:
            done, total = next(generator)
            print(f"  {label}: {done} of {total}")
        except StopIteration as stop:
            return stop.value


def waypoint(item: dict) -> dict | None:
    """What looking a waypoint up needs of an OpenAIP airport, navaid or reporting point."""
    if item["list"] == "airports":
        kind, names = "airport", (item.get("icaoCode"), item.get("altIdentifier"))
    elif item["list"] == "navaids":
        kind, names = "ndb" if item.get("type") == 2 else "vor", (item.get("identifier"),)
    else:
        kind, names = "fix", (item.get("name"),)
    # Capitals without spaces, as they are typed in a route. Longer names cannot be.
    idents = dict.fromkeys("".join((name or "").upper().split()) for name in names)
    idents = [i for i in idents if IDENT.fullmatch(i)]
    if not idents:
        return None
    lon, lat = item["geometry"]["coordinates"][:2]
    return {"idents": " ".join(idents), "kind": kind, "lat": lat, "lon": lon, "name": item.get("name") or "",
            "country": item.get("country") or "", "declination": item.get("magneticDeclination") or 0}


def load_waypoints() -> list[dict]:
    """Every place that can be named in a route. Kept for a week, like the airports."""
    found = []
    for path in ("airports", "navaids", "reporting-points"):
        def page(number, path=path):
            data = openaip.fetch_page(path, number, fields=openaip.WAYPOINT_FIELDS)
            return data | {"items": [item | {"list": path} for item in data["items"]]}

        cache = WAYPOINT_CACHE.with_stem(f"waypoint_cache_{path}")
        found += finish(airports.load(cache, CACHE_SECONDS, page, openaip.write_atomic, waypoint, "waypoints"), path)
    return found


def write_data(name: str, data) -> None:
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    path = SITE / "data" / f"{name}.json.gz"
    path.write_bytes(gzip.compress(text, 9, mtime=0))
    print(f"  {path.relative_to(ROOT)}: {path.stat().st_size / 1e3:,.0f} kB")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--proxy", default="", help="address of the tile proxy, for the aviation charts")
    args = parser.parse_args()

    print("Compiling the core")
    build_core()
    print("Getting the data")
    known = finish(airports.load(AIRPORT_CACHE, CACHE_SECONDS, openaip.fetch_airport_page, openaip.write_atomic), "airports")
    zones = finish(airports.load(AIRSPACE_CACHE, CACHE_SECONDS, openaip.fetch_class_b_page, openaip.write_atomic,
                                 airspace.reduce_airspace, "airspace"), "airspace")
    waypoints = load_waypoints()

    print("Writing site/")
    if SITE.exists():
        shutil.rmtree(SITE)
    (SITE / "data").mkdir(parents=True)
    shutil.copytree(ROOT / "static", SITE / "static")
    (SITE / "engine").mkdir()
    for name in ("engine.js", "worker.js", "plan.js", "tiles.js"):
        shutil.copy(ROOT / "web" / name, SITE / "engine")
    shutil.copy(WASM, SITE / "engine")
    (SITE / "config.js").write_text(f"window.GLIDE_CONFIG = {json.dumps({'tileProxy': args.proxy.rstrip('/')})};\n", encoding="utf-8")
    shutil.copy(ROOT / "web" / "index.html", SITE)

    place = lambda value: round(value, 6)
    write_data("airports", {key: [int(v) if isinstance(v, bool) else place(v) if key in ("lat", "lon") else v
                                  for v in (a[key] for a in known)] for key in known[0]})
    write_data("airspace", [{k: z[k] for k in ("floor_ft", "ceiling_ft", "rings")} for z in zones])
    write_data("waypoints", {"kinds": KINDS, "rows": [
        [w["idents"], KINDS.index(w["kind"]), place(w["lat"]), place(w["lon"]), w["name"], w["country"], round(w["declination"], 2)]
        for w in waypoints]})
    if openaip.API_KEY and any(openaip.API_KEY.encode() in p.read_bytes() for p in SITE.rglob("*") if p.is_file()):
        shutil.rmtree(SITE)
        raise SystemExit("The API key ended up in site/, so it was deleted again.")
    print("Done. Try it with:  .venv\\Scripts\\python.exe serve_site.py")


if __name__ == "__main__":
    try:
        main()
    except openaip.DownloadFailed as error:
        raise SystemExit(str(error))
