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
  const HOVER_PX = 30; // how close the cursor must be to the path
  const $ = (id) => document.getElementById(id);
  const form = $("aircraft-form"), button = $("glide-run"), bar = $("glide-bar");
  const inputs = {
    glide_ratio: $("glide-ratio"), landing_ft: $("landing-ft"), safety_percent: $("safety-percent"),
    minimum_ft: $("minimum-ft"), corridor_nm: $("corridor-nm"), corrections: $("corrections"), extra_percent: $("extra-percent"),
  };
  const unpaved = $("unpaved-ok"), avoidB = $("avoid-b"), showGrid = $("show-grid");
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
    Math.max(0, cruise.ft - result.airports[cruise.assigned[stretch]].elev_ft) * result.safe_ratio / FT_PER_NM;

  // Ranges belong to the middle of each stretch; blend between them so the ring grows smoothly.
  function smoothRangeNm(i, along) {
    const { samples } = result, { assigned } = cruise;
    const middle = (k) => (samples[k][2] + samples[k + 1][2]) / 2;
    const other = Math.min(assigned.length - 1, Math.max(0, along < middle(i) ? i - 1 : i + 1));
    if (other === i) return rangeNm(i);
    const t = (along - middle(i)) / (middle(other) - middle(i));
    return rangeNm(i) + t * (rangeNm(other) - rangeNm(i));
  }

  // The lowest altitude that keeps a landing field in reach at a place on stretch i, and that field.
  function lowestSafe(here, i) {
    let best = { ft: Infinity };
    for (const options of result.choices.slice(Math.max(0, i - 1), i + 2)) {
      for (const [index] of options) {
        const airport = result.airports[index];
        const nm = map.distance(here, [airport.lat, airport.lng]) / 1852;
        const ft = airport.elev_ft + nm * FT_PER_NM / result.safe_ratio;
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
    const here = L.latLng(lat, lon), lowest = lowestSafe(here, i);
    const reached = cruise.reached[i], short = !reached && lowest.ft > cruise.ft;
    const airport = reached ? result.airports[cruise.assigned[i]] : lowest.airport;
    const there = L.latLng(airport.lat, airport.lng);
    const nm = map.distance(here, there) / 1852;

    pathDot.setLatLng(here);
    glideLine.setLatLngs([here, there]);
    // Never let blending draw the ring short of a field in reach, or up to one that is not.
    const range = reached ? smoothRangeNm(i, along)
      : Math.max(0, cruise.ft - airport.elev_ft) * result.safe_ratio / FT_PER_NM;
    ring.setLatLng(here).setRadius((short ? Math.min(range, nm) : Math.max(range, nm)) * 1852);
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
  function troubleSpots(ft) {
    const { samples, local_ft: local, choices } = result;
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

    const spots = troubleSpots(ft + 0.05);
    drawTape(spots);
    const share = (kind) => {
      const nm = spots.reduce((sum, spot) => sum + (spot.kind === kind ? spot.to - spot.from : 0), 0);
      return nm ? `${nm.toFixed(1)} nm (${(100 * nm / result.length_nm).toFixed(0)}%)` : "none of the path";
    };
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
    $("glide-notes").replaceChildren(...data.notes.map((text) => {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    $("glide-notes").hidden = !data.notes.length;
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

  // --- Calculation ---
  const STAGES = {
    airports: (done, total) => total > 1
      ? `Downloading the airport list, ${done} of ${total}. This is only needed once a week.`
      : "Downloading the airport list…",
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
          avoid_class_b: avoidB.checked,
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
        avoid_class_b: avoidB.checked,
        ...Object.fromEntries(Object.entries(inputs).map(([key, input]) => [key, input.value])),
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
      avoidB.checked = saved.avoid_class_b === true;
    }
  } catch { /* ignore a corrupt or unavailable store */ }
  setRunning(null);
}
