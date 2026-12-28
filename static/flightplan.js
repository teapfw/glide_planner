"use strict";
// Flight plan dialog and route display. Expects the Leaflet map as a global `map`.
{
  const PLAN_KEY = "glide-planner-plan";
  const ROUTE_COLOR = "#c2189b";
  const request = window.glideBackend ?? window.fetch; // the static site has no server, see web/engine.js
  const $ = (id) => document.getElementById(id);
  const dialog = $("plan"), planText = $("plan-text"), loadButton = $("plan-load");
  const routeLayer = L.featureGroup().addTo(map);
  let plan = null;
  let latest = 0; // so a slow, outdated reply cannot replace a newer plan

  function storePlan(text) {
    try {
      if (text) localStorage.setItem(PLAN_KEY, text);
      else localStorage.removeItem(PLAN_KEY);
    } catch { /* storage may be blocked */ }
  }

  const planButton = L.control({ position: "topleft" });
  planButton.onAdd = () => {
    const bar = L.DomUtil.create("div", "leaflet-bar");
    const button = L.DomUtil.create("button", "plan-button", bar);
    button.type = "button";
    button.textContent = "Plan";
    button.title = "Enter or import a flight plan";
    L.DomEvent.disableClickPropagation(bar);
    button.addEventListener("click", () => {
      if (!dialog.open) dialog.show(); // non-modal, so the map stays usable
      planText.focus();
    });
    return bar;
  };
  planButton.addTo(map);

  function setBusy(busy) {
    loadButton.disabled = busy;
    loadButton.textContent = busy ? "Loading…" : "Show on map";
  }

  function showError(message) {
    $("plan-error").textContent = message;
    $("plan-error").hidden = !message;
  }

  function announce() {
    document.dispatchEvent(new CustomEvent("planchange", { detail: plan })); // glide.js listens
  }

  function clearPlan() {
    plan = null;
    routeLayer.clearLayers();
    $("plan-result").hidden = true;
    announce();
  }

  function drawPlan(fit) {
    routeLayer.clearLayers();
    const line = (color, weight) =>
      L.polyline(plan.path, { color, weight, opacity: 0.9, interactive: false }).addTo(routeLayer);
    line("#fff", 8);
    line(ROUTE_COLOR, 4);

    let lng = plan.path[0][1];
    for (const w of plan.waypoints) {
      lng = w.lon + 360 * Math.round((lng - w.lon) / 360); // follow the path over the antimeridian
      const label = document.createElement("span"); // text only: names can come from a file
      label.textContent = w.ident;
      L.circleMarker([w.lat, lng], { radius: 6, color: ROUTE_COLOR, weight: 3, fillColor: "#fff", fillOpacity: 1 })
        .bindTooltip(label, { permanent: true, direction: "right", offset: [8, 0], className: "wpt-label" })
        .addTo(routeLayer);
    }

    if (fit) {
      // Keep the route clear of the dialog when there is room beside it.
      const covered = dialog.open ? dialog.offsetLeft + dialog.offsetWidth : 0;
      const left = map.getSize().x - covered > 250 ? covered + 30 : 40;
      map.fitBounds(routeLayer.getBounds(), {
        paddingTopLeft: [left, 40], paddingBottomRight: [80, 40], maxZoom: 12,
      });
    }
  }

  function showResult() {
    $("plan-warnings").replaceChildren(...plan.warnings.map((text) => {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    $("plan-warnings").hidden = !plan.warnings.length;

    $("plan-legs").replaceChildren(...plan.waypoints.map((w) => {
      const row = document.createElement("tr");
      const ident = document.createElement("strong");
      const detail = document.createElement("small");
      ident.textContent = w.ident;
      detail.textContent = [w.name, w.country].filter(Boolean).join(", ");
      row.insertCell().append(ident, " ", detail);
      const leg = w.leg ? [`${String(w.leg.course).padStart(3, "0")}°`, w.leg.nm.toFixed(1)] : ["", ""];
      for (const value of leg) {
        const cell = row.insertCell();
        cell.className = "num";
        cell.textContent = value;
      }
      return row;
    }));
    $("plan-summary").textContent = `${plan.waypoints.length} waypoints, ${plan.total_nm.toFixed(1)} nm`;
    $("plan-result").hidden = false;
  }

  async function loadPlan(text, { fit = true } = {}) {
    const mine = ++latest;
    showError("");
    setBusy(true);
    try {
      const res = await request("/api/flightplan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      const data = await res.json().catch(() => ({}));
      if (mine !== latest) return;
      if (!res.ok || !data.path) throw new Error(data.error || "The flight plan could not be read.");
      plan = data;
      planText.value = plan.route;
      storePlan(plan.route);
      showResult();
      drawPlan(fit);
      announce();
    } catch (error) {
      if (mine !== latest) return;
      clearPlan(); // never leave an old route up beside new text
      showError(error instanceof TypeError
        ? "The Glide Planner server is not responding. Is app.py still running?"
        : error.message);
      if (!dialog.open) dialog.show();
    } finally {
      if (mine === latest) setBusy(false);
    }
  }

  $("plan-form").addEventListener("submit", (e) => {
    e.preventDefault();
    loadPlan(planText.value);
  });
  planText.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      $("plan-form").requestSubmit();
    }
  });

  $("plan-open").addEventListener("click", () => $("plan-file").click());
  $("plan-file").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const text = file.size <= 1024 * 1024 ? await file.text() : "";
    e.target.value = ""; // so the same file can be chosen again
    if (text.trimStart().startsWith("<")) {
      loadPlan(text);
    } else {
      latest++;
      setBusy(false);
      clearPlan();
      showError("That file is not a .fpl flight plan.");
    }
  });

  $("plan-clear").addEventListener("click", () => {
    latest++;
    setBusy(false);
    clearPlan();
    showError("");
    storePlan("");
    planText.value = "";
    planText.focus();
  });
  $("plan-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("keydown", (e) => { if (e.key === "Escape") dialog.close(); });

  $("plan-copy").addEventListener("click", async (e) => {
    const button = e.currentTarget;
    try {
      await navigator.clipboard.writeText(plan.link);
      button.textContent = "Copied";
      setTimeout(() => { button.textContent = "Copy SkyVector link"; }, 1500);
    } catch {
      window.prompt("Copy this link:", plan.link);
    }
  });

  $("plan-fpl").addEventListener("click", () => {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([plan.fpl], { type: "application/xml" }));
    link.download = `${plan.title.replace(/[^A-Za-z0-9]+/g, "-")}.fpl`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  });

  // The dialog ends above the map credits, which must stay visible and can take several lines.
  const credits = map.attributionControl.getContainer();
  new ResizeObserver(() => dialog.style.setProperty("--credits", `${credits.offsetHeight}px`)).observe(credits);
  dialog.show();

  // Bring back the last plan without moving the map from where the user left it.
  let saved = null;
  try { saved = localStorage.getItem(PLAN_KEY); } catch { /* storage may be blocked */ }
  if (saved) {
    planText.value = saved;
    loadPlan(saved, { fit: false });
  }
}
