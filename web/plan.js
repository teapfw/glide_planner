"use strict";
// Reads, resolves and writes flight plans in the browser. A port of flightplan.py, which has the
// reasoning. tests/web_plan.py compares the two. Defines window.flightPlans.
window.flightPlans = (() => {
  const MAX_TOKENS = 200, EARTH_NM = 3440.065, OFF_KIND_PENALTY_NM = 30;
  const FPL_NS = "http://www8.garmin.com/xmlschemas/FlightPlan/v1";
  const FPL_TYPES = { airport: "AIRPORT", vor: "VOR", ndb: "NDB", fix: "INT", user: "USER WAYPOINT" };
  const SPEED_ALT = /^(?:[NK]\d{4}|M\d{3})(?:F\d{3}|A\d{3}|S\d{4}|M\d{4}|VFR)?$/;
  const COORD = /^(\d{2})(?:(\d{2})(?:(\d{2})|(\.\d+))?)?([NS])\/?(\d{3})(?:(\d{2})(?:(\d{2})|(\.\d+))?)?([EW])$/;
  const RADIAL = /^([A-Z]{2,5})(\d{3})(\d{3})$/;
  const AIRWAY = /^[A-Z]{1,2}\d{1,3}[A-Z]?$/;
  const IDENT = /^[A-Z0-9]{2,12}$/;

  /** The plan cannot be read. The message is shown to the user. */
  class PlanError extends Error {}

  const point = (ident, lat, lon, more) =>
    ({ ident, lat, lon, kind: "user", name: "", country: "", declination: 0, token: "", ...more });

  // --- Geometry ---
  const rad = (degrees) => degrees * Math.PI / 180, deg = (radians) => radians * 180 / Math.PI;
  const wrap = (lon) => ((lon + 180) % 360 + 360) % 360 - 180;

  function distanceNm(a, b) {
    const la = rad(a.lat), lb = rad(b.lat);
    const h = Math.sin((lb - la) / 2) ** 2 + Math.cos(la) * Math.cos(lb) * Math.sin(rad(b.lon - a.lon) / 2) ** 2;
    return 2 * EARTH_NM * Math.asin(Math.min(1, Math.sqrt(h)));
  }

  function trueCourse(a, b) {
    const la = rad(a.lat), lb = rad(b.lat), dl = rad(b.lon - a.lon);
    const y = Math.sin(dl) * Math.cos(lb);
    const x = Math.cos(la) * Math.sin(lb) - Math.sin(la) * Math.cos(lb) * Math.cos(dl);
    return (deg(Math.atan2(y, x)) + 360) % 360;
  }

  function project(lat, lon, course, nm) {
    const la = rad(lat), c = rad(course), d = nm / EARTH_NM;
    const lb = Math.asin(Math.sin(la) * Math.cos(d) + Math.cos(la) * Math.sin(d) * Math.cos(c));
    const dl = Math.atan2(Math.sin(c) * Math.sin(d) * Math.cos(la), Math.cos(d) - Math.sin(la) * Math.sin(lb));
    return [deg(lb), wrap(lon + deg(dl))];
  }

  // Points along the route, with longitudes unwrapped across the antimeridian.
  function greatCirclePath(points) {
    const path = [];
    const add = (lat, lon) => path.push([lat, path.length ? lon + 360 * Math.round((path.at(-1)[1] - lon) / 360) : lon]);
    points.forEach((p, i) => {
      add(p.lat, p.lon);
      if (i + 1 === points.length) return;
      const nm = distanceNm(p, points[i + 1]), course = trueCourse(p, points[i + 1]), steps = Math.ceil(nm / 50);
      for (let step = 1; step < steps; step++) add(...project(p.lat, p.lon, course, nm * step / steps));
    });
    return path;
  }

  // --- Route text ---
  function parseCoordinate(token) {
    const g = COORD.exec(token);
    if (!g) return null;
    if (Boolean(g[2]) !== Boolean(g[7]) || Boolean(g[3]) !== Boolean(g[8])) {
      throw new PlanError(`${token} is not a valid coordinate: write latitude and longitude the same way, ` +
        "with three digits for degrees of longitude, such as 4730N00930E.");
    }
    const degrees = (d, minutes, seconds, fraction) => {
      const m = Number(minutes ?? 0) + Number(fraction ?? 0), s = Number(seconds ?? 0);
      if (m >= 60 || s >= 60) throw new PlanError(`${token} is not a valid coordinate: minutes and seconds must be below 60.`);
      return Number(d) + m / 60 + s / 3600;
    };
    const lat = degrees(...g.slice(1, 5)), lon = degrees(...g.slice(6, 10));
    if (lat > 90 || lon > 180) throw new PlanError(`${token} is not a valid coordinate: it is off the globe.`);
    return [g[5] === "S" ? -lat : lat, g[10] === "W" ? -lon : lon];
  }

  // DDMMN/DDDMMW, adding seconds only when the point needs them.
  function formatCoordinate(lat, lon) {
    const total = [lat, lon].map((v) => Math.round(Math.abs(v) * 3600));
    const seconds = total.some((s) => s % 60), pad = (v, width) => String(v).padStart(width, "0");
    return total.map((s, i) => pad(Math.floor(s / 3600), 2 + i) + pad(Math.floor(s % 3600 / 60), 2)
      + (seconds ? pad(s % 60, 2) : "") + (i ? (lon < 0 ? "W" : "E") : (lat < 0 ? "S" : "N"))).join("");
  }

  // Returns [speed/altitude group, route tokens] from route text or a SkyVector link.
  function splitRoute(text) {
    text = text.trim();
    if (/^(https?:\/\/|(www\.)?skyvector\.com)/i.test(text)) {
      if (!text.includes("://")) text = `https://${text}`;
      try { text = new URL(text).searchParams.get("fpl") ?? ""; } catch { text = ""; }
      if (!text.trim()) throw new PlanError("That link has no flight plan in it (no fpl= part).");
    }
    let tokens = text.toUpperCase().split(/[\s,]+/).filter(Boolean);
    const group = SPEED_ALT.test(tokens[0] ?? "") ? tokens.shift() : "";
    tokens = tokens.filter((t) => t !== "DCT");
    if (tokens.length > MAX_TOKENS) throw new PlanError(`That plan has too many waypoints (the limit is ${MAX_TOKENS}).`);
    if (!tokens.length) throw new PlanError("Enter at least a departure and a destination.");
    return [group, tokens];
  }

  // Every place a route token could mean.
  function candidates(token, lookup) {
    // "WPT/N0090A065" is a speed or level change at WPT.
    const slash = token.indexOf("/");
    if (slash >= 0 && SPEED_ALT.test(token.slice(slash + 1))) {
      return candidates(token.slice(0, slash), lookup).map((p) => ({ ...p, token }));
    }
    const position = parseCoordinate(token);
    if (position) return [point(token, ...position, { token })];
    if (!IDENT.test(token)) return [];
    const found = lookup(token).map((p) => ({ ...p, token }));
    const radial = RADIAL.exec(token);
    if (!found.length && radial && Number(radial[2]) <= 360) {
      // Radials are magnetic.
      for (const base of lookup(radial[1])) {
        const place = project(base.lat, base.lon, Number(radial[2]) + base.declination, Number(radial[3]));
        found.push(point(token, ...place, {
          token, country: base.country, name: `${Number(radial[3])} nm on the ${radial[2]} radial of ${base.name}`,
        }));
      }
    }
    return found;
  }

  const least = (items, value) => items.reduce((best, item) => value(item) < value(best) ? item : best);

  // Pick one candidate per waypoint so that the whole route is shortest.
  function choose(options) {
    if (!options.length) return [];
    const penalty = (i, p) => {
      const usual = i === 0 || i === options.length - 1 ? ["airport", "user"] : ["vor", "ndb", "fix", "user"];
      return usual.includes(p.kind) ? 0 : OFF_KIND_PENALTY_NM;
    };
    let best = options[0].map((p) => ({ cost: penalty(0, p), route: [p] }));
    options.slice(1).forEach((points, i) => {
      best = points.map((p) => least(best.map(({ cost, route }) =>
        ({ cost: cost + distanceNm(route.at(-1), p) + penalty(i + 1, p), route: [...route, p] })), (item) => item.cost));
    });
    return least(best, (item) => item.cost).route;
  }

  // Returns [points, warnings].
  function resolve(tokens, lookup) {
    const warnings = [], options = [], airways = [];
    tokens.forEach((token, i) => {
      let found = candidates(token, lookup);
      if (AIRWAY.test(token) && i > 0 && i < tokens.length - 1) {
        // Some small airfields look like airways (S50, N07). Believe the airfield only if it
        // lies roughly between its neighbours.
        const before = options.at(-1) ?? [], after = candidates(tokens[i + 1], lookup);
        found = found.filter((p) => before.some((a) => after.some((b) =>
          distanceNm(a, p) + distanceNm(p, b) <= 1.5 * distanceNm(a, b) + 20)));
        if (!found.length) {
          airways.push(token);
          return;
        }
        warnings.push(`${token} was read as ${found[0].name}, not as an airway.`);
      }
      if (found.length) options.push(found);
      else {
        warnings.push(`${token} was not found in OpenAIP, so it is missing from the route on the map. ` +
          "Use a coordinate instead, such as 4730N00930E.");
      }
    });
    if (airways.length) warnings.push(`OpenAIP has no airway data. ${airways.join(", ")}: drawn as a direct leg.`);
    return [choose(options), warnings];
  }

  // --- Files ---
  const childText = (element, name) =>
    [...element.children].find((c) => c.localName === name)?.firstChild?.nodeValue?.trim() ?? "";

  function filePoint(ident, kind, lat, lon, name) {
    const [la, lo] = [lat, lon].map((text) => text ? Number(text) : NaN);
    if (!(Math.abs(la) <= 90 && Math.abs(lo) <= 180)) { // also refuses NaN
      throw new PlanError(`Waypoint ${ident || "?"} in that file has no valid position.`);
    }
    const ours = Object.keys(FPL_TYPES).find((k) => FPL_TYPES[k] === kind) ?? "user";
    return point(ident.slice(0, 40), la, lo, { kind: ours, name: name.slice(0, 80) });
  }

  const isFile = (text) => /^[\ufeff \t\r\n]*</.test(text);

  // Waypoints from a Garmin .fpl file, in route order.
  function parseFile(text) {
    if (/<!(DOCTYPE|ENTITY)/i.test(text)) throw new PlanError("That file is not a plain .fpl flight plan.");
    const file = new DOMParser().parseFromString(text.replace(/^[\ufeff \t\r\n]+/, ""), "application/xml");
    if (file.querySelector("parsererror")) throw new PlanError("That file is damaged or is not a .fpl flight plan.");
    if (file.documentElement.localName !== "flight-plan") throw new PlanError("That file is not a .fpl flight plan.");
    const all = (name) => [...file.getElementsByTagNameNS("*", name)];
    const table = new Map(), points = [];
    for (const w of all("waypoint")) {
      const [ident, type, country] = ["identifier", "type", "country-code"].map((name) => childText(w, name));
      table.set(JSON.stringify([ident, type, country]),
        { ident, point: filePoint(ident, type, childText(w, "lat"), childText(w, "lon"), childText(w, "comment")) });
    }
    for (const r of all("route-point")) {
      const key = ["identifier", "type", "country-code"].map((name) => childText(r, `waypoint-${name}`));
      const match = table.get(JSON.stringify(key)) ?? [...table.values()].find((w) => w.ident === key[0]);
      if (!match) throw new PlanError(`The route in that file uses ${key[0]}, which it does not define.`);
      points.push(match.point);
    }
    if (!points.length) throw new PlanError("That file has no route in it.");
    if (points.length > MAX_TOKENS) throw new PlanError(`That plan has too many waypoints (the limit is ${MAX_TOKENS}).`);
    return points;
  }

  // Keep the file's positions, but name points OpenAIP knows so they export by name.
  function matchFilePoints(points, lookup) {
    return points.map((p) => {
      const ident = p.ident.toUpperCase();
      const known = p.kind === "user" ? [] : lookup(ident).filter((k) => distanceNm(k, p) < 3);
      if (known.length) return { ...least(known, (k) => distanceNm(k, p)), lat: p.lat, lon: p.lon, token: ident };
      const coordinate = formatCoordinate(p.lat, p.lon);
      return { ...p, ident: p.ident || coordinate, token: coordinate };
    });
  }

  // A unique [identifier, type] per place. Garmin allows 12 letters and digits.
  function garminNames(points) {
    const used = new Map();
    return points.map((p, i) => {
      let name = [p.ident.toUpperCase(), FPL_TYPES[p.kind]];
      const place = `${p.lat},${p.lon}`;
      if (!IDENT.test(name[0]) || (used.get(name.join()) ?? place) !== place) {
        name = [`WPT${String(i + 1).padStart(3, "0")}`, "USER WAYPOINT"];
      }
      used.set(name.join(), place);
      return name;
    });
  }

  function toFpl(points, title) {
    // Everything written is a number, or was reduced to capitals, digits, spaces and slashes.
    const tag = (depth, name, value) => `${"  ".repeat(depth)}${value === "" ? `<${name} />` : `<${name}>${value}</${name}>`}`;
    const table = [], route = [], seen = new Set();
    garminNames(points).forEach(([ident, type], i) => {
      if (!seen.has(ident + type)) {
        seen.add(ident + type);
        table.push("    <waypoint>", tag(3, "identifier", ident), tag(3, "type", type), tag(3, "country-code", ""),
          tag(3, "lat", points[i].lat.toFixed(6)), tag(3, "lon", points[i].lon.toFixed(6)), tag(3, "comment", ""), "    </waypoint>");
      }
      route.push("    <route-point>", tag(3, "waypoint-identifier", ident), tag(3, "waypoint-type", type),
        tag(3, "waypoint-country-code", ""), "    </route-point>");
    });
    return ['<?xml version="1.0" encoding="utf-8"?>', `<flight-plan xmlns="${FPL_NS}">`,
      tag(1, "created", `${new Date().toISOString().slice(0, 19)}Z`), "  <waypoint-table>", ...table, "  </waypoint-table>",
      "  <route>", tag(2, "route-name", title.toUpperCase().replace(/[^A-Z0-9 /]/g, "").slice(0, 25)),
      tag(2, "flight-plan-index", "1"), ...route, "  </route>", "</flight-plan>", ""].join("\n");
  }

  // --- Whole plan ---
  // Whether anything in the text has to be looked up by name.
  function needsLookup(text) {
    if (isFile(text)) return true;
    try {
      return splitRoute(text)[1].some((t) => !COORD.test(t));
    } catch {
      return false;
    }
  }

  // Read any supported form and return everything the web page needs.
  // lookup(ident) returns the points an identifier can refer to.
  function loadPlan(text, lookup) {
    let group = "", tokens, points, warnings = [];
    if (isFile(text)) {
      points = matchFilePoints(parseFile(text), lookup);
      tokens = points.map((p) => p.token);
    } else {
      [group, tokens] = splitRoute(text);
      [points, warnings] = resolve(tokens, lookup);
    }
    if (points.length < 2) {
      throw new PlanError(["A plan needs at least two waypoints that can be placed on the map.", ...warnings].join(" "));
    }
    const tenth = (v) => Math.round(v * 10) / 10;
    const title = `${points[0].ident} ${points.at(-1).ident}`;
    // As SkyVector does, leave the first field blank when no speed or altitude is set.
    const route = `${group} ${tokens.join(" ")}`;
    const quoted = encodeURIComponent(route).replace(/%2F/g, "/")
      .replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
    const path = greatCirclePath(points), [lat, lon] = path[Math.floor(path.length / 2)];
    return {
      route: route.trim(),
      link: `https://skyvector.com/?ll=${lat.toFixed(5)},${wrap(lon).toFixed(5)}&chart=301&zoom=5&fpl=${quoted}`,
      title,
      waypoints: points.map((p, i) => ({
        ident: p.ident, name: p.name, kind: p.kind, country: p.country, lat: p.lat, lon: p.lon,
        leg: i ? { nm: tenth(distanceNm(points[i - 1], p)), course: Math.round(trueCourse(points[i - 1], p)) % 360 } : null,
      })),
      path,
      total_nm: tenth(points.slice(1).reduce((sum, p, i) => sum + distanceNm(points[i], p), 0)),
      warnings,
      fpl: toFpl(points, title),
    };
  }

  return { loadPlan, needsLookup, PlanError };
})();
