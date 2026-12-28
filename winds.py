"""Winds aloft from Open-Meteo, and what they do to a glide.

A glide keeps its best glide airspeed, so from altitude H down to elevation E it covers
ratio x (H - E) through the air, in any direction. Meanwhile the air itself moves: the wind
at each height, times the time spent there, adds up to a drift D. A field at r (east, north)
is in reach if |r - D| <= ratio x (H - E).

The wind also changes from place to place. Along a straight glide to r, the wind at height h
is that above the start, plus the change per nm times the distance covered so far. That makes

    D = integral of w dh  +  [H x integral of w' dh - integral of h w' dh] r / (H - E)

so the area in reach is an ellipse, shifted downwind. The integrals are tabulated from the
ground up ("tables"), which makes every glide a matter of subtracting two rows.
"""

import math
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import requests

URL = "https://api.open-meteo.com/v1/forecast"
PRESSURES = (1000, 975, 950, 925, 900, 850, 800, 700, 600, 500, 400, 300, 250, 200)  # hPa, to about 39,000 ft
CACHE_SECONDS = 3600
MAX_NODES = 100  # forecast points in one calculation: Open-Meteo allows about 130 a minute
GRADIENT_NM = 30.0  # the change of wind from place to place is measured over this far each way
FT_PER_NM = 1852 / 0.3048

# Heights in ft at which the integrals are kept. They are close together near the ground,
# where the wind changes fastest and most glides end.
LEVELS = np.array([-2000, -1000, *range(0, 6000, 500), *range(6000, 20000, 1000), *range(20000, 60001, 2000)], float)
_FINE = np.arange(-2000, 60001, 100.0)

_cache: dict[tuple[float, float], tuple[float, datetime, dict]] = {}


class WeatherError(ValueError):
    """The forecast cannot be used. The message is shown to the user."""


def true_airspeed_factor(ft):
    """True over indicated airspeed, in the standard atmosphere."""
    ft = np.asarray(ft, float)
    density = np.where(ft < 36089, np.maximum(1 - 6.87535e-6 * ft, .1) ** 4.2561,
                       .29707 * np.exp(-(ft - 36089) / 20806))
    return 1 / np.sqrt(density)


def east_north(speed, direction):
    """A wind given as speed and the direction it blows from."""
    angle = np.radians(direction)
    return np.stack([-speed * np.sin(angle), -speed * np.cos(angle)], axis=-1)


def download(places: list[tuple[float, float]], start: datetime, end: datetime) -> list[dict]:
    """The hourly forecast for each (lat, lon), with both hours included."""
    names = ["wind_speed_10m", "wind_direction_10m"]
    names += [f"{name}_{p}hPa" for p in PRESSURES for name in ("wind_speed", "wind_direction", "geopotential_height")]
    try:
        response = requests.get(URL, timeout=30, params={
            "latitude": ",".join(f"{lat:g}" for lat, _ in places),
            "longitude": ",".join(f"{lon:g}" for _, lon in places),
            "hourly": ",".join(names), "wind_speed_unit": "kn", "timezone": "GMT",
            "start_hour": start.strftime("%Y-%m-%dT%H:%M"), "end_hour": end.strftime("%Y-%m-%dT%H:%M"),
        })
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        raise WeatherError("Could not get the wind forecast from Open-Meteo. Try again in a moment.") from error
    if response.status_code == 429:
        raise WeatherError("Open-Meteo's request limit was reached. Wait a minute and try again.")
    if not response.ok:
        if "out of allowed range" in str(data):
            raise WeatherError("There is no wind forecast for that departure time. Forecasts reach about two weeks ahead.")
        raise WeatherError("Open-Meteo could not provide the wind forecast.")
    return data if isinstance(data, list) else [data]


def fetch(places: list[tuple[float, float]], start: datetime, end: datetime) -> list[dict]:
    """Like download, but reuses what was fetched in the last hour."""
    def usable(place):
        saved = _cache.get(place)
        return saved and time.time() - saved[0] < CACHE_SECONDS and saved[1] <= start and saved[2] >= end

    missing = [p for p in places if not usable(p)]
    first, last = start - timedelta(hours=1), end + timedelta(hours=3)  # so small changes need no new data
    for i in range(0, len(missing), 50):
        part = missing[i:i + 50]
        try:
            found, span = download(part, first, last), (first, last)
        except WeatherError:  # the extra hours may be beyond the forecast
            found, span = download(part, start, end), (start, end)
        for place, item in zip(part, found, strict=True):
            _cache[place] = (time.time(), *span, item)
    return [_cache[p][3] for p in places]


