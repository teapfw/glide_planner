// Cloudflare Worker that hands out OpenAIP's chart tiles without giving away the API key.
// Set-up is described in README.md.

const KEEP_SECONDS = 7 * 24 * 3600;
const MIN_ZOOM = 2, MAX_ZOOM = 17;

export default {
  async fetch(request, env, context) {
    const origin = request.headers.get("Origin") ?? "";
    // Keeps other websites from using it. A program can send any origin, so this is no more than that.
    if (!env.ALLOWED_ORIGINS.split(",").map((o) => o.trim()).includes(origin)) return problem("Not allowed.", 403, origin);
    if (request.method !== "GET") return problem("Not allowed.", 405, origin);
    const match = /^\/(\d{1,2})\/(\d{1,6})\/(\d{1,6})\.png$/.exec(new URL(request.url).pathname);
    const [z, x, y] = match ? match.slice(1).map(Number) : [];
    if (!match || z < MIN_ZOOM || z > MAX_ZOOM || Math.max(x, y) >= 2 ** z) return problem("No such tile.", 404, origin);

    // Without the query, so that nobody can get past the cache with one.
    const key = new URL(`/${z}/${x}/${y}.png`, request.url).href;
    let tile = await caches.default.match(key);
    if (!tile) {
      let upstream;
      try {
        upstream = await fetch(`https://api.tiles.openaip.net/api/data/openaip/${z}/${x}/${y}.png`,
          { headers: { "x-openaip-api-key": env.OPENAIP_API_KEY } });
      } catch {
        return problem("Could not reach OpenAIP.", 502, origin);
      }
      if (upstream.status === 401 || upstream.status === 403) return problem("OpenAIP rejected the API key.", 502, origin);
      if (upstream.status === 429) return problem("OpenAIP rate limit reached. Wait a moment.", 429, origin);
      const empty = upstream.status === 204; // nothing to draw there
      if (!empty && !(upstream.ok && upstream.headers.get("Content-Type")?.startsWith("image/"))) {
        return problem(`OpenAIP returned HTTP ${upstream.status}.`, 502, origin);
      }
      tile = new Response(empty ? EMPTY : upstream.body, {
        headers: { "Content-Type": empty ? "image/svg+xml" : "image/png", "Cache-Control": `public, max-age=${KEEP_SECONDS}` },
      });
      context.waitUntil(caches.default.put(key, tile.clone()));
    }
    return allow(new Response(tile.body, tile), origin);
  },
};

const EMPTY = '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>';

function allow(response, origin) {
  response.headers.set("Access-Control-Allow-Origin", origin);
  response.headers.set("Vary", "Origin");
  return response;
}

function problem(error, status, origin) {
  return allow(Response.json({ error }, { status, headers: { "Cache-Control": "no-store" } }), origin || "null");
}
