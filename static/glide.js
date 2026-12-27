"use strict";
// Aircraft step, safe-altitude calculation, and the glide ring that follows the cursor.
// Expects the Leaflet map as a global `map`. flightplan.js announces plans with "planchange".
{
  const AIRCRAFT_KEY = "glide-planner-aircraft";
  const FIELD_COLOR = "#1a7f37";
  const FT_PER_NM = 1852 / 0.3048;
  const HOVER_PX = 30; // how close the cursor must be to the route
  const $ = (id) => document.getElementById(id);
  const form = $("aircraft-form"), button = $("glide-run"), bar = $("glide-bar");
  const inputs = { glide_ratio: $("glide-ratio"), landing_ft: $("landing-ft"), safety_percent: $("safety-percent") };
  const unpaved = $("unpaved-ok");
  const fieldLayer = L.layerGroup().addTo(map);

  let plan = null;
  let result = null;
  let running = null; // AbortController of the calculation in progress
  const feet = (value) => Math.round(value).toLocaleString("en-US");
  const label = (airport) => airport.ident || airport.name || "Unnamed field";

  // --- Cursor preview ---
  const pathDot = L.circleMarker([0, 0], { radius: 6, color: "#fff", weight: 2, fillColor: "#111", fillOpacity: 1, interactive: false });
  const ring = L.circle([0, 0], { radius: 1, color: FIELD_COLOR, weight: 2, fillOpacity: 0.08, interactive: false });
  const glideLine = L.polyline([], { color: "#111", weight: 3, dashArray: "7 7", interactive: false });
  const preview = L.layerGroup([ring, glideLine, pathDot]);
  const previewText = document.createElement("span");
  pathDot.bindTooltip(previewText, { permanent: true, direction: "top", offset: [0, -8], className: "glide-tip" });
  let pixels = null; // the route in pixels at the current zoom: { zoom, points }

  function hidePreview() {
    preview.remove();
  }

  // The closest place on the route: { i, t, px } is a fraction t along stretch i.
  function nearestOnRoute(latlng) {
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
    const { i, t, px } = nearestOnRoute(event.latlng);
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
    hidePreview();
    fieldLayer.clearLayers();
    $("glide-result").hidden = true;
  }

  function describe(airport) {
    const runway = `${feet(airport.runway_ft)} ft ${airport.surface}`;
    return [airport.name, `elev ${feet(airport.elev_ft)} ft`, runway, airport.private && "private"]
      .filter(Boolean).join(", ");
  }

  function showResult(data) {
    result = data;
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
    $("glide-limit").textContent =
      `Set by the point ${limit.at_nm.toFixed(0)} nm along the route, where ` +
      `${label(result.airports[limit.airport])} is ${limit.distance_nm.toFixed(1)} nm away. ` +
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
  form.addEventListener("input", () => {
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
  document.addEventListener("planchange", (event) => {
    plan = event.detail;
    stop();
    clearResult();
    showError("");
    $("glide-hint").hidden = Boolean(plan);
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
