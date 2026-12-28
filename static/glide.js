"use strict";
// Aircraft and safe-path steps, the calculation, and the glide ring that follows the cursor.
// Expects the Leaflet map as a global `map`. flightplan.js announces plans with "planchange".
{
  const AIRCRAFT_KEY = "glide-planner-aircraft";
  const FIELD_COLOR = "#1a7f37";
  const FT_PER_NM = 1852 / 0.3048;
  const SAFE_COLOR = "#1d5fa8";
  const SHORT_COLOR = "#c0483d";
  const TAPES = { // drawn in this order, so red ends up on top
    tight: { dark: "#b08d57", light: "#f7e7bd" }, // the cruise altitude is only just enough
    short: { dark: SHORT_COLOR, light: "#fbdcd6" }, // it is too low to reach a landing field
  };
  const TIGHT_SHARE = 0.1; // "only just" means within the top tenth of the cruise altitude
  const TAPE_PX = 12, STRIPE_PX = 6; // width of the tape, and of each stripe on it
  const WIND_CREDIT = 'Wind forecast by <a href="https://open-meteo.com">Open-Meteo</a> (CC BY 4.0)';
  const HOVER_PX = 30; // how close the cursor must be to the path
  const request = window.glideBackend ?? window.fetch; // the static site has no server, see web/engine.js
  const $ = (id) => document.getElementById(id);
  const form = $("aircraft-form"), button = $("glide-run"), bar = $("glide-bar");
  const inputs = {
    glide_ratio: $("glide-ratio"), landing_ft: $("landing-ft"), safety_percent: $("safety-percent"),
    minimum_ft: $("minimum-ft"), corridor_nm: $("corridor-nm"), corrections: $("corrections"), extra_percent: $("extra-percent"),
  };
  const unpaved = $("unpaved-ok"), avoidB = $("avoid-b"), showGrid = $("show-grid");
  const useWeather = $("use-weather"), departure = $("departure");
  const speeds = { cruise_kt: $("cruise-kt"), glide_kt: $("glide-kt") };
  const corridorLayer = L.layerGroup().addTo(map);
  const pathLayer = L.layerGroup().addTo(map);
  const tapeLayer = L.layerGroup().addTo(map);
  const turnLayer = L.layerGroup().addTo(map);
  const fieldLayer = L.layerGroup().addTo(map);
  const gridLayer = L.layerGroup();
  const gridCanvas = L.canvas(); // thousands of points are too many for SVG

  // Leaflet rounds the points of a line to whole pixels, which visibly bends shapes as small as
  // the tape. These lines and polygons keep the fractions.
  const exact = {
    _projectLatlngs(places, result, bounds) {
      if (!(places[0] instanceof L.LatLng)) {
        for (const part of places) this._projectLatlngs(part, result, bounds);
        return;
      }
      const origin = this._map.getPixelOrigin();
      const points = places.map((place) => this._map.project(place).subtract(origin));
      points.forEach((point) => bounds.extend(point));
      result.push(points);
    },
  };
  const ExactLine = L.Polyline.extend(exact), ExactPolygon = L.Polygon.extend(exact);

  let plan = null;
  let tapes = []; // the marked parts of the path: [{ parts, stripes }]
  let cruise = null; // the altitude chosen with the slider, and the field for each stretch: { ft, assigned, reached }
  let result = null; // the path the cursor follows: the safe one, or the nominal one if there is none
  let paths = {}; // both calculated paths, as { safe, nominal }
  let running = null; // AbortController of the calculation in progress
  const feet = (value) => Math.round(value).toLocaleString("en-US");
  const duration = (minutes) => `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, "0")} min`;
  const label = (airport) => airport.ident || airport.name || "Unnamed field";

  // --- Corridor ---
  let corridorRequest = null;
  async function drawCorridor() {
    corridorRequest?.abort();
    const width = inputs.corridor_nm;
    if (!plan || !width.checkValidity()) { corridorLayer.clearLayers(); return; }
    const controller = corridorRequest = new AbortController();
    try {
      const response = await request("/api/corridor", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify({ points: plan.waypoints.map((w) => [w.lat, w.lon]), corridor_nm: width.valueAsNumber }),
      });
      if (!response.ok) throw new Error("The corridor could not be drawn.");
      const { areas, outline } = await response.json();
      if (controller !== corridorRequest) return;
      corridorLayer.clearLayers();
      // One shape for all legs, so that overlaps at the waypoints are not shaded twice.
      const fill = L.polygon(areas.map((ring) => [ring]), {
        stroke: false, fillColor: SAFE_COLOR, fillOpacity: 0.12, fillRule: "nonzero", interactive: false,
      }).addTo(corridorLayer);
      const edge = L.polyline(outline, { color: SAFE_COLOR, weight: 2, opacity: 0.8, dashArray: "8 6", interactive: false })
        .addTo(corridorLayer);
      edge.bringToBack(); // under the route and markers
      fill.bringToBack();
    } catch {
      if (controller === corridorRequest) corridorLayer.clearLayers(); // never show an outdated corridor
    }
  }

  // --- Cursor preview ---
  const pathDot = L.circleMarker([0, 0], { radius: 6, color: "#fff", weight: 2, fillColor: "#111", fillOpacity: 1, interactive: false });
  const ring = L.polygon([], { smoothFactor: 0, color: FIELD_COLOR, weight: 2, fillOpacity: 0.08, interactive: false });
  const glideLine = L.polyline([], { color: "#111", weight: 3, dashArray: "7 7", interactive: false });
  const preview = L.layerGroup([ring, glideLine, pathDot]);
  const previewText = document.createElement("span");
  pathDot.bindTooltip(previewText, { permanent: true, direction: "top", offset: [0, -8], className: "glide-tip" });
  let pixels = null; // the path in pixels at the current zoom: { zoom, points }

  function hidePreview() {
    preview.remove();
  }

  // The closest place on the path: { i, t, px } is a fraction t along stretch i.
  function nearestOnPath(latlng) {
    const zoom = map.getZoom();
    if (!pixels || pixels.zoom !== zoom) {
      pixels = { zoom, points: result.samples.map(([lat, lon]) => map.project([lat, lon], zoom)) };
    }
    const cursor = map.project(latlng, zoom), points = pixels.points;
    let best = { px: Infinity };
    for (let i = 0; i + 1 < points.length; i++) {
      const a = points[i], b = points[i + 1];
      const dx = b.x - a.x, dy = b.y - a.y;
      const length = dx * dx + dy * dy;
      const t = length ? Math.min(1, Math.max(0, ((cursor.x - a.x) * dx + (cursor.y - a.y) * dy) / length)) : 0;
      const px = Math.hypot(cursor.x - a.x - t * dx, cursor.y - a.y - t * dy);
      if (px < best.px) best = { i, t, px };
    }
    return best;
  }

  // Fields belong to the middle of each stretch; blend their elevations so the ring grows smoothly.
  function smoothElevation(i, along) {
    const { samples } = result, { assigned } = cruise;
    const elevation = (k) => result.airports[assigned[k]].elev_ft;
    const middle = (k) => (samples[k][2] + samples[k + 1][2]) / 2;
    const other = Math.min(assigned.length - 1, Math.max(0, along < middle(i) ? i - 1 : i + 1));
    if (other === i) return elevation(i);
    const t = (along - middle(i)) / (middle(other) - middle(i));
    return elevation(i) + t * (elevation(other) - elevation(i));
  }

  // --- Glides in the wind (see winds.py for the reasoning) ---
  // A row of the wind table a fraction t along stretch i, at some altitude.
  function windRow(i, t, ft) {
    const { levels, tables } = result.wind;
    let k = levels.findIndex((level) => level > ft) - 1;
    if (k < 0) k = ft < levels[0] ? 0 : levels.length - 2;
    const up = Math.min(1, Math.max(0, (ft - levels[k]) / (levels[k + 1] - levels[k])));
    const a = tables[i], b = tables[i + 1];
    return Array.from({ length: 10 }, (_, c) => {
      const at = (table) => table[10 * k + c] + up * (table[10 * k + 10 + c] - table[10 * k + c]);
      return at(a) + t * (at(b) - at(a));
    });
  }

  // The drift in nm of a glide between two altitudes: a fixed part, and a part that grows with
  // the distance glided [east, north] because the wind differs from place to place.
  function driftOf(i, t, high, low) {
    if (!result.wind) return { fixed: [0, 0], matrix: [0, 0, 0, 0] };
    const top = windRow(i, t, high), bottom = windRow(i, t, low), depth = Math.max(1e-6, high - low);
    const change = (c) => top[c] - bottom[c];
    const grow = (c) => (high * change(c) - 1000 * change(c + 4)) / depth;
    return { fixed: [change(0), change(1)], matrix: [grow(2), grow(4), grow(3), grow(5)] };
  }

  // How far a glide has to go through the air, in nm, to cover [east, north] over the ground.
  function airDistance([east, north], { fixed, matrix: [a, b, c, d] }) {
    return Math.hypot(east - fixed[0] - a * east - b * north, north - fixed[1] - c * east - d * north);
  }

  // [east, north] in nm from one place to another.
  function offsetTo(here, lat, lng) {
    const rad = Math.PI / 180, a = here.lat * rad, b = lat * rad, turn = (lng - here.lng) * rad;
    const course = Math.atan2(Math.sin(turn) * Math.cos(b), Math.cos(a) * Math.sin(b) - Math.sin(a) * Math.cos(b) * Math.cos(turn));
    const nm = map.distance(here, [lat, lng]) / 1852;
    return [nm * Math.sin(course), nm * Math.cos(course)];
  }

  function placeAt(here, east, north) {
    const rad = Math.PI / 180, arc = Math.hypot(east, north) * 1852 / 6371000, course = Math.atan2(east, north), a = here.lat * rad;
    const b = Math.asin(Math.sin(a) * Math.cos(arc) + Math.cos(a) * Math.sin(arc) * Math.cos(course));
    const turn = Math.atan2(Math.sin(course) * Math.sin(arc) * Math.cos(a), Math.cos(arc) - Math.sin(a) * Math.sin(b));
    return [b / rad, here.lng + turn / rad];
  }

  // The outline of everything within reach: a circle in still air, an ellipse shifted downwind otherwise.
  function reachOutline(here, { fixed, matrix: [a, b, c, d] }, airNm) {
    const size = (1 - a) * (1 - d) - b * c;
    return Array.from({ length: 90 }, (_, k) => {
      const angle = k * Math.PI / 45;
      const x = fixed[0] + airNm * Math.sin(angle), y = fixed[1] + airNm * Math.cos(angle);
      return placeAt(here, ((1 - d) * x + b * y) / size, (c * x + (1 - a) * y) / size);
    });
  }

  // The lowest altitude from which a field can be reached from a place on stretch i.
  function altitudeFor(here, i, t, airport) {
    const way = offsetTo(here, airport.lat, airport.lng);
    const perNm = FT_PER_NM / result.safe_ratio;
    if (!result.wind) return airport.elev_ft + Math.hypot(...way) * perNm;
    const enough = (ft) => (ft - airport.elev_ft) / perNm >= airDistance(way, driftOf(i, t, ft, airport.elev_ft));
    const { levels } = result.wind;
    const k = levels.findIndex((level) => level > airport.elev_ft && enough(level));
    if (k < 0) return Infinity;
    let low = Math.max(airport.elev_ft, levels[k - 1]), high = levels[k];
    while (high - low > 0.1) {
      const middle = (low + high) / 2;
      if (enough(middle)) high = middle; else low = middle;
    }
    return high;
  }

  // The lowest altitude that keeps a landing field in reach at a place on stretch i, and that field.
  function lowestSafe(here, i, t) {
    let best = { ft: Infinity };
    for (const options of result.choices.slice(Math.max(0, i - 1), i + 2)) {
      for (const [index] of options) {
        const airport = result.airports[index];
        const ft = altitudeFor(here, i, t, airport);
        if (ft < best.ft) best = { ft, airport };
      }
    }
    return best;
  }

  function showPreview(event) {
    if (!result) return;
    const { i, t, px } = nearestOnPath(event.latlng);
    if (!(px <= HOVER_PX)) { hidePreview(); return; }
    const a = result.samples[i], b = result.samples[i + 1];
    const [lat, lon, along] = a.map((v, k) => v + t * (b[k] - v));
    const here = L.latLng(lat, lon), lowest = lowestSafe(here, i, t);
    const reached = cruise.reached[i], short = !reached && lowest.ft > cruise.ft;
    const airport = reached ? result.airports[cruise.assigned[i]] : lowest.airport;
    const there = L.latLng(airport.lat, airport.lng);
    const nm = map.distance(here, there) / 1852;

    pathDot.setLatLng(here);
    glideLine.setLatLngs([here, there]);
    // Never let blending draw the ring short of a field in reach, or up to one that is not.
    const elevation = Math.min(cruise.ft, reached ? smoothElevation(i, along) : airport.elev_ft);
    const drift = driftOf(i, t, cruise.ft, elevation);
    const range = (cruise.ft - elevation) * result.safe_ratio / FT_PER_NM;
    const way = airDistance(offsetTo(here, airport.lat, airport.lng), drift);
    ring.setLatLngs(reachOutline(here, drift, short ? Math.min(range, way) : Math.max(range, way)));
    ring.setStyle({ color: short ? SHORT_COLOR : FIELD_COLOR });
    glideLine.setStyle({ color: short ? SHORT_COLOR : "#111" });
    previewText.textContent =
      `${label(airport)}, ${nm.toFixed(1)} nm\nMinimum glide altitude ${feet(Math.ceil(lowest.ft))} ft\n${along.toFixed(1)} nm along`;
    // Beside the dialog, put the label on the right so the dialog does not cover it.
    const dialog = $("plan"), tip = pathDot.getTooltip();
    const edge = dialog.open ? dialog.offsetLeft + dialog.offsetWidth : 0;
    const beside = map.latLngToContainerPoint(here).x - edge < 100;
    tip.options.direction = beside ? "right" : "top";
    tip.options.offset = beside ? [8, 0] : [0, -8];
    preview.addTo(map);
    tip.update();
  }
  map.on("mousemove", showPreview);
  map.on("mouseout zoomstart", hidePreview);

  // --- Results ---
  function clearResult() {
    if (result?.wind) map.attributionControl.removeAttribution(WIND_CREDIT);
    result = null;
    pixels = null;
    tapes = [];
    cruise = null;
    tapeLayer.clearLayers();
    turnLayer.clearLayers();
    hidePreview();
    fieldLayer.clearLayers();
    pathLayer.clearLayers();
    gridLayer.clearLayers();
    $("glide-result").hidden = true;
  }

  function describe(airport) {
    const runway = `${feet(airport.runway_ft)} ft ${airport.surface}`;
    return [airport.name, `elev ${feet(airport.elev_ft)} ft`, runway, airport.private && "private"]
      .filter(Boolean).join(", ");
  }

  // The part of a path between two distances, as [lat, lon] points.
  function slicePath({ samples }, from, to) {
    const at = (nm) => {
      const i = Math.max(1, samples.findIndex((s) => s[2] >= nm - 1e-9));
      const a = samples[i - 1], b = samples[i], t = (nm - a[2]) / (b[2] - a[2]);
      return [a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])];
    };
    return [at(from), ...samples.filter((s) => s[2] > from && s[2] < to).map(([lat, lon]) => [lat, lon]), at(to)];
  }

  // The diagonal stripes on the tape. They have a fixed size on screen, so they are made again
  // whenever the map moves, and only where they can be seen.
  function drawStripes() {
    const zoom = map.getZoom(), half = TAPE_PX / 2;
    const view = map.getPixelBounds(), pad = L.point(200, 200);
    const visible = L.bounds(view.min.subtract(pad), view.max.add(pad));
    // Each stripe is built from rows across the tape. Trimming every row to the tape's rounded
    // outline keeps the slant the same right up to the ends.
    const rows = Array.from({ length: 13 }, (_, k) => half * (k / 6 - 1));
    for (const tape of tapes) {
      tape.stripes.setLatLngs(tape.parts.flatMap(stripesOn));
    }

    function stripesOn(part) {
      const stripes = [];
      const points = part.map((place) => map.project(place, zoom));
      const along = [0];
      for (let i = 1; i < points.length; i++) along.push(along[i - 1] + points[i].distanceTo(points[i - 1]));
      const length = along[along.length - 1];
      let i = 1;
      // The place `d` along the tape and `side` pixels to the side of its middle. Before the
      // start and after the end, the tape carries on straight.
      const corner = (d, side) => {
        while (i < points.length - 1 && along[i] < d) i++;
        while (i > 1 && along[i - 1] > d) i--;
        const a = points[i - 1], b = points[i], size = along[i] - along[i - 1] || 1;
        const x = (b.x - a.x) / size, y = (b.y - a.y) / size, t = d - along[i - 1];
        return L.point(a.x + x * t - y * side, a.y + y * t + x * side);
      };
      for (let start = -2 * half; start < length + 2 * half; start += 2 * STRIPE_PX) {
        if (!visible.contains(corner(start, 0))) continue;
        const left = [], right = [];
        for (const side of rows) {
          const cap = Math.sqrt(half * half - side * side); // how far the rounded end reaches here
          const from = Math.max(start + side, -cap), to = Math.min(start + side + STRIPE_PX, length + cap);
          if (from >= to) continue;
          left.push(corner(from, side));
          right.unshift(corner(to, side));
        }
        if (left.length > 1) stripes.push([[...left, ...right].map((p) => map.unproject(p, zoom))]);
      }
      return stripes;
    }
  }
  map.on("moveend", drawStripes); // also fires after zooming

  function drawSafePath(path) {
    const line = (color, weight) => new ExactLine(path.samples.map(([lat, lon]) => [lat, lon]),
      { color, weight, opacity: 0.9, interactive: false }).addTo(pathLayer);
    line("#fff", 8);
    line(SAFE_COLOR, 4);
    path.turns.forEach(([lat, lon], index) => {
      const near = path.samples.find((s) => Math.abs(s[0] - lat) < 1e-6 && Math.abs((s[1] - lon) % 360) < 1e-6);
      const tip = document.createElement("span");
      tip.textContent = `Course correction ${index + 1}: ${lat.toFixed(4)}, ${lon.toFixed(4)}`;
      L.circleMarker([lat, near ? near[1] : lon], { radius: 6, color: SAFE_COLOR, weight: 3, fillColor: "#fff", fillOpacity: 1 })
        .bindTooltip(tip, { direction: "top", offset: [0, -8] })
        .addTo(turnLayer);
    });
  }

  // The parts of the path where the altitude is too low or only just enough: [{ kind, from, to }].
  function troubleSpots({ samples, local_ft: local, choices }, ft) {
    const levels = [ft * (1 - TIGHT_SHARE), ft], spots = [];
    for (let i = 0; i + 1 < samples.length; i++) {
      const a = local[i], b = local[i + 1];
      // Both ends can be fine while the middle is not, when they rely on different fields.
      const hidden = Math.max(a, b) <= ft && !(choices[i][0][1] <= ft);
      const cuts = [0, ...levels.map((level) => (level - a) / (b - a)).filter((t) => t > 0 && t < 1).sort((p, q) => p - q), 1];
      for (let k = 0; k + 1 < cuts.length; k++) {
        const middle = a + (b - a) * (cuts[k] + cuts[k + 1]) / 2;
        const kind = hidden || middle > ft ? "short" : middle > levels[0] ? "tight" : null;
        if (!kind) continue;
        const at = (t) => samples[i][2] + t * (samples[i + 1][2] - samples[i][2]);
        const from = at(cuts[k]), to = at(cuts[k + 1]), last = spots[spots.length - 1];
        if (last && last.kind === kind && from - last.to < 1e-6) last.to = to;
        else spots.push({ kind, from, to });
      }
    }
    return spots;
  }

  // Minutes since departure at each sample of a path when cruising at an altitude. Null if the
  // wind there is too strong to fly it.
  function clockAt(path, ft) {
    if (!path.wind) return path.samples.map((sample) => 60 * sample[2] / paths.cruiseKt);
    const { times_ft: levels, minutes } = path.wind;
    const k = Math.max(0, Math.min(levels.length - 2, levels.findLastIndex((level) => level <= ft)));
    const t = (ft - levels[k]) / (levels[k + 1] - levels[k]);
    const [low, high] = [minutes[k], minutes[k + 1]];
    if (!low && t < 1 || !high && t > 0) return null;
    return (low || high).map((_, i) => (low ? low[i] * (1 - t) : 0) + (high ? high[i] * t : 0));
  }

  const timeEnRoute = (path, ft) => {
    const clock = path && clockAt(path, ft);
    return clock ? duration(Math.round(clock.at(-1))) : "–";
  };

  // Share of the flying time on a path with no landing field in reach at a cruise altitude.
  function timeWithout(path, ft) {
    const clock = path && clockAt(path, ft);
    if (!clock) return "–";
    const { samples } = path;
    const at = (nm) => {
      const i = Math.max(1, samples.findIndex((sample) => sample[2] >= nm - 1e-9));
      const from = samples[i - 1][2], span = samples[i][2] - from;
      return clock[i - 1] + (span ? (nm - from) / span : 0) * (clock[i] - clock[i - 1]);
    };
    const without = troubleSpots(path, ft + 0.05).filter(({ kind }) => kind === "short")
      .reduce((sum, { from, to }) => sum + at(to) - at(from), 0);
    const percent = 100 * without / clock[clock.length - 1];
    const text = percent > 0 && percent < 0.1 ? "<0.1%" : `${percent.toFixed(percent ? 1 : 0)}%`;
    return without ? `${text} (${without < 1 ? "<1" : without.toFixed(0)} min)` : text;
  }

  function drawTape(spots) {
    tapeLayer.clearLayers();
    tapes = [];
    for (const [kind, { dark, light }] of Object.entries(TAPES)) {
      const parts = spots.filter((spot) => spot.kind === kind).map(({ from, to }) => slicePath(result, from, to));
      if (!parts.length) continue;
      for (const [color, weight] of [[dark, TAPE_PX + 3], [light, TAPE_PX]]) {
        new ExactLine(parts, { color, weight, opacity: 1, lineCap: "round", smoothFactor: 0, interactive: false }).addTo(tapeLayer);
      }
      const stripes = new ExactPolygon([], { stroke: false, fillColor: dark, fillOpacity: 1, smoothFactor: 0, interactive: false })
        .addTo(tapeLayer);
      tapes.push({ parts, stripes });
    }
    drawStripes();
    turnLayer.eachLayer((turn) => turn.bringToFront());
  }

  // Everything that depends on the cruise altitude: markings, landing fields and the glide ring.
  function setCruise(ft) {
    const { samples, choices, airports } = result;
    hidePreview();
    // The nearest field in reach needs the most altitude. With none, take the one that needs the least.
    const best = choices.map((options) => options.findLast(([, needed]) => needed <= ft + 0.05));
    cruise = {
      ft,
      reached: best.map(Boolean),
      assigned: best.map((choice, i) => (choice || choices[i][0])[0]),
    };
    $("cruise-value").textContent = `${feet(ft)} ft`;

    const spots = troubleSpots(result, ft + 0.05);
    drawTape(spots);
    const share = (kind) => {
      const nm = spots.reduce((sum, spot) => sum + (spot.kind === kind ? spot.to - spot.from : 0), 0);
      return nm ? `${nm.toFixed(1)} nm (${(100 * nm / result.length_nm).toFixed(0)}%)` : "none of the path";
    };
    $("time-safe").textContent = timeEnRoute(paths.safe, ft);
    $("time-nominal").textContent = timeEnRoute(paths.nominal, ft);
    $("too-windy").hidden = [paths.safe, paths.nominal].every((path) => !path || clockAt(path, ft));
    $("gap-safe").textContent = timeWithout(paths.safe, ft);
    $("gap-nominal").textContent = timeWithout(paths.nominal, ft);
    $("short-text").textContent = `Too low to reach a landing field: ${share("short")}.`;
    $("tight-text").textContent =
      `Needs more than ${feet(ft * (1 - TIGHT_SHARE))} ft, the top 10% of this altitude: ${share("tight")}.`;

    fieldLayer.clearLayers();
    for (const index of new Set(cruise.assigned.filter((_, i) => cruise.reached[i]))) {
      const airport = airports[index], tip = document.createElement("span");
      tip.textContent = `${label(airport)}: ${describe(airport)}`;
      L.circleMarker([airport.lat, airport.lng], { radius: 8, color: "#fff", weight: 2, fillColor: FIELD_COLOR, fillOpacity: 1 })
        .bindTooltip(tip, { direction: "top", offset: [0, -8] })
        .addTo(fieldLayer);
    }

    const rows = [];
    cruise.assigned.forEach((airport, i) => {
      const reached = cruise.reached[i], last = rows[rows.length - 1];
      if (last && last.reached === reached && (!reached || last.airport === airport)) {
        last.to = samples[i + 1][2];
        last.needed = Math.max(last.needed, choices[i][0][1]);
      } else {
        rows.push({ airport, reached, from: samples[i][2], to: samples[i + 1][2], needed: choices[i][0][1] });
      }
    });
    $("glide-fields").replaceChildren(...rows.map((span) => {
      const row = document.createElement("tr"), range = row.insertCell();
      range.className = "range";
      range.textContent = `${span.from.toFixed(0)}–${span.to.toFixed(0)}`;
      const ident = document.createElement("strong"), detail = document.createElement("small");
      ident.textContent = span.reached ? label(airports[span.airport]) : "None in reach";
      ident.classList.toggle("none", !span.reached);
      detail.textContent = span.reached ? describe(airports[span.airport]) : `needs ${feet(Math.ceil(span.needed))} ft`;
      row.insertCell().append(ident, " ", detail);
      return row;
    }));
  }

  function drawGrid(nodes, middle) {
    for (const [lat, lon] of nodes) {
      L.circleMarker([lat, lon + 360 * Math.round((middle - lon) / 360)], {
        renderer: gridCanvas, radius: 2, stroke: false, fillColor: "#111", fillOpacity: 0.7, interactive: false,
      }).addTo(gridLayer);
    }
  }

  function showComparison({ nominal, safe }) {
    const rows = [
      ["Minimum cruise altitude", (p) => `${feet(p.altitude_ft)} ft`],
      [`Time without a landing field at ${feet(result.altitude_ft)} ft`, (p) => timeWithout(p, result.altitude_ft)],
      ["Average altitude needed", (p) => `${feet(p.average_ft)} ft`],
      ["Distance", (p) => `${p.length_nm.toFixed(1)} nm`],
      [`Time en route at ${feet(result.altitude_ft)} ft`, (p) => timeEnRoute(p, result.altitude_ft)],
      ["Added course corrections", (p) => String(p.turns.length)],
    ];
    $("glide-compare").tBodies[0].replaceChildren(...rows.map(([name, value]) => {
      const row = document.createElement("tr");
      row.insertCell().textContent = name;
      for (const path of [safe, nominal]) {
        const cell = row.insertCell();
        cell.className = "num";
        cell.textContent = path ? value(path) : "–";
      }
      return row;
    }));
  }

  // What the safe path costs, with both paths flown at the suggested altitude.
  function showAdded({ nominal, safe }) {
    const callout = $("added-time");
    callout.hidden = !(safe && nominal);
    if (callout.hidden) return;
    const signed = (value, digits) => {
      const text = Math.abs(value).toFixed(digits);
      return `${+text === 0 ? "" : value < 0 ? "−" : "+"}${text}`;
    };
    const [big, small] = callout.children, clocks = [safe, nominal].map((path) => clockAt(path, result.altitude_ft));
    if (clocks.every(Boolean)) {
      const [mine, total] = clocks.map((clock) => clock.at(-1));
      big.textContent = `${signed(mine - total, 0)} min (${signed(100 * (mine - total) / total, 1)}%) flight time`;
    } else {
      big.textContent = "Too windy to fly at this altitude";
    }
    small.textContent = `${signed(safe.length_nm - nominal.length_nm, 1)} nm compared with the nominal path`;
  }

  function showResult(data, cruiseKt) {
    paths = { ...data, cruiseKt };
    result = data.safe || data.nominal;
    if (data.safe) drawSafePath(data.safe);
    drawGrid(data.grid, result.samples[0][1]);
    showComparison(data);
    showAdded(data);
    $("path-export").hidden = !data.safe;
    $("glide-which").textContent = data.safe ? " on the safe path" : " on the nominal path";
    $("glide-notes").replaceChildren(...data.notes.map((text) => {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    $("glide-notes").hidden = !data.notes.length;
    const { wind } = result;
    $("wind-row").hidden = !wind;
    $("assumed-wind").textContent = wind ? "the forecast winds" : "still air";
    if (wind) {
      map.attributionControl.addAttribution(WIND_CREDIT);
      const clock = clockAt(result, result.altitude_ft);
      const arrival = clock && new Date(new Date(departure.value).getTime() + clock.at(-1) * 60000);
      $("wind-text").textContent = `Forecast wind at ${feet(result.altitude_ft)} ft along the path: ` +
        `${wind.from_kt}–${wind.to_kt} kt.` +
        (arrival ? ` Arrival about ${arrival.toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}.` : "");
    }
    // Put each field on the same copy of the world as the part of the path that uses it.
    result.choices.forEach((options, i) => options.forEach(([index]) => {
      const airport = result.airports[index];
      airport.lng ??= airport.lon + 360 * Math.round((result.samples[i][1] - airport.lon) / 360);
    }));

    $("glide-altitude").textContent = `${feet(result.altitude_ft)} ft MSL`;
    const { limit } = result;
    $("glide-limit").textContent = (limit.by_floor
      ? `Set by your minimum flight plan altitude. Landing fields alone would need ${feet(limit.needed_ft)} ft. `
      : `Set by the point ${limit.at_nm.toFixed(0)} nm along the path, where ` +
        `${label(result.airports[limit.airport])} is ${limit.distance_nm.toFixed(1)} nm away. `) +
      `Uses a glide ratio of ${+result.safe_ratio.toFixed(2)}:1 after the safety factor.`;
    // The slider runs from the minimum flight plan altitude to well above what is needed.
    const slider = $("cruise-ft"), least = Math.floor(inputs.minimum_ft.valueAsNumber / 100) * 100;
    slider.min = least;
    slider.max = Math.min(60000, Math.max(least + 1000, Math.ceil(result.altitude_ft * 1.25 / 500) * 500));
    slider.value = result.altitude_ft;
    setCruise(result.altitude_ft);
    $("glide-result").hidden = false;
    $("glide-result").scrollIntoView({ block: "nearest" });
  }

  // --- Export ---
  const FPL_TYPES = { airport: "AIRPORT", vor: "VOR", ndb: "NDB", fix: "INT" };

  // The plan's waypoints and the course corrections of a path, in the order they are flown.
  function pathPoints({ samples, turns }) {
    const waypoints = [...plan.waypoints], corrections = turns.map(([lat, lon]) => ({ lat, lon, ident: "", kind: "user" }));
    const points = [];
    const isAt = (p, [lat, lon]) => p && Math.abs(p.lat - lat) < 1e-6 && Math.abs(Math.sin((p.lon - lon) * Math.PI / 360)) < 1e-8;
    for (const sample of samples) { // these include every point where the path can turn
      while (isAt(waypoints[0], sample)) points.push(waypoints.shift());
      while (isAt(corrections[0], sample)) points.push(corrections.shift());
    }
    if (waypoints.length || corrections.length) throw new Error("The safe path could not be exported.");
    return points;
  }

  // A Garmin .fpl file. Everything written is a number, or only capitals, digits and spaces.
  function toFpl(points) {
    const names = new Map(), table = [], route = [];
    points.forEach(({ ident, kind, lat, lon }, i) => {
      let name = ident.toUpperCase(), type = FPL_TYPES[kind] ?? "USER WAYPOINT";
      const place = `${lat},${lon}`;
      // Garmin allows 12 letters and digits, and a name can stand for only one place.
      if (!/^[A-Z0-9]{2,12}$/.test(name) || (names.get(name + type) ?? place) !== place) {
        [name, type] = [`WPT${String(i + 1).padStart(3, "0")}`, "USER WAYPOINT"];
      }
      if (!names.has(name + type)) {
        names.set(name + type, place);
        table.push(`    <waypoint>
      <identifier>${name}</identifier>
      <type>${type}</type>
      <country-code />
      <lat>${lat.toFixed(6)}</lat>
      <lon>${lon.toFixed(6)}</lon>
      <comment />
    </waypoint>`);
      }
      route.push(`    <route-point>
      <waypoint-identifier>${name}</waypoint-identifier>
      <waypoint-type>${type}</waypoint-type>
      <waypoint-country-code />
    </route-point>`);
    });
    return `<?xml version="1.0" encoding="utf-8"?>
<flight-plan xmlns="http://www8.garmin.com/xmlschemas/FlightPlan/v1">
  <created>${new Date().toISOString().slice(0, 19)}Z</created>
  <waypoint-table>
${table.join("\n")}
  </waypoint-table>
  <route>
    <route-name>SAFE PATH</route-name>
    <flight-plan-index>1</flight-plan-index>
${route.join("\n")}
  </route>
</flight-plan>
`;
  }

  function exportPath() {
    if (!paths.safe || !plan) return;
    showError("");
    try {
      const link = document.createElement("a"), ends = [plan.waypoints[0], plan.waypoints.at(-1)];
      link.href = URL.createObjectURL(new Blob([toFpl(pathPoints(paths.safe))], { type: "application/xml" }));
      link.download = `${ends.map((w) => w.ident.replace(/[^A-Za-z0-9]+/g, "-")).join("-")}-safe-path.fpl`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch (error) {
      showError(error.message);
    }
  }

  // --- Calculation ---
  const STAGES = {
    airports: (done, total) => total > 1
      ? `Downloading the airport list, ${done} of ${total}. This is only needed once a week.`
      : "Downloading the airport list…",
    weather: () => "Getting the wind forecast from Open-Meteo…",
    airspace: () => "Downloading class B airspace. This is only needed once a week.",
    route: (done, total) => `Checking landing fields, ${done} of ${total} stretches`,
    search: (done, total) => `Finding the lowest altitude, step ${done} of ${total}`,
    legs: (done, total) => `Planning a safe path, leg ${Math.floor(done / 100) + 1} of ${total / 100}`,
  };

  function showProgress({ stage, done, total }) {
    bar.max = total;
    bar.value = done;
    $("glide-status").textContent = STAGES[stage](done, total);
  }

  function showError(message) {
    $("glide-error").textContent = message;
    $("glide-error").hidden = !message;
  }

  function setRunning(controller) {
    running = controller;
    button.textContent = controller ? "Cancel" : "Calculate";
    button.disabled = !controller && !plan;
    $("glide-progress").hidden = !controller;
  }

  function stop() {
    running?.abort();
    setRunning(null);
  }

  // Calls onLine with each JSON object in a response that has one per line.
  async function readLines(response, onLine) {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let rest = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      const lines = (rest + value).split("\n");
      rest = lines.pop();
      for (const line of lines) if (line) onLine(JSON.parse(line));
    }
  }

  async function calculate() {
    const controller = new AbortController(), cruiseKt = speeds.cruise_kt.valueAsNumber;
    clearResult();
    showError("");
    setRunning(controller);
    bar.removeAttribute("value");
    $("glide-status").textContent = "Starting…";
    try {
      const response = await request("/api/glide", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify({
          points: plan.waypoints.map((w) => [w.lat, w.lon]),
          unpaved_ok: unpaved.checked,
          avoid_class_b: avoidB.checked,
          weather: useWeather.checked ? {
            departure: new Date(departure.value).toISOString(),
            cruise_kt: cruiseKt, glide_kt: speeds.glide_kt.valueAsNumber,
          } : null,
          ...Object.fromEntries(Object.entries(inputs).map(([key, input]) => [key, input.valueAsNumber])),
        }),
      });
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.error || "The calculation could not be started.");
      }
      let outcome = null;
      await readLines(response, (line) => {
        if (line.stage) { if (controller === running) showProgress(line); } else outcome = line;
      });
      if (controller !== running) return;
      if (!outcome) throw new Error("The calculation stopped before it finished. Try again.");
      if (outcome.error) throw new Error(outcome.error);
      showResult(outcome.result, cruiseKt);
    } catch (error) {
      if (controller !== running) return; // cancelled, or replaced by a newer plan
      showError(error instanceof TypeError
        ? "The Glide Planner server is not responding. Is app.py still running?" : error.message);
    } finally {
      if (controller === running) setRunning(null);
    }
  }

  function showWeatherFields() {
    $("weather-fields").hidden = $("weather-fields").disabled = !useWeather.checked;
    speeds.glide_kt.required = useWeather.checked; // only the wind's drift depends on it
    const when = new Date(departure.value);
    $("departure-utc").textContent = (isNaN(when) ? "" : `Departure ${when.toISOString().slice(0, 16).replace("T", " ")} UTC. `) +
      "Your route is sent to Open-Meteo.";
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (running) stop();
    else if (plan) calculate();
  });
  // Results must always match what is on screen, so any change discards them.
  form.addEventListener("input", (event) => {
    if (event.target === showGrid) return; // only changes what is drawn
    if (event.target === inputs.corridor_nm) drawCorridor();
    showWeatherFields();
    stop();
    clearResult();
    showError("");
    try {
      localStorage.setItem(AIRCRAFT_KEY, JSON.stringify({
        unpaved_ok: unpaved.checked,
        avoid_class_b: avoidB.checked,
        use_weather: useWeather.checked,
        ...Object.fromEntries(Object.entries({ ...inputs, ...speeds }).map(([key, input]) => [key, input.value])),
      }));
    } catch { /* storage may be blocked */ }
  });
  $("cruise-ft").addEventListener("input", (event) => {
    if (result) setCruise(Math.max(event.target.valueAsNumber, inputs.minimum_ft.valueAsNumber));
  });
  $("cruise-reset").addEventListener("click", () => {
    if (!result) return;
    $("cruise-ft").value = result.altitude_ft;
    setCruise(result.altitude_ft);
  });
  $("path-fpl").addEventListener("click", exportPath);
  showGrid.addEventListener("change", () => {
    if (showGrid.checked) gridLayer.addTo(map); else gridLayer.remove();
  });
  document.addEventListener("planchange", (event) => {
    plan = event.detail;
    stop();
    clearResult();
    showError("");
    $("glide-hint").hidden = Boolean(plan);
    drawCorridor();
  });

  try {
    const saved = JSON.parse(localStorage.getItem(AIRCRAFT_KEY));
    if (saved) {
      for (const [key, input] of Object.entries({ ...inputs, ...speeds })) if (saved[key] !== undefined) input.value = saved[key];
      unpaved.checked = saved.unpaved_ok === true;
      avoidB.checked = saved.avoid_class_b === true;
      useWeather.checked = saved.use_weather === true;
    }
  } catch { /* ignore a corrupt or unavailable store */ }
  // The departure is not saved, since it would soon be in the past. Suggest the next full hour.
  const soon = new Date(Math.ceil(Date.now() / 3600000) * 3600000);
  departure.value = new Date(soon.getTime() - soon.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  showWeatherFields();
  setRunning(null);
}
