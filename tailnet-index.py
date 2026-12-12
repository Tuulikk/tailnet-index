#!/usr/bin/env python3
"""tailnet-index — rotsidan för maskinens tailnet.

Ligger bakom `tailscale serve` på roten (https://<host>.ts.net/) och listar
ALLA projekt som exponerats via `tailscale serve`, med länkar per port.

Principer:
- Ingen doc-drift: portlistan hämtas LEVANDE från
  `tailscale serve status --json` vid varje anrop. Nya `serve`-poster
  dyker upp automatiskt; döda försvinner.
- Driftsynlig: en port som saknas i registret (REGISTRY nedan) listas som
  "Okänd tjänst" i stället för att döljas — registret ska hållas aktuell
  av den som lägger upp tjänsten.
- Stdlib bara; bindar 127.0.0.1 (tailscale serve proxyar).
"""
import html
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import strftime

# Port -> (namn, beskrivning). Hålls aktuell av den som exponerar tjänsten.
# En port som saknas här listas som "Okänd tjänst" — uppdatera då registret.
REGISTRY = {
    5055: ("Torsk", "Fråge- och svarsmotor (GEDE UI)"),
    8080: ("PolyStrata", "LLM-strata-API (OpenAI-kompatibelt)"),
    8504: ("PI WEB", "PI WEB-app"),
    9530: ("GnawPlanner", "Personlig planering — dag/vecka/månad (etapp 1)"),
    9630: ("GnawRelay", "Samordningsserver — board, ärenden, regler"),
}

# Den egna index-porten listas inte (den ÄR sidan): 4430 = lokal lyssnare,
# 443 = indexet självt bakom tailscale serve-roten.
SELF_PORTS = {4430, 443}


def served_ports():
    """Ports exponerade via `tailscale serve` (HTTPS), sorterade."""
    out = subprocess.run(
        ["tailscale", "serve", "status", "--json"],
        capture_output=True, text=True, timeout=10,
    )
    if out.returncode != 0:
        raise RuntimeError(f"tailscale serve status --json: {out.stderr.strip()}")
    data = json.loads(out.stdout)
    tcp = data.get("TCP", {})
    ports = sorted(int(p) for p in tcp.keys() if tcp[p].get("HTTPS"))
    return [p for p in ports if p not in SELF_PORTS]


def render(ports, error=None):
    host = "pika-miss-and-love-you.ilish-pollux.ts.net"
    rows = []
    if error:
        rows.append(
            f'<p class="error">tailscale CLI svarade inte: {html.escape(str(error))}'
            " — listan visar därför inget. (Tjänsten är uppe; sidan är det inte.)</p>"
        )
    else:
        for port in ports:
            name, desc = REGISTRY.get(port, (None, None))
            if name is None:
                name, desc = (
                    "Okänd tjänst",
                    f"proxy till 127.0.0.1:{port} — saknas i tailnet-index-registret",
                )
                cls = "unknown"
            else:
                cls = "known"
            url = f"https://{host}:{port}/"
            rows.append(
                f'<li class="{cls}"><a href="{url}">{html.escape(name)}</a>'
                f'<span class="port">:{port}</span>'
                f"<p>{html.escape(desc)}</p></li>"
            )
        if not ports:
            rows.append("<p>Inga tjänster exponerade via tailscale serve.</p>")
    stamp = strftime("%Y-%m-%d %H:%M")
    return f"""<!doctype html>
<html lang="sv" data-theme="tailnet-dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tailnet — {html.escape(host)}</title>
<style>
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: #0d0f14; color: #e9eaf0;
       font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }}
main {{ max-width: 40rem; margin: 3rem auto; padding: 0 1rem; }}
h1 {{ font-size: 1.3rem; margin: 0 0 0.2rem; }}
.sub {{ color: #737a90; font-size: 0.85rem; margin: 0 0 1.5rem; }}
ul {{ list-style: none; padding: 0; display: grid; gap: 0.6rem; }}
li {{ background: #1c1f29; border: 1px solid #2b3040; border-radius: 8px;
      padding: 0.7rem 0.9rem; }}
li.unknown {{ border-color: #e2a83d55; }}
a {{ color: #5b9dd9; font-weight: 600; font-size: 1.05rem;
     text-decoration: none; }}
a:hover {{ color: #79b3e8; }}
.port {{ color: #737a90; font-size: 0.8rem; margin-left: 0.4rem; }}
li p {{ margin: 0.2rem 0 0; color: #b4b8c8; font-size: 0.88rem; }}
.error {{ color: #e05a5a; }}
footer {{ margin-top: 2rem; color: #737a90; font-size: 0.75rem; }}
</style>
</head>
<body>
<main>
<h1>Tailnet — pika-miss-and-love-you</h1>
<p class="sub">Projekt som går att nå via Tailscale (tailnet only).</p>
<ul>
{''.join(rows)}
</ul>
<footer>tailnet-index · portlistan läses live från <code>tailscale serve status</code> · {stamp}</footer>
</main>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path not in ("/", "/index.html"):
            self.send_response(404)
            self.end_headers()
            return
        try:
            body = render(served_ports()).encode("utf-8")
        except Exception as e:  # CLI nere/ändrad: visa fel, dölj inget tyst
            body = render([], error=e).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        sys.stderr.write("[tailnet-index] %s\n" % (fmt % args))


def main():
    port = 4430
    if len(sys.argv) > 1:
        port = int(sys.argv[1])
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"[tailnet-index] lyssnar på 127.0.0.1:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
