"use strict";
// Aircraft and safe-path steps, the calculation, and the glide ring that follows the cursor.
// Expects the Leaflet map as a global `map`. flightplan.js announces plans with "planchange".
{
  const AIRCRAFT_KEY = "glide-planner-aircraft";
  const FIELD_COLOR = "#1a7f37";
  const FT_PER_NM = 1852 / 0.3048;
  const SAFE_COLOR = "#1d5fa8";
  const TAPE_DARK = "#b08d57", TAPE_LIGHT = "#f7e7bd";
  const TAPE_PX = 12, STRIPE_PX = 6; // width of the tape, and of each stripe on it
  const HOVER_PX = 30; // how close the cursor must be to the path
  const $ = (id) => document.getElementById(id);
  const form = $("aircraft-form"), button = $("glide-run"), bar = $("glide-bar");
  const inputs = {
    glide_ratio: $("glide-ratio"), landing_ft: $("landing-ft"), safety_percent: $("safety-percent"),
    minimum_ft: $("minimum-ft"), corridor_nm: $("corridor-nm"), corrections: $("corrections"), extra_percent: $("extra-percent"),
  };
  const unpaved = $("unpaved-ok"), showGrid = $("show-grid");
  const corridorLayer = L.layerGroup().addTo(map);
  const pathLayer = L.layerGroup().addTo(map);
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
  let tape = null; // the marked parts of the safe path: { parts, stripes }
  let result = null; // the path the cursor follows: the safe one, or the nominal one if there is none
  let running = null; // AbortController of the calculation in progress
  const feet = (value) => Math.round(value).toLocaleString("en-US");
  const label = (airport) => airport.ident || airport.name || "Unnamed field";

  // --- Corridor ---
  let corridorRequest = null;
  async function drawCorridor() {
    corridorRequest?.abort();
    const width = inputs.corridor_nm;
    if (!plan || !width.checkValidity()) { corridorLayer.clearLayers(); return; }
    const controller = corridorRequest = new AbortController();
    try {
      const response = await fetch("/api/corridor", {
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
  const ring = L.circle([0, 0], { radius: 1, color: FIELD_COLOR, weight: 2, fillOpacity: 0.08, interactive: false });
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

  // How far the aircraft can glide before it is down at the selected field's elevation.
  const rangeNm = (stretch) =>
    (result.altitude_ft - result.airports[result.assigned[stretch]].elev_ft) * result.safe_ratio / FT_PER_NM;

  // Ranges belong to the middle of each stretch; blend between them so the ring grows smoothly.
  function smoothRangeNm(i, along) {
    const { samples, assigned } = result;
    const middle = (k) => (samples[k][2] + samples[k + 1][2]) / 2;
    const other = Math.min(assigned.length - 1, Math.max(0, along < middle(i) ? i - 1 : i + 1));
    if (other === i) return rangeNm(i);
    const t = (along - middle(i)) / (middle(other) - middle(i));
    return rangeNm(i) + t * (rangeNm(other) - rangeNm(i));
  }

  function showPreview(event) {
    if (!result) return;
    const { i, t, px } = nearestOnPath(event.latlng);
    if (!(px <= HOVER_PX)) { hidePreview(); return; }
    const a = result.samples[i], b = result.samples[i + 1];
    const [lat, lon, along] = a.map((v, k) => v + t * (b[k] - v));
    const airport = result.airports[result.assigned[i]];
    const here = L.latLng(lat, lon), there = L.latLng(airport.lat, airport.lng);
    const nm = map.distance(here, there) / 1852;
    const spare = result.altitude_ft - airport.elev_ft - nm * FT_PER_NM / result.safe_ratio;

    pathDot.setLatLng(here);
    glideLine.setLatLngs([here, there]);
    // The field is always reachable, so never let blending draw the ring short of it.
    ring.setLatLng(here).setRadius(Math.max(smoothRangeNm(i, along), nm) * 1852);
    previewText.textContent =
      `${label(airport)}, ${nm.toFixed(1)} nm\n${feet(Math.max(0, spare))} ft to spare\n${along.toFixed(1)} nm along`;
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
    result = null;
    pixels = null;
    tape = null;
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
    if (!tape) return;
    const zoom = map.getZoom(), half = TAPE_PX / 2;
    const view = map.getPixelBounds(), pad = L.point(200, 200);
    const visible = L.bounds(view.min.subtract(pad), view.max.add(pad));
    // Each stripe is built from rows across the tape. Trimming every row to the tape's rounded
    // outline keeps the slant the same right up to the ends.
    const rows = Array.from({ length: 13 }, (_, k) => half * (k / 6 - 1));
    const stripes = [];
    for (const part of tape.parts) {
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
    }
    tape.stripes.setLatLngs(stripes);
  }
  map.on("moveend", drawStripes); // also fires after zooming

  function drawSafePath(path) {
    const line = (color, weight) => new ExactLine(path.samples.map(([lat, lon]) => [lat, lon]),
      { color, weight, opacity: 0.9, interactive: false }).addTo(pathLayer);
    line("#fff", 8);
    line(SAFE_COLOR, 4);
    const parts = path.peaks.spans.map(([from, to]) => slicePath(path, from, to));
    for (const [color, weight] of [[TAPE_DARK, TAPE_PX + 3], [TAPE_LIGHT, TAPE_PX]]) {
      new ExactLine(parts, { color, weight, opacity: 1, lineCap: "round", smoothFactor: 0, interactive: false }).addTo(pathLayer);
    }
    const stripes = new ExactPolygon([], { stroke: false, fillColor: TAPE_DARK, fillOpacity: 1, smoothFactor: 0, interactive: false })
      .addTo(pathLayer);
    tape = { parts, stripes };
    drawStripes();
    path.turns.forEach(([lat, lon], index) => {
      const near = path.samples.find((s) => Math.abs(s[0] - lat) < 1e-6 && Math.abs((s[1] - lon) % 360) < 1e-6);
      const tip = document.createElement("span");
      tip.textContent = `Course correction ${index + 1}: ${lat.toFixed(4)}, ${lon.toFixed(4)}`;
      L.circleMarker([lat, near ? near[1] : lon], { radius: 6, color: SAFE_COLOR, weight: 3, fillColor: "#fff", fillOpacity: 1 })
        .bindTooltip(tip, { direction: "top", offset: [0, -8] })
        .addTo(pathLayer);
    });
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
      ["Average altitude needed", (p) => `${feet(p.average_ft)} ft`],
      ["Distance", (p) => `${p.length_nm.toFixed(1)} nm`],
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

  function showResult(data) {
    result = data.safe || data.nominal;
    if (data.safe) drawSafePath(data.safe);
    drawGrid(data.grid, result.samples[0][1]);
    showComparison(data);
    $("glide-which").textContent = data.safe ? " on the safe path" : " on the nominal path";
    const peaks = data.safe ? data.safe.peaks : { spans: [] };
    $("peak-key").hidden = !peaks.spans.length;
    if (peaks.spans.length) {
      // Less than 10% is marked when the rest is all at the minimum flight plan altitude.
      const marked = peaks.spans.reduce((sum, [from, to]) => sum + to - from, 0) / data.safe.length_nm;
      $("peak-text").textContent = marked > 0.099
        ? `The 10% of the safe path with the highest local minimum altitude, above ${feet(peaks.above_ft)} ft.`
        : `The only parts of the safe path that need more than your minimum of ${feet(peaks.above_ft)} ft.`;
    }
    $("glide-notes").replaceChildren(...data.notes.map((text) => {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    $("glide-notes").hidden = !data.notes.length;
    result.airports.forEach((airport, index) => {
      // Draw the field on the same copy of the world as the route.
      const lon = result.samples[result.assigned.indexOf(index)][1];
      airport.lng = airport.lon + 360 * Math.round((lon - airport.lon) / 360);
      const tip = document.createElement("span");
      tip.textContent = `${label(airport)}: ${describe(airport)}`;
      L.circleMarker([airport.lat, airport.lng], { radius: 8, color: "#fff", weight: 2, fillColor: FIELD_COLOR, fillOpacity: 1 })
        .bindTooltip(tip, { direction: "top", offset: [0, -8] })
        .addTo(fieldLayer);
    });

    $("glide-altitude").textContent = `${feet(result.altitude_ft)} ft MSL`;
    const { limit } = result;
    $("glide-limit").textContent = (limit.by_floor
      ? `Set by your minimum flight plan altitude. Landing fields alone would need ${feet(limit.needed_ft)} ft. `
      : `Set by the point ${limit.at_nm.toFixed(0)} nm along the path, where ` +
        `${label(result.airports[limit.airport])} is ${limit.distance_nm.toFixed(1)} nm away. `) +
      `Uses a glide ratio of ${+result.safe_ratio.toFixed(2)}:1 after the safety factor.`;
    $("glide-fields").replaceChildren(...result.spans.map((span) => {
      const airport = result.airports[span.airport];
      const row = document.createElement("tr");
      const range = row.insertCell();
      range.className = "range";
      range.textContent = `${span.from_nm.toFixed(0)}–${span.to_nm.toFixed(0)}`;
      const ident = document.createElement("strong"), detail = document.createElement("small");
      ident.textContent = label(airport);
      detail.textContent = describe(airport);
      row.insertCell().append(ident, " ", detail);
      return row;
    }));
    $("glide-result").hidden = false;
    $("glide-result").scrollIntoView({ block: "nearest" });
  }

  // --- Calculation ---
  const STAGES = {
    airports: (done, total) => total > 1
      ? `Downloading the airport list, ${done} of ${total}. This is only needed once a week.`
      : "Downloading the airport list…",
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
    const controller = new AbortController();
    clearResult();
    showError("");
    setRunning(controller);
    bar.removeAttribute("value");
    $("glide-status").textContent = "Starting…";
    try {
      const response = await fetch("/api/glide", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify({
          points: plan.waypoints.map((w) => [w.lat, w.lon]),
          unpaved_ok: unpaved.checked,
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
      showResult(outcome.result);
    } catch (error) {
      if (controller !== running) return; // cancelled, or replaced by a newer plan
      showError(error instanceof TypeError
        ? "The Glide Planner server is not responding. Is app.py still running?" : error.message);
    } finally {
      if (controller === running) setRunning(null);
    }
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
    stop();
    clearResult();
    showError("");
    try {
      localStorage.setItem(AIRCRAFT_KEY, JSON.stringify({
        unpaved_ok: unpaved.checked,
        ...Object.fromEntries(Object.entries(inputs).map(([key, input]) => [key, input.value])),
      }));
    } catch { /* storage may be blocked */ }
  });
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
      for (const [key, input] of Object.entries(inputs)) if (saved[key] !== undefined) input.value = saved[key];
      unpaved.checked = saved.unpaved_ok === true;
    }
  } catch { /* ignore a corrupt or unavailable store */ }
  setRunning(null);
}
