# Tile proxy

Only needed for the published site. For local testing `serve_site.py` can use your OpenAIP key directly.

Needs Node.js. In this folder:

    npx wrangler login
    npx wrangler secret put OPENAIP_API_KEY
    npx wrangler deploy

`deploy` prints the proxy's address. To build the site for it:

    .venv\Scripts\python.exe build_site.py --proxy https://glide-planner-tiles.<you>.workers.dev

`ALLOWED_ORIGINS` in `wrangler.toml` lists the sites that may use the proxy.

To run the proxy itself on this computer, put `OPENAIP_API_KEY=…` in `tile-proxy/.dev.vars`, start
`npx wrangler dev`, and point the local site at it: `serve_site.py --proxy http://localhost:8787`.