def profile(item: dict, hour: datetime) -> np.ndarray:
    """(east, north) wind in kt at each height in _FINE, for one place and hour."""
    data = item["hourly"]
    try:
        i = data["time"].index(hour.strftime("%Y-%m-%dT%H:%M"))
    except ValueError:
        raise WeatherError("Open-Meteo's forecast does not cover the whole flight.") from None
    ground = (item.get("elevation") or 0) / .3048
    points = [(ground + 33, data["wind_speed_10m"][i], data["wind_direction_10m"][i])]  # 10 m up
    for p in PRESSURES:
        height = data[f"geopotential_height_{p}hPa"][i]
        # Pressure levels under the ground are made up by the model.
        if height is not None and height / .3048 > ground + 100:
            points.append((height / .3048, data[f"wind_speed_{p}hPa"][i], data[f"wind_direction_{p}hPa"][i]))
    points = sorted(p for p in points if None not in p)
    if len(points) < 3:
        raise WeatherError("Open-Meteo has no winds aloft for part of this route at that time.")
    height, speed, direction = np.array(points, float).T
    wind = east_north(speed, direction)
    return np.stack([np.interp(_FINE, height, wind[:, k]) for k in (0, 1)], axis=1)


class Forecast:
    """The wind over an area for some hours, on a regular grid of latitude and longitude."""

    def __init__(self, start: datetime, step: float, south: int, west: int, winds: np.ndarray):
        """winds[row, column, hour, height in _FINE] is (east, north) in kt, NaN where unknown.

        Row 0 is at latitude south x step, column 0 at longitude west x step.
        """
        self.start, self.step, self.south, self.west = start, step, south, west
        at = np.searchsorted(_FINE, LEVELS)
        self.winds = winds[:, :, :, at]
        # Time spent at a height is inversely proportional to true airspeed.
        moved = winds / true_airspeed_factor(_FINE)[:, None]
        moved = np.concatenate([moved, moved * (_FINE / 1000)[:, None]], axis=-1)
        pieces = (moved[..., 1:, :] + moved[..., :-1, :]) / 2 * 100
        self.integrals = np.concatenate([np.zeros_like(moved[..., :1, :]), np.cumsum(pieces, axis=-2)], axis=-2)[..., at, :]

    @classmethod
    def load(cls, lat: np.ndarray, lon: np.ndarray, reach_nm: float, start: datetime, end: datetime, fetch=fetch):
        """The forecast for everything within reach_nm of the given places (continuous longitudes)."""
        start = start.replace(minute=0, second=0, microsecond=0)
        hours = math.ceil((end - start).total_seconds() / 3600) + 1
        pad = (reach_nm + GRADIENT_NM + 3) / 60
        step = .5
        while True:
            cells = set()
            for a, o in set(zip(np.round(lat, 1).tolist(), np.round(lon, 1).tolist())):
                wide = pad / max(.05, math.cos(math.radians(min(89, abs(a) + pad))))
                rows = range(math.floor((a - pad - .05) / step), math.floor((a + pad + .05) / step) + 2)
                columns = range(math.floor((o - wide - .05) / step), math.floor((o + wide + .05) / step) + 2)
                cells |= {(r, c) for r in rows for c in columns if abs(r * step) <= 90}
            if len(cells) <= MAX_NODES:
                break
            step *= 2
        cells = sorted(cells)
        places = [(r * step, (c * step + 180) % 360 - 180) for r, c in cells]
        south, west = min(r for r, _ in cells), min(c for _, c in cells)
        shape = max(r for r, _ in cells) - south + 1, max(c for _, c in cells) - west + 1
        winds = np.full((*shape, hours, len(_FINE), 2), np.nan)
        for (r, c), item in zip(cells, fetch(places, start, start + timedelta(hours=hours - 1))):
            for h in range(hours):
                winds[r - south, c - west, h] = profile(item, start + timedelta(hours=h))
        return cls(start, step, south, west, winds)

    def _blend(self, values: np.ndarray, lat, lon, hours) -> np.ndarray:
        """Linear interpolation in place and time."""
        rows, columns, times = values.shape[:3]
        middle = (self.west + (columns - 1) / 2) * self.step
        lon = lon - 360 * np.round((lon - middle) / 360)
        y = np.clip(np.asarray(lat) / self.step - self.south, 0, rows - 1)
        x = np.clip(lon / self.step - self.west, 0, columns - 1)
        t = np.clip(hours, 0, times - 1)
        total = 0.0
        corners = []
        for position, size in ((y, rows), (x, columns), (t, times)):
            low = np.minimum(position.astype(int), max(0, size - 2))
            corners.append(((low, 1 - (position - low)), (np.minimum(low + 1, size - 1), position - low)))
        extra = (slice(None),) + (None,) * (values.ndim - 3)
        for row, a in corners[0]:
            for column, b in corners[1]:
                for hour, c in corners[2]:
                    total = total + values[row, column, hour] * (a * b * c)[extra]
        return total

    def wind_at(self, lat, lon, hours, altitude: float) -> np.ndarray:
        """(east, north) in kt at each place and time, all at one altitude."""
        k = int(np.clip(np.searchsorted(LEVELS, altitude) - 1, 0, len(LEVELS) - 2))
        t = np.clip((altitude - LEVELS[k]) / (LEVELS[k + 1] - LEVELS[k]), 0, 1)
        return self._blend(self.winds[..., k, :] * (1 - t) + self.winds[..., k + 1, :] * t,
                           np.asarray(lat, float), np.asarray(lon, float), np.asarray(hours, float))


