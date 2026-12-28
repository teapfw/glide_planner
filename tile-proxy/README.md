# Tile proxy

A Cloudflare Worker that hands out OpenAIP's chart tiles to the published site without giving away the API key. It
keeps each tile for a week. Local testing does not need it, because `serve_site.py` uses your key directly.

The free plan allows 100,000 requests a day and stops there, so it cannot run up a bill.

## In the dashboard

1. At [dash.cloudflare.com](https://dash.cloudflare.com), open **Workers & Pages** and create a Worker from the
   **Hello World** example, not by uploading static files. Name it `glide-planner-tiles` and deploy it.
2. **Check the address before sharing it.** Cloudflare may base the `NAME` in `glide-planner-tiles.NAME.workers.dev`
   on your email address, and everyone who visits the site can see it. To change it for free, use **Change** next to
   the subdomain on the Workers & Pages overview. A new address can take a few minutes to work.
3. Choose **Edit code**, replace everything with the contents of [worker.js](worker.js), and deploy.
4. Under **Settings > Variables and Secrets**, add these and deploy:

   | Type | Name | Value |
   |---|---|---|
   | Text | `ALLOWED_ORIGINS` | `https://teapfw.github.io,http://localhost:8051` |
   | Secret | `OPENAIP_API_KEY` | Your OpenAIP key |

5. Put the address in the `TILE_PROXY` variable on GitHub, starting with `https://`. See the
   [main README](../README.md#publishing).

After changing `worker.js`, repeat step 3. Publishing the site does not update the Worker.

## With Wrangler

The same from the command line, which needs Node.js. In this folder:

    npx wrangler login
    npx wrangler secret put OPENAIP_API_KEY
    npx wrangler deploy

`ALLOWED_ORIGINS` then comes from `wrangler.toml`, and replaces the one in the dashboard.

To run the proxy itself on this computer, put `OPENAIP_API_KEY=…` in `tile-proxy/.dev.vars`, start
`npx wrangler dev`, and point the local site at it: `serve_site.py --proxy http://localhost:8787`.

## Testing it

Opening the address in a browser says "Not allowed", which is right: it only answers the sites in `ALLOWED_ORIGINS`.
To test it, serve the site through it, as the [main README](../README.md#developing-locally) describes.

That list stops other websites from using the proxy, but not a program that pretends to be the site. A secret in the
page would not help, since every visitor could read it. If someone abuses it, add a rate limit in Cloudflare,
replace the key, or turn the Worker off.
