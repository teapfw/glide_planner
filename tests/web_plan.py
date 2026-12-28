"""Compare web/plan.js with flightplan.py, in a browser.

Run:  .venv\\Scripts\\python.exe tests/web_plan.py   and open the address it prints.

The page reads each plan with both and lists every difference. Not part of "unittest discover",
because it needs a browser.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "tests" / "reference")]

import flightplan as fp
from test_flightplan import WORLD, fpl, load

ROUTES = [
    "N0055A045 EDNY ZUE 4730N00930E LSZH", "n0055a045 edny zue, 4730n00930e lszh", "EDNY DCT LSZH", "EDNY ZUE/N0090A065 LSZH",
    "skyvector.com/?fpl=%20EDNY%20LSZH", "https://skyvector.com/?ll=47.5,9.5&chart=301&zoom=3&fpl=N0055A045+EDNY%20ZUE%20LSZH",
    "EDNY 473015N0094530E 4730.5N00930.5E 3345S/15112W 33S151E", "KATL MCN KAGS", "ATL KAGS", "KATL ATL090020 KAGS",
    "KATL ATL400020 KAGS", "KATL MCN V5 KAGS", "KBFI S50 KTIW", "S50 KTIW", "KATL S50 KAGS", "EDNY QQXZQ LSZH", "EDNY A&B<C> LSZH",
    "EDNY ZUE EDNY", "40N170E 40N170W", "4730N930E 47N009E", "4730N093E EDNY", "4760N00930E EDNY", "9130N00930E EDNY",
    "4730N18130E EDNY", "", "  ,", "EDNY", "N0055A045", "https://skyvector.com/?ll=1,2", "NOPE NADA", "http://[bad", " ".join(["EDNY"] * 300),
]
FILES = [
    fpl(("EDNY", "AIRPORT", 47.6713, 9.5114), ("ZUE", "VOR", 47.5922, 8.8177), ("WPT003", "USER WAYPOINT", 47.504167, 9.758333), ("LSZH", "AIRPORT", 47.4581, 8.5481)),
    fpl(("EDNY", "AIRPORT", 47.6713, 9.5114), ("ZUE", "VOR", 47.5922, 8.8177), ("EDNY", "AIRPORT", 47.6713, 9.5114)),
    "\ufeff \n" + fpl(("EDNY", "AIRPORT", 47.6713, 9.5114), ("LSZH", "AIRPORT", 47.4581, 8.5481)),
    fpl(("KATL", "AIRPORT", 47.5, 9.5), ("LSZH", "AIRPORT", 47.4581, 8.5481)), fpl(("RIDGE", "USER WAYPOINT", 47.5, 9.5), ("LSZH", "AIRPORT", 47.4581, 8.5481)),
    fpl(("lower", "ODD", 1, 2), ("A &amp; B", "INT", -1, -2)), fpl(("A1", "AIRPORT", "nan", 1), ("B1", "AIRPORT", 1, 1)), fpl(("A1", "VOR", "", 1), ("B1", "VOR", 1, 1)),
    fpl(("A1", "VOR", 95, 1), ("B1", "VOR", 1, 1)), "<flight-plan", "<kml/>", "<flight-plan/>", '<!DOCTYPE x [<!ENTITY a "b">]><flight-plan/>',
    "<flight-plan><route><route-point><waypoint-identifier>X</waypoint-identifier></route-point></route></flight-plan>",
]

PAGE = """<!DOCTYPE html><meta charset="utf-8"><title>Flight plans in JavaScript and Python</title>
<h1 id="result">Comparing…</h1><pre id="differences"></pre><script src="plan.js"></script><script>
function differ(a, b, at = "") {
  if (typeof a === "number" && typeof b === "number") return Math.abs(a - b) < 1e-9 ? [] : [`${at}: ${a} not ${b}`];
  if (a && b && typeof a === "object" && typeof b === "object") {
    return [...new Set([...Object.keys(a), ...Object.keys(b)])].flatMap((key) => differ(a[key], b[key], `${at}.${key}`));
  }
  return a === b ? [] : [`${at}: ${JSON.stringify(a)} not ${JSON.stringify(b)}`];
}
(async () => {
  const { world, cases } = await (await fetch("cases")).json(), { loadPlan, PlanError } = flightPlans, found = [];
  for (const { text, expected } of cases) {
    let got;
    try { got = loadPlan(text, (ident) => world.filter((p) => p.ident === ident)); } catch (error) { got = { error: error instanceof PlanError ? error.message : `CRASHED: ${error.stack}` }; }
    found.push(...differ(got, expected, JSON.stringify(text.slice(0, 60))));
  }
  document.getElementById("result").textContent = found.length ? `${found.length} differences` : `All ${cases.length} plans agree`;
  document.getElementById("differences").textContent = found.join("\\n");
})();
</script>"""


def expected(text: str) -> dict:
    try:
        return load(text)
    except fp.PlanError as error:
        return {"error": str(error)}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/cases":
            kind, body = "application/json", json.dumps({"world": [vars(p) for p in WORLD], "cases": [
                {"text": t, "expected": expected(t)} for t in ROUTES + FILES]})
        elif self.path == "/plan.js":
            kind, body = "text/javascript", (ROOT / "web" / "plan.js").read_text(encoding="utf-8")
        else:
            kind, body = "text/html", PAGE
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("http://localhost:8052  (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", 8052), Handler).serve_forever()