class Flight:
    """When the aircraft is where, and how far the forecast wind carries it in a glide."""

    def __init__(self, forecast: Forecast, departure: datetime, cruise_kt: float, glide_kt: float,
                 altitude_ft: float = 5000):
        self.forecast = forecast
        self.cruise_kt, self.glide_kt = cruise_kt, glide_kt
        self.altitude_ft = altitude_ft  # only decides which wind sets the ground speed
        self.leaves = (departure - forecast.start).total_seconds() / 3600

    def _follow(self, samples, altitude_ft: float, slowest: float) -> tuple[np.ndarray, np.ndarray]:
        """(hours since the start of the forecast at each sample, ground speed in kt between them).

        Time is counted with at least the ground speed `slowest`. The speeds returned are the true
        ones, or 0 where the crosswind is too strong to hold the course.
        """
        lat, lon, nm = np.asarray(samples, float).T
        legs = np.diff(nm)
        a, b = np.radians(lat[:-1]), np.radians(lat[1:])
        turn = np.radians(np.diff(lon))
        course = np.arctan2(np.sin(turn) * np.cos(b), np.cos(a) * np.sin(b) - np.sin(a) * np.cos(b) * np.cos(turn))
        middle = (lat[:-1] + lat[1:]) / 2, (lon[:-1] + lon[1:]) / 2
        speed = np.full(len(legs), self.cruise_kt)
        for _ in range(6):  # the wind depends on the time and the time on the wind
            hours = self.leaves + np.concatenate([[0], np.cumsum(legs / np.maximum(speed, slowest))])
            east, north = self.forecast.wind_at(*middle, (hours[:-1] + hours[1:]) / 2, altitude_ft).T
            along = east * np.sin(course) + north * np.cos(course)
            across = east * np.cos(course) - north * np.sin(course)
            speed = np.where(np.abs(across) < self.cruise_kt,
                             np.sqrt(np.maximum(0, self.cruise_kt ** 2 - across ** 2)) + along, 0)
        return hours, speed

    def hours(self, samples) -> np.ndarray:
        """Hours since the start of the forecast at each (lat, lon, nm along) of a route.

        Used to pick the forecast for each place, so it always has an answer.
        """
        return self._follow(samples, self.altitude_ft, self.cruise_kt * MIN_GROUND_SPEED)[0]

    def minutes(self, samples, altitude_ft: float) -> np.ndarray | None:
        """Minutes since departure at each sample when cruising at an altitude.

        None if the wind there is too strong to fly the route, or to finish it within the forecast.
        """
        hours, speed = self._follow(samples, altitude_ft, 1.0)
        if speed.min() < 1 or hours[-1] > self.forecast.winds.shape[2] - 1:
            return None
        return (hours - hours[0]) * 60

    def tables(self, lat, lon, hours, ratio: float) -> np.ndarray:
        """[place, level, 10]: the integrals from the lowest level up, for a glide from each place.

        Columns: drift east and north in nm; its change per nm to the east (east, north) and to
        the north (east, north); and the same four with the height in thousands of ft inside.
        """
        lat, lon, hours = (np.asarray(v, float) for v in (lat, lon, hours))
        up = GRADIENT_NM / 60
        aside = up / np.maximum(.05, np.cos(np.radians(lat)))
        blend, values = self.forecast._blend, self.forecast.integrals
        here = blend(values, lat, lon, hours)[..., :2]
        to_east = (blend(values, lat, lon + aside, hours) - blend(values, lat, lon - aside, hours)) / (2 * GRADIENT_NM)
        to_north = (blend(values, lat + up, lon, hours) - blend(values, lat - up, lon, hours)) / (2 * GRADIENT_NM)
        found = np.concatenate([here, to_east[..., :2], to_north[..., :2], to_east[..., 2:], to_north[..., 2:]], axis=-1)
        return found * (ratio / self.glide_kt / FT_PER_NM)


MIN_GROUND_SPEED = .25  # average, as a part of the cruise speed: decides how many hours of forecast to get
TIMES_FT = range(0, 60_001, 1000)  # cruise altitudes that flight times are worked out for


