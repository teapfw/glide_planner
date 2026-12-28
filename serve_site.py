"""Try the static site from build_site.py on this computer.

Run:  .venv\\Scripts\\python.exe serve_site.py

By default the page gets the aviation charts straight from OpenAIP with the key in .env, so the
Cloudflare proxy is not used. With --proxy it uses a proxy, as the published site does.
"""

import argparse
import json
import os
import threading
import webbrowser
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"


class Handler(SimpleHTTPRequestHandler):
    # Windows may have other ideas about some of these.
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript", ".wasm": "application/wasm",
                      ".gz": "application/gzip", ".css": "text/css"}

    def __init__(self, *args, config: dict, **kwargs):
        self.config = config
        super().__init__(*args, directory=str(SITE), **kwargs)

    def do_GET(self):
        # Another site could point a name of its own at this computer, to read the key.
        if self.headers.get("Host", "").rsplit(":", 1)[0] not in ("localhost", "127.0.0.1"):
            return self.send_error(403)
        if self.path.split("?")[0] != "/config.js":
            return super().do_GET()
        # Other sites could load this as a script, too.
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return self.send_error(403)
        body = f"window.GLIDE_CONFIG = {json.dumps(self.config)};\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *args):
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8051)
    parser.add_argument("--proxy", default="", help="address of a tile proxy to use instead of the key in .env")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not (SITE / "index.html").exists():
        raise SystemExit("There is no site yet. Run build_site.py first.")
    load_dotenv(ROOT / ".env")
    key = os.environ.get("OPENAIP_API_KEY", "").strip()
    config = {"tileProxy": args.proxy.rstrip("/")} if args.proxy else {"tileProxy": "", "openaipKey": key}
    url = f"http://localhost:{args.port}"
    print(f"Static Glide Planner: {url}  (Ctrl+C to stop)")
    print(f"Charts: {f'through {args.proxy}' if args.proxy else 'straight from OpenAIP' if key else 'off, no key in .env'}")
    if not args.no_browser:
        threading.Timer(1, webbrowser.open, [url]).start()
    try:
        ThreadingHTTPServer(("127.0.0.1", args.port), partial(Handler, config=config)).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
