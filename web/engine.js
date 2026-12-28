"use strict";
// Answers the page's /api/ requests in the browser. There is no server.
// The calculations are in the Rust core, which runs in several workers. All of them prepare the
// same leg, then share out its altitudes and edges. The first one, the lead, collects the edges
// and finds the path. Defines window.glideBackend, which is used like fetch().
{
  const NM = 3440.065, HOUR = 3600e3, GRID_NM = 2;
  const PRESSURES = [1000, 975, 950, 925, 900, 850, 800, 700, 600, 500, 400, 300, 250, 200];
  const LEVELS = [-2000, -1000, ...steps(0, 6000, 500), ...steps(6000, 20000, 1000), ...steps(20000, 60001, 2000)];
  const TIMES_FT = steps(0, 60001, 1000);
  const FORECAST_URL = "https://api.open-meteo.com/v1/forecast";

  /** A problem whose message is for the user. */
  class Refused extends Error {}

  function steps(from, to, by) {
    return Array.from({ length: Math.ceil((to - from) / by) }, (_, i) => from + i * by);
  }

  // --- Data ---
  // Keeps a promise, but forgets it if it fails, so that the next try starts afresh.
  function once(make) {
    let saved = null;
    return () => saved ??= make().catch((error) => { saved = null; throw error; });
  }

  async function loadData(name) {
    try {
      const response = await fetch(`data/${name}.json.gz`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return await new Response(response.body.pipeThrough(new DecompressionStream("gzip"))).json();
    } catch (error) {
      console.error(error);
      throw new Refused("Could not load the airport or airspace data. Check your connection and try again.");
    }
  }

  const airportTable = once(() => loadData("airports"));
  const zoneTable = once(() => loadData("airspace"));
  const waypoints = once(async () => {
    const { kinds, rows } = await loadData("waypoints"), found = new Map();
    for (const [idents, kind, lat, lon, name, country, declination] of rows) {
      for (const ident of idents.split(" ")) {
        if (!found.has(ident)) found.set(ident, []);
        found.get(ident).push({ ident, kind: kinds[kind], lat, lon, name, country, declination });
      }
    }
    return found;
  });

  // --- Workers ---
  class CoreWorker {
    constructor(module) {
      this.waiting = new Map();
      this.count = 0;
      this.worker = new Worker("engine/worker.js");
      this.worker.onmessage = ({ data: { id, data, refused, crashed } }) => {
        const { resolve, reject } = this.waiting.get(id) ?? {};
        this.waiting.delete(id);
        if (crashed) this.fail(new Error(crashed), reject);
        else if (refused) reject(new Refused(refused));
        else resolve?.(data);
      };
      this.worker.onerror = (event) => this.fail(new Error(event.message || "A worker could not start."));
      this.worker.postMessage({ module });
    }

    // A core that crashed cannot be used again, so start over with new workers next time.
    fail(error, reject) {
      team.reset();
      reject?.(error);
      for (const other of this.waiting.values()) other.reject(error);
      this.waiting.clear();
    }

    call(name, args = [], given = null, transfer = []) {
      const id = this.count++;
      return new Promise((resolve, reject) => {
        this.waiting.set(id, { resolve, reject });
        this.worker.postMessage({ id, name, args, given }, transfer);
      });
    }
  }

  const team = {
    workers: null,
    ready: null, // resolves to the workers once they have the airports
    zones: null,

    start() {
      return this.ready ??= (async () => {
        const [module, airports] = await Promise.all([
          WebAssembly.compileStreaming(fetch("engine/glide_core.wasm")).catch((error) => {
            console.error(error);
            throw new Refused("Could not load the calculation. Check your connection, or try a current browser.");
          }),
          airportTable(),
        ]);
        const size = Math.max(2, Math.min(12, (navigator.hardwareConcurrency || 4) - 1));
        this.workers = Array.from({ length: size }, () => new CoreWorker(module));
        const columns = Float64Array.from([airports.lat, airports.lon, airports.elev_ft, airports.paved_ft, airports.unpaved_ft].flat());
        await this.all("set_airports", [], columns);
        return this.workers;
      })().catch((error) => { this.reset(); throw error; });
    },

    reset() {
      this.workers?.forEach((w) => w.worker.terminate());
      this.workers = this.ready = this.zones = null;
    },

    // Every worker does the same, so the first answer will do. Each takes its messages in order.
    all(name, args, given) {
      const answers = this.workers.map((w) => w.call(name, args, given));
      answers.forEach((answer) => answer.catch(() => {}));
      return Promise.race(answers);
    },

    loadZones() {
      return this.zones ??= zoneTable().then((zones) => {
        const flat = [zones.length];
        for (const { floor_ft, ceiling_ft, rings } of zones) {
          flat.push(floor_ft, ceiling_ft, rings.length);
          for (const ring of rings) {
            flat.push(ring.length);
            for (const [lon, lat] of ring) flat.push(lon, lat);
          }
        }
        return this.all("set_zones", [], Float64Array.from(flat));
      }).catch((error) => { this.zones = null; throw error; });
    },

    // Calls work(worker, from, to) for pieces of a range until it is all done.
    async share(total, piece, signal, work, onProgress = () => {}) {
      let next = 0, done = 0;
      const take = async (worker) => {
        while (next < total) {
          signal.throwIfAborted();
          const from = next, to = next = Math.min(total, from + piece);
          await work(worker, from, to);
          onProgress(done += to - from, total);
        }
      };
      // Two pieces each, so that no worker waits for its next one.
      await Promise.all(this.workers.flatMap((w) => [take(w), take(w)]));
      signal.throwIfAborted();
    },
  };

  // --- Requests ---
  function readNumber(body, name, label, low, high) {
    const value = body?.[name];
    if (typeof value !== "number" || !(value >= low && value <= high)) {
      throw new Refused(`${label} must be between ${low} and ${high}.`);
    }
    return value;
  }

  function readRoute(body) {
    const points = body?.points;
    if (!Array.isArray(points) || points.length < 2 || points.length > 200
        || !points.every(([lat, lon]) => Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) {
      throw new Refused("Show a flight plan on the map first.");
    }
    return { points, width: readNumber(body, "corridor_nm", "Corridor width", 2, 50) };
  }

  function readRequest(body) {
    const number = (...limits) => readNumber(body, ...limits);
    const request = {
      ...readRoute(body),
      safeRatio: number("glide_ratio", "Glide ratio", 1, 100) * (1 - number("safety_percent", "Safety factor", 0, 90) / 100),
      landingFt: number("landing_ft", "Minimum landing distance", 1, 20000),
      unpaved: body.unpaved_ok === true,
      corrections: Math.trunc(number("corrections", "Maximum course corrections", 0, 10)),
      extra: number("extra_percent", "Maximum extra distance", 0, 100) / 100,
      floorFt: number("minimum_ft", "Minimum flight plan altitude", 0, 60000),
      avoid: body.avoid_class_b === true,
      weather: null,
    };
    if (body.weather) {
      const departure = Date.parse(body.weather.departure);
      if (Number.isNaN(departure)) throw new Refused("Enter the departure date and time.");
      if (departure < Date.now() - 24 * HOUR) throw new Refused("That departure time has passed. Enter a new one.");
      request.weather = {
        departure,
        cruiseKt: readNumber(body.weather, "cruise_kt", "Cruise speed", 40, 600),
        glideKt: readNumber(body.weather, "glide_kt", "Best glide speed", 20, 300),
      };
    }
    return request;
  }

  function distanceNm([lat1, lon1], [lat2, lon2]) {
    const rad = Math.PI / 180;
    const h = Math.sin((lat2 - lat1) * rad / 2) ** 2
      + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin((lon2 - lon1) * rad / 2) ** 2;
    return 2 * NM * Math.asin(Math.min(1, Math.sqrt(h)));
  }

  // --- Weather, as in tests/reference/winds.py ---
  const forecasts = new Map(); // "lat,lon" -> { saved, start, end, item }
  const hourText = (time) => new Date(time).toISOString().slice(0, 16);

  async function download(places, start, end, signal) {
    const names = ["wind_speed_10m", "wind_direction_10m",
      ...PRESSURES.flatMap((p) => ["wind_speed", "wind_direction", "geopotential_height"].map((name) => `${name}_${p}hPa`))];
    const query = new URLSearchParams({
      latitude: places.map((p) => p[0]).join(), longitude: places.map((p) => p[1]).join(),
      hourly: names.join(), wind_speed_unit: "kn", timezone: "GMT", start_hour: hourText(start), end_hour: hourText(end),
    });
    let response, data;
    try {
      response = await fetch(`${FORECAST_URL}?${query}`, { signal: AbortSignal.any([signal, AbortSignal.timeout(30000)]) });
      data = await response.json();
    } catch (error) {
      signal.throwIfAborted();
      console.error(error);
      throw new Refused("Could not get the wind forecast from Open-Meteo. Try again in a moment.");
    }
    if (response.status === 429) throw new Refused("Open-Meteo's request limit was reached. Wait a minute and try again.");
    if (!response.ok) {
      throw new Refused(JSON.stringify(data).includes("out of allowed range")
        ? "There is no wind forecast for that departure time. Forecasts reach about two weeks ahead."
        : "Open-Meteo could not provide the wind forecast.");
    }
    return Array.isArray(data) ? data : [data];
  }

  async function forecastFor(places, start, end, signal) {
    const missing = places.filter((place) => {
      const saved = forecasts.get(place.join());
      return !(saved && Date.now() - saved.saved < HOUR && saved.start <= start && saved.end >= end);
    });
    const wide = [start - HOUR, end + 3 * HOUR]; // so small changes need no new data
    for (let i = 0; i < missing.length; i += 50) {
      const part = missing.slice(i, i + 50);
      let span = wide, found;
      try {
        found = await download(part, ...span, signal);
      } catch (error) { // the extra hours may be beyond the forecast
        if (!(error instanceof Refused)) throw error;
        span = [start, end];
        found = await download(part, ...span, signal);
      }
      part.forEach((place, k) => forecasts.set(place.join(), { saved: Date.now(), start: span[0], end: span[1], item: found[k] }));
    }
    return places.map((place) => forecasts.get(place.join()).item);
  }

  // Gives every worker the forecast. `still` is the result in still air, if there is one.
  async function addWeather({ points, weather, extra, floorFt }, still, signal) {
    const [step, ...flat] = await team.workers[0].call("forecast_cells");
    const cells = [];
    for (let i = 0; i < flat.length; i += 2) cells.push([flat[i], flat[i + 1]]);
    let length = 0;
    for (let i = 1; i < points.length; i++) length += distanceNm(points[i - 1], points[i]);
    const start = Math.floor(weather.departure / HOUR) * HOUR;
    // The longest it can take, with the strongest headwind that is allowed for.
    const end = weather.departure + length * (1 + extra) / (weather.cruiseKt * 0.25) * HOUR;
    const hours = Math.ceil((end - start) / HOUR) + 1;
    const places = cells.map(([r, c]) => [r * step, ((c * step + 180) % 360 + 360) % 360 - 180]);
    const items = await forecastFor(places, start, start + (hours - 1) * HOUR, signal);

    // The altitude is not known yet, and only matters for the ground speed.
    const given = [step, hours, (weather.departure - start) / HOUR, weather.cruiseKt, weather.glideKt,
      still ? still.altitude_ft : Math.max(10000, floorFt)];
    items.forEach(({ elevation, hourly }, k) => {
      given.push(...cells[k], elevation ?? 0);
      const columns = [hourly.wind_speed_10m, hourly.wind_direction_10m,
        ...PRESSURES.flatMap((p) => ["geopotential_height", "wind_speed", "wind_direction"].map((name) => hourly[`${name}_${p}hPa`]))];
      const first = hourly.time.indexOf(hourText(start));
      if (first < 0 || first + hours > hourly.time.length) {
        throw new Refused("Open-Meteo's forecast does not cover the whole flight.");
      }
      for (let h = first; h < first + hours; h++) for (const column of columns) given.push(column[h] ?? NaN);
    });
    await team.all("set_forecast", [], Float64Array.from(given));
  }

  // --- Results ---
  // Turns the numbers from the core into what glide.calculate returns in tests/reference/glide.py.
  function unpack(data, airports, { safeRatio, unpaved }, turns) {
    let at = 0;
    const next = () => data[at++], take = (n) => Array.from(data.subarray(at, at += n));
    const [altitude_ft, average_ft, length_nm] = take(3);
    const [airport, at_nm, distance_nm, needed_ft, by_floor] = take(5);
    const count = next(), pairs = (n, size) => Array.from({ length: n }, () => take(size));
    const samples = pairs(count, 3), local_ft = take(count), assigned = take(count - 1);
    const fields = take(next()).map((i) => {
      const grass = unpaved && airports.unpaved_ft[i] > airports.paved_ft[i];
      return {
        ident: airports.ident[i], name: airports.name[i], country: airports.country[i], lat: airports.lat[i], lon: airports.lon[i],
        elev_ft: airports.elev_ft[i], private: Boolean(airports.private[i]),
        runway_ft: (grass ? airports.unpaved_ft : airports.paved_ft)[i], surface: grass ? "unpaved" : "paved",
      };
    });
    const choices = assigned.map(() => pairs(next(), 2));
    const spans = [];
    assigned.forEach((field, i) => {
      if (spans.at(-1)?.airport === field) spans.at(-1).to_nm = samples[i + 1][2];
      else spans.push({ airport: field, from_nm: samples[i][2], to_nm: samples[i + 1][2] });
    });
    const result = {
      altitude_ft, safe_ratio: safeRatio, samples, turns, length_nm, average_ft, local_ft, choices, assigned,
      airports: fields, spans, limit: { airport, at_nm, distance_nm, needed_ft, by_floor: Boolean(by_floor) },
    };
    if (at < data.length) {
      const [from_kt, to_kt] = take(2);
      const minutes = TIMES_FT.map(() => next() ? take(count) : null);
      result.wind = { times_ft: TIMES_FT, minutes, from_kt, to_kt, levels: LEVELS, tables: pairs(count, LEVELS.length * 10) };
    }
    return result;
  }

  // Returns the course corrections on one leg, and adds the grid nodes to `grid`.
  async function planLeg(index, grid, signal, onProgress) {
    const [lead] = team.workers;
    const [altitudeCount, ...places] = await team.all("leg", [index]);
    const nodes = places.length / 2;
    for (let i = 1; i < nodes - 1; i++) {
      const place = [places[2 * i], places[2 * i + 1]].map((v) => Math.round(v * 1e6) / 1e6);
      grid.set(place.join(), place);
    }
    const altitudes = new Float32Array(altitudeCount);
    await team.share(altitudeCount, 500, signal, async (worker, from, to) => {
      altitudes.set(await worker.call("altitudes", [from, to]), from);
    });
    // Messages arrive in order, so there is no need to wait for these.
    team.all("set_altitudes", [], altitudes);
    lead.call("reset_edges").catch(() => {});
    const collected = [];
    await team.share(nodes - 1, 8, signal, async (worker, from, to) => {
      if (worker === lead) return worker.call("own_edges", [from, to]);
      const rows = await worker.call("edges", [from, to]);
      const stored = lead.call("put_edges", [from], rows, [rows.buffer]);
      stored.catch(() => {});
      collected.push(stored);
    }, onProgress);
    await Promise.all(collected);
    const turns = await lead.call("search") ?? [];
    return Array.from({ length: turns.length / 2 }, (_, i) => [turns[2 * i], turns[2 * i + 1]]);
  }

  // Generator-like: calls tell({ stage, done, total }) as it goes and returns the result.
  async function planGlide(body, tell, signal) {
    const request = readRequest(body), { points } = request;
    tell({ stage: "airports", done: 0, total: 1 });
    await team.start();
    const airports = await airportTable();
    if (request.avoid) {
      tell({ stage: "airspace", done: 0, total: 1 });
      await team.loadZones();
    }
    signal.throwIfAborted();
    await team.all("begin", [], Float64Array.of(request.safeRatio, request.landingFt, request.unpaved, request.width,
      request.corrections, request.extra, request.floorFt, request.avoid, ...points.flat()));
    const calculate = async (worker, path, inWind, turns = []) =>
      unpack(await worker.call("calculate", [inWind], Float64Array.from(path.flat())), airports, request, turns);
    const lead = team.workers[0], windy = request.weather ? 1 : 0;
    if (windy) {
      tell({ stage: "weather", done: 0, total: 1 });
      const still = await calculate(lead, points, 0).catch((error) => {
        if (error instanceof Refused) return null;
        throw error;
      });
      await addWeather(request, still, signal);
      signal.throwIfAborted();
    }

    // Either path can fail alone, for example when only the nominal one has a gap.
    const notes = [], problems = [];
    const attempt = (label, work) => work.catch((error) => {
      if (!(error instanceof Refused)) throw error;
      notes.push(`${label}: ${error.message}`);
      problems.push(error.message);
      return null;
    });
    const nominalWork = attempt("Nominal path", calculate(team.workers.at(-1), points, windy));
    const grid = new Map();
    const safeWork = attempt("Safe path", (async () => {
      const path = [points[0]], turns = [], total = 100 * (points.length - 1);
      for (let i = 0; i + 1 < points.length; i++) {
        tell({ stage: "legs", done: 100 * i, total });
        if (distanceNm(points[i], points[i + 1]) >= GRID_NM) { // shorter legs have nothing to gain
          const added = await planLeg(i, grid, signal, (done, all) =>
            tell({ stage: "legs", done: 100 * i + Math.floor(99 * done / all), total }));
          turns.push(...added);
          path.push(...added);
        }
        path.push(points[i + 1]);
      }
      return calculate(lead, path, windy, turns);
    })());
    const [nominal, safe] = await Promise.all([nominalWork, safeWork]);
    signal.throwIfAborted();
    if (!nominal && !safe) throw new Refused([...new Set(problems)].join(" "));
    return { nominal, safe, grid: [...grid.values()], notes: notes.sort() };
  }

  // --- The page's requests ---
  const answer = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });

  // A stream with one JSON object per line: progress, then either a result or an error.
  function glide(body, signal) {
    const stop = new AbortController();
    signal?.addEventListener("abort", () => stop.abort());
    const encoder = new TextEncoder();
    return new Response(new ReadableStream({
      async start(controller) {
        const tell = (line) => { if (!stop.signal.aborted) controller.enqueue(encoder.encode(`${JSON.stringify(line)}\n`)); };
        let last = "";
        const progress = (line) => { // once per percent is plenty
          const key = `${line.stage}${Math.floor(100 * line.done / line.total)}`;
          if (key !== last) tell(line);
          last = key;
        };
        try {
          tell({ result: await planGlide(body, progress, stop.signal) });
        } catch (error) {
          if (!stop.signal.aborted && !(error instanceof Refused)) console.error(error);
          tell({ error: error instanceof Refused ? error.message
            : "The calculation failed. Details are in the browser's console." });
        }
        if (stop.signal.aborted) controller.error(new DOMException("Cancelled", "AbortError"));
        else controller.close();
      },
      cancel() { stop.abort(); },
    }), { headers: { "Content-Type": "application/x-ndjson" } });
  }

  async function corridor(body) {
    const { points, width } = readRoute(body);
    await team.start();
    const data = await team.workers.at(-1).call("corridor_shape", [], Float64Array.of(width, ...points.flat()));
    let at = 0;
    const lines = () => Array.from({ length: data[at++] }, () =>
      Array.from({ length: data[at++] }, () => [data[at++], data[at++]]));
    return { areas: lines(), outline: lines() };
  }

  async function readPlan({ text }) {
    if (!text?.trim()) throw new Refused("Enter a flight plan first.");
    const { loadPlan, PlanError, needsLookup } = window.flightPlans;
    try {
      const known = needsLookup(text) ? await waypoints() : new Map();
      return loadPlan(text, (ident) => known.get(ident) ?? []);
    } catch (error) {
      throw error instanceof PlanError ? new Refused(error.message) : error;
    }
  }

  window.glideBackend = async (url, { body, signal } = {}) => {
    const given = JSON.parse(body);
    if (url === "/api/glide") return glide(given, signal);
    try {
      return answer(await (url === "/api/corridor" ? corridor : readPlan)(given));
    } catch (error) {
      if (!(error instanceof Refused)) console.error(error);
      return answer({ error: error instanceof Refused ? error.message : "Something went wrong. Details are in the browser's console." }, 400);
    }
  };

  team.start().catch(() => {}); // get ready early; a problem is reported when a calculation needs it
}
