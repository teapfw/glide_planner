# Glide Planner

A web map that looks for a route and cruise altitude from which an aeroplane could always glide to a
landing field.

**Live: https://teapfw.github.io/glide_planner/**

> **For exploratory and simulation purposes only. Not to be used for primary navigation or flight planning.**
> It knows nothing about terrain, and the airport and airspace data is not certified.

You enter a route, or import a Garmin `.fpl` file, and describe the aircraft. It finds:

- the lowest cruise altitude that keeps a landing field in reach along your own route (the *nominal* path)
- a *safe* path nearby that needs less altitude on the way, with a limited number of course corrections

It can take forecast winds into account, stay out of class B airspace, and export the safe path as `.fpl`.

## How it works

Everything is calculated in the visitor's browser. The site is a set of plain files on GitHub Pages.

| Part | Where | What it does |
|---|---|---|
| Page | `web/index.html`, `static/` | The map, the dialog and the results |
| Engine | `web/engine.js`, `web/worker.js` | Shares the work out over several web workers, and gets the wind forecast from Open-Meteo |
| Core | `core/` | The calculations, in Rust, compiled to WebAssembly |
| Plan reader | `web/plan.js` | Reads routes, SkyVector links and `.fpl` files |
| Charts | `web/tiles.js`, `tile-proxy/` | Gets OpenAIP's chart tiles through a small Cloudflare Worker, which keeps the API key secret |
| Build | `build_site.py`, `openaip.py`, `airports.py`, `airspace.py` | Compiles the core, downloads OpenAIP's data and writes `site/` |
| Tests | `tests/` | See [Tests](#tests) |

`web/worker.js` is a web worker, which runs in the browser. `tile-proxy/worker.js` is a Cloudflare Worker, which
runs on Cloudflare's servers. They have nothing else in common.

## Setting up a computer

The commands are for PowerShell on Windows, in the project folder.

1. Install [Python](https://www.python.org/downloads/) 3.13 or later and [Rust](https://rustup.rs/), then add
   Rust's WebAssembly target:

   ```powershell
   rustup target add wasm32-unknown-unknown
   ```

2. Install the Python packages:

   ```powershell
   py -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
   ```

3. Create a free API client in your profile at [openaip.net](https://www.openaip.net), under **API Clients**. Copy
   `.env.example` to `.env` and put the key in it. Git ignores `.env`; never commit the key.

## Developing locally

Build the site, then serve it at http://localhost:8051:

```powershell
.venv\Scripts\python.exe build_site.py
```

```powershell
.venv\Scripts\python.exe serve_site.py
```

- **After any change, build again and refresh the page.** The server can stay running. Edit the sources, not
  `site/`: every build replaces that folder.
- **The first build takes a few minutes**, because it downloads OpenAIP's data. That is kept for a week in the
  `*_cache*.json` files. Delete them to download it again sooner.
- **Charts come straight from OpenAIP** with the key in `.env`, so Cloudflare's daily allowance is not used. The key
  is only given to pages on this computer and is never written to `site/`.
- **To try the real tile proxy**, stop the server and start it with the proxy's address. Keep port 8051, the only
  local one the proxy accepts:

  ```powershell
  .venv\Scripts\python.exe serve_site.py --proxy https://glide-planner-tiles.teapfw.workers.dev
  ```

### Tests

Build first, because some tests run the compiled core.

```powershell
.venv\Scripts\python.exe -m unittest discover tests
```

The Rust core and `web/plan.js` were ported from Python. The originals are kept in `tests/reference/`. They are not
part of the site, but they are how the tests know that the answers are right, and their comments explain the methods:

| To change | Edit | And the reference |
|---|---|---|
| Glides, altitudes and landing fields | `core/src/glide.rs` | `glide.py` |
| The safe path | `core/src/` `roadmap.rs`, `corridor.rs`, `chart.rs`, `search.rs` | `roadmap.py` |
| Wind | `core/src/winds.rs`, `web/engine.js` | `winds.py` |
| Reading flight plans | `web/plan.js` | `flightplan.py` |

**A change to a calculation has to be made in both places**, or `test_core.py` fails.

Reading flight plans needs a browser to test. Run this, open the address it prints, and it should say that all plans agree:

```powershell
.venv\Scripts\python.exe tests\web_plan.py
```

## Publishing

Every push to `main` runs [`.github/workflows/publish.yml`](.github/workflows/publish.yml). It runs the tests, builds
the site and publishes it, which takes a few minutes. If anything fails, the old site stays up. It also runs every
Monday, for fresh OpenAIP data. The [Actions tab](https://github.com/teapfw/glide_planner/actions) shows each run,
and can start one by hand.

### Setting it up from scratch

1. **Tile proxy.** Follow [tile-proxy/README.md](tile-proxy/README.md) and note the proxy's address.
2. **Repository.** On a free GitHub account it has to be public for Pages. That includes its whole history, so check
   first that no key was ever committed.
3. **Settings > Secrets and variables > Actions:**

   | Tab | Name | Value |
   |---|---|---|
   | Secrets | `OPENAIP_API_KEY` | Your OpenAIP key, used to download the data during the build |
   | Variables | `TILE_PROXY` | The proxy's address, starting with `https://` |

4. **Settings > Pages:** set **Source** to **GitHub Actions**, not "Deploy from a branch".
5. **Push `main`.** For another account or repository, change the addresses in this file and `ALLOWED_ORIGINS` in
   the proxy.

## Problems

| Problem | Likely cause |
|---|---|
| No charts on the live site | Look at the Worker in the Cloudflare dashboard. The free plan stops at 100,000 requests a day. Also check its `OPENAIP_API_KEY` and `ALLOWED_ORIGINS`. |
| No charts locally | The key in `.env` is missing or wrong, or OpenAIP's rate limit was reached. The page says which. |
| `--proxy` shows no charts locally | The proxy only accepts the addresses in `ALLOWED_ORIGINS`, so use http://localhost:8051. |
| The workflow stops at "Check the settings" | The secret or variable it names is missing. |
| The data is old | GitHub pauses weekly runs after 60 days without activity in the repository. Turn them on again in the Actions tab. |
| The address is already in use | Another `serve_site.py` is running. Stop it with Ctrl+C. |

## Data and licences

| Source | Used for | Terms |
|---|---|---|
| [OpenAIP](https://www.openaip.net/legal) | Airports, class B airspace, waypoints and charts | CC BY-NC 4.0 |
| [OpenStreetMap](https://operations.osmfoundation.org/policies/tiles/) | Street map | Tile usage policy, with credit |
| [OpenTopoMap](https://opentopomap.org/about) | Terrain map | CC BY-SA |
| [Open-Meteo](https://open-meteo.com/en/terms) | Wind forecasts | CC BY 4.0; free for non-commercial use, under 10,000 calls a day |

The files in `site/data/` are OpenAIP's data, reduced and simplified, and stay under
[CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/). The credits on the map are a condition of these
licences, so keep them visible.

This site is free and non-commercial. Read the terms again before changing that: Open-Meteo's free service does not
allow adverts or subscriptions, and OpenAIP does not allow selling its data.
