"""A local copy of OpenAIP's airports, reduced to what choosing a landing field needs."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

FT_PER_M = 1 / 0.3048
FIELDS = "name,icaoCode,altIdentifier,type,country,geometry,elevation,runways,private"
CACHE_VERSION = 1

# OpenAIP airport types with nowhere for an aeroplane to land:
# military heliport, civil heliport, closed, water.
UNUSABLE_TYPES = {4, 7, 8, 10}
# OpenAIP surface codes. Anything in neither set (grass, gravel, earth, unknown...) is unpaved.
PAVED = {0, 1, 5, 6, 7, 16, 17, 18, 19}  # asphalt, concrete, tar, brick, macadam, laminate, metal, mats
UNUSABLE_SURFACES = {4, 14, 15}  # water, ice, snow
UNSAFE_CONDITION = 3

_lock = threading.Lock()


def landing_length_ft(runway: dict) -> float:
    """The published landing distance, or the runway length when there is none."""
    declared = ((runway.get("declaredDistance") or {}).get("lda") or {}).get("value")
    length = ((runway.get("dimension") or {}).get("length") or {}).get("value")
    return (declared or length or 0) * FT_PER_M  # OpenAIP always gives metres


def reduce_airport(item: dict) -> dict | None:
    """Keep the useful parts of an OpenAIP airport, or None if nothing can land there."""
    elevation = (item.get("elevation") or {}).get("value")
    if item.get("type") in UNUSABLE_TYPES or elevation is None:
        return None
    paved = unpaved = 0.0
    for runway in item.get("runways") or []:
        surface = runway.get("surface") or {}
        kind = surface.get("mainComposite")
        if (runway.get("operations") != 0 or runway.get("takeOffOnly")
                or kind in UNUSABLE_SURFACES or surface.get("condition") == UNSAFE_CONDITION):
            continue
        if kind in PAVED:
            paved = max(paved, landing_length_ft(runway))
        else:
            unpaved = max(unpaved, landing_length_ft(runway))
    if not paved and not unpaved:
        return None
    lon, lat = item["geometry"]["coordinates"][:2]
    return {
        "ident": item.get("icaoCode") or item.get("altIdentifier") or "",
        "name": item.get("name") or "",
        "country": item.get("country") or "",
        "lat": lat, "lon": lon,
        "elev_ft": round(elevation * FT_PER_M),
        "paved_ft": int(paved), "unpaved_ft": int(unpaved),
        "private": bool(item.get("private")),
    }


def _read(path: Path, key: str) -> list[dict] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data[key] if data["version"] == CACHE_VERSION else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load(path: Path, max_age: float, fetch_page, write, reduce=reduce_airport, key: str = "airports"):
    """Generator that returns the airport list (or another list), yielding (pages done, pages) if it must download.

    fetch_page(n) returns one page of OpenAIP's list; write(path, bytes) saves a file; reduce(item)
    keeps what is needed of an item, or returns None to drop it.
    An out-of-date copy is used if a new one cannot be fetched.
    """
    with _lock:
        saved = _read(path, key)
        if saved and time.time() - path.stat().st_mtime < max_age:
            return saved
        try:
            yield 0, 1
            first = fetch_page(1)
            pages, items = first["totalPages"], list(first["items"])
            yield 1, pages
            pool = ThreadPoolExecutor(3)
            try:
                jobs = [pool.submit(fetch_page, n) for n in range(2, pages + 1)]
                for done, job in enumerate(as_completed(jobs), 2):
                    items += job.result()["items"]
                    yield done, pages
            finally:  # also reached when the user cancels
                pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            if saved:
                return saved
            raise
        unique = {item["_id"]: item for item in items}
        found = [a for a in map(reduce, unique.values()) if a]
        write(path, json.dumps({"version": CACHE_VERSION, key: found}).encode())
        return found