def drift(change: np.ndarray, high, low, east, north) -> tuple[np.ndarray, np.ndarray]:
    """How far the wind carries a glide towards (east, north), given the change of its table row."""
    depth = np.maximum(high - low, 1e-6)
    result = []
    for k in (0, 1):
        per_east = (high * change[..., 2 + k] - 1000 * change[..., 6 + k]) / depth
        per_north = (high * change[..., 4 + k] - 1000 * change[..., 8 + k]) / depth
        result.append(change[..., k] + per_east * east + per_north * north)
    return result[0], result[1]


def strength(tables: np.ndarray, ratio: float) -> np.ndarray:
    """For each level, a limit on wind speed / airspeed anywhere below it, for ruling fields out."""
    rows = np.diff(tables, axis=1) / (np.diff(LEVELS) / FT_PER_NM * ratio)[:, None]
    here = np.hypot(rows[..., 0], rows[..., 1]).max(axis=0)
    change = np.hypot(np.hypot(rows[..., 2], rows[..., 3]), np.hypot(rows[..., 4], rows[..., 5])).max(axis=0)
    far = ratio * np.maximum(LEVELS[1:], 0) / FT_PER_NM * 1.5
    return np.maximum.accumulate(np.concatenate([[0], here + change * far]))


def glide_altitudes(tables: np.ndarray, start: np.ndarray, east: np.ndarray, north: np.ndarray,
                    elevation: np.ndarray, ratio: float, top: float = LEVELS[-1]) -> np.ndarray:
    """The lowest altitude in ft from which each glide reaches its field, infinite if above `top`.

    Glide i leaves from place start[i] in the tables, for a field at (east[i], north[i]) nm.
    """
    result = np.full(len(start), np.inf)
    count = min(len(LEVELS), int(np.searchsorted(LEVELS, top)) + 1)
    levels = LEVELS[:count]
    for i in range(0, len(start), 20_000):
        part = slice(i, i + 20_000)
        e, n, low, rows = east[part], north[part], elevation[part], tables[start[part], :count]
        each = np.arange(len(e))
        ground = table_rows(tables, start[part], low)

        def margin(high, row):
            """How much further the glide could go than it needs to, in nm."""
            dx, dy = drift(row - (ground if row.ndim == 2 else ground[:, None]), high,
                           *((low, e, n) if row.ndim == 2 else (low[:, None], e[:, None], n[:, None])))
            if row.ndim == 2:
                return ratio * (high - low) / FT_PER_NM - np.hypot(e - dx, n - dy)
            return ratio * (high - low[:, None]) / FT_PER_NM - np.hypot(e[:, None] - dx, n[:, None] - dy)

        enough = (margin(levels, rows) >= 0) & (levels > low[:, None])
        found = enough.any(axis=1)
        first = np.maximum(enough.argmax(axis=1), 1)
        above, below = rows[each, first], rows[each, first - 1]
        bottom, height = levels[first - 1], levels[first] - levels[first - 1]
        lower, upper = np.maximum(bottom, low), levels[first].copy()
        for _ in range(18):
            middle = (lower + upper) / 2
            share = ((middle - bottom) / height)[:, None]
            good = margin(middle, below * (1 - share) + above * share) >= 0
            upper = np.where(good, middle, upper)
            lower = np.where(good, lower, middle)
        result[part] = np.where(found, upper, np.inf)
    return np.where(result <= top, result, np.inf)


def table_rows(tables: np.ndarray, start: np.ndarray, ft: np.ndarray) -> np.ndarray:
    """The table row of each place at its own altitude."""
    k = np.clip(np.searchsorted(LEVELS, ft, side="right") - 1, 0, len(LEVELS) - 2)
    t = ((ft - LEVELS[k]) / (LEVELS[k + 1] - LEVELS[k]))[:, None]
    return tables[start, k] * (1 - t) + tables[start, k + 1] * t


def in_reach(tables, start, east, north, elevation, ratio: float, altitude) -> np.ndarray:
    """Whether each glide reaches its field from the given altitude."""
    change = table_rows(tables, start, altitude) - table_rows(tables, start, elevation)
    dx, dy = drift(change, altitude, elevation, east, north)
    return ratio * (altitude - elevation) / FT_PER_NM >= np.hypot(east - dx, north - dy)


def flight_hours(length_nm: float, cruise_kt: float) -> float:
    """The longest a route can take, with the strongest headwind that is allowed for."""
    return length_nm / (cruise_kt * MIN_GROUND_SPEED)


def parse_departure(text) -> datetime:
    """A departure time sent by the page, in UTC."""
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        raise WeatherError("Enter the departure date and time.") from None
    if when < datetime.now(timezone.utc) - timedelta(days=1):
        raise WeatherError("That departure time has passed. Enter a new one.")
    return when
