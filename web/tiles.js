"use strict";
// OpenAIP's chart tiles for the static site. config.js decides where they come from: the tile
// proxy, which holds the key, or OpenAIP itself with a key given by serve_site.py.
window.openaipLayer = (options) => {
  const { tileProxy, openaipKey } = window.GLIDE_CONFIG;
  if (!openaipKey) return L.tileLayer(`${tileProxy}/{z}/{x}/{y}.png`, { ...options, crossOrigin: true });

  const KEEP_MS = 7 * 24 * 3600e3, SAVED = "x-saved-at";
  const PROBLEMS = {
    401: "OpenAIP rejected the API key. Check it in .env.", 403: "OpenAIP rejected the API key. Check it in .env.",
    429: "OpenAIP rate limit reached. Wait a moment.",
  };

  // The image of a tile, or null where OpenAIP has nothing to draw. Kept for a week, because OpenAIP limits requests.
  async function load({ x, y, z }, signal) {
    const url = `https://api.tiles.openaip.net/api/data/openaip/${z}/${x}/${y}.png`;
    const cache = await caches.open("openaip-tiles");
    let response = await cache.match(url);
    if (!response || Date.now() - response.headers.get(SAVED) > KEEP_MS) {
      let fresh;
      try {
        fresh = await fetch(url, { headers: { "x-openaip-api-key": openaipKey }, signal });
      } catch (error) {
        signal.throwIfAborted();
        if (!response) throw new Error("Could not reach OpenAIP.", { cause: error });
      }
      if (fresh?.ok) {
        response = new Response(fresh.status === 204 ? "" : await fresh.blob(), { headers: { [SAVED]: Date.now() } });
        await cache.put(url, response.clone());
      } else if (!response) {
        throw new Error(PROBLEMS[fresh.status] ?? `OpenAIP returned HTTP ${fresh.status}.`);
      }
    }
    const image = await response.blob();
    return image.size ? image : null;
  }

  const Direct = L.GridLayer.extend({
    createTile(coords, done) {
      const tile = document.createElement("img"), stop = new AbortController();
      tile.alt = "";
      tile.stop = () => stop.abort();
      load(coords, stop.signal).then((image) => {
        if (!image) return done(null, tile);
        tile.onload = () => { URL.revokeObjectURL(tile.src); done(null, tile); };
        tile.onerror = () => done(new Error("OpenAIP sent a chart tile that could not be shown."), tile);
        tile.src = URL.createObjectURL(image);
      }).catch((error) => { if (!stop.signal.aborted) done(error, tile); });
      return tile;
    },
  });
  const layer = new Direct(options);
  layer.on("tileunload", ({ tile }) => tile.stop());
  return layer;
};
