"""Downloads lists from OpenAIP's Core API, for build_site.py."""

import os
import tempfile
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

import airports
import airspace

load_dotenv(Path(__file__).resolve().parent / ".env")

API_KEY = os.environ.get("OPENAIP_API_KEY", "").strip()
CORE_API = "https://api.core.openaip.net/api"
WAYPOINT_FIELDS = "name,icaoCode,altIdentifier,identifier,type,country,geometry,magneticDeclination"

http = requests.Session()  # reuses connections


class DownloadFailed(Exception):
    """The message is for whoever runs the build."""


def write_atomic(path: Path, data: bytes) -> None:
    """Write via a temp file, so that an interrupted build never leaves half a file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except OSError:
        # Keeping a copy is best effort (e.g. Windows may have the target file open).
        Path(tmp).unlink(missing_ok=True)


def fetch_page(path: str, number: int, **params) -> dict:
    """One page of a whole OpenAIP list, retrying brief failures."""
    if not API_KEY:
        raise DownloadFailed("Downloading OpenAIP's data needs OPENAIP_API_KEY. Copy .env.example to .env and add your key.")
    for attempt in range(3):
        try:
            response = http.get(
                f"{CORE_API}/{path}",
                params={"limit": 1000, "page": number, "sortBy": "_id", **params},
                headers={"x-openaip-api-key": API_KEY},
                timeout=60,
            )
            if response.status_code in (401, 403):
                raise DownloadFailed("OpenAIP rejected the API key.")
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError):
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    raise DownloadFailed(f"Could not download the list of {path} from OpenAIP. Try again in a moment.")


def fetch_airport_page(number: int) -> dict:
    return fetch_page("airports", number, fields=airports.FIELDS)


def fetch_class_b_page(number: int) -> dict:
    return fetch_page("airspaces", number, fields=airspace.FIELDS, icaoClass=airspace.CLASS_B)
