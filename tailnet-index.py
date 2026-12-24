#!/usr/bin/env python3
"""tailnet-index — rotsida och kontrollpanel för maskinens tailnet.

Ligger bakom `tailscale serve` på roten (https://<host>.ts.net/) och listar
ALLA projekt som exponerats via `tailscale serve` — plus direkt-bindna
tjänster (t.ex. OpenCode som lyssnar på tailnet-IP:et i stället).

Principer:
- Ingen doc-drift: portlistan hämtas LEVANDE från
  `tailscale serve status --json` vid varje anrop; OpenCode:s URL läses
  live från `~/.local/state/opencode/service.json`. Nya `serve`-poster
  dyker upp automatiskt.
- Driftsynlig: en port som saknas i registret (REGISTRY nedan) listas som
  "Okänd tjänst" i stället för att döljas.
- Status: varje tjänst probas (HTTP GET mot lokalt gränssnitt) → grön
  punkt = svarar, röd = nere. Nere-tjänster listas kvar — de ska kunna
  startas.
- Kontroll: "=" -knappen öppnar en meny med start/stopp (POST-endpoint,
  kommandona kommer ENDAST från REGISTRY — aldrig från anropet).
  "(i)" -knappen visar hur projektet är serverat.
- Stdlib bara; bindar 127.0.0.1 (tailscale serve proxyar).
"""
import getpass
import html
import http.client
import json
import mimetypes
import os
import re
import signal
import shutil
import socket
import ssl
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import strftime
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, quote, unquote, urlparse

# ------------------------------------------------ konfig (config.json)
# Publik kod ska inte veta vilken maskin den kör på: hostname, sökvägar,
# exponering och eventuell token bor i config.json bredvid skriptet
# (se config.example.json). TAILNET_INDEX_CONFIG överrider för tester.
PANEL_DIR = os.path.dirname(os.path.abspath(__file__))
VALID_EXPOSURE = ("tailscale", "local", "lan", "manual")


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


CONFIG_FILE = (os.environ.get("TAILNET_INDEX_CONFIG")
               or os.path.join(PANEL_DIR, "config.json"))
CFG = _load_json(CONFIG_FILE)
CFG.setdefault("exposure", "tailscale")
if CFG["exposure"] not in VALID_EXPOSURE:
    CFG["exposure"] = "tailscale"
CFG.setdefault("hostname", "")
CFG.setdefault("local_port", 4430)
CFG.setdefault("state_dir", "~/.local/state/tailnet-index")
CFG.setdefault("opencode_state", "~/.local/state/opencode/service.json")
CFG.setdefault("lan_ip", "")
CFG.setdefault("token", "")
CFG.setdefault("registry_file", "registry.json")
TOKEN = str(CFG["token"])
REGISTRY_FILE = (os.environ.get("TAILNET_INDEX_REGISTRY")
                 or (CFG["registry_file"] if os.path.isabs(CFG["registry_file"])
                     else os.path.join(PANEL_DIR, CFG["registry_file"])))
BOOKMARKS_FILE = (os.environ.get("TAILNET_INDEX_BOOKMARKS")
                  or os.path.join(PANEL_DIR, "bookmarks.json"))
BOOKMARKS_ASSETS_DIR = os.path.join(os.path.dirname(BOOKMARKS_FILE),
                                    "bookmarks-assets")


def _abspath(p):
    return os.path.expanduser(p) if p else ""


def load_registry():
    """Läs registry.json — panelens poster är data, inte kod."""
    return _load_json(REGISTRY_FILE)


_host_cache = {"ts": 0.0, "host": ""}

_ts_bin_cache = {"bin": None}


def _ts_fallback_path():
    """Tysta OS-specifika fallback-sökvägar (ingen PATH-träff)."""
    if _OS == "darwin":
        for c in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                  "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale"):
            if os.path.exists(c):
                return c
    elif _OS == "win32":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        lad = os.environ.get("LocalAppData") or ""
        for c in (os.path.join(pf, "Tailscale", "tailscale.exe"),
                  os.path.join(lad, "Tailscale", "tailscale.exe") if lad else None):
            if c and os.path.exists(c):
                return c
    return None


def tailscale_bin():
    """tailscale-binär: PATH först, sedan tysta OS-fallback. Lat —
    cachar endast en uppslagen sökväg; om inget hittades returneras
    'tailscale' (PATH-hopp) och nästa anrop försöker igen. Så en senare
    installation/PATH-ändring plockas upp utan omstart."""
    if _ts_bin_cache["bin"]:
        return _ts_bin_cache["bin"]
    p = shutil.which("tailscale") or _ts_fallback_path()
    if p:
        _ts_bin_cache["bin"] = p
    return p or "tailscale"


def current_host():
    """Hostname för externa URL:er: config > härleds ur serve-status >
    localhost-fallback. Cachad 60 s (serve-status är subprocess-tung)."""
    if CFG.get("hostname"):
        return CFG["hostname"]
    if CFG["exposure"] == "tailscale":
        if time.time() - _host_cache["ts"] > 60 or not _host_cache["host"]:
            try:
                out = subprocess.run(
                    [tailscale_bin(), "serve", "status", "--json"],
                    capture_output=True, text=True, timeout=10)
                for key in (json.loads(out.stdout or "{}").get("Web") or {}):
                    host = key.rsplit(":", 1)[0]
                    if host and host not in ("0.0.0.0", "::"):
                        _host_cache["host"] = host
                        break
            except Exception:
                pass
            _host_cache["ts"] = time.time()
        return _host_cache["host"] or "localhost"
    return "localhost"


def _detect_lan_ip():
    """Första routingbara IPv4-adressen (utan att skicka trafik)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def _is_loopback_host(host):
    return host in ("127.0.0.1", "localhost", "::1")


def entry_url_variants(conf, port, direct=False, state_url=None):
    """URL-alternativ för en post: (huvud-URL, [(etikett, URL), ...]).

    Explicit 'url' i registret vinner alltid. Annars defaultar huvud-URL:en
    till Tailscale-rutten när den finns (tailscale-läget), sedan
    exponeringsbackendens rutt. Etikettlistan ('Tailscale', 'Local', 'LAN',
    ...) returneras bara när posten har mer än en nåbar väg och varje
    etikett länkar till sin egen URL.
    """
    override = conf.get("url")
    if override:
        return override, []
    exposure = CFG["exposure"]
    scheme = conf.get("scheme", "http")
    local = ts = lan = state_primary = None
    if state_url:
        parsed = urlparse(state_url)
        state_primary = state_url
        host = parsed.hostname or ""
        path = parsed.path or "/"
        sport = parsed.port or port
        if _is_loopback_host(host):
            local = state_url
            if sport:
                if exposure == "tailscale":
                    ts = f"https://{current_host()}:{sport}{path}"
                elif exposure == "lan":
                    lan = (f"http://{CFG.get('lan_ip') or _detect_lan_ip()}"
                           f":{sport}{path}")
        else:
            if sport:
                local = f"{scheme}://127.0.0.1:{sport}{path}"
            if exposure == "tailscale":
                ts = state_url
            elif exposure == "lan" and sport:
                lan = (f"http://{CFG.get('lan_ip') or _detect_lan_ip()}"
                       f":{sport}{path}")
    elif port:
        if direct:
            local = f"{scheme}://127.0.0.1:{port}/"
            if exposure == "tailscale":
                ts = f"http://{tailnet_ip()}:{port}/"
        else:
            local = f"{scheme}://127.0.0.1:{port}/"
            if exposure == "tailscale":
                ts = f"https://{current_host()}:{port}/"
        if exposure == "lan":
            lan = f"http://{CFG.get('lan_ip') or _detect_lan_ip()}:{port}/"

    if exposure == "tailscale":
        primary = ts or state_primary
        cands = []
        if ts:
            cands.append(("Tailscale", ts))
        if local and local != ts:
            cands.append(("Local", local))
    elif exposure == "local":
        primary = local or state_primary
        cands = [("Local", primary)] if primary else []
    elif exposure == "lan":
        primary = lan or state_primary
        cands = []
        if lan:
            cands.append(("LAN", lan))
        if local and local != primary:
            cands.append(("Local", local))
    else:  # manual
        primary = state_primary
        cands = []
    return primary, cands if len(cands) > 1 else []


def entry_url(conf, port, direct=False):
    """Extern huvud-URL per post (bevarad API-yta)."""
    return entry_url_variants(conf, port, direct)[0]
LOCAL_PORT = int(CFG["local_port"])

# Den egna index-porten listas inte (den ÄR sidan): 4430 = lokal lyssnare,
# 443 = indexet självt bakom tailscale serve-roten.
# Registret bor i registry.json — panelens poster är data, inte kod.
# Publikt repo skeppar registry.example.json; din riktiga är gitignored.
REGISTRY_ERROR = None
_REG_DATA = load_registry()
REGISTRY = _REG_DATA.get("registry", {})
DIRECT = _REG_DATA.get("direct", {})
SELF_PORTS = set(_REG_DATA.get("self_ports", [443, 4430]))
# Användarens ordning (drag-ordning, sparas i registry.json "order").
# Tom lista = default: kända portar numeriskt, port=None (OpenCode) sist.
ORDER = list(_REG_DATA.get("order", []))


def reload_registry():
    """Läs om registry.json (för tester och en framtida läs om-knapp)."""
    global _REG_DATA, REGISTRY, DIRECT, SELF_PORTS, ORDER, REGISTRY_ERROR
    _REG_DATA = load_registry()
    REGISTRY = _REG_DATA.get("registry", {})
    DIRECT = _REG_DATA.get("direct", {})
    SELF_PORTS = set(_REG_DATA.get("self_ports", [443, 4430]))
    ORDER = list(_REG_DATA.get("order", []))
    REGISTRY_ERROR = None if _REG_DATA else (
        f"registry.json saknas eller är tom ({REGISTRY_FILE}) — kopiera "
        "registry.example.json och fyll i dina tjänster")

OPENCODE_STATE = _abspath(CFG["opencode_state"])
STATE_DIR = _abspath(CFG["state_dir"])
LOG_DIR = os.path.join(STATE_DIR, "logs")
EVENTS_FILE = os.path.join(STATE_DIR, "events.jsonl")
SAMPLES_FILE = os.path.join(STATE_DIR, "samples.jsonl")

# Händelsespår: panel-händelser loggas med by="panel", övergångar som
# panelen inte orsakade med by="mätt" (källmärkning — panelen påstår
# aldrig att den gjorde något den inte gjorde). Dedupfönstret hindrar
# att samma övergång loggas två gånger efter en panel-åtgärd.
_last_alive = {}
_recent_panel = {}
_last_sample = {"ts": 0.0}

# Central OS-detektion: 'linux' | 'darwin' (macOS) | 'win32' (Windows).
# All plattformsgrening i filen branchar på denna — en kodbase, dispatch
# vid körtid. Sys är redan importerat (rad 34), inget nytt beroende.
_OS = sys.platform

SYSTEMCTL = shutil.which("systemctl") or "/usr/bin/systemctl"
SS_BIN = shutil.which("ss") or "/usr/bin/ss"
MOTOR2 = ""  # avvecklad som konstant — binärsökvägar bor i registry.json

# Registret: id -> metadata. Id är porten (som str) eller ett namn för
# direkt-bindna tjänster. Kontrollkommandon definieras HÄR — API:et tar
# emot bara id + verb ("start"/"stop") och slår upp kommandot, så inget
# anrop kan köra godtyckliga kommandon.
#
# Kontrollfält:
#   unit      — systemd user-unit: start/stopp via systemctl --user
#   start     — argv som startas fristående (setsid, logg i LOG_DIR)
#   stop      — argv för ordnad stopp (t.ex. Motor2:s egen CLI)
#   stop_port — stopp = hitta pid på porten och skicka SIGTERM
#   none      — ingen kontroll (varför står i "note")
REGISTRY = _REG_DATA.get("registry", {})

# Direkt-bindna tjänster: syns inte i `tailscale serve status` men är
# ändå nåbara på tailnet. De binder själv 0.0.0.0 eller tailnet-IP:et —
# en serve-post på samma port skulle krocka med bindningen (EADDRINUSE),
# så länken pekar direkt på tailnet-IP (HTTP; tailnet-trafik krypteras
# av WireGuard). "port" = porten tjänsten lyssnar på; URL:en byggs live
# från `tailscale ip -4`. OpenCode:s fulla URL läses i stället live från
# state-filen (porten väljs dynamiskt av opencode serve).
DIRECT = _REG_DATA.get("direct", {})

# Poster som ÄN är i REGISTRY men saknar serve-post listas med röd punkt
# och notis — serve-kommandot står i (i)-overlayt.


def serve_ports():
    """Ports exponerade via `tailscale serve` (HTTPS), sorterade."""
    out = subprocess.run(
        [tailscale_bin(), "serve", "status", "--json"],
        capture_output=True, text=True, timeout=10,
    )
    if out.returncode != 0:
        raise RuntimeError(f"tailscale serve status --json: {out.stderr.strip()}")
    data = json.loads(out.stdout)
    tcp = data.get("TCP", {})
    ports = sorted(int(p) for p in tcp.keys() if tcp[p].get("HTTPS"))
    return [p for p in ports if p not in SELF_PORTS]


def opencode_state_source(state_path=None):
    """Läs OpenCode service-state och rapportera varför det misslyckades.

    Returnerar (state, status, path) där state är (url, port) eller None.
    Status är ett maskinläsbart skäl: ok, saknas, oläsbar, ogiltig-json,
    död-pid eller saknar-url. Det gör att panelen kan visa källan, inte bara
    en tom 'nere'-status."""
    path = _abspath(state_path) if state_path else OPENCODE_STATE
    state, status = None, "ok"
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        url = data.get("url")
        pid = data.get("pid")
        parsed = urlparse(url) if url else None
        port = parsed.port if parsed else None
        if pid and not os.path.exists(f"/proc/{pid}"):
            status = "död-pid"
        elif not url:
            status = "saknar-url"
        else:
            state = (url, port)
    except FileNotFoundError:
        status = "saknas"
    except PermissionError:
        status = "oläsbar"
    except json.JSONDecodeError as e:
        status = "ogiltig-json"
    except Exception:
        status = "oläsbar"
    return state, status, path


def opencode_state(state_path=None):
    """Service-URL/port från OpenCode state-filen, eller None."""
    return opencode_state_source(state_path)[0]


def opencode_url(state_path=None):
    """Service-URL från state-filen (bakåtkompatibel hjälpare)."""
    state = opencode_state(state_path)
    return state[0] if state else None


_tsip_cache = {"ts": 0.0, "ip": None}


def tailnet_ip():
    """Maskinens tailnet-IPv4, cachad 60 s (för direkt-bindna URL:er)."""
    now = time.time()
    if _tsip_cache["ip"] is None or now - _tsip_cache["ts"] > 60:
        try:
            out = subprocess.run(
                [tailscale_bin(), "ip", "-4"],
                capture_output=True, text=True, timeout=5,
            )
            if out.returncode == 0 and out.stdout.strip():
                _tsip_cache["ip"] = out.stdout.strip().splitlines()[0].strip()
        except Exception:
            pass
        _tsip_cache["ts"] = now
    return _tsip_cache["ip"] or "127.0.0.1"


def probe_url(host, port, path="/", timeout=1.5, scheme="http"):
    """True om en HTTP(S)-server svarar (status < 500) på host:port."""
    try:
        conn = _connection(host, port, scheme, timeout)
        conn.request("GET", path)
        resp = conn.getresponse()
        resp.read(64)
        conn.close()
        return resp.status < 500
    except Exception:
        return False


_tls_ctx = None


def _connection(host, port, scheme, timeout):
    if scheme == "https":
        global _tls_ctx
        if _tls_ctx is None:
            # Lokala tjänster kan ha self-signed cert (Cockpit) —
            # vi probas bara liveness, cert valideras inte.
            _tls_ctx = ssl.create_default_context()
            _tls_ctx.check_hostname = False
            _tls_ctx.verify_mode = ssl.CERT_NONE
        return http.client.HTTPSConnection(host, port, timeout=timeout,
                                           context=_tls_ctx)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def probe(entry, timeout=1.5):
    """Liveness för en post: (alive, detalj-text).

    Serve-poster probas mot 127.0.0.1:port — serve-proxy svarar nämligen
    med eget (fel)svar även när backend är nere, så ett DNS-prob genom
    proxy:n kan inte skilja uppe från nere.
    """
    target = entry.get("probe_target")
    scheme = "http"
    if target:
        host, port, path = target[0], target[1], target[2]
        if len(target) > 3:
            scheme = target[3]
    elif entry.get("url"):
        parsed = urlparse(entry["url"])
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        scheme = parsed.scheme
    else:
        return False, "saknar URL (tjänsten ej startad?)"
    if probe_url(host, port, path, timeout, scheme):
        return True, f"HTTP-svar på {host}:{port}"
    return False, "ingen HTTP-svar (anslutningen nekas eller timeout)"


def collect_entries(force=False):
    """Bygg alla poster: serve-poster ∪ registerposter ∪ direkt-bindna.

    Varje post: id, port, name, desc, url, urls, served, known, alive, note,
    info (rader för (i)-overlayt), can_start, can_stop, controls.
    """
    live, serve_error = [], None
    if CFG["exposure"] == "tailscale":
        try:
            live = serve_ports()
        except Exception as e:
            serve_error = e

    entries = []
    # url_state-poster (t.ex. OpenCode) läses en gång: porten ägs av posten
    # och ska inte också dyka upp som en okänd serve-post.
    direct_states, state_sources, state_ports = {}, {}, set()
    fallback_ports = set()
    for did, conf in DIRECT.items():
        if conf.get("url_state"):
            state, state_status, state_path = opencode_state_source(
                conf.get("url_state"))
            direct_states[did] = state
            state_sources[did] = {
                "path": state_path,
                "status": state_status,
                "fallback_port": conf.get("port"),
            }
            if state and state[1]:
                state_ports.add(state[1])
            elif conf.get("port"):
                fallback_ports.add(int(conf["port"]))

    for port in sorted(set(live) | {int(k) for k in REGISTRY if k.isdigit()}):
        if port in state_ports or port in fallback_ports:
            continue
        pid = str(port)
        conf = REGISTRY.get(pid)
        if conf is None:
            if CFG["exposure"] != "tailscale":
                continue  # okända serve-portar finns bara i tailscale-läget
            entry = {
                "id": pid, "port": port, "name": "Okänd tjänst",
                "kind": "okänd typ",
                "desc": f"proxy till 127.0.0.1:{port} — saknas i registret",
                "served": port in live, "known": False,
                "note": "Uppdatera REGISTRY i tailnet-index.py.",
            }
        else:
            entry = {
                "id": pid, "port": port, "name": conf["name"],
                "kind": conf.get("kind", ""),
                "desc": conf["desc"], "served": port in live, "known": True,
                "note": conf.get("note"),
            }
            _add_controls(entry, conf, port)
        entry["loopback"] = True
        primary, variants = entry_url_variants(conf or {}, port)
        entry["url"] = primary
        entry["urls"] = variants
        entry["probe_target"] = ("127.0.0.1", port, "/")
        entries.append(entry)

    # Direkt-bindna (Motor2 test, Jobseeker, Cockpit, OpenCode)
    for did, conf in DIRECT.items():
        entry = {
            "id": did, "name": conf["name"],
            "kind": conf.get("kind", ""),
            "desc": conf["desc"], "served": False, "known": True,
            "note": conf.get("note"),
        }
        if conf.get("url_state"):
            # URL live från state-fil (OpenCode). Om state-filen saknas/
            # oläsbar för panelanvändaren kan registret ha en port-fallback.
            source = state_sources.get(did, {})
            state = direct_states.get(did)
            url, port = state if state else (None, None)
            state_status = source.get("status", "saknas")
            fallback_port = conf.get("port")
            if not state and fallback_port:
                port = int(fallback_port)
                url = f"http://127.0.0.1:{port}/"
                state = (url, port)
                state_status += " + port-fallback"
            served = bool(port and port in live)
            entry["port"] = port
            entry["served"] = served
            primary, variants = (entry_url_variants(conf, port, state_url=url)
                                 if url else (None, []))
            entry["url"] = primary
            entry["urls"] = variants
            entry["state_source"] = source.get("path") or conf.get("url_state")
            entry["state_status"] = state_status
            entry["port_fallback"] = bool(not direct_states.get(did) and fallback_port)
            entry["info_url_source"] = entry["state_source"]
            if url:
                parsed = urlparse(url)
                scheme = parsed.scheme or "http"
                host = parsed.hostname or "127.0.0.1"
                entry["loopback"] = _is_loopback_host(host)
                entry["probe_target"] = (
                    host, parsed.port or (443 if scheme == "https" else 80),
                    parsed.path or "/", scheme)
            _add_controls(entry, conf, port)
        else:
            # Fast port; URL per exponeringsbackend, prob mot loopback
            port = conf["port"]
            entry["port"] = port
            scheme = conf.get("scheme", "http")
            primary, variants = entry_url_variants(conf, port, direct=True)
            entry["url"] = primary
            entry["urls"] = variants
            entry["probe_target"] = ("127.0.0.1", port, "/", scheme)
            _add_controls(entry, conf, port)
        entries.append(entry)

    # Liveness — parallellt
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda e: (e, probe(e)), entries))
    for entry, (alive, detail) in results:
        entry["alive"] = alive
        entry["probe_detail"] = detail

    # OpenCode och andra url_state-poster kan nås både lokalt och via
    # Tailscale. Panelen ska inte visa enbart rött/grönt när en väg är nere:
    # lokal är sanningen om processen, Tailscale rapporteras separat.
    for entry in entries:
        if not entry.get("state_source") or not entry.get("port"):
            continue
        port = entry["port"]
        local_ok = probe_url("127.0.0.1", port, "/", timeout=1.5)
        routes = [{
            "label": "Lokal",
            "url": f"http://127.0.0.1:{port}/",
            "ok": local_ok,
        }]
        ts_host = CFG.get("hostname") or current_host()
        ts_ok = None
        ts_url = None
        if ts_host and ts_host != "localhost":
            ts_url = f"https://{ts_host}:{port}/"
            ts_ok = probe_url(ts_host, port, "/", timeout=2.0, scheme="https")
        routes.append({
            "label": "Tailscale",
            "url": ts_url,
            "ok": ts_ok,
        })
        entry["routes"] = routes
        entry["alive"] = local_ok or any(r["ok"] is True for r in routes)
        local_txt = "uppe" if local_ok else "nere"
        ts_txt = ("uppe" if ts_ok else
                  ("nere" if ts_ok is False else "okänd"))
        entry["probe_detail"] = f"Lokal: {local_txt} · Tailscale: {ts_txt}"
        entry["route_state"] = f"Lokal {local_txt} · Tailscale {ts_txt}"
        if isinstance(entry.get("info"), list):
            entry["info"].append(("Lokal", f"http://127.0.0.1:{port}/ — {local_txt}"))
            entry["info"].append(("Tailscale", f"{ts_url or 'okänd'} — {ts_txt}"))

    # Händelsespår: övergångar panelen inte orsakade loggas som "mätt"
    # (panelåtgärder loggas redan i /api/action — dedupfönstret 90 s).
    now = time.time()
    known_ids = {ev.get("id") for ev in _read_events()}
    for entry in entries:
        eid = entry["id"]
        prev = _last_alive.get(eid)
        cur = entry["alive"]
        _last_alive[eid] = cur
        if prev is not None and prev != cur:
            if now - _recent_panel.get(eid, 0) < 90:
                continue
            record_event(eid, entry["name"], "up" if cur else "down", "mätt")
        elif prev is None and cur and eid not in known_ids:
            # Baslinje vid första observationen (en gång per tjänst):
            # panelen vet inte när tjänsten startade före sitt liv, så
            # upptiden kan bara redovisas som "minst så här länge".
            record_event(eid, entry["name"], "up", "mätt",
                         "baslinje — upptid ≥ detta")

    # Upptid/nere-sedan ur händelseloggen (överlever panelomstart)
    for entry in entries:
        uptime, down_since, _ = service_uptime(entry["id"], entry["alive"])
        entry["uptime"] = uptime
        entry["down_since"] = down_since

    # Hjärtslag var 5:e minut — underlag för tillgänglighet i procent
    if now - _last_sample.get("ts", 0) > 300:
        _last_sample["ts"] = now
        _append_sample({e["id"]: e["alive"] for e in entries})

    # Sortering: registry-ordning först (användarens drag-ordning ur
    # registry.json "order"); id:n som saknas där behåller default — kända
    # portar numeriskt, OpenCode (port=None) sist — efter de ordnade.
    pos = {eid: i for i, eid in enumerate(ORDER)}
    entries.sort(key=lambda e: (pos.get(e["id"], len(pos)),
                                e["port"] is None, e["port"] or 0))
    return entries, serve_error


def _add_controls(entry, conf, port):
    """Fyll entry med kontroll-info + (i)-rader utifrån REGISTRY-konf."""
    info = []
    start_cmd, stop_cmd = None, None
    if conf.get("unit"):
        unit = conf["unit"]
        start_cmd = f"systemctl --user start {unit}"
        stop_cmd = f"systemctl --user stop {unit}"
        info.append(("Systemd-unit", unit))
        entry["can_start"] = True
        entry["can_stop"] = True
    else:
        if conf.get("start"):
            start_cmd = " ".join(conf["start"]) + (
                f"  (från {conf['cwd']})" if conf.get("cwd") else "")
            info.append(("Projektmapp", conf.get("cwd") or conf.get("repo")))
            entry["can_start"] = True
        if conf.get("stop"):
            stop_cmd = " ".join(conf["stop"])
            entry["can_stop"] = True
        if conf.get("stop_port"):
            stop_cmd = f"SIGTERM till processen på port {port}"
            entry["can_stop"] = entry.get("can_start", False)
    if conf.get("repo") and ("Projektmapp", conf.get("cwd")) not in info:
        info.append(("Projekt", conf["repo"]))
    if start_cmd:
        info.append(("Start", start_cmd))
    if stop_cmd:
        info.append(("Stopp", stop_cmd))
    if entry.get("served"):
        info.append(("Mekanism",
                     f"tailscale serve → 127.0.0.1:{port}"))
        info.append(("Serve-kommando",
                     f"tailscale serve --bg --https={port} "
                     f"http://127.0.0.1:{port}"))
    elif entry.get("url"):
        exposure = CFG["exposure"]
        if exposure == "local":
            info.append(("Mekanism",
                         "lokal — nås på 127.0.0.1 (ingen extern exponering)"))
        elif exposure == "lan":
            info.append(("Mekanism", "nås via LAN (ingen tailscale serve)"))
        elif exposure == "manual":
            info.append(("Mekanism",
                         "manuell — URL:en kommer från registret"))
        elif entry.get("loopback"):
            info.append(("Mekanism",
                         f"loopback — ingen tailscale serve-post på :{port} "
                         "(når bara lokalt)"))
        else:
            info.append(("Mekanism",
                         "direkt-bindning — lyssnar själv på tailnet-IP "
                         "(ingen tailscale serve)"))
        if entry.get("info_url_source"):
            info.append(("URL-källa",
                         f"läs live: {entry['info_url_source']}"))
        if entry.get("state_status"):
            status_labels = {
                "ok": "läst OK",
                "saknas": "fil saknas",
                "oläsbar": "fil oläsbar",
                "ogiltig-json": "ogiltig JSON",
                "död-pid": "pid i filen är död",
                "saknar-url": "url saknas i filen",
                "port-fallback": "saknas/oläsbar — port-fallback används",
            }
            detail = status_labels.get(entry["state_status"],
                                       entry["state_status"])
            if entry.get("port_fallback"):
                detail += " + port-fallback"
            info.append(("State-status", detail))
    entry["has_log"] = (bool(conf.get("unit") or conf.get("start"))
                        and not conf.get("no_log"))
    entry["info"] = info
    entry["controls"] = {
        "unit": conf.get("unit"),
        "start": conf.get("start"),
        "stop": conf.get("stop"),
        "stop_port": conf.get("stop_port", False),
        "port": port,
        "cwd": _abspath(conf["cwd"]) if conf.get("cwd") else None,
    }
    entry["conflicts_with"] = conf.get("conflicts_with", [])
    entry["start_cmd"] = start_cmd
    entry["stop_cmd"] = stop_cmd


# ---------------------------------------------------------------- kontroll

def pid_on_port(port):
    """PID för processen som lyssnar på `port` — cross-platform."""
    try:
        if _OS == "win32":
            # netstat -ano -p TCP. Kolumnlayout:
            #   Proto  Local Address    Foreign Address   State        PID
            #   TCP    0.0.0.0:4430     0.0.0.0:0         LISTENING    1234
            #   TCP    [::]:4430        [::]:0            LISTENING    1234
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                                 capture_output=True, text=True, timeout=5)
            for line in out.stdout.splitlines():
                parts = line.split()
                if len(parts) < 5:
                    continue
                proto, local, state, pid = parts[0], parts[1], parts[3], parts[4]
                if proto != "TCP" or state != "LISTENING":
                    continue
                # Exakt port: local är "addr:port" (ev. "[::]:port" för IPv6).
                # Dela på SISTA kolon → port-delen. Jämför exakt (inte
                # substring, så :4430 inte matchar :443).
                if local.rsplit(":", 1)[-1] == str(port):
                    return int(pid)
            return None
        elif _OS == "darwin":
            # lsof -t = endast PID, -sTCP:LISTEN = listening-state, -iTCP:<port>
            out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}",
                                 "-sTCP:LISTEN", "-t"],
                                 capture_output=True, text=True, timeout=5)
            pids = out.stdout.split()
            return int(pids[0]) if pids else None
        else:  # linux — oförändrat
            out = subprocess.run(
                [SS_BIN, "-tlnpH", f"sport = :{port}"],
                capture_output=True, text=True, timeout=5,
            )
            m = re.search(r"pid=(\d+)", out.stdout)
            return int(m.group(1)) if m else None
    except Exception:
        return None


def run_checked(argv, timeout=60):
    out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return out.returncode == 0, (out.stdout + out.stderr).strip()[:400]


def _sh(argv, timeout=15):
    """Kör kommando, returnera (returncode, samlad utdata)."""
    out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return out.returncode, (out.stdout + out.stderr).strip()


def setup_checks():
    """Självdiagnos av setup-kraven: tillstånd + vad avvikelsen betyder +
    (där det går på user-nivå) en fix med exakt kommando synligt."""
    checks = []
    user = getpass.getuser()

    exposure = CFG["exposure"]
    if exposure != "tailscale":
        checks.append({"id": "exposure", "label": "Exponering", "state": "ok",
                       "detail": f"läge {exposure} — tailscale-kontroller "
                                 "hoppas över", "fix": None})
        code, out = 0, "{}"
        web, live = {}, []
    else:
        code, out = _sh([tailscale_bin(), "serve", "status", "--json"])
    if code != 0:
        checks.append({"id": "cli", "label": "tailscale CLI", "state": "fail",
                       "detail": "svarar inte (" + out[:160] + ") — panelen "
                                 "kan inte se vilka tjänster som är "
                                 "exponerade", "fix": None})
        live, web = [], {}
    else:
        data = json.loads(out)
        tcp = data.get("TCP", {})
        web = data.get("Web", {})
        live = [int(p) for p in tcp if tcp[p].get("HTTPS")]
        checks.append({"id": "cli", "label": "tailscale CLI", "state": "ok",
                       "detail": "svarar", "fix": None})

    if exposure == "tailscale":
        root = (web.get(f"{current_host()}:443", {}).get("Handlers", {})
                .get("/", {}).get("Proxy"))
        if root == f"http://127.0.0.1:{LOCAL_PORT}":
            checks.append({"id": "serve-root",
                           "label": "Serve-post för roten (443)",
                           "state": "ok",
                           "detail": f"roten proxyar till "
                                     f"127.0.0.1:{LOCAL_PORT} — panelen når "
                                     "via ts.net-adressen",
                           "fix": None})
        else:
            checks.append({"id": "serve-root",
                           "label": "Serve-post för roten (443)",
                           "state": "fail",
                           "detail": f"saknas — panelen går bara att nå "
                                     f"direkt på 127.0.0.1:{LOCAL_PORT}, "
                                     "inte via tailnet-domänen",
                           "fix": {"label": "Skapa serve-post",
                                   "port": LOCAL_PORT,
                                   "cmd": f"tailscale serve --bg --https=443 "
                                          f"http://127.0.0.1:{LOCAL_PORT}"}})

    for cid, what, good in (("unit-active", "is-active", "active"),
                            ("unit-enabled", "is-enabled", "enabled")):
        code, out = _sh([SYSTEMCTL, "--user", what, "tailnet-index"])
        ok = out.strip() == good
        checks.append({"id": cid,
                       "label": f"systemd user-unit ({what.split('-')[1]})",
                       "state": "ok" if ok else "fail",
                       "detail": out.strip() or "saknas",
                       "fix": None if ok else
                              {"label": "Installera + aktivera",
                               "cmd": "kopiera unit → ~/.config/systemd/user/"
                                      " + daemon-reload + enable --now"}})

    code, out = _sh(["loginctl", "show-user", user, "--property=Linger"])
    linger = "Linger=yes" in out
    checks.append({"id": "linger", "label": "Linger (start vid boot)",
                   "state": "ok" if linger else "fail",
                   "detail": ("på — user-tjänsterna (panelen och övriga) "
                              "startar vid boot") if linger else
                             ("av — user-tjänsterna startar först vid "
                              "inloggning"),
                   "fix": None if linger else
                          {"label": "Aktivera linger",
                           "cmd": f"loginctl enable-linger {user}"}})

    os.makedirs(LOG_DIR, exist_ok=True)
    if os.access(LOG_DIR, os.W_OK):
        checks.append({"id": "logdir", "label": "Loggkatalog", "state": "ok",
                       "detail": LOG_DIR + " skrivbar", "fix": None})
    else:
        checks.append({"id": "logdir", "label": "Loggkatalog", "state": "fail",
                       "detail": LOG_DIR + " ej skrivbar — panelstartade "
                                 "tjänster loggar ingenstans", "fix": None})

    # Registret mot serve-posterna: loopback-tjänster SKA vara serve:ade,
    # direkt-bindna FÅR inte vara det (bindningskrock, EADDRINUSE).
    # Bara meningsfullt i tailscale-läget.
    if exposure != "tailscale":
        return checks
    for pid, conf in REGISTRY.items():
        if int(pid) in live:
            continue
        checks.append({"id": f"serve-add-{pid}",
                       "label": f"{conf['name']} (:{pid}) — serve-post",
                       "state": "warn",
                       "detail": "loopback-tjänst utan serve-post — syns "
                                 "med röd punkt i panelen men når inte "
                                 "via ts.net",
                       "fix": {"label": "Skapa serve-post",
                               "port": int(pid),
                               "cmd": f"tailscale serve --bg --https={pid} "
                                      f"http://127.0.0.1:{pid}"}})
    for conf in DIRECT.values():
        port = conf.get("port")
        if port and port in live:
            checks.append({"id": f"serve-off-{port}",
                           "label": f"{conf['name']} (:{port}) — DIRECT-tjänst",
                           "state": "warn",
                           "detail": "har serve-post på samma port — nästa "
                                     "start av tjänsten krockar (EADDRINUSE)",
                           "fix": {"label": "Stäng av serve-post",
                                   "port": port,
                                   "cmd": f"tailscale serve --https={port} "
                                          "off"}})
    return checks


def build_agent_context(entries, checks):
    """Agentkontext: en kuraterad sammanfattning av vad en agent behöver
    veta om panelen och tjänsterna — struktur och kommandon, aldrig
    hemligheter. Renderas synligt på setup-sidan (människan ser vad som
    delas) och serveras som markdown på /api/context."""
    stamp = strftime("%Y-%m-%d %H:%M")
    ok = sum(1 for c in checks if c["state"] == "ok")
    problem = [c for c in checks if c["state"] != "ok"]
    lines = [
        "# Tailnet-panel — agentkontext",
        f"Genererad: {stamp} · källa: tailnet-index (livestatus, inte "
        "cachade gissningar)",
        f"Maskin: {current_host()} (exponering: {CFG['exposure']}; "
        "tailnet-trafik krypteras av WireGuard)",
        "Panel: tailnet-index.service (user-unit, port 4430, exponerad på "
        "roten via serve) · kod: tailnet-index.py i panel-repot",
        "",
        "## Konventioner",
        "- Loopback-tjänst → exponeras via `tailscale serve --bg "
        "--https=<port> http://127.0.0.1:<port>`",
        "- Tjänst som binder 0.0.0.0 → nås direkt på tailnet-IP; en "
        "serve-post på samma port ger EADDRINUSE i tjänsten",
        '- Start/stopp via panelens API kräver visningsläget "riktig"; '
        "kommandona nedan är terminalsäkra",
        "- Loggar: systemd → `journalctl --user -u <unit>`; panelstartade → "
        "~/.local/state/tailnet-index/logs/<id>.log",
        "",
        "## Tjänster",
        "| Namn | Port | Nås via | Status | Start | Stopp | Logg |",
        "|---|---|---|---|---|---|---|",
    ]
    for e in entries:
        via = (f"{e['url']} ({'serve' if e.get('served') else 'direkt'})"
               if e.get("url") else "—")
        unit = (e.get("controls") or {}).get("unit")
        if unit:
            logg = f"journalctl --user -u {unit}"
        elif e.get("has_log"):
            logg = f"~/.local/state/tailnet-index/logs/{e['id']}.log"
        else:
            logg = "—"
        lines.append(
            f"| {e['name']} | {e['port'] or '—'} | {via} | "
            f"{'uppe' if e['alive'] else 'nere'} | "
            f"{e.get('start_cmd') or '—'} | {e.get('stop_cmd') or '—'} "
            f"| {logg} |"
        )
    ned = [e for e in entries if not e["alive"]]
    lines.append("")
    lines.append("## Nere just nu")
    if ned:
        for e in ned:
            lines.append(f"- {e['name']} (:{e['port']}) — start: "
                         f"{e.get('start_cmd') or 'se (i) i panelen'}")
    else:
        lines.append("- inga — alla listade tjänster svarar")
    lines.append("")
    lines.append("## Setup-läge")
    lines.append(f"- {ok}/{len(checks)} kontroller gröna")
    for c in problem:
        lines.append(f"- [{c['state']}] {c['label']} — {c['detail']}")
    hs = history_summary(entries)
    lines.append("")
    lines.append("## Tillgänglighet (senaste 7 dagar)")
    if hs["samples_kept"] == 0:
        lines.append("- inga mätningar lagrade än (hjärtslag var 5:e minut)")
    else:
        for s in hs["services"]:
            avail = (f"{s['avail_pct']} %" if s["avail_pct"] is not None
                     else "—")
            lines.append(f"- {s['name']}: {avail} ({s['samples']} mätningar, "
                         f"{s['down_count_7d']} avbrott) · upptid nu: "
                         f"{s['current_uptime'] or '—'}")
    lines.append("")
    lines.append("## Senaste händelser")
    if hs["recent"]:
        for ev in hs["recent"]:
            lines.append(f"- {ev['iso']} · {ev['name']} · {ev['event']} "
                         f"({ev['by']})")
    else:
        lines.append("- inga loggade än")
    lines += [
        "",
        "## Gränser",
        "- Detta kort innehåller struktur och kommandon, inte hemligheter "
        "— lösenord ligger i respektive tjänsts config och läses inte av "
        "panelen",
        "- Det avslöjar tjänstestrukturen på maskinen; dela inom kretsen",
    ]
    return "\n".join(lines)


def read_log(entry, n=40):
    """Sista N loggrader för en post: journal för systemd-units,
    loggfil för panelstartade tjänster."""
    unit = (entry.get("controls") or {}).get("unit")
    if unit:
        code, out = _sh(["/usr/bin/journalctl", "--user", "-u", unit,
                         "-n", str(n), "--no-pager"])
        return out or "(journalen gav ingen utdata)"
    path = os.path.join(LOG_DIR, f"{entry['id']}.log")
    if os.path.exists(path):
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:])
    return "(ingen loggfil hittad — starta tjänsten från panelen så skapas den)"


def record_event(eid, name, event, by, detail=""):
    os.makedirs(STATE_DIR, exist_ok=True)
    line = json.dumps({"ts": time.time(),
                       "iso": strftime("%Y-%m-%d %H:%M:%S"),
                       "id": eid, "name": name, "event": event,
                       "by": by, "detail": detail}, ensure_ascii=False)
    with open(EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    _prune_lines(EVENTS_FILE, 500)


def _prune_lines(path, keep):
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > keep:
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(lines[-keep:])
    except FileNotFoundError:
        pass


def _append_sample(alive_map):
    """Hjärtslag var 5:e minut — underlag för tillgänglighet i procent."""
    os.makedirs(STATE_DIR, exist_ok=True)
    line = json.dumps({"ts": time.time(), "alive": alive_map},
                      ensure_ascii=False)
    with open(SAMPLES_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    try:
        with open(SAMPLES_FILE, encoding="utf-8") as f:
            n = sum(1 for _ in f)
        if n > 5000:
            _prune_lines(SAMPLES_FILE, 3500)
    except FileNotFoundError:
        pass


def _read_events():
    try:
        with open(EVENTS_FILE, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except FileNotFoundError:
        return []


def _humanize_dur(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec} s"
    m, _ = divmod(sec, 60)
    if m < 60:
        return f"{m} m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h} h {m} m"
    d, h = divmod(h, 24)
    return f"{d} d {h} h"


def service_uptime(eid, alive):
    """(upptidstr, nere-sedan-iso, senaste up-/start-händelse) ur loggen."""
    last_up = last_down = None
    for ev in _read_events():
        if ev.get("id") != eid:
            continue
        if ev.get("event") in ("up", "start"):
            last_up = ev
        elif ev.get("event") in ("down", "stop"):
            last_down = ev
    if alive:
        if last_up is None:
            return None, None, None
        dur = _humanize_dur(time.time() - last_up["ts"])
        if str(last_up.get("detail", "")).startswith("baslinje"):
            dur = "≥ " + dur
        return dur, None, last_up
    if last_down is None:
        return None, None, None
    return None, last_down["iso"][:16], last_down


def _started_line(e, evs):
    last = evs[-1] if evs else None
    if e["alive"]:
        if last and last.get("event") in ("up", "start"):
            by = ("startades av panelen" if last.get("by") == "panel"
                  else "blev uppe (start utanför panelen)")
            return (f"uppe · upptid {e.get('uptime') or 'okänd'} — {by}, "
                    f"{last['iso'][:16]}")
        return (f"uppe · upptid {e.get('uptime') or 'okänd'} "
                "(ingen händelsehistorik)")
    if last:
        by = "stoppad av panelen" if last.get("by") == "panel" else "mätt nere"
        return f"nere sedan {last['iso'][:16]} ({by})"
    return "nere — ingen händelsehistorik"


def history_summary(entries):
    """Samlad data: tillgänglighet 7 d (hjärtslag), avbrott (händelser),
    upptid + senaste händelser per tjänst. Rådata prunas automatiskt."""
    now = time.time()
    window = now - 7 * 86400
    events = _read_events()
    try:
        with open(SAMPLES_FILE, encoding="utf-8") as f:
            samples = [json.loads(l) for l in f if l.strip()]
    except FileNotFoundError:
        samples = []
    samples = [s for s in samples if s.get("ts", 0) >= window]
    services = []
    for e in entries:
        eid = e["id"]
        evs = [ev for ev in events if ev.get("id") == eid]
        smp = [s for s in samples if eid in s.get("alive", {})]
        if smp:
            alive_n = sum(1 for s in smp if s["alive"][eid])
            avail = round(100 * alive_n / len(smp), 1)
        else:
            avail = None
        downs = [ev for ev in evs if ev.get("event") in ("down", "stop")
                 and ev.get("ts", 0) >= window]
        services.append({
            "id": eid, "name": e["name"],
            "avail_pct": avail, "samples": len(smp),
            "down_count_7d": len(downs),
            "last_down_iso": (downs[-1]["iso"][:16] if downs else None),
            "current_uptime": e.get("uptime"),
            "started_line": _started_line(e, evs),
            "recent": [{"iso": ev["iso"][:16], "event": ev["event"],
                        "by": ev["by"]} for ev in evs[-3:]],
        })
    return {
        "generated": strftime("%Y-%m-%d %H:%M"),
        "window_days": 7,
        "events_kept": len(events),
        "samples_kept": len(samples),
        "services": services,
        "recent": [{"iso": ev["iso"][:16], "name": ev.get("name", ev["id"]),
                    "event": ev["event"], "by": ev["by"]}
                   for ev in events[-8:]],
    }


def spawn_detached(argv, cwd=None, log_name=None):
    """Starta fristående: egen session, stdout/stderr → loggfil.
    POSIX (linux+darwin): start_new_session (setsid). Windows:
    CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS (start_new_session är
    POSIX-only). Engångsstart — ingen omstartsloop (princip 3)."""
    os.makedirs(LOG_DIR, exist_ok=True)
    log = open(os.path.join(LOG_DIR, f"{log_name}.log"), "ab")
    kwargs = dict(argv=argv, cwd=cwd, stdout=log,
                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    if _OS == "win32":
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.DETACHED_PROCESS)
    else:  # linux + darwin (POSIX)
        kwargs["start_new_session"] = True
    return subprocess.Popen(**kwargs)


def do_action(entry, action):
    """Utför start/stopp för en post. Retur: (ok, meddelande)."""
    c = entry["controls"]
    try:
        if action == "start":
            if c.get("unit"):
                ok, out = run_checked([SYSTEMCTL, "--user", "start", c["unit"]])
                return ok, out or "systemd-unit startad"
            if c.get("start"):
                spawn_detached(c["start"], cwd=c.get("cwd"), log_name=entry["id"])
                return True, "startkommando kört — statusen uppdateras om en stund"
            return False, "posten har ingen startmetod"
        if action == "stop":
            if c.get("unit"):
                ok, out = run_checked([SYSTEMCTL, "--user", "stop", c["unit"]])
                return ok, out or "systemd-unit stoppad"
            if c.get("stop"):
                ok, out = run_checked(c["stop"])
                return ok, out or "stoppkommando kört"
            if c.get("stop_port") and c.get("port"):
                pid = pid_on_port(c["port"])
                if pid is None:
                    return False, "hittar ingen process på porten (redan nere?)"
                os.kill(pid, signal.SIGTERM)
                return True, f"SIGTERM skickad till pid {pid}"
            return False, "posten har ingen stoppmetod"
        return False, f"okänd åtgärd: {action}"
    except subprocess.TimeoutExpired:
        return False, "kommandot tog för lång tid — kontrollera status"
    except Exception as e:
        return False, str(e)[:300]


# ------------------------------------------------------------------ vy

# Privacy-läge: varje dold uppgift ersätts av VAD DEN ÄR — radens
# etikett finns kvar och platshållaren säger vilken roll värdet spelar,
# så att översikten förblir lika begriplig som med rådata (ibland
# tydligare: förmågorna syns, detaljerna gör inte det).
_INFO_REPLACEMENTS = {
    "Systemd-unit": "dold unit — start/stopp via menyn",
    "Projekt": "dold sökväg — lokal projektmapp",
    "Projektmapp": "dold sökväg — arbetskatalog vid start",
    "Start": "dolt kommando — Starta finns i menyn",
    "Stopp": "dolt kommando — Stoppa finns i menyn",
    "Serve-kommando": "dolt kommando — serve-proxy:n är aktiv",
    "URL-källa": "dold källfil — URL:en läses live",
}


def public_entries(entries, privacy):
    """Posterna som renderas och bäddas in i sidan.

    I privacy-läge syns bara namn + kategori + status: URL/port
    nollställs, beskrivningen ersätts av postens icke-känsliga kategori
    (kind), notisen av en generisk platshållare och varje info-rad av
    vad värdet spelar för roll (se _INFO_REPLACEMENTS). Detta är DÄRMED
    samma data som JS:en och kopieringsknapparna ser — de kan aldrig
    kopiera något som inte renderas.
    """
    if not privacy:
        return entries
    out = []
    for e in entries:
        e = dict(e)
        url_finns = bool(e.get("url") or e.get("urls"))
        e["url"] = None
        e["urls"] = []
        e["port"] = None
        e["probe_detail"] = ""
        e["uptime"] = None
        e["down_since"] = None
        e.pop("probe_target", None)  # innehåller porten
        e["desc"] = e.get("kind") or ""
        e["note"] = "notis dold (driftinformation)" if e.get("note") else None
        # Kontrolluppgifter (argv/pid-mekanik) behövs inte av JS:en —
        # /api/action slår upp dem server-side via id. Inbäddade här
        # skulle de läcka portar i privacy-läge.
        e.pop("controls", None)
        e.pop("start_cmd", None)
        e.pop("stop_cmd", None)
        info = []
        if url_finns:
            info.append(("URL", "dold länk — nås via tailnet"))
        for k, _v in e.get("info", []):
            if k == "Mekanism":
                if e.get("served"):
                    v = "serveras via tailscale serve-proxy (adress dold)"
                elif e.get("loopback"):
                    v = "loopback — ingen serve-post (adress dold)"
                else:
                    v = "nås direkt på tailnet (adress dold)"
            else:
                v = _INFO_REPLACEMENTS.get(k, "dold detalj")
            info.append((k, v))
        e["info"] = info
        out.append(e)
    return out


FAVICON_LINK = ('<link rel="icon" href="/favicon.ico" sizes="any">'
                '<link rel="icon" href="/favicon.svg" type="image/svg+xml">')


PAGE_CSS = """
* { box-sizing: border-box; }
body { margin: 0; background: #0d0f14; color: #e9eaf0;
       font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
       border-top: 3px solid var(--theme-accent, transparent); }
main { max-width: 44rem; margin: 3rem auto; padding: 0 1rem; }
.top-row { display: flex; align-items: flex-start; justify-content: space-between;
           gap: 0.8rem; flex-wrap: nowrap; }
.topbtns { display: flex; gap: 0.4rem; flex: none; margin-top: 0.15rem; }
/* ---- teman: subtil stämning (ackcent + glyph + datum) ---- */
.top-right { display: flex; flex-direction: column; align-items: flex-start;
             gap: 0.4rem; flex: none; }
.theme-meta { display: flex; align-items: center; gap: 0.5rem;
              font-size: 0.95rem; color: #9aa0b4; flex: none; }
.theme-glyphs { font-size: 1.15rem; line-height: 1; }
.date-chip { background: #1c1f29; border: 1px solid #2b3040; border-radius: 999px;
             padding: 0.25rem 0.75rem; font-size: 0.95rem; white-space: nowrap; }
.theme-group { margin: 1.2rem 0 0.4rem; font-size: 0.85rem; color: #8b90a3;
               text-transform: uppercase; letter-spacing: 0.05em; }
.theme-list { display: grid; gap: 0.4rem; }
.theme-item { display: flex; align-items: center; gap: 0.5rem;
              background: #1c1f29; border: 1px solid #2b3040; border-radius: 8px;
              padding: 0.5rem 0.7rem; cursor: pointer; }
.theme-item input { accent-color: var(--theme-accent, #e2a83d); }
.theme-actions { display: flex; gap: 0.5rem; margin-top: 1rem; flex-wrap: wrap; }
.theme-actions .btn { width: auto; height: 32px; padding: 0 0.9rem;
                      font-size: 0.85rem; }
.settings-row { display: flex; flex-direction: column; gap: 0.25rem;
                margin: 0.6rem 0; }
.settings-row label { font-size: 0.85rem; color: #b4b8c8; }
.settings-row input[type="text"], .settings-row input[type="password"],
.settings-row input[type="number"], .settings-row select {
  background: #141822; border: 1px solid #3a4056; border-radius: 8px;
  color: #e9eaf0; padding: 0.45rem 0.6rem; font-size: 0.9rem;
  width: 100%; max-width: 26rem; box-sizing: border-box; }
.settings-row .hint { font-size: 0.75rem; color: #737a90; }
.settings-info { font-size: 0.82rem; color: #9aa0b2; line-height: 1.5;
  background: #1c1f29; border: 1px solid #2b3040; border-radius: 8px;
  padding: 0.6rem 0.8rem; margin-top: 0.5rem; }
.settings-info code { background: #242836; border-radius: 4px;
  padding: 0.05rem 0.3rem; }
.settings-grid { display: grid; gap: 0.6rem; }
.settings-card { display: flex; align-items: flex-start;
  justify-content: space-between; gap: 0.8rem; background: #1c1f29;
  border: 1px solid #2b3040; border-radius: 8px; padding: 0.75rem 0.9rem;
  text-decoration: none; color: inherit; }
.settings-card:hover { background: #242836; border-color: #3a4056; }
.settings-card-title { display: block; font-weight: 600; color: #5b9dd9;
  font-size: 1rem; }
.settings-card-desc { display: block; font-size: 0.84rem; color: #9aa0b2;
  margin-top: 0.15rem; }
.settings-card-arrow { color: #737a90; font-size: 1rem; flex: none;
  padding-top: 0.05rem; }
.title-btn { width: 22px; height: 22px; border-radius: 50%;
  border: 1px solid #3a4056; background: #1c1f29; color: #9aa0b2;
  font-size: 0.78rem; cursor: pointer; padding: 0; margin-left: 0.5rem;
  display: inline-flex; align-items: center; justify-content: center;
  vertical-align: middle; }
.title-btn:hover { background: #2e3345; color: #fff; }
.sysinfo { border-collapse: collapse; width: 100%; }
.sysinfo td { padding: 0.35rem 0.5rem 0.35rem 0;
  border-bottom: 1px solid #202535; vertical-align: top; font-size: 0.86rem; }
.sysinfo tr:last-child td { border-bottom: none; }
.sysinfo td.k { color: #8b90a3; white-space: nowrap; width: 11rem; }
.sysinfo td.v { color: #d5d8e2; word-break: break-word; }
.sysinfo td.v.masked { color: #737a90; font-style: italic; }
.view-tabs { display: flex; gap: 0.3rem; margin: 0 0 1rem;
             border-bottom: 1px solid #2b3040; }
.view-tab { padding: 0.45rem 0.9rem; border: 1px solid #2b3040;
  border-bottom: none; border-radius: 8px 8px 0 0; color: #9aa0b2;
  text-decoration: none; font-size: 0.9rem; background: #1c1f29; }
.view-tab:hover { color: #e9eaf0; }
.view-tab.active { color: #e9eaf0; background: #242836;
  border-color: #3a4056; }
.bookmark-section { margin-bottom: 1.4rem; }
.bookmark-section-text { margin: -0.4rem 0 0.7rem; color: #9aa0b2;
  font-size: 0.85rem; max-width: 38rem; }
.bookmark-grid { display: grid; gap: 0.6rem;
  grid-template-columns: repeat(auto-fill, minmax(16rem, 1fr)); }
.bookmark-card { display: flex; gap: 0.7rem; align-items: flex-start;
  background: #1c1f29; border: 1px solid #2b3040; border-radius: 8px;
  padding: 0.7rem 0.8rem; text-decoration: none; color: inherit; }
.bookmark-card:hover { background: #242836; border-color: #3a4056; }
.bookmark-icon { width: 36px; height: 36px; flex: none; border-radius: 6px;
  background: #242836; color: #5b9dd9; display: flex; align-items: center;
  justify-content: center; overflow: hidden; font-weight: 600;
  font-size: 1rem; }
.bookmark-icon img { width: 100%; height: 100%; object-fit: cover;
  display: block; }
.bookmark-initial { display: flex; }
.bookmark-body { min-width: 0; }
.bookmark-title { display: block; color: #5b9dd9; font-weight: 600;
  font-size: 0.98rem; overflow-wrap: anywhere; }
.bookmark-desc { display: block; color: #9aa0b2; font-size: 0.82rem;
  margin-top: 0.15rem; }
.theme-status { margin-top: 0.6rem; font-size: 0.85rem; color: #8b90a3;
                min-height: 1.2em; }
.btn.top { width: auto; height: 30px; padding: 0 0.75rem; font-size: 0.82rem;
           border-radius: 999px; white-space: nowrap;
           text-decoration: none; font-weight: normal; }
.btn.top.active { background: #3a2f1e; border-color: #e2a83d66; color: #e2a83d; }
h1 { font-size: 1.3rem; margin: 0 0 0.2rem; }
.sub { color: #737a90; font-size: 0.85rem; margin: 0 0 1.5rem; }
ul { list-style: none; padding: 0; display: grid; gap: 0.6rem; }
li { background: #1c1f29; border: 1px solid #2b3040; border-radius: 8px;
     padding: 0.7rem 0.9rem; display: flex; align-items: flex-start;
     gap: 0.7rem; }
li.unknown { border-color: #e2a83d55; }
.dot { flex: none; width: 11px; height: 11px; border-radius: 50%;
       margin-top: 0.5rem; background: #555c6e; }
.dot.up { background: #3fbf6f; box-shadow: 0 0 6px #3fbf6f66; }
.dot.down { background: #e05a5a; box-shadow: 0 0 6px #e05a5a55; }
.dot.unknown { background: #e2a83d; }
.body { flex: 1; min-width: 0; }
.name-row { display: flex; align-items: baseline; gap: 0.4rem; }
a { color: #5b9dd9; font-weight: 600; font-size: 1.05rem;
     text-decoration: none; }
a:hover { color: #79b3e8; }
.port { color: #737a90; font-size: 0.8rem; }
.body p { margin: 0.2rem 0 0; color: #b4b8c8; font-size: 0.88rem; }
.state { display: flex; align-items: baseline; justify-content: space-between;
         gap: 0.5rem; font-size: 0.75rem; margin-top: 0.25rem !important;
         color: #737a90; }
.state-links { display: flex; gap: 0.35rem; flex-wrap: wrap;
               justify-content: flex-end; margin-left: auto; flex: none; }
.state-links a { font-size: 0.72rem; font-weight: 500;
                 color: #5b9dd9; text-decoration: none;
                 border: 1px solid #3a4056; border-radius: 999px;
                 padding: 0 0.42rem; line-height: 1.35; }
.state-links a:hover { background: #242836; color: #79b3e8; }
.buttons { flex: none; display: flex; gap: 0.35rem; margin-top: 0.25rem; }
.btn { width: 26px; height: 26px; border-radius: 6px; border: 1px solid #3a4056;
       background: #242836; color: #c6cad8; font-size: 0.85rem; cursor: pointer;
       display: flex; align-items: center; justify-content: center; padding: 0; }
.btn:hover { background: #2e3345; color: #fff; }
.error { color: #e05a5a; }
footer { margin-top: 2rem; color: #737a90; font-size: 0.75rem; }
.name { color: #5b9dd9; font-weight: 600; font-size: 1.05rem; }
/* Mobil: stapla header, låt knappraden och etiketterna wrappa — inget får
   förlänga sidbredden. Desktop/surfplatta (över 40rem) är oförändrade. */
@media (max-width: 40rem) {
  main { margin: 1.2rem auto; padding: 0 0.75rem; }
  .top-row { flex-wrap: wrap; }
  .top-row > div:first-child { flex: 1 1 100%; min-width: 0; }
  .top-right { width: 100%; align-items: stretch; }
  .topbtns { flex: 1 1 100%; flex-wrap: wrap; width: 100%; }
  .topbtns .btn.top { height: 28px; padding: 0 0.6rem; font-size: 0.78rem; }
  .theme-meta { flex-wrap: wrap; }
  h1, .sub, .body, .state-text { overflow-wrap: anywhere; }
  .name-row { flex-wrap: wrap; }
  .state { flex-wrap: wrap; row-gap: 0.25rem; }
  .state-links { flex-wrap: wrap; }
  .sysinfo tr { display: block; border-bottom: 1px solid #202535;
                padding: 0.25rem 0; }
  .sysinfo tr:last-child { border-bottom: none; }
  .sysinfo td { display: block; width: auto; padding: 0.1rem 0; }
  .sysinfo td.k { white-space: normal; border-bottom: none; }
  body.editing li .grip { min-width: 2.25rem; min-height: 2.25rem;
    align-items: center; justify-content: center; border-radius: 6px;
    margin-right: 0.25rem; background: #242836; }
}
@media (min-width: 56rem) {
  main { max-width: 74rem; }
  ul { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
/* overlays */
.overlay { position: fixed; inset: 0; background: #0d0f14cc;
           display: flex; align-items: center; justify-content: center;
           z-index: 10; }
.overlay.hidden { display: none; }
.topbtns.hidden { display: none; }
li .grip { display: none; }
body.editing li[data-id] { cursor: grab; user-select: none;
  -moz-user-select: none; }
body.editing li .grip { touch-action: none; }
body.editing li[data-id]:active { cursor: grabbing; }
body.editing li[data-id] .btn { visibility: hidden; }
body.editing li[data-id] a { pointer-events: none; }
body.editing li .grip { display: inline-flex; align-items: center;
    color: #737a90; padding-right: .35rem; font-size: 1.1rem; }
body.editing li.dragging { opacity: .45; border-style: dashed; }
.panel { background: #171a23; border: 1px solid #3a4056; border-radius: 12px;
         padding: 1.2rem 1.4rem; max-width: 34rem; width: calc(100% - 2rem);
         max-height: 80vh; overflow: auto; }
.panel h2 { margin: 0 0 0.4rem; font-size: 1.1rem; }
.panel .close { float: right; }
.panel table { border-collapse: collapse; width: 100%; margin-top: 0.6rem; }
.panel td { padding: 0.3rem 0.5rem 0.3rem 0; vertical-align: top;
            font-size: 0.88rem; }
.panel td.k { color: #737a90; white-space: nowrap; }
.panel td.v { color: #d5d8e2; word-break: break-all; }
.panel code { background: #242836; border-radius: 4px; padding: 0.1rem 0.3rem;
              font-size: 0.82rem; }
.actions { display: flex; gap: 0.6rem; margin-top: 1rem; flex-wrap: wrap; }
.abtn { border-radius: 8px; border: 1px solid #3a4056; background: #242836;
        color: #e9eaf0; padding: 0.45rem 1rem; font-size: 0.9rem; cursor: pointer; }
.abtn:hover { background: #2e3345; }
.abtn.danger { border-color: #e05a5a66; color: #e59a9a; }
.abtn:disabled { opacity: 0.45; cursor: default; }
.msg { margin-top: 0.8rem; font-size: 0.85rem; color: #9aa0b2; min-height: 1.2em; }
.msg.err { color: #e05a5a; }
.note { color: #e2a83d; font-size: 0.85rem; margin-top: 0.6rem; }
.banner { background: #3a2f1e; border: 1px solid #e2a83d66; color: #e2a83d;
          border-radius: 8px; padding: 0.5rem 0.8rem; margin: 0 0 1rem;
          font-size: 0.85rem; }
.modes { display: grid; gap: 0.5rem; margin-top: 0.8rem; }
.mode-row { display: block; border: 1px solid #3a4056; border-radius: 8px;
            padding: 0.6rem 0.8rem; text-decoration: none; color: inherit;
            background: #1c1f29; }
.mode-row:hover { background: #242836; }
.mode-row.current { border-color: #3fbf6f66; }
.mode-label { display: block; font-weight: 600; color: #5b9dd9; }
.mode-desc { display: block; font-size: 0.82rem; color: #9aa0b2; margin-top: 0.15rem; }
.logpre { background: #0d0f14; border: 1px solid #2b3040; border-radius: 8px;
          padding: 0.6rem 0.8rem; margin-top: 0.6rem; overflow: auto;
          max-height: 50vh; white-space: pre-wrap; word-break: break-all;
          font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace;
          color: #c6cad8; }
.fixmsg { font-size: 0.75rem; color: #9aa0b2; max-width: 11rem; }
.hist { margin-top: 0.8rem; font-size: 0.85rem; color: #9aa0b2; }
.hist-line { margin-top: 0.2rem; }
.hist-line b { color: #d5d8e2; font-weight: 600; }
.evlist { font-size: 0.85rem; color: #d5d8e2; }
.panel th { text-align: left; color: #9aa0b2; font-size: 0.8rem;
            padding: 0.3rem 0.5rem 0.3rem 0; }
"""

PAGE_JS = """
const ENTRIES = __ENTRIES__;
const CURRENT_MODE = __MODE__;
const OPEN_NEW_TAB = __NEW_TAB__;
const HEADER = __HEADER__;
const overlay = document.getElementById('overlay');
const panel = document.getElementById('panel');
let currentId = null;

function entry(id) { return ENTRIES[id]; }
function esc(s) { const d = document.createElement('div'); d.textContent = s ?? ''; return d.innerHTML; }

function openPanel(html) {
  panel.innerHTML = html;
  overlay.classList.remove('hidden');
}
function closePanel() { overlay.classList.add('hidden'); currentId = null; }
overlay.addEventListener('click', e => { if (e.target === overlay) closePanel(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') closePanel(); });

/* ---- visningsläge: knappen öppnar menyn; varje rad är en länk som
   servern svarar med Set-Cookie + redirect på (ingen JS-cookie) ---- */
const MODES = [
  ['real', '👁 Riktig visning', 'Allt innehåll; tjänsterna styrs via knapparna.'],
  ['privacy', '🙈 Privacy', 'Namn, kategori och status — adresser och kommandon dolda.'],
  ['example1', '🎭 Exempel 1', 'Fiktiva namn, samma uppsättning tjänster, detaljer dolda.'],
  ['example2', '🎭 Exempel 2', 'Helt fiktiv värld — även portar, adresser och antal är påhittade.'],
];
function modeMenu() {
  openPanel(`
    <button class="close abtn" data-close>Stäng</button>
    <h2>Visningsläge</h2>
    <p style="color:#9aa0b2;font-size:.9rem">Läget sparas i en cookie och gäller tills du byter. Start/stopp kräver riktig visning.</p>
    <div class="modes">
      ${MODES.map(([id, label, desc]) => `
        <a class="mode-row${id === CURRENT_MODE ? ' current' : ''}" href="/mode/${id}">
          <span class="mode-label">${label}${id === CURRENT_MODE ? ' ✓' : ''}</span>
          <span class="mode-desc">${desc}</span>
        </a>`).join('')}
    </div>
  `);
  panel.querySelectorAll('[data-close]').forEach(b =>
    b.addEventListener('click', closePanel));
}
document.getElementById('mode-btn').addEventListener('click', modeMenu);

function headerEditor() {
  const modes = HEADER.modes.map(([id, label]) =>
    `<option value="${esc(id)}"${id === HEADER.mode ? ' selected' : ''}>${esc(label)}</option>`).join('');
  openPanel(`
    <button class="close abtn" data-close>Stäng</button>
    <h2>Sidhuvud</h2>
    <p style="color:#9aa0b2;font-size:.9rem">Namn i rubriken och fliken — maskinens hostname visas aldrig här.</p>
    <div class="settings-row"><label for="header-name">Eget namn</label>
      <input type="text" id="header-name" maxlength="60" value="${esc(HEADER.name)}" placeholder="Tailnet"></div>
    <div class="settings-row"><label for="header-mode">Visningsläge</label>
      <select id="header-mode">${modes}</select></div>
    <label class="theme-item"><input type="checkbox" id="header-keep-prefix"${HEADER.keep_prefix ? ' checked' : ''}><span>Behåll "Tailnet -" före namnet</span></label>
    <div class="actions"><button class="abtn" id="header-save">Spara</button></div>
    <div class="msg" id="header-msg"></div>
  `);
  panel.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', closePanel));
  const save = panel.querySelector('#header-save');
  save.addEventListener('click', async () => {
    const msg = panel.querySelector('#header-msg');
    const name = panel.querySelector('#header-name').value.trim();
    const mode = panel.querySelector('#header-mode').value;
    const keepPrefix = panel.querySelector('#header-keep-prefix').checked;
    save.disabled = true; msg.className = 'msg'; msg.textContent = 'Sparar…';
    try {
      const r = await fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ header_name: name, header_mode: mode,
                               header_keep_prefix: keepPrefix }),
      });
      const d = await r.json();
      msg.textContent = d.detail || (d.ok ? 'Sparat.' : 'Misslyckades.');
      if (d.ok) setTimeout(() => { location.reload(); }, 500);
    } catch (e) { msg.textContent = 'Fel: ' + e.message; msg.className = 'msg err'; }
    save.disabled = false;
  });
}
const titleEdit = document.getElementById('title-edit');
if (titleEdit) titleEdit.addEventListener('click', headerEditor);

/* ---- kopiering: läser ENDAST från ENTRIES. I privacy- och
   exempel-lägena är ENTRIES maskad/fiktiv av servern — kopiering kan
   därmed aldrig ut data som inte renderas. ---- */
async function copyText(text, btn) {
  const old = btn.textContent;
  const restore = msg => { btn.textContent = msg;
                           setTimeout(() => { btn.textContent = old; }, 1500); };
  try { await navigator.clipboard.writeText(text); restore('✓ Kopierat'); return; }
  catch (e) { /* ingen clipboard-åtkomst — fallback nedan */ }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
    restore('✓ Kopierat');
  } catch (e) { restore('✗ Misslyckades'); }
}

function listText() {
  return Object.values(ENTRIES).map(e =>
    `${e.name}${e.port ? ' (:' + e.port + ')' : ''}` +
    `${e.url ? ' — ' + e.url : ''} — ${e.alive ? 'uppe' : 'nere'}`
  ).join('\\n');
}
document.getElementById('copy-all').addEventListener('click', function () {
  copyText(listText(), this);
});

/* ---- status ---- */
function setDot(id, alive, state) {
  const dot = document.querySelector(`li[data-id="${id}"] .dot`);
  if (dot) dot.className = 'dot ' + (alive ? 'up' : 'down');
  const st = document.querySelector(`li[data-id="${id}"] .state-text`);
  if (st) st.textContent = state || (alive ? 'uppe' : 'nere');
}

async function refreshStatus() {
  try {
    const r = await fetch('/api/status');
    const data = await r.json();
    for (const [id, s] of Object.entries(data.status)) setDot(id, s.alive, s.state);
  } catch (e) { /* sidan kan ha startat om */ }
}
setInterval(refreshStatus, 10000);

/* ---- "=" -meny ---- */
function actionMenu(id) {
  const e = entry(id);
  currentId = id;
  const btns = [];
  if (e.can_start) btns.push(`<button class="abtn" data-act="start">Starta</button>`);
  if (e.can_stop) btns.push(`<button class="abtn danger" data-act="stop">Stoppa</button>`);
  openPanel(`
    <button class="close abtn" data-close>Stäng</button>
    <h2>${esc(e.name)}</h2>
    ${e.desc ? `<p style="color:#9aa0b2;font-size:.9rem">${esc(e.desc)}</p>` : ''}
    <div class="actions">${btns.join('') ||
      '<span style="color:#737a90;font-size:.85rem">Inga kontroller för den här posten.</span>'}</div>
    ${e.note ? `<div class="note">${esc(e.note)}</div>` : ''}
    <div class="msg" id="msg"></div>
    <div class="hist" id="hist"></div>
  `);
  panel.querySelectorAll('[data-act]').forEach(b =>
    b.addEventListener('click', () => runAction(id, b.dataset.act, b)));
  panel.querySelectorAll('[data-close]').forEach(b =>
    b.addEventListener('click', closePanel));
  fillHistory(id);
}

async function runAction(id, act, btn) {
  const msg = panel.querySelector('#msg');
  btn.disabled = true;
  msg.className = 'msg'; msg.textContent = 'Kör ' + act + ' …';
  try {
    const r = await fetch('/api/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, action: act }),
    });
    const data = await r.json();
    msg.textContent = data.ok ? (data.detail + ' — ' + (data.alive ? 'tjänsten svarar.' : 'tjänsten svarar inte än.')) : ('Misslyckades: ' + data.detail);
    msg.className = 'msg' + (data.ok ? '' : ' err');
    refreshStatus();
  } catch (e) {
    msg.textContent = 'Fel: ' + e; msg.className = 'msg err';
  }
  btn.disabled = false;
}

/* ---- (i) — serveringsinfo ---- */
function infoText(e) {
  const lines = [e.name];
  if (e.url) lines.push('URL: ' + e.url);
  for (const [k, v] of (e.info || [])) lines.push(k + ': ' + v);
  if (e.note) lines.push('Not: ' + e.note);
  return lines.join('\\n');
}

function infoPanel(id) {
  const e = entry(id);
  currentId = id;
  const rows = (e.info || []).map(([k, v]) =>
    `<tr><td class="k">${esc(k)}</td><td class="v"><code>${esc(v)}</code></td></tr>`).join('');
  const urlRow = e.url ? `<tr><td class="k">URL</td><td class="v"><a href="${esc(e.url)}"${OPEN_NEW_TAB ? ' target="_blank" rel="noopener noreferrer"' : ''}>${esc(e.url)}</a></td></tr>` : '';
  openPanel(`
    <button class="close abtn" data-close>Stäng</button>
    <h2>${esc(e.name)} <span class="port">— servering</span></h2>
    <table>${urlRow}${rows}</table>
    ${e.note ? `<div class="note">${esc(e.note)}</div>` : ''}
    ${(e.info || []).some(([k, v]) => /dol[dt]/.test(String(v))) ?
      `<div class="note">Känsliga detaljer är dolda (privacy) — växla till riktig visning för att se dem.</div>` : ''}
    <div class="actions">
      ${e.has_log ? '<button class="abtn" data-log>Visa logg</button>' : ''}
      <button class="abtn" data-copyinfo>Kopiera info</button>
    </div>
  `);
  panel.querySelectorAll('[data-close]').forEach(b =>
    b.addEventListener('click', closePanel));
  panel.querySelectorAll('[data-copyinfo]').forEach(b =>
    b.addEventListener('click', () => copyText(infoText(e), b)));
  panel.querySelectorAll('[data-log]').forEach(b =>
    b.addEventListener('click', () => showLog(id, b)));
}

async function showLog(id, btn) {
  btn.disabled = true;
  try {
    const r = await fetch('/api/log?id=' + encodeURIComponent(id));
    const d = await r.json();
    if (d.ok) {
      openPanel(`
        <button class="close abtn" data-infoback>Tillbaka</button>
        <h2>${esc(entry(id).name)} — logg</h2>
        <pre class="logpre">${esc(d.lines)}</pre>
      `);
      panel.querySelectorAll('[data-infoback]').forEach(b =>
        b.addEventListener('click', () => infoPanel(id)));
    }
  } catch (e) {}
  btn.disabled = false;
}

/* ---- historik: upptid + vem/vad som startade, senaste händelser ---- */
const EVENT_SV = {start: 'start', stop: 'stopp', up: 'blev uppe', down: 'blev nere'};

async function fillHistory(id) {
  const box = panel.querySelector('#hist');
  if (!box) return;
  try {
    const r = await fetch('/api/history');
    const d = await r.json();
    const s = (d.services || []).find(x => x.id === id);
    if (!s || !(s.recent || []).length) {
      box.innerHTML = '<div class="hist-line">Ingen händelsehistorik loggad än.</div>';
      return;
    }
    const evs = (s.recent || []).map(ev =>
      `<div class="hist-line">${esc(ev.iso)} · <b>${esc(EVENT_SV[ev.event] || ev.event)}</b> (${esc(ev.by)})</div>`).join('');
    box.innerHTML = `<div class="hist-line"><b>${esc(s.started_line)}</b></div>${evs}`;
  } catch (e) { box.innerHTML = ''; }
}

async function historyOverlay() {
  openPanel(`
    <button class="close abtn" data-close>Stäng</button>
    <h2>Historik — samlad data</h2>
    <div class="msg" id="histmsg">Läser …</div>
    <div id="histbody"></div>
  `);
  panel.querySelectorAll('[data-close]').forEach(b =>
    b.addEventListener('click', closePanel));
  try {
    const r = await fetch('/api/history');
    const d = await r.json();
    const rows = (d.services || []).map(s => `
      <tr><td class="k">${esc(s.name)}</td>
      <td class="v">${s.avail_pct == null ? '—' : s.avail_pct + ' %'}</td>
      <td class="v">${s.down_count_7d}</td>
      <td class="v">${esc(s.last_down_iso || '—')}</td>
      <td class="v">${esc(s.current_uptime || '—')}</td></tr>`).join('');
    const evs = (d.recent || []).map(ev =>
      `<div class="hist-line">${esc(ev.iso)} · ${esc(ev.name)} · <b>${esc(EVENT_SV[ev.event] || ev.event)}</b> (${esc(ev.by)})</div>`).join('');
    panel.querySelector('#histbody').innerHTML = `
      <table><tr><th>Tjänst</th><th>Tillg. 7 d</th><th>Avbrott</th><th>Senaste avbrott</th><th>Upptid nu</th></tr>${rows}</table>
      <h2 style="font-size:.95rem;margin-top:1rem">Senaste händelser</h2>
      <div class="evlist">${evs || '—'}</div>
      <p style="color:#737a90;font-size:.75rem">Behålls: ${d.events_kept} händelser, ${d.samples_kept} mätningar (7-dagarsfönster i vyerna, rådata prunas automatiskt).</p>`;
    const msg = panel.querySelector('#histmsg');
    if (msg) msg.remove();
  } catch (e) {
    const msg = panel.querySelector('#histmsg');
    if (msg) msg.textContent = 'Fel: ' + e;
  }
}
document.getElementById('hist-btn').addEventListener('click', historyOverlay);

document.querySelectorAll('li[data-id]').forEach(li => {
  const id = li.dataset.id;
  const menu = li.querySelector('[data-menu]');
  const info = li.querySelector('[data-info]');
  if (menu) menu.addEventListener('click', () => actionMenu(id));
  if (info) info.addEventListener('click', () => infoPanel(id));
});

/* ---- drag-ordning: POINTER-baserad — ingen HTML5 DnD.
   Firefox text-drag (setData text/plain) triggar sökning/Google; ett
   pointer-drag har ingen drag-operation alltså → aldrig sökning. ---- */
const orderBtn = document.getElementById('order-btn');
const viewBtns = document.getElementById('view-btns');
const orderBtns = document.getElementById('order-btns');
const ul = document.querySelector('ul');
let editMode = false, dragEl = null;

function setEditMode(on) {
  editMode = on;
  document.body.classList.toggle('editing', on);
  viewBtns.classList.toggle('hidden', on);
  orderBtns.classList.toggle('hidden', !on);
}
if (orderBtn) orderBtn.addEventListener('click', () => setEditMode(true));

let activePointerId = null;

function reorderForPointerY(li, clientY) {
  const els = [...ul.querySelectorAll('li[data-id]:not(.dragging)')];
  const after = els.find(el =>
    el.getBoundingClientRect().top + el.offsetHeight / 2 > clientY);
  if (after) ul.insertBefore(li, after);
  else ul.appendChild(li);
}

ul.addEventListener('pointerdown', e => {
  if (!editMode || !e.isPrimary) return;
  if (e.pointerType === 'mouse' && e.button !== 0) return;
  const li = e.target.closest('li[data-id]');
  if (!li) return;
  // Touch drar från greppet (⠿); annars ska fingerdra fortfarande skrolla.
  const grip = e.target.closest('.grip');
  if (e.pointerType === 'touch' && !grip) return;
  // preventDefault + touch-action:none i redigeringsläge: touch får inte
  // tolkas som scroll, och compatibility-mouse-events undviks.
  e.preventDefault();
  if (activePointerId !== null) return;
  activePointerId = e.pointerId;
  dragEl = li;
  li.classList.add('dragging');
  try { li.setPointerCapture(e.pointerId); } catch {}
});

ul.addEventListener('pointermove', e => {
  if (!editMode || !dragEl || e.pointerId !== activePointerId) return;
  e.preventDefault();
  reorderForPointerY(dragEl, e.clientY);
});

function endOrderDrag(e) {
  if (e && e.pointerId !== activePointerId) return;
  if (dragEl) dragEl.classList.remove('dragging');
  dragEl = null;
  activePointerId = null;
}

document.addEventListener('pointerup', endOrderDrag);
document.addEventListener('pointercancel', endOrderDrag);

ul.addEventListener('click', e => { if (editMode) e.preventDefault(); }, true);

const orderCancel = document.getElementById('order-cancel');
if (orderCancel) orderCancel.addEventListener('click', () => location.reload());

const orderSave = document.getElementById('order-save');
if (orderSave) orderSave.addEventListener('click', async () => {
  const ids = [...ul.querySelectorAll('li[data-id]')].map(li => li.dataset.id);
  orderSave.disabled = true;
  orderSave.textContent = 'Sparar …';
  try {
    const r = await fetch('/api/order', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ order: ids }),
    });
    const d = await r.json();
    if (d.ok) { location.reload(); return; }
    orderSave.textContent = '✗ ' + (d.detail || 'misslyckades');
  } catch (e) {
    orderSave.textContent = '✗ Fel: ' + e;
  }
  orderSave.disabled = false;
});
refreshStatus();
"""


# ------------------------------------------------- visningslägen

# En axel, fyra lägen: riktig → privacy → exempel 1 → exempel 2.
# Ett läge i taget (cookien "mode") — inga tvetydiga kombinationer.
VALID_MODES = ("real", "privacy", "example1", "example2")
_MODE_LABELS = {"real": "riktig", "privacy": "privacy",
                "example1": "exempel 1", "example2": "exempel 2"}
_MODE_EMOJI = {"real": "👁", "privacy": "🙈",
               "example1": "🎭", "example2": "🎭"}

# ------------------------------------------------- teman: säsong + särdagar
# Subtil stämning (som Google Doodles men för en dashboard man tittar på
# dagligen: ackcent + glyph, inte full takeover). Server-side-beräkning →
# säkerhetsmodellen orörd (maskering förblir server-side). Teman visas bara
# i riktig + privacy-läge — exempel-lägena är inbillade världar. Varje tema
# kan senare få eget `level` (subtil/medium/kraftig); iteration 1 är allt
# subtilt.

WEEKDAYS_SV = ("mån", "tis", "ons", "tors", "fre", "lör", "sön")
MONTHS_SV = ("jan", "feb", "mar", "apr", "maj", "jun",
             "jul", "aug", "sep", "okt", "nov", "dec")


def _midsummer_eve(year):
    """Midsommarafton: fredagen mellan 19–25 juni."""
    for d in range(19, 26):
        dt = date(year, 6, d)
        if dt.weekday() == 4:
            return dt
    return None


def _midsummer_day(year):
    """Midsommardagen: dagen efter midsommarafton (lördag 20–26 juni)."""
    eve = _midsummer_eve(year)
    return eve + timedelta(days=1) if eve else None


def _easter(year):
    """Påskdagen (Anonymous Gregorian-algoritm) — för framtida påsk-teman."""
    a, b, c = year % 19, year // 100, year % 100
    d, e, f = b // 4, b % 4, (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    lvl = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * lvl) // 451
    month = (h + lvl - 7 * m + 114) // 31
    day = (h + lvl - 7 * m + 114) % 31 + 1
    return date(year, month, day)


_MOVABLE = {"midsummer_eve": _midsummer_eve,
            "midsummer_day": _midsummer_day,
            "easter": _easter}

# group "season" (exakt en aktiv gången) eller "day" (datum-bunden).
# Day-teman overrider säsongs-ackcent (mer specifik).
THEMES = [
    {"id": "season-spring", "name": "Vår", "group": "season", "glyph": "🌸",
     "accent": "#7fb069", "range": ((3, 1), (5, 31))},
    {"id": "season-summer", "name": "Sommar", "group": "season", "glyph": "☀️",
     "accent": "#e9b44c", "range": ((6, 1), (8, 31))},
    {"id": "season-autumn", "name": "Höst", "group": "season", "glyph": "🍂",
     "accent": "#c16635", "range": ((9, 1), (11, 30))},
    {"id": "season-winter", "name": "Vinter", "group": "season", "glyph": "❄️",
     "accent": "#6b9bd1", "range": ((12, 1), (2, 29))},
    {"id": "lucia", "name": "Lucia", "group": "day", "glyph": "🕯️",
     "accent": "#f4d35e", "fixed": (12, 13)},
    {"id": "midsummer-eve", "name": "Midsommarafton", "group": "day", "glyph": "🌻",
     "accent": "#f4d35e", "movable": "midsummer_eve"},
    {"id": "midsummer-day", "name": "Midsommardagen", "group": "day", "glyph": "🌻",
     "accent": "#f4d35e", "movable": "midsummer_day"},
    {"id": "julafton", "name": "Julafton", "group": "day", "glyph": "🎄",
     "accent": "#2e7d46", "fixed": (12, 24)},
    {"id": "nyarafton", "name": "Nyårsafton", "group": "day", "glyph": "🎆",
     "accent": "#9b59b6", "fixed": (12, 31)},
    {"id": "may-fourth", "name": "May the 4th", "group": "day", "glyph": "⭐",
     "accent": "#c0392b", "fixed": (5, 4)},
]

THEME_GROUPS = (("season", "Årstider"), ("day", "Särdagar"))


def _in_md_range(d, start, end):
    """(månad, dag) inom intervall? Årsomslutning hanteras (vinter dec–feb)."""
    md = (d.month, d.day)
    if start <= end:
        return start <= md <= end
    return md >= start or md <= end


def theme_active(t, d):
    if "range" in t:
        return _in_md_range(d, t["range"][0], t["range"][1])
    if "fixed" in t:
        return (d.month, d.day) == t["fixed"]
    if "movable" in t:
        fn = _MOVABLE.get(t["movable"])
        return bool(fn) and fn(d.year) == d
    return False


def theme_settings():
    """Tema-inställningar ur CFG: inaktiverade tema-id:n + om datum visas."""
    ts = CFG.get("themes")
    ts = ts if isinstance(ts, dict) else {}
    disabled = {x for x in ts.get("disabled", []) if isinstance(x, str)}
    show_date = bool(ts.get("show_date", True))
    return disabled, show_date


def new_tab_setting():
    """Inställning: öppna tjänstelänkar i ny flik (default True)."""
    return bool(CFG.get("open_new_tab", True))


HEADER_PROVIDERS = {
    "name": ("Eget namn / standard", lambda: _header_name_value()),
}


def header_mode_setting():
    mode = CFG.get("header_mode", "name")
    return mode if mode in HEADER_PROVIDERS else "name"


def header_name_setting():
    name = CFG.get("header_name", "")
    if not isinstance(name, str):
        return ""
    return name.strip()[:60]


def header_keep_prefix_setting():
    return bool(CFG.get("header_keep_prefix", True))


def _header_name_value():
    name = header_name_setting()
    if not name:
        return "Tailnet"
    if header_keep_prefix_setting():
        return f"Tailnet - {name}"
    return name


def header_label():
    """Rubrik till sidhuvudet/tab-titeln. Provider-krok för framtiden:
    lägg till nya lägen i HEADER_PROVIDERS (t.ex. quote/help) och välj
    dem via header_mode — standard är alltid 'Tailnet'."""
    mode = header_mode_setting()
    try:
        value = str(HEADER_PROVIDERS[mode][1]() or "").strip()
    except Exception:
        value = ""
    return value[:80] or "Tailnet"


BOOKMARKS_NAV_MODES = {
    "toggle": "Knapp i verktygsraden (Visa bokmärken / Visa tjänster)",
    "tabs": "Flikar (Services / Bookmarks)",
    "hidden": "Dold på huvudsidan (nås via Inställningar → Bokmärken)",
}


def bookmarks_cfg():
    b = CFG.get("bookmarks")
    return b if isinstance(b, dict) else {}


def bookmarks_enabled():
    return bool(bookmarks_cfg().get("enabled", True))


def bookmarks_nav():
    nav = bookmarks_cfg().get("nav", "toggle")
    return nav if nav in BOOKMARKS_NAV_MODES else "toggle"


def load_bookmarks():
    """Läs bookmarks.json (egen innehållsfil). Returnerar (sektioner, fel).
    Tolerant mot handredigering: ogiltiga poster hoppas över och rapporteras;
    saknad fil = tom lista utan fel."""
    try:
        with open(BOOKMARKS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return [], None
    except json.JSONDecodeError as e:
        return [], f"bookmarks.json: ogiltig JSON ({e})"
    except Exception as e:
        return [], f"bookmarks.json: kunde inte läsas ({e})"
    if not isinstance(raw, dict) or not isinstance(raw.get("sections"), list):
        return [], ("bookmarks.json: toppen måste vara ett objekt med "
                    "listan 'sections'")
    sections, errors = [], []
    for si, sec in enumerate(raw.get("sections") or [], 1):
        if not isinstance(sec, dict):
            errors.append(f"sektion {si} är inte ett objekt")
            continue
        title = str(sec.get("title", "")).strip() or f"Sektion {si}"
        text = str(sec.get("text", "")).strip()
        raw_items = sec.get("bookmarks")
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            errors.append(f"sektion {si}: 'bookmarks' måste vara en lista")
            raw_items = []
        items = []
        for bi, bm in enumerate(raw_items, 1):
            if not isinstance(bm, dict):
                errors.append(f"bokmärke {si}.{bi} är inte ett objekt")
                continue
            name = str(bm.get("name", "")).strip()
            url = str(bm.get("url", "")).strip()
            if not name or not url:
                errors.append(f"bokmärke {si}.{bi} saknar name eller url")
                continue
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                errors.append(f"bokmärke '{name}': url måste vara http/https")
                continue
            items.append({
                "name": name,
                "url": url,
                "description": str(bm.get("description", "")).strip(),
                "image": str(bm.get("image", "")).strip(),
            })
        sections.append({"title": title, "text": text, "bookmarks": items})
    return sections, ("; ".join(errors) if errors else None)


def bookmark_image_src(image):
    """Extern http(s)-URL eller säkert lokalt filnamn i bookmarks-assets/."""
    image = (image or "").strip()
    if not image:
        return None
    if image.startswith(("http://", "https://")):
        return image
    name = os.path.basename(image)
    if name != image or name in (".", "..") or name.startswith("."):
        return None
    return "/bookmarks/asset/" + quote(name)


IMPORT_MAX_BYTES = 2_000_000


def _norm_import_url(url):
    url = (url or "").strip()
    try:
        p = urlparse(url)
    except Exception:
        return None
    if p.scheme in ("http", "https") and p.netloc:
        return url
    return None


class _NetscapeBookmarkParser(HTMLParser):
    """Netscape bookmark-HTML (Firefox/Chrome/Edge/Safari-export)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"title": "", "children": []}
        self.stack = [self.root]
        self.pending_folder = None
        self.capture = None
        self.skipped = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "dl":
            if self.pending_folder is not None:
                folder = {"title": self.pending_folder, "children": []}
                self.stack[-1]["children"].append(folder)
                self.stack.append(folder)
                self.pending_folder = None
            elif len(self.stack) > 1:
                container = {"title": "", "children": []}
                self.stack[-1]["children"].append(container)
                self.stack.append(container)
            return
        if self.capture is None and tag == "h3":
            self.capture = {"tag": "h3", "text": []}
        elif self.capture is None and tag == "a":
            ad = {str(k).lower(): (v or "") for k, v in attrs}
            href = ad.get("href", "").strip()
            if href:
                self.capture = {"tag": "a", "text": [], "href": href,
                                "description": ad.get("description", "").strip()}
            else:
                self.skipped += 1

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.capture is not None and tag == self.capture["tag"]:
            text = "".join(self.capture["text"]).strip()
            if tag == "h3":
                self.pending_folder = text
            else:
                self.stack[-1]["children"].append({
                    "title": text or self.capture["href"],
                    "url": self.capture["href"],
                    "description": self.capture["description"],
                    "image": "",
                })
            self.capture = None
        elif tag == "dl":
            if len(self.stack) > 1:
                self.stack.pop()

    def handle_data(self, data):
        if self.capture is not None:
            self.capture["text"].append(data)


def _flatten_import_tree(nodes, default_title="Bokmärken"):
    sections, skipped = [], 0

    def walk(children, path):
        nonlocal skipped
        direct, folders = [], []
        for node in children:
            if not isinstance(node, dict):
                skipped += 1
                continue
            if node.get("url"):
                url = _norm_import_url(node.get("url"))
                if not url:
                    skipped += 1
                    continue
                name = str(node.get("title") or "").strip() or url
                direct.append({
                    "name": name,
                    "url": url,
                    "description": str(node.get("description") or "").strip(),
                    "image": str(node.get("image") or "").strip(),
                })
            else:
                folders.append(node)
        if direct:
            sections.append({
                "title": " / ".join(path) if path else default_title,
                "text": "",
                "bookmarks": direct,
            })
        for folder in folders:
            name = str(folder.get("title") or "").strip() or "Sektion"
            kids = folder.get("children")
            if isinstance(kids, list):
                walk(kids, path + [name])

    walk(nodes, [])
    return sections, skipped


def _normalize_import_sections(raw):
    sections, skipped = [], 0
    for sec in raw.get("sections") or []:
        if not isinstance(sec, dict):
            skipped += 1
            continue
        title = str(sec.get("title") or "").strip() or "Sektion"
        text = str(sec.get("text") or "").strip()
        items = []
        raw_items = sec.get("bookmarks")
        if not isinstance(raw_items, list):
            raw_items = []
        for bm in raw_items:
            if not isinstance(bm, dict):
                skipped += 1
                continue
            name = str(bm.get("name") or "").strip()
            url = _norm_import_url(bm.get("url"))
            if not name or not url:
                skipped += 1
                continue
            items.append({
                "name": name,
                "url": url,
                "description": str(bm.get("description") or "").strip(),
                "image": str(bm.get("image") or "").strip(),
            })
        if items or text:
            sections.append({"title": title, "text": text, "bookmarks": items})
    return sections, skipped


def _ff_node(node):
    out = {"title": str(node.get("title") or ""), "children": []}
    if node.get("uri"):
        out["url"] = str(node.get("uri") or "")
        out["description"] = str(node.get("description") or "")
        out["image"] = str(node.get("image") or "")
    kids = node.get("children")
    if isinstance(kids, list):
        out["children"] = [_ff_node(k) for k in kids if isinstance(k, dict)]
    return out


def _chrome_node(node):
    out = {"title": str(node.get("name") or ""), "children": []}
    if node.get("type") == "url" and node.get("url"):
        out["url"] = str(node.get("url") or "")
    kids = node.get("children")
    if isinstance(kids, list):
        out["children"] = [_chrome_node(k) for k in kids if isinstance(k, dict)]
    return out


def parse_bookmark_import(filename, content):
    text = (content or "").lstrip("\ufeff \t\r\n")
    if not text:
        raise ValueError("filen är tom")
    if text.startswith("{") or text.startswith("["):
        try:
            raw = json.loads(text)
        except Exception as e:
            raise ValueError(f"ogiltig JSON: {e}")
        if isinstance(raw, dict) and isinstance(raw.get("roots"), dict):
            trees = []
            for key in ("bookmark_bar", "other", "synced"):
                node = raw["roots"].get(key)
                if isinstance(node, dict):
                    trees.append(_chrome_node(node))
            sections, skipped = _flatten_import_tree(trees)
            if not sections:
                raise ValueError("hittade inga bokmärken i Chromium-filen")
            return "chromium-json", sections, skipped
        if isinstance(raw, dict) and isinstance(raw.get("sections"), list):
            sections, skipped = _normalize_import_sections(raw)
            return "bookmarks-json", sections, skipped
        if isinstance(raw, dict) and isinstance(raw.get("children"), list):
            trees = [_ff_node(k) for k in raw["children"] if isinstance(k, dict)]
            sections, skipped = _flatten_import_tree(trees)
            if not sections:
                raise ValueError("hittade inga bokmärken i Firefox-filen")
            return "firefox-json", sections, skipped
        raise ValueError("okänt JSON-format (Firefox-backup, Chromium "
                         "Bookmarks eller sections-format)")
    parser = _NetscapeBookmarkParser()
    try:
        parser.feed(content)
        parser.close()
    except Exception as e:
        raise ValueError(f"kunde inte tolka HTML: {e}")
    sections, skipped = _flatten_import_tree(parser.root["children"])
    skipped += parser.skipped
    if not sections:
        raise ValueError("hittade inga bokmärken i filen (Netscape-HTML-export "
                         "förväntas)")
    return "netscape-html", sections, skipped


def write_bookmarks_import(sections, action="merge"):
    if action not in ("merge", "replace"):
        raise ValueError("action måste vara merge eller replace")
    if action == "merge":
        existing, err = load_bookmarks()
        if err:
            raise ValueError(f"befintlig bookmarks.json är ogiltig: {err}")
        out = [{"title": s["title"], "text": s["text"],
                "bookmarks": list(s["bookmarks"])} for s in existing]
        by_title = {s["title"]: s for s in out}
        for sec in sections:
            if sec["title"] in by_title:
                by_title[sec["title"]]["bookmarks"].extend(sec["bookmarks"])
            else:
                new_sec = {"title": sec["title"],
                           "text": sec.get("text", ""),
                           "bookmarks": list(sec["bookmarks"])}
                out.append(new_sec)
                by_title[sec["title"]] = new_sec
    else:
        out = [{"title": s["title"], "text": s.get("text", ""),
                "bookmarks": list(s["bookmarks"])} for s in sections]
    os.makedirs(os.path.dirname(os.path.abspath(BOOKMARKS_FILE)),
                exist_ok=True)
    tmp = BOOKMARKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"sections": out}, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, BOOKMARKS_FILE)
    return sum(len(s["bookmarks"]) for s in sections)
def bookmark_count():
    sections, _err = load_bookmarks()
    return sum(len(s["bookmarks"]) for s in sections)


def bookmarks_toggle_btn(mode, current):
    if mode != "real" or not bookmarks_enabled():
        return ""
    if bookmarks_nav() != "toggle":
        return ""
    if bookmark_count() == 0:
        return ""
    if current == "services":
        return ('<a class="btn top" href="/bookmarks" '
                'title="Visa bokmärken">🔖 Visa bokmärken</a>')
    return ('<a class="btn top" href="/" '
            'title="Visa tjänster">📋 Visa tjänster</a>')


def bookmarks_tabs_html(mode, current):
    if mode != "real" or not bookmarks_enabled():
        return ""
    if bookmarks_nav() != "tabs":
        return ""
    if bookmark_count() == 0:
        return ""
    s_act = " active" if current == "services" else ""
    b_act = " active" if current == "bookmarks" else ""
    return (f'<nav class="view-tabs" aria-label="Vy">'
            f'<a class="view-tab{s_act}" href="/">Services</a>'
            f'<a class="view-tab{b_act}" href="/bookmarks">Bookmarks</a>'
            f'</nav>')
def collect_system_info():
    """(sektion, etikett, värde, känslig) för Systeminfo-sidan. Läses bara
    när sidan öppnas; känsliga värden maskas i privacy-läge."""
    import platform
    rows = []

    def add(section, label, value, sensitive=True):
        rows.append((section, label, str(value), bool(sensitive)))

    def safe(fn, fallback="okänt"):
        try:
            v = fn()
            return str(v) if v not in (None, "") else fallback
        except Exception:
            return fallback

    add("Identitet", "Användare", safe(getpass.getuser), True)
    add("Identitet", "Hostname", safe(socket.gethostname), True)
    host = safe(current_host)
    add("Identitet", "Tailscale-namn", host, True)
    add("Identitet", "Tailscale-URL",
        f"https://{host}/" if host and host != "localhost" else host, True)
    add("Identitet", "Tailscale-IP", safe(tailnet_ip), True)

    add("System", "OS",
        f"{platform.system()} {platform.release()}".strip(), True)
    add("System", "Kärnversion", safe(platform.version), True)
    add("System", "Arkitektur", safe(platform.machine), False)
    add("System", "Python", safe(platform.python_version), False)
    uptime = "okänt"
    try:
        if os.path.exists("/proc/uptime"):
            with open("/proc/uptime", encoding="utf-8") as f:
                uptime = _humanize_dur(int(float(f.read().split()[0])))
    except Exception:
        pass
    add("System", "Upptid", uptime, False)

    cpu = safe(platform.processor)
    try:
        if sys.platform.startswith("linux") and os.path.exists("/proc/cpuinfo"):
            with open("/proc/cpuinfo", encoding="utf-8",
                      errors="replace") as f:
                for line in f:
                    if line.lower().startswith("model name"):
                        cpu = line.split(":", 1)[1].strip()
                        break
    except Exception:
        pass
    add("Hårdvara", "CPU-modell", cpu or "okänt", True)
    add("Hårdvara", "Kärnor",
        f"{os.cpu_count() or 'okänt'}", True)
    mem = "okänt"
    try:
        if os.path.exists("/proc/meminfo"):
            with open("/proc/meminfo", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        mem = f"{kb / 1024 / 1024:.1f} GiB"
                        break
        elif hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            psize = os.sysconf("SC_PAGE_SIZE")
            mem = f"{pages * psize / 1024 ** 3:.1f} GiB"
    except Exception:
        pass
    add("Hårdvara", "Minne", mem, True)
    disk = "okänt"
    try:
        usage = shutil.disk_usage(os.path.abspath(os.sep))
        disk = (f"{usage.total / 1024 ** 3:.1f} GiB "
                f"(fritt {usage.free / 1024 ** 3:.1f} GiB)")
    except Exception:
        pass
    add("Hårdvara", "Disk (rot)", disk, True)
    add("Panel", "Exponering", CFG.get("exposure", "tailscale"), False)
    add("Panel", "Lokal port", str(CFG.get("local_port", 4430)), True)
    add("Panel", "Config-fil", CONFIG_FILE, True)
    oc_state, oc_status, oc_path = opencode_state_source()
    add("OpenCode", "State-fil (panelen letar här)", oc_path, True)
    add("OpenCode", "State-status", oc_status, False)
    add("OpenCode", "OpenCode-URL", oc_state[0] if oc_state else "—", True)
    add("OpenCode", "OpenCode-lokal port", oc_state[1] if oc_state else "—", True)
    return rows
def active_themes(d, disabled):
    """Teman aktiva datum d som inte är inaktiverade."""
    return [t for t in THEMES if t["id"] not in disabled and theme_active(t, d)]


def sv_date(d):
    """Svenskt kort datum: 'tis 15 dec 2026'."""
    return f"{WEEKDAYS_SV[d.weekday()]} {d.day} {MONTHS_SV[d.month - 1]} {d.year}"


def sv_now(dt):
    """Svenskt kort datum + klockslag: 'tis 15 dec 2026 - 14:32'."""
    return (f"{WEEKDAYS_SV[dt.weekday()]} {dt.day} "
            f"{MONTHS_SV[dt.month - 1]} {dt.year} - {dt.strftime('%H:%M')}")

# Exempel 1: fiktiva titlar i stabil ordning (samma uppsättning tjänster,
# så screenshots från olika tidpunkter hänger ihop).
EXAMPLE1_NAMES = ["Rökbay", "Nattmur", "Solvind", "Fjällväv", "Månprotokoll",
                  "Dagsljus", "Granvind", "Kaskadkarta", "Ljungbox",
                  "Tallkott", "Vindros", "Strandhugg"]

# Exempel 2: helt fiktiv värld. Portarna ligger i uppenbart påhittade
# span, adresserna på example.com (RFC 2606, reserverat för exempel) och
# antalet (7) motsvarar inte det riktiga (12).
_EXAMPLE2_SET = [
    ("Rökbay", "Webb-app", "Exempel-app för demonstration", 4123, True),
    ("Nattmur API", "API-tjänst", "Exempel-API (OpenAI-kompatibelt)", 5177, True),
    ("Solvind Portal", "Webb-app", "Exempel-gränssnitt", 6044, True),
    ("Fjällväv", "AI-server (auth)", "Exempel-server (auth krävs)", 7310, False),
    ("Månprotokoll", "Samordningstjänst",
     "Exempel-samordning — board och ärenden", 4448, True),
    ("Dagsljus", "Statisk sajt", "Exempel-sajt (byggd output)", 5282, True),
    ("Granvind", "Admin-gränssnitt", "Exempel-admin med systemkonto", 6906, False),
]


def apply_view(entries, mode):
    """Vänd riktiga poster till valt visningsläge.

    Samma funktion används av sidrenderingen, /api/status och därmed
    indirekt kopieringsknapparna — alla vyer visar samma värld.
    """
    if mode == "real":
        return entries
    if mode == "privacy":
        return public_entries(entries, True)
    if mode == "example1":
        view = public_entries(entries, True)
        for i, e in enumerate(view):
            e["name"] = EXAMPLE1_NAMES[i % len(EXAMPLE1_NAMES)]
            e["id"] = f"ex1-{i + 1}"  # riktiga port-id:n lämnar inte DOM:en
        return view
    if mode == "example2":
        out = []
        for i, (name, kind, desc, port, alive) in enumerate(_EXAMPLE2_SET, 1):
            out.append({
                "id": f"ex2-{i}", "port": port, "name": name, "kind": kind,
                "desc": desc, "served": True, "known": True,
                "url": f"https://demo-{i}.example.com:{port}/",
                "alive": alive,
                "probe_detail": f"exempel-status: {'uppe' if alive else 'nere'}",
                "uptime": (f"{i} d {i} h" if alive else None),
                "down_since": (None if alive else f"{8 + i}:{i:02d}"),
                "note": "Exempel-läge — uppgifterna är påhittade och styr "
                        "inga riktiga tjänster.",
                "can_start": True, "can_stop": True,
                "info": [
                    ("Systemd-unit", f"example-{i}.service (påhittad)"),
                    ("Start", f"systemctl --user start example-{i}.service"),
                    ("Stopp", f"systemctl --user stop example-{i}.service"),
                    ("Mekanism",
                     f"tailscale serve-proxy till 127.0.0.1:{port} (exempel)"),
                    ("Serve-kommando",
                     f"tailscale serve --bg --https={port} "
                     f"http://127.0.0.1:{port} (exempel)"),
                ],
            })
        return out
    return entries


def state_line(entry):
    """Statusradens text: uppe/nere + upptid eller nere-sedan.
    En enda källa — renderingen OCH /api/status använder den, så
    JS-pollern aldrig skriver över upptiden med bar text."""
    state = "uppe" if entry["alive"] else "nere"
    if entry.get("uptime"):
        state += " · " + entry["uptime"]
    elif entry.get("down_since"):
        state += " · sedan " + entry["down_since"]
    if entry.get("route_state"):
        state += " · " + entry["route_state"]
    return state


def render(entries, serve_error=None, mode="real"):
    rows = []
    new_tab = new_tab_setting()
    link_target = ' target="_blank" rel="noopener noreferrer"' if new_tab else ""
    if serve_error:
        rows.append(
            f'<p class="error">tailscale CLI svarade inte: {html.escape(str(serve_error))}'
            " — listan visar därför inget. (Tjänsten är uppe; sidan är det inte.)</p>"
        )
    else:
        for e in entries:
            cls = "unknown" if not e["known"] else ""
            dot = "up" if e["alive"] else ("unknown" if not e["known"] else "down")
            state = state_line(e)
            alt_links = ""
            alt_urls = e.get("urls") or []
            if alt_urls:
                alt_links = '<span class="state-links">' + "".join(
                    f'<a href="{html.escape(u)}"{link_target}'
                    f' title="{html.escape(lbl)}">'
                    f"{html.escape(lbl)}</a>" for lbl, u in alt_urls
                ) + "</span>"
            port_html = f'<span class="port">:{e["port"]}</span>' if e["port"] else ""
            url = e.get("url")
            name_html = (
                f'<a href="{html.escape(url)}"{link_target}>'
                f'{html.escape(e["name"])}</a>'
                if url else
                f'<span class="name">{html.escape(e["name"])}</span>'
            )
            desc_html = (f"<p>{html.escape(e['desc'])}</p>"
                         if e.get("desc") else "")
            buttons = ""
            if e["known"]:
                buttons = (
                    '<span class="buttons">'
                    '<button class="btn" data-menu title="Meny: start/stopp">=</button>'
                    '<button class="btn" data-info title="Hur serveras den?">i</button>'
                    "</span>"
                )
            rows.append(
                f'<li class="{cls}" data-id="{html.escape(e["id"])}">'
                '<span class="grip" title="Dra för att flytta">⠿</span>'
                f'<span class="dot {dot}" title="{html.escape(e.get("probe_detail", ""))}"></span>'
                f'<span class="body"><span class="name-row">'
                f'{name_html}'
                f"{port_html}</span>"
                f"{desc_html}"
                f'<p class="state"><span class="state-text">{state}</span>'
                f'{alt_links}</p></span>'
                f"{buttons}</li>"
            )
        if not entries:
            rows.append("<p>Inga tjänster exponerade via tailscale serve.</p>")
    stamp = strftime("%Y-%m-%d %H:%M")
    page_title = header_label() if mode in ("real", "privacy") else "Tailnet"
    title_btn_html = ""
    if mode == "real":
        title_btn_html = ('<button class="title-btn" id="title-edit" '
                          'title="Byt namn / visningsläge för sidhuvudet" '
                          'aria-label="Redigera sidhuvud">✎</button>')
    bookmark_btn = bookmarks_toggle_btn(mode, "services")
    bookmark_tabs = bookmarks_tabs_html(mode, "services")
    header_json = json.dumps({
        "name": header_name_setting(),
        "mode": header_mode_setting(),
        "keep_prefix": header_keep_prefix_setting(),
        "modes": [[k, v[0]] for k, v in HEADER_PROVIDERS.items()],
    }, ensure_ascii=False)
    footer_html = {
        "real": f'tailnet-index · portlistan läses live från '
                f'<code>tailscale serve status</code> · status probas mot '
                f'varje tjänst · <a href="/setup">setup &amp; diagnos</a> · '
                f'<a href="/settings">inställningar</a> · {stamp}',
        "privacy": f"tailnet-index · listan är live, statusen uppdateras "
                   f"automatiskt · {stamp}",
        "example1": f"tailnet-index · exempelvisning — namnen är påhittade · {stamp}",
        "example2": f"tailnet-index · exempeldatum — allt innehåll är påhittat · {stamp}",
    }[mode]
    banner = {
        "example1": "🎭 Exempelvisning — namnen är påhittade; detaljer och "
                    "adresser dolda.",
        "example2": "🎭 Exempelläge — ALLT innehåll är påhittat: namn, "
                    "portar, adresser och antal tjänster.",
    }.get(mode)
    if REGISTRY_ERROR:
        banner = ("⚠ " + REGISTRY_ERROR + (" — " + banner if banner else ""))
    banner_html = f'<div class="banner">{banner}</div>' if banner else ""
    hist_btn = ('<button class="btn top" id="hist-btn" '
                'title="Samlad tillgänglighet och händelser">📊 Historik</button>'
                if mode == "real" else "")
    order_btn = ('<button class="btn top" id="order-btn" '
                 'title="Ändra ordningen — dra upp eller ner">⇅ Ordning</button>'
                 if mode == "real" else "")
    # teman: subtil stämning — bara i riktig + privacy (exempel = inbillad värld)
    theme_accent = ""
    theme_meta_html = ""
    theme_btn = ""
    if mode in ("real", "privacy"):
        today = date.today()
        now = datetime.now()
        disabled, show_date = theme_settings()
        active = active_themes(today, disabled)
        day_themes = [t for t in active if t["group"] == "day"]
        season_themes = [t for t in active if t["group"] == "season"]
        accent_src = day_themes or season_themes
        if accent_src:
            theme_accent = accent_src[-1].get("accent", "")
        glyphs = "".join(t["glyph"] for t in active)
        meta_parts = []
        if glyphs:
            meta_parts.append(f'<span class="theme-glyphs">{glyphs}</span>')
        if show_date:
            meta_parts.append(f'<span class="date-chip">{sv_now(now)}</span>')
        if meta_parts:
            theme_meta_html = '<span class="theme-meta">' + "".join(meta_parts) + "</span>"
        if mode == "real":
            theme_btn = ('<a class="btn top" href="/settings" '
                         'title="Inställningar — teman, datumvisning, '
                         'länkar i ny flik">⚙ Inställningar</a>')
        elif mode == "privacy":
            theme_btn = ('<a class="btn top" href="/settings" '
                         'title="Inställningar (kräver riktig visning)">'
                         '⚙ Inställningar</a>')
    body_style = f' style="--theme-accent:{theme_accent}"' if theme_accent else ""
    entries_json = json.dumps(
        {e["id"]: e for e in entries}, ensure_ascii=False, default=str
    )
    js = (PAGE_JS
          .replace("__ENTRIES__", entries_json)
          .replace("__MODE__", json.dumps(mode))
          .replace("__NEW_TAB__", json.dumps(new_tab))
          .replace("__HEADER__", header_json))
    return f"""<!doctype html>
<html lang="sv" data-theme="tailnet-dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>{html.escape(page_title)}</title>
<style>{PAGE_CSS}</style>
</head>
<body{body_style}>
<main>
<div class="top-row">
<div>
<h1>{html.escape(page_title)}{title_btn_html}</h1>
<p class="sub">Projekt som går att nå via Tailscale (tailnet only). Grön punkt = svarar, röd = nere. <code>=</code> öppnar start/stopp, <code>i</code> visar hur projektet serveras.</p>
</div>
{theme_meta_html}
</div>
<div class="top-right">
<span class="topbtns" id="view-btns">
{theme_btn}
{bookmark_btn}
<button class="btn top" id="copy-all" title="Kopiera listan som text">⧉ Kopiera lista</button>
{hist_btn}
{order_btn}
<button class="btn top" id="mode-btn" title="Välj visningsläge">{_MODE_EMOJI[mode]} Visning: {_MODE_LABELS[mode]}</button>
</span>
<span class="topbtns hidden" id="order-btns">
<button class="btn top" id="order-save">✓ Spara ordning</button>
<button class="btn top" id="order-cancel">✕ Avbryt</button>
</span>
</div>
{banner_html}
{bookmark_tabs}
<ul>
{''.join(rows)}
</ul>
<footer>{footer_html}</footer>
</main>
<div id="overlay" class="overlay hidden"><div class="panel" id="panel"></div></div>
<script>{js}</script>
</body>
</html>"""


# ------------------------------------------------- setup & diagnos

SETUP_JS = """
document.querySelectorAll('[data-fix]').forEach(b => b.addEventListener('click', async () => {
  b.disabled = true;
  const msg = b.closest('li').querySelector('.fixmsg');
  msg.textContent = 'Kör …';
  try {
    const r = await fetch('/api/setup/fix', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({check: b.dataset.fix,
                            port: b.dataset.port ? Number(b.dataset.port) : undefined})});
    const d = await r.json();
    msg.textContent = (d.ok ? '✓ ' : '✗ ') + d.detail;
    if (d.ok) setTimeout(() => location.reload(), 1500);
  } catch (e) { msg.textContent = 'Fel: ' + e; }
  b.disabled = false;
}));
document.getElementById('copy-ctx').addEventListener('click', async function () {
  const text = document.getElementById('agentctx').textContent;
  const old = this.textContent;
  const restore = m => { this.textContent = m;
                         setTimeout(() => { this.textContent = old; }, 1500); };
  try { await navigator.clipboard.writeText(text); restore('✓ Kopierat'); }
  catch (e) {
    try {
      const ta = document.createElement('textarea');
      ta.value = text; document.body.appendChild(ta); ta.select();
      document.execCommand('copy'); ta.remove(); restore('✓ Kopierat');
    } catch (e2) { restore('✗ Misslyckades'); }
  }
});
"""


def render_setup(checks, agent_ctx):
    """Setup-sida: diagnosrader (dot + label + betydelse) + fixknappar
    med exakt kommando synligt i titeln, plus agentkontextkortet
    (människan ser exakt vad som kan delas med en agent)."""
    dotmap = {"ok": "up", "warn": "unknown", "fail": "down"}
    rows = []
    for c in checks:
        fix = ""
        if c.get("fix"):
            port_attr = (f' data-port="{c["fix"]["port"]}"'
                         if c["fix"].get("port") else "")
            cmd_title = html.escape(c["fix"].get("cmd", ""))
            fix = (f'<span class="buttons">'
                   f'<button class="btn top" data-fix="{c["id"]}"{port_attr} '
                   f'title="Kör: {cmd_title}">'
                   f'{html.escape(c["fix"]["label"])}</button>'
                   f'<span class="fixmsg"></span></span>')
        rows.append(
            f'<li class="{"" if c["state"] == "ok" else "unknown"}">'
            f'<span class="dot {dotmap[c["state"]]}" title="{c["state"]}"></span>'
            f'<span class="body"><span class="name-row">'
            f'<span class="name">{html.escape(c["label"])}</span></span>'
            f"<p>{html.escape(c['detail'])}</p></span>"
            f"{fix}</li>"
        )
    stamp = strftime("%Y-%m-%d %H:%M")
    return f"""<!doctype html>
<html lang="sv" data-theme="tailnet-dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Setup &amp; diagnos — Tailnet</title>
<style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Setup &amp; diagnos</h1>
<p class="sub">Självdiagnos av det panelen behöver: CLI, serve-poster, unit, linger, loggkatalog. Fix-knapparna kör endast user-nivå-kommandon — kommandot syns när du håll musen över knappen.</p>
</div>
<span class="topbtns">
<button class="btn top" id="copy-ctx" title="Kopiera agentkontexten — klar att klistra in i en agent">⧉ Kopiera agentkontext</button>
</span>
</div>
<ul>
{''.join(rows)}
</ul>
<details>
<summary>Agentkontext — vad du kan ge en agent (i stället för hela filen eller saxade bitar)</summary>
<pre class="logpre" id="agentctx">{html.escape(agent_ctx)}</pre>
</details>
<p><a href="/">← Tillbaka till panelen</a></p>
<footer>tailnet-index · setup &amp; diagnos · {stamp}</footer>
</main>
<script>{SETUP_JS}</script>
</body>
</html>"""


def render_notice(text):
    return f"""<!doctype html>
<html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Tailnet</title><style>{PAGE_CSS}</style></head>
<body><main>
<div class="banner">{html.escape(text)}</div>
<p><a href="/mode/real">Växla till riktig visning</a> · <a href="/">← Tillbaka till panelen</a></p>
</main></body></html>"""


THEME_JS = """
const statusEl = document.getElementById('status');
function syncGroups() {
  document.querySelectorAll('[data-group-toggle]').forEach(gt => {
    const gid = gt.dataset.groupToggle;
    const boxes = [...document.querySelectorAll('[data-group="' + gid + '"] [data-theme-id]')];
    gt.checked = boxes.length > 0 && boxes.every(b => b.checked);
  });
}
document.querySelectorAll('[data-group-toggle]').forEach(gt => {
  gt.addEventListener('change', () => {
    const gid = gt.dataset.groupToggle;
    document.querySelectorAll('[data-group="' + gid + '"] [data-theme-id]').forEach(b => { b.checked = gt.checked; });
  });
});
document.querySelectorAll('[data-theme-id]').forEach(b => b.addEventListener('change', syncGroups));
document.getElementById('all-on').addEventListener('click', () => {
  document.querySelectorAll('[data-theme-id]').forEach(b => { b.checked = true; });
  syncGroups();
});
document.getElementById('all-off').addEventListener('click', () => {
  document.querySelectorAll('[data-theme-id]').forEach(b => { b.checked = false; });
  syncGroups();
});
document.getElementById('save').addEventListener('click', async () => {
  const disabled = [...document.querySelectorAll('[data-theme-id]')]
    .filter(b => !b.checked).map(b => b.dataset.themeId);
  statusEl.textContent = 'Sparar…';
  try {
    const r = await fetch('/api/theme', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ disabled }),
    });
    const d = await r.json();
    statusEl.textContent = d.detail || (d.ok ? 'Sparat.' : 'Misslyckades.');
    if (d.ok) setTimeout(() => { location.href = '/'; }, 700);
  } catch (e) {
    statusEl.textContent = 'Fel: ' + e.message;
  }
});
syncGroups();
"""


def render_theme(disabled):
    """Teman-sida: toggla teman per tema/grupp/alla. Sparas via /api/theme
    (skyddad som /api/order)."""
    disabled = set(disabled)
    today = date.today()
    season = next((t for t in THEMES if t["group"] == "season"
                   and theme_active(t, today)), None)
    body_style = (f' style="--theme-accent:{season["accent"]}"' if season else "")
    groups_html = []
    for gid, glabel in THEME_GROUPS:
        group_themes = [t for t in THEMES if t["group"] == gid]
        all_on = all(t["id"] not in disabled for t in group_themes)
        items = []
        for t in group_themes:
            checked = "" if t["id"] not in disabled else " checked"
            items.append(
                f'<label class="theme-item" data-group="{gid}">'
                f'<input type="checkbox" data-theme-id="{html.escape(t["id"])}"'
                f'{checked}><span class="glyph">{t["glyph"]}</span>'
                f'<span>{html.escape(t["name"])}</span></label>')
        groups_html.append(
            f'<div class="theme-group" data-group="{gid}">'
            f'<label><input type="checkbox" data-group-toggle="{gid}"'
            f'{" checked" if all_on else ""}> {html.escape(glabel)}'
            f' (toggle alla)</label></div>'
            f'<div class="theme-list">{"".join(items)}</div>')
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Teman — Tailnet</title><style>{PAGE_CSS}</style>
</head>
<body{body_style}>
<main>
<div class="top-row">
<div>
<h1>Teman</h1>
<p class="sub">Säsongvariation och särdagar — subtil stämning. Toggla per tema, per grupp eller alla. Sparas till config.json.</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings">⚙ Inställningar</a><a class="btn top" href="/">← Tillbaka till panelen</a></span>
</div>
{''.join(groups_html)}
<div class="theme-actions">
<button class="btn" id="all-on">Alla på</button>
<button class="btn" id="all-off">Alla av</button>
<button class="btn" id="save">Spara</button>
</div>
<div class="theme-status" id="status"></div>
</main>
<script>{THEME_JS}</script>
</body>
</html>"""


SETTINGS_JS = """
const statusEl = document.getElementById('status');
document.getElementById('save-settings').addEventListener('click', async () => {
  const showDate = document.getElementById('show-date').checked;
  const openNewTab = document.getElementById('open-new-tab').checked;
  statusEl.textContent = 'Sparar…';
  try {
    const r = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ show_date: showDate,
                             open_new_tab: openNewTab }),
    });
    const d = await r.json();
    statusEl.textContent = d.detail || (d.ok ? 'Sparat.' : 'Misslyckades.');
  } catch (e) {
    statusEl.textContent = 'Fel: ' + e.message;
  }
});
"""


SETTINGS_SERVER_JS = """
const statusEl = document.getElementById('status');
document.getElementById('save-settings').addEventListener('click', async () => {
  const exposure = document.getElementById('exposure').value;
  const hostname = document.getElementById('hostname').value.trim();
  const lanIp = document.getElementById('lan-ip').value.trim();
  const localPort = Number(document.getElementById('local-port').value);
  statusEl.textContent = 'Sparar…';
  try {
    const r = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ exposure, hostname, lan_ip: lanIp,
                             local_port: localPort }),
    });
    const d = await r.json();
    statusEl.textContent = d.detail || (d.ok ? 'Sparat.' : 'Misslyckades.');
  } catch (e) {
    statusEl.textContent = 'Fel: ' + e.message;
  }
});
"""
def render_settings():
    """Inställningar — hubb som samlar undersidorna (Teman, Visning &
    länkar, Server & exponering, Säkerhet, Filer & avancerat) + hjälp och
    övrig config att redigera i config.json. Inga formulärfält här."""
    known_keys = {
        "exposure", "hostname", "local_port", "state_dir", "opencode_state",
        "lan_ip", "token", "registry_file", "themes", "open_new_tab",
        "header_name", "header_mode", "header_keep_prefix", "bookmarks",
    }
    extra_keys = sorted(k for k in CFG if k not in known_keys)
    unknown_html = (
        " Övriga nycklar i filen (redigeras för hand): "
        f"<code>{html.escape(', '.join(extra_keys))}</code>."
        if extra_keys else " Inga okända nycklar i filen just nu.")
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Inställningar — Tailnet</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Inställningar</h1>
<p class="sub">Välj område — varje sida har sina egna inställningar.</p>
</div>
<span class="topbtns"><a class="btn top" href="/">← Tillbaka till panelen</a></span>
</div>
<div class="theme-group">Utseende</div>
<div class="settings-grid">
<a class="settings-card" href="/theme"><span><span class="settings-card-title">🎨 Teman</span><span class="settings-card-desc">Årstider, särdagar och grupp-toggles</span></span><span class="settings-card-arrow">→</span></a>
<a class="settings-card" href="/settings/header"><span><span class="settings-card-title">✎ Sidhuvud</span><span class="settings-card-desc">Eget namn och framtida visningslägen (ordspråk/hjälptext)</span></span><span class="settings-card-arrow">→</span></a>
</div>
<div class="theme-group">Innehåll</div>
<div class="settings-grid">
<a class="settings-card" href="/settings/bookmarks"><span><span class="settings-card-title">🔖 Bokmärken</span><span class="settings-card-desc">På/av, visning (knapp/flikar/dold) och bookmarks.json</span></span><span class="settings-card-arrow">→</span></a>
</div>
<div class="theme-group">Visning &amp; länkar</div>
<div class="settings-grid">
<a class="settings-card" href="/settings/display"><span><span class="settings-card-title">🖥 Visning &amp; länkar</span><span class="settings-card-desc">Visa datum uppe till höger · öppna tjänstelänkar i ny flik</span></span><span class="settings-card-arrow">→</span></a>
</div>
<div class="theme-group">Server &amp; exponering</div>
<div class="settings-grid">
<a class="settings-card" href="/settings/server"><span><span class="settings-card-title">🌐 Server &amp; exponering</span><span class="settings-card-desc">Exponering (tailscale/local/lan/manual) · hostname · LAN-IP · local_port</span></span><span class="settings-card-arrow">→</span></a>
</div>
<div class="theme-group">Säkerhet</div>
<div class="settings-grid">
<a class="settings-card" href="/settings/security"><span><span class="settings-card-title">🔒 Säkerhet</span><span class="settings-card-desc">Åtkomsttoken — sätt eller rensa lösenordsskydd</span></span><span class="settings-card-arrow">→</span></a>
</div>
<div class="theme-group">Filer &amp; avancerat</div>
<div class="settings-grid">
<a class="settings-card" href="/settings/advanced"><span><span class="settings-card-title">🗂 Filer &amp; avancerat</span><span class="settings-card-desc">registry_file · state_dir · opencode_state</span></span><span class="settings-card-arrow">→</span></a>
</div>
<div class="theme-group">System</div>
<div class="settings-grid">
<a class="settings-card" href="/settings/system"><span><span class="settings-card-title">🖥 Systeminfo</span><span class="settings-card-desc">OS, hårdvara, hostname &amp; Tailscale-URL — censureras i privacy</span></span><span class="settings-card-arrow">→</span></a>
</div>
<div class="theme-group">Hjälp</div>
<div class="settings-grid">
<a class="settings-card" href="/setup"><span><span class="settings-card-title">🔧 Setup &amp; diagnos</span><span class="settings-card-desc">Självdiagnos och fix-knappar för driften</span></span><span class="settings-card-arrow">→</span></a>
</div>
<div class="theme-group">Övrig config (redigeras i config.json)</div>
<div class="settings-info">
Alla kända inställningar redigeras via korten ovan och sparas i <code>config.json</code>.{unknown_html}
</div>
<p class="sub" style="margin-top:.6rem">Det som ännu inte kan ändras här redigeras i <code>config.json</code> — se README → Konfiguration.</p>
</main>
</body>
</html>"""
SETTINGS_SECURITY_JS = """
const statusEl = document.getElementById('status');
document.getElementById('save-settings').addEventListener('click', async () => {
  const tokenEl = document.getElementById('token');
  const clearEl = document.getElementById('clear-token');
  let token = tokenEl.value.trim();
  if (clearEl.checked) token = "";
  if (!token && !clearEl.checked) {
    statusEl.textContent = 'Ange nytt token eller markera "Rensa token".';
    return;
  }
  statusEl.textContent = 'Sparar…';
  try {
    const r = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token }),
    });
    const d = await r.json();
    statusEl.textContent = d.detail || (d.ok ? 'Sparat.' : 'Misslyckades.');
    if (d.ok) { tokenEl.value = ''; clearEl.checked = false; }
  } catch (e) { statusEl.textContent = 'Fel: ' + e.message; }
});
"""


SETTINGS_ADVANCED_JS = """
const statusEl = document.getElementById('status');
document.getElementById('save-settings').addEventListener('click', async () => {
  const registryFile = document.getElementById('registry-file').value.trim();
  const stateDir = document.getElementById('state-dir').value.trim();
  const opencodeState = document.getElementById('opencode-state').value.trim();
  statusEl.textContent = 'Sparar…';
  try {
    const r = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ registry_file: registryFile,
                             state_dir: stateDir,
                             opencode_state: opencodeState }),
    });
    const d = await r.json();
    statusEl.textContent = d.detail || (d.ok ? 'Sparat.' : 'Misslyckades.');
  } catch (e) { statusEl.textContent = 'Fel: ' + e.message; }
});
"""
def render_settings_display():
    """Inställningar → Visning & länkar: datumchip och ny-flik-läge."""
    _, show_date = theme_settings()
    show_checked = " checked" if show_date else ""
    new_tab_checked = " checked" if new_tab_setting() else ""
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Visning &amp; länkar — Inställningar</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Visning &amp; länkar</h1>
<p class="sub">Datumchip uppe till höger och hur tjänstelänkar öppnas — sparas i config.json via /api/settings.</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings">← Inställningar</a><a class="btn top" href="/">← Panelen</a></span>
</div>
<div class="theme-group">Visning</div>
<label class="theme-item"><input type="checkbox" id="show-date"{show_checked}><span>Visa datum (veckodag + datum + år, uppe till höger)</span></label>
<div class="theme-group">Tjänstelänkar</div>
<label class="theme-item"><input type="checkbox" id="open-new-tab"{new_tab_checked}><span>Öppna tjänstelänkar i ny flik (annars i samma flik)</span></label>
<div class="theme-actions">
<button class="btn" id="save-settings">Spara</button>
</div>
<div class="theme-status" id="status"></div>
</main>
<script>{SETTINGS_JS}</script>
</body>
</html>"""


def render_settings_server():
    """Inställningar → Server & exponering: exponering, hostname, LAN-IP."""
    exposure = CFG["exposure"]
    hostname = CFG.get("hostname", "")
    lan_ip = CFG.get("lan_ip", "")
    local_port = CFG.get("local_port", 4430)
    exp_options = "".join(
        f'<option value="{html.escape(o)}"'
        f'{" selected" if o == exposure else ""}>{html.escape(o)}</option>'
        for o in VALID_EXPOSURE)
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Server &amp; exponering — Inställningar</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Server &amp; exponering</h1>
<p class="sub">Hur externa URL:er beräknas och vilka adresser panelen annonserar — sparas i config.json via /api/settings.</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings">← Inställningar</a><a class="btn top" href="/">← Panelen</a></span>
</div>
<div class="settings-row">
<label for="exposure">Exponering</label>
<select id="exposure">{exp_options}</select>
<span class="hint">Hur externa URL:er beräknas: tailscale, local, lan eller manual.</span>
</div>
<div class="settings-row">
<label for="hostname">Hostname</label>
<input type="text" id="hostname" value="{html.escape(hostname)}" placeholder="automatiskt (serve-status)">
<span class="hint">Tomt = härleds ur tailscale serve-status i tailscale-läget, annars localhost.</span>
</div>
<div class="settings-row">
<label for="lan-ip">LAN-IP</label>
<input type="text" id="lan-ip" value="{html.escape(lan_ip)}" placeholder="auto-detekterad">
<span class="hint">Används av lan-backenden; tomt = auto-detekterad.</span>
</div>
<div class="settings-row">
<label for="local-port">Lokal port (local_port)</label>
<input type="number" id="local-port" min="1" max="65535" value="{html.escape(str(local_port))}">
<span class="hint">Panelen lyssnar på denna port efter omstart; ändringen sparas direkt i config.json.</span>
</div>
<div class="theme-actions">
<button class="btn" id="save-settings">Spara</button>
</div>
<div class="theme-status" id="status"></div>
</main>
<script>{SETTINGS_SERVER_JS}</script>
</body>
</html>"""
def render_settings_security():
    """Inställningar → Säkerhet: åtkomsttoken (sätt/rensa)."""
    token_state = "satt (dold)" if TOKEN else "ej satt"
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Säkerhet — Inställningar</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Säkerhet</h1>
<p class="sub">Panelens åtkomsttoken — när det är satt krävs token för allt utom /healthz. Lämna fältet tomt om du inte vill ändra.</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings">← Inställningar</a><a class="btn top" href="/">← Panelen</a></span>
</div>
<div class="theme-group">Token</div>
<div class="settings-info">Nuvarande token: <code>{token_state}</code></div>
<div class="settings-row">
<label for="token">Nytt token</label>
<input type="password" id="token" value="" autocomplete="new-password" placeholder="nytt token">
<span class="hint">Sparas i config.json; webbläsaren får token-cookie direkt så du blir inte utelåst.</span>
</div>
<label class="theme-item"><input type="checkbox" id="clear-token"><span>Rensa token (ta bort lösenordsskyddet)</span></label>
<div class="theme-actions">
<button class="btn" id="save-settings">Spara</button>
</div>
<div class="theme-status" id="status"></div>
</main>
<script>{SETTINGS_SECURITY_JS}</script>
</body>
</html>"""


def render_settings_advanced():
    """Inställningar → Filer & avancerat: registry_file, state_dir,
    opencode_state."""
    registry_file = CFG.get("registry_file", "registry.json")
    state_dir = CFG.get("state_dir", "")
    opencode_state = CFG.get("opencode_state", "")
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Filer &amp; avancerat — Inställningar</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Filer &amp; avancerat</h1>
<p class="sub">Filsökvägar och avancerad konfiguration — sparas i config.json via /api/settings.</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings">← Inställningar</a><a class="btn top" href="/">← Panelen</a></span>
</div>
<div class="settings-row">
<label for="registry-file">registry_file</label>
<input type="text" id="registry-file" value="{html.escape(str(registry_file))}">
<span class="hint">Tjänsteregistret (JSON). Relativ sökväg = bredvid panelen; måste finnas och vara giltig JSON. Läses om direkt.</span>
</div>
<div class="settings-row">
<label for="state-dir">state_dir</label>
<input type="text" id="state-dir" value="{html.escape(str(state_dir))}">
<span class="hint">Händelser, hjärtslag och loggar. ~ expanderas; gäller direkt.</span>
</div>
<div class="settings-row">
<label for="opencode-state">opencode_state</label>
<input type="text" id="opencode-state" value="{html.escape(str(opencode_state))}">
<span class="hint">OpenCode service.json (url + pid) för dynamiska URL:er; gäller direkt.</span>
</div>
<div class="theme-actions">
<button class="btn" id="save-settings">Spara</button>
</div>
<div class="theme-status" id="status"></div>
</main>
<script>{SETTINGS_ADVANCED_JS}</script>
</body>
</html>"""
SETTINGS_HEADER_JS = """
const statusEl = document.getElementById('status');
document.getElementById('save-settings').addEventListener('click', async () => {
  const headerName = document.getElementById('header-name').value.trim();
  const headerMode = document.getElementById('header-mode').value;
  const keepPrefix = document.getElementById('header-keep-prefix').checked;
  statusEl.textContent = 'Sparar…';
  try {
    const r = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ header_name: headerName,
                             header_mode: headerMode,
                             header_keep_prefix: keepPrefix }),
    });
    const d = await r.json();
    statusEl.textContent = d.detail || (d.ok ? 'Sparat.' : 'Misslyckades.');
  } catch (e) { statusEl.textContent = 'Fel: ' + e.message; }
});
"""


def render_settings_header():
    """Inställningar → Sidhuvud: eget namn + framtida visningslägen."""
    name = header_name_setting()
    mode = header_mode_setting()
    keep_checked = " checked" if header_keep_prefix_setting() else ""
    opts = "".join(
        f'<option value="{html.escape(k)}"'
        f'{" selected" if k == mode else ""}>{html.escape(v[0])}</option>'
        for k, v in HEADER_PROVIDERS.items())
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Sidhuvud — Inställningar</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Sidhuvud</h1>
<p class="sub">Rubriken och flikens titel — standard är Tailnet. Eget namn visas som "Tailnet - Namn" (eller bara Namn om kryssrutan stängs av). Maskinens hostname/Tailscale-URL visas aldrig här (se Systeminfo).</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings">← Inställningar</a><a class="btn top" href="/">← Panelen</a></span>
</div>
<div class="settings-row">
<label for="header-name">Eget namn</label>
<input type="text" id="header-name" maxlength="60" value="{html.escape(name)}" placeholder="Tailnet">
<span class="hint">Tomt = Tailnet. Visas i rubriken och webbläsarfliken (real + privacy).</span>
</div>
<div class="settings-row">
<label for="header-mode">Visningsläge</label>
<select id="header-mode">{opts}</select>
<span class="hint">Framtida lägen (t.ex. dagens ordspråk/hjälptext) kopplas in som providers; bara tillgängliga val listas.</span>
</div>
<label class="theme-item"><input type="checkbox" id="header-keep-prefix"{keep_checked}><span>Behåll "Tailnet -" före namnet (av = visa bara eget namn)</span></label>
<div class="theme-actions">
<button class="btn" id="save-settings">Spara</button>
</div>
<div class="theme-status" id="status"></div>
</main>
<script>{SETTINGS_HEADER_JS}</script>
</body>
</html>"""


def render_system_info(mode="real"):
    """Inställningar → Systeminfo: system- och hårdvaruinfo bakom en egen
    sida/knapp. I privacy-läge maskas känsliga värden (användare, hostname,
    Tailscale-URL/IP samt hårdvarufingeravtryck)."""
    privacy = (mode == "privacy")
    sections = []
    current = None
    for section, label, value, sensitive in collect_system_info():
        if section != current:
            sections.append((section, []))
            current = section
        masked = privacy and sensitive
        shown = "dold (privacy)" if masked else value
        sections[-1][1].append((label, shown, masked))
    tables_html = []
    for section, items in sections:
        rows = "".join(
            f'<tr><td class="k">{html.escape(label)}</td>'
            f'<td class="v{" masked" if masked else ""}">'
            f'{html.escape(shown)}</td></tr>'
            for label, shown, masked in items)
        tables_html.append(
            f'<div class="theme-group">{html.escape(section)}</div>'
            f'<table class="sysinfo">{rows}</table>')
    if privacy:
        toggle = ('<a class="btn top" href="/mode/real?next=/settings/system">'
                  '👁 Riktig visning</a>')
        banner = ('<div class="banner">Privacy-läge: identifierare och '
                  'hårdvarufingeravtryck är dolda.</div>')
    else:
        toggle = ('<a class="btn top" href="/mode/privacy?next=/settings/system">'
                  '🙈 Privacy</a>')
        banner = ""
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Systeminfo — Inställningar</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Systeminfo</h1>
<p class="sub">System- och hårdvaruinformation — läses bara när du öppnar denna sida. Känsliga värden döljs i privacy.</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings">← Inställningar</a><a class="btn top" href="/">← Panelen</a>{toggle}</span>
</div>
{banner}
{''.join(tables_html)}
<p class="sub" style="margin-top:.8rem">Använd anslutningsknappen ovan för att växla till/från privacy utan att lämna sidan. Maskerade rader visas som <em>dold (privacy)</em>.</p>
</main>
</body>
</html>"""
SETTINGS_BOOKMARKS_JS = """
const statusEl = document.getElementById('status');
document.getElementById('save-settings').addEventListener('click', async () => {
  const enabled = document.getElementById('bookmarks-enabled').checked;
  const nav = document.getElementById('bookmarks-nav').value;
  statusEl.textContent = 'Sparar…';
  try {
    const r = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ bookmarks_enabled: enabled,
                             bookmarks_nav: nav }),
    });
    const d = await r.json();
    statusEl.textContent = d.detail || (d.ok ? 'Sparat.' : 'Misslyckades.');
  } catch (e) { statusEl.textContent = 'Fel: ' + e.message; }
});
"""


def render_settings_bookmarks():
    """Inställningar → Bokmärken: på/av, navigering och filstatus."""
    enabled_checked = " checked" if bookmarks_enabled() else ""
    nav = bookmarks_nav()
    nav_opts = "".join(
        f'<option value="{html.escape(k)}"'
        f'{" selected" if k == nav else ""}>{html.escape(v)}</option>'
        for k, v in BOOKMARKS_NAV_MODES.items())
    sections, err = load_bookmarks()
    total = sum(len(s["bookmarks"]) for s in sections)
    if err:
        status_html = f'<div class="banner">⚠ {html.escape(err)}</div>'
    elif not os.path.exists(BOOKMARKS_FILE):
        status_html = ('<div class="settings-info">Ingen '
                       '<code>bookmarks.json</code> än — skapa den bredvid '
                       'panelen (se <code>bookmarks.example.json</code>).</div>')
    else:
        status_html = (
            f'<div class="settings-info">{len(sections)} sektion(er), '
            f'{total} bokmärke(n) i <code>{html.escape(BOOKMARKS_FILE)}</code>.'
            '</div>')
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Bokmärken — Inställningar</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Bokmärken</h1>
<p class="sub">Sajter utanför tjänstelistan — egen innehållsfil (bookmarks.json), på/av och visning på huvudsidan.</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings">← Inställningar</a><a class="btn top" href="/">← Panelen</a><a class="btn top" href="/bookmarks">🔖 Öppna bokmärken</a><a class="btn top" href="/settings/bookmarks/import">📥 Importera</a></span>
</div>
<label class="theme-item"><input type="checkbox" id="bookmarks-enabled"{enabled_checked}><span>Bokmärkesfunktionen på (av = inga bokmärkesytor på huvudsidan)</span></label>
<div class="settings-row">
<label for="bookmarks-nav">Visning på huvudsidan</label>
<select id="bookmarks-nav">{nav_opts}</select>
<span class="hint">Gäller bara när funktionen är på och det finns minst ett bokmärke (oavsett läge syns inget om listan är tom).</span>
</div>
<div class="theme-group">Fil &amp; status</div>
{status_html}
<p class="sub" style="margin-top:.6rem">Redigera <code>bookmarks.json</code> i valfri texteditor — sektionen har <code>title</code>, valfri <code>text</code> och <code>bookmarks</code> (name, url, valfri description/image). Exempel: <code>bookmarks.example.json</code>.</p>
<div class="theme-actions">
<button class="btn" id="save-settings">Spara</button>
</div>
<div class="theme-status" id="status"></div>
</main>
<script>{SETTINGS_BOOKMARKS_JS}</script>
</body>
</html>"""


def render_bookmarks(mode="real"):
    """Bokmärkessida: sektioner med text + kort; valfri bild (URL eller
    fil i bookmarks-assets/) med initial som fallback."""
    sections, err = load_bookmarks()
    enabled = bookmarks_enabled()
    page_title = header_label()
    attrs = (' target="_blank" rel="noopener noreferrer"'
             if new_tab_setting() else "")
    parts = []
    if not enabled:
        parts.append('<div class="banner">Bokmärken är avstängda — slå på dem '
                     'under <a href="/settings/bookmarks">Inställningar → '
                     'Bokmärken</a>.</div>')
    else:
        if err:
            parts.append(f'<div class="banner">⚠ {html.escape(err)}</div>')
        has_any = any(s["bookmarks"] for s in sections)
        if not has_any:
            parts.append('<p class="sub">Inga bokmärken än — lägg till dem i '
                         '<code>bookmarks.json</code> (se '
                         '<code>bookmarks.example.json</code>) och uppdatera '
                         'sidan.</p>')
        for sec in sections:
            cards = []
            for bm in sec["bookmarks"]:
                src = bookmark_image_src(bm["image"])
                initial = (bm["name"][:1] or "?").upper()
                if src:
                    icon = ('<span class="bookmark-icon">'
                            f'<img src="{html.escape(src)}" alt="" loading="lazy" '
                            'referrerpolicy="no-referrer" '
                            'onerror="this.style.display=\'none\';'
                            'this.nextElementSibling.style.display=\'flex\'">'
                            '<span class="bookmark-initial" style="display:none">'
                            f'{html.escape(initial)}</span></span>')
                else:
                    icon = ('<span class="bookmark-icon">'
                            f'<span class="bookmark-initial">'
                            f'{html.escape(initial)}</span></span>')
                desc = (f'<span class="bookmark-desc">'
                        f'{html.escape(bm["description"])}</span>'
                        if bm["description"] else "")
                cards.append(
                    f'<a class="bookmark-card" href="{html.escape(bm["url"])}"'
                    f'{attrs}>{icon}<span class="bookmark-body">'
                    f'<span class="bookmark-title">{html.escape(bm["name"])}</span>'
                    f'{desc}</span></a>')
            sec_text = (f'<p class="bookmark-section-text">'
                        f'{html.escape(sec["text"])}</p>'
                        if sec["text"] else "")
            cards_html = (f'<div class="bookmark-grid">{"".join(cards)}</div>'
                          if cards else "")
            if cards or sec["text"] or not has_any:
                parts.append(
                    f'<section class="bookmark-section">'
                    f'<div class="theme-group">{html.escape(sec["title"])}</div>'
                    f'{sec_text}{cards_html}</section>')
    toggle = bookmarks_toggle_btn(mode, "bookmarks")
    tabs = bookmarks_tabs_html(mode, "bookmarks")
    back = ('<a class="btn top" href="/">← Tjänster</a>' if not toggle else "")
    top = (toggle + '<a class="btn top" href="/settings">⚙ Inställningar</a>'
           + back)
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Bokmärken — {html.escape(page_title)}</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>{html.escape(page_title)}</h1>
<p class="sub">Bokmärken — sektioner och sajter utanför tjänstelistan. Redigeras i <code>bookmarks.json</code>.</p>
</div>
<span class="topbtns">{top}</span>
</div>
{tabs}
{''.join(parts)}
</main>
</body>
</html>"""
SETTINGS_BOOKMARKS_IMPORT_JS = """
const statusEl = document.getElementById('status');
const previewBox = document.getElementById('preview-box');
const mergeBtn = document.getElementById('bm-merge');
const replaceBtn = document.getElementById('bm-replace');
function esc(s) {
  const d = document.createElement('div');
  d.textContent = s == null ? '' : String(s);
  return d.innerHTML;
}
async function sendImport(action) {
  const input = document.getElementById('bm-file');
  const file = input.files && input.files[0];
  if (!file) { statusEl.textContent = 'Välj en bokmärkesfil först.'; return null; }
  statusEl.textContent = action === 'preview' ? 'Läser & förhandsgranskar…' : 'Importerar…';
  try {
    const content = await file.text();
    const r = await fetch('/api/bookmarks/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ filename: file.name, content, action }),
    });
    const d = await r.json();
    if (!d.ok) { statusEl.textContent = 'Fel: ' + (d.detail || 'misslyckades'); return null; }
    return d;
  } catch (e) { statusEl.textContent = 'Fel: ' + e.message; return null; }
}
document.getElementById('bm-preview').addEventListener('click', async () => {
  const d = await sendImport('preview');
  if (!d) return;
  previewBox.hidden = false;
  previewBox.innerHTML = '<b>' + esc(d.detail) + '</b> — hoppade över ' +
    esc(d.skipped) + ' ogiltiga poster.' +
    (d.sections || []).map(sec =>
      '<div class="theme-group">' + esc(sec.title) + '</div>' +
      '<div>' + (sec.bookmarks || []).slice(0, 12).map(b =>
        '<div>' + esc(b.name) + ' — <code>' + esc(b.url) + '</code></div>'
      ).join('') +
      ((sec.bookmarks || []).length > 12 ? '<div>… +' + (sec.bookmarks.length - 12) + ' till</div>' : '') +
      '</div>').join('');
  mergeBtn.disabled = false;
  replaceBtn.disabled = false;
});
document.getElementById('bm-merge').addEventListener('click', async () => {
  const d = await sendImport('merge');
  if (d) {
    statusEl.textContent = d.detail || 'Klart.';
    mergeBtn.disabled = true;
    replaceBtn.disabled = true;
    setTimeout(() => { location.href = '/bookmarks'; }, 900);
  }
});
document.getElementById('bm-replace').addEventListener('click', async () => {
  if (!confirm('Ersätta hela bookmarks.json med filens innehåll?')) return;
  const d = await sendImport('replace');
  if (d) {
    statusEl.textContent = d.detail || 'Klart.';
    mergeBtn.disabled = true;
    replaceBtn.disabled = true;
    setTimeout(() => { location.href = '/bookmarks'; }, 900);
  }
});
"""


def render_settings_bookmarks_import():
    """Inställningar → Bokmärken → Importera: fil → förhandsgranskning →
    lägg till eller ersätt bookmarks.json."""
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{FAVICON_LINK}
<title>Importera bokmärken — Inställningar</title><style>{PAGE_CSS}</style>
</head>
<body>
<main>
<div class="top-row">
<div>
<h1>Importera bokmärken</h1>
<p class="sub">Läs in Firefox-backup (JSON), Netscape-HTML-export (Firefox/Chrome/Edge/Safari) eller Chromium/Chrome Bookmarks-fil. Förhandsgranska först — välj sedan lägg till eller ersätt.</p>
</div>
<span class="topbtns"><a class="btn top" href="/settings/bookmarks">← Bokmärken</a><a class="btn top" href="/settings">← Inställningar</a><a class="btn top" href="/">← Panelen</a></span>
</div>
<div class="theme-group">Fil</div>
<div class="settings-row">
<label for="bm-file">Bokmärkesfil</label>
<input type="file" id="bm-file" accept=".json,.html,.htm">
<span class="hint">Mappar blir sektioner (djupa mappar som "Huvud / Undermapp"); endast http/https-länkar importeras. Bild/description tas med när formatet har dem.</span>
</div>
<div class="theme-actions">
<button class="btn" id="bm-preview">Läs in &amp; förhandsgranska</button>
<button class="btn" id="bm-merge" disabled>Lägg till i bookmarks.json</button>
<button class="btn" id="bm-replace" disabled>Ersätt bookmarks.json</button>
</div>
<div class="settings-info" id="preview-box" hidden></div>
<div class="theme-status" id="status"></div>
<p class="sub" style="margin-top:.8rem">Samma sak kan göras manuellt: skriv/redigera <code>bookmarks.json</code> direkt (se <code>bookmarks.example.json</code>).</p>
</main>
<script>{SETTINGS_BOOKMARKS_IMPORT_JS}</script>
</body>
</html>"""
# cache för prober (sidan + /api/status delar 5 s)
_probe_cache = {"ts": 0.0, "entries": None, "error": None}
# Insamlingsspärr — se cached_entries(): förhindrar att en prob som
# träffar en sida som själv samlar startar en ny insamling (loop).
_collecting = {"active": False}


def cached_entries(max_age=5.0):
    now = time.time()
    if _probe_cache["entries"] is None or now - _probe_cache["ts"] > max_age:
        if _collecting["active"]:
            # En insamling pågår redan — den som ringer (t.ex. en prob som
            # träffar en sida som själv samlar) får den gamla listan i
            # stället för att starta en ny; annars exponerar sig proben
            # själv och timed outar.
            return _probe_cache["entries"] or [], _probe_cache["error"]
        _collecting["active"] = True
        try:
            entries, err = collect_entries()
            _probe_cache["entries"], _probe_cache["error"] = entries, err
        except Exception as e:
            _probe_cache["entries"], _probe_cache["error"] = [], e
        finally:
            _collecting["active"] = False
        _probe_cache["ts"] = now
    return _probe_cache["entries"], _probe_cache["error"]


class Handler(BaseHTTPRequestHandler):
    def view_mode(self):
        """Aktivt visningsläge ur cookien (bakåtkompatibel med privacy=1)."""
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "mode" and v in VALID_MODES:
                return v
        if any(p.strip() == "privacy=1"
               for p in cookie.split(";") if p.strip()):
            return "privacy"
        return "real"

    def _set_mode(self, mode, next_path="/"):
        """Byt läge utan JS: cookie sätts av servern + redirect."""
        if not next_path or not next_path.startswith("/") or next_path.startswith("//"):
            next_path = "/"
        self.send_response(303)
        self.send_header("Set-Cookie",
                         f"mode={mode}; Max-Age=31536000; "
                         "SameSite=Strict; Path=/")
        self.send_header("Location", next_path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _token_supplied(self):
        """Token via header, query eller cookie (sätts av /login)."""
        if self.headers.get("X-Panel-Token") == TOKEN:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and auth[7:] == TOKEN:
            return True
        if parse_qs(urlparse(self.path).query).get("token", [""])[0] == TOKEN:
            return True
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "token" and v == TOKEN:
                return True
        return False

    def _authorized(self):
        """Utan konfigurerad token är panelen öppen (tailnet-perimetern
        är spärren); med token krävs den överallt utom /healthz."""
        return not TOKEN or self._token_supplied()

    def do_GET(self):
        if self.path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path in ("/favicon.ico", "/favicon.svg"):
            name = self.path.lstrip("/")
            try:
                with open(os.path.join(PANEL_DIR, name), "rb") as f:
                    body = f.read()
            except OSError:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            ctype = ("image/svg+xml" if name.endswith(".svg")
                     else "image/x-icon")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=604800")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # Token-lås: allt utom /healthz kräver token när en är konfigurerad
        if TOKEN and not self._authorized():
            if self.path == "/login":
                pass  # hanteras direkt nedan
            elif self.path.startswith("/api/"):
                self._json({"ok": False, "detail": "token krävs"}, code=401)
                return
            else:
                self.send_response(303)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if self.path == "/login":
            qs = parse_qs(urlparse(self.path).query)
            tok = (qs.get("token") or [""])[0]
            if TOKEN and tok == TOKEN:
                self.send_response(303)
                self.send_header("Set-Cookie",
                                 f"token={tok}; Max-Age=31536000; "
                                 "SameSite=Strict; Path=/")
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = render_notice(
                "Panelen är låst med en token — öppna "
                "/login?token=&lt; ditt token &gt; för att logga in."
            ).encode()
            self.send_response(TOKEN and tok and tok != TOKEN and 401 or 200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        parsed_path = urlparse(self.path).path
        m_priv = re.match(r"^/privacy/(on|off)$", parsed_path)
        if m_priv:  # bakåtkompatibla länkar mappas på mode-cookien
            self._set_mode("privacy" if m_priv.group(1) == "on" else "real")
            return
        m_mode = re.match(r"^/mode/([a-z0-9]+)$", parsed_path)
        if m_mode and m_mode.group(1) in VALID_MODES:
            nxt = parse_qs(urlparse(self.path).query).get("next", ["/"])[0]
            self._set_mode(m_mode.group(1), nxt)
            return
        if self.path == "/setup":
            # Setup-vyn innehåller maskinens insida — bara i riktig visning
            mode = self.view_mode()
            if mode != "real":
                body = render_notice(
                    "Setup & diagnos finns bara i riktig visning.").encode()
            else:
                entries, _ = cached_entries()
                checks = setup_checks()
                body = render_setup(
                    checks,
                    build_agent_context(entries, checks)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/status":
            entries, _ = cached_entries()
            mode = self.view_mode()
            view = apply_view(entries, mode)
            self._json({"status": {
                e["id"]: {"alive": e["alive"],
                          "state": state_line(e),
                          **({} if mode in ("privacy", "example1")
                             else {"detail": e.get("probe_detail")})}
                for e in view
            }})
            return
        if self.path.startswith("/api/log"):
            # Loggar kan innehålla känligt — bara i riktig visning
            if self.view_mode() != "real":
                self._json({"ok": False, "lines": "",
                            "detail": "loggar visas bara i riktig visning"},
                           code=403)
                return
            qs = parse_qs(urlparse(self.path).query)
            entry_id = (qs.get("id") or [""])[0]
            entries, _ = cached_entries()
            entry = next((e for e in entries
                          if e["id"] == entry_id and e.get("has_log")), None)
            if entry is None:
                self._json({"ok": False, "lines": "",
                            "detail": "okänd post eller ingen loggkälla"},
                           code=404)
                return
            self._json({"ok": True, "lines": read_log(entry)})
            return
        if self.path == "/api/context":
            # Agentkontext: endast riktig visning (innehåller hostname,
            # IP och portar — det är dess syfte)
            if self.view_mode() != "real":
                self._json({"ok": False,
                            "detail": "agentkontext finns bara i riktig "
                                      "visning"}, code=403)
                return
            entries, _ = cached_entries()
            ctx = build_agent_context(entries, setup_checks()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(ctx)))
            self.end_headers()
            self.wfile.write(ctx)
            return
        if self.path == "/api/history":
            # Händelsehistorik + tillgänglighet — endast riktig visning
            if self.view_mode() != "real":
                self._json({"ok": False,
                            "detail": "historik finns bara i riktig visning"},
                           code=403)
                return
            entries, _ = cached_entries()
            self._json(history_summary(entries))
            return
        if self.path == "/bookmarks":
            mode = self.view_mode()
            if mode != "real":
                body = render_notice(
                    "Bokmärken finns bara i riktig visning.").encode("utf-8")
            else:
                body = render_bookmarks(mode).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/bookmarks/asset/"):
            name = unquote(self.path[len("/bookmarks/asset/"):])
            if (not name or "/" in name or "\\" in name
                    or name in (".", "..") or name.startswith(".")):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            asset_path = os.path.join(BOOKMARKS_ASSETS_DIR, name)
            try:
                with open(asset_path, "rb") as f:
                    body = f.read()
            except OSError:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path in ("/theme", "/settings", "/settings/display",
                         "/settings/server", "/settings/security",
                         "/settings/advanced", "/settings/system",
                         "/settings/header", "/settings/bookmarks",
                         "/settings/bookmarks/import"):
            # Inställningar (hubb + undersidor) och Teman — riktig visning
            mode = self.view_mode()
            if self.path == "/settings/system":
                if mode not in ("real", "privacy"):
                    body = render_notice(
                        "Systeminfo finns bara i riktig visning eller "
                        "privacy.").encode("utf-8")
                else:
                    body = render_system_info(mode).encode("utf-8")
            elif mode != "real":
                what = ("Teman" if self.path == "/theme"
                        else "Inställningar")
                body = render_notice(
                    f"{what} finns bara i riktig visning.").encode("utf-8")
            elif self.path == "/theme":
                disabled, _show_date = theme_settings()
                body = render_theme(disabled).encode("utf-8")
            elif self.path == "/settings/display":
                body = render_settings_display().encode("utf-8")
            elif self.path == "/settings/server":
                body = render_settings_server().encode("utf-8")
            elif self.path == "/settings/security":
                body = render_settings_security().encode("utf-8")
            elif self.path == "/settings/advanced":
                body = render_settings_advanced().encode("utf-8")
            elif self.path == "/settings/header":
                body = render_settings_header().encode("utf-8")
            elif self.path == "/settings/bookmarks":
                body = render_settings_bookmarks().encode("utf-8")
            elif self.path == "/settings/bookmarks/import":
                body = render_settings_bookmarks_import().encode("utf-8")
            else:
                body = render_settings().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path not in ("/", "/index.html"):
            self.send_response(404)
            self.end_headers()
            return
        entries, err = cached_entries()
        mode = self.view_mode()
        body = render(apply_view(entries, mode),
                      serve_error=err, mode=mode).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_fix(self):
        """Fix-knappar på setup-sidan: endast user-nivå, endast riktig
        visning, kommandona hårdkodade per check-id (aldrig från anropet)."""
        origin = self.headers.get("Origin", "")
        if origin not in {f"https://{current_host()}",
                          f"http://127.0.0.1:{LOCAL_PORT}",
                          f"http://localhost:{LOCAL_PORT}"}:
            self._json({"ok": False, "detail": "origin ej tillåten"}, code=403)
            return
        if self.view_mode() != "real":
            self._json({"ok": False,
                        "detail": "fixar kräver riktig visning"}, code=403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length) or b"{}")
        except Exception as e:
            self._json({"ok": False, "detail": f"felaktig begäran: {e}"},
                       code=400)
            return
        check, port = req.get("check"), req.get("port")
        try:
            if check == "linger":
                ok, detail = run_checked(["loginctl", "enable-linger",
                                          getpass.getuser()])
                detail = detail or "linger aktiverad"
            elif check == "serve-root":
                ok, detail = run_checked([tailscale_bin(), "serve", "--bg",
                                          "--https=443",
                                          f"http://127.0.0.1:{LOCAL_PORT}"])
                detail = detail or "serve-post för roten skapad"
            elif check == "serve-add" and port:
                ok, detail = run_checked([tailscale_bin(), "serve", "--bg",
                                          f"--https={port}",
                                          f"http://127.0.0.1:{port}"])
                detail = detail or f"serve-post för :{port} skapad"
            elif check == "serve-off" and port:
                ok, detail = run_checked([tailscale_bin(), "serve",
                                          f"--https={port}", "off"])
                detail = detail or f"serve-post :{port} avstängd"
            elif check == "unit-enable":
                dest_dir = os.path.expanduser("~/.config/systemd/user")
                dest = os.path.join(dest_dir, "tailnet-index.service")
                src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "tailnet-index.service")
                note = ""
                if os.path.exists(src) and not os.path.exists(dest):
                    os.makedirs(dest_dir, exist_ok=True)
                    shutil.copy2(src, dest)
                    note = "unit kopierad + "
                run_checked([SYSTEMCTL, "--user", "daemon-reload"])
                ok, out = run_checked([SYSTEMCTL, "--user", "enable", "--now",
                                       "tailnet-index.service"])
                detail = note + ("unit aktiverad" if ok else out)
            else:
                ok, detail = False, "okänd fix"
        except Exception as e:
            ok, detail = False, str(e)[:300]
        if ok and check:
            record_event("setup", "Setup & diagnos", f"fix:{check}", "panel",
                         detail[:120])
        self._json({"ok": ok, "detail": detail[:400]})

    def do_POST(self):
        if TOKEN and not self._authorized():
            self._json({"ok": False, "detail": "token krävs"}, code=401)
            return
        if self.path == "/api/setup/fix":
            return self._handle_fix()
        if self.path == "/api/order":
            return self._handle_order()
        if self.path == "/api/theme":
            return self._handle_theme()
        if self.path == "/api/settings":
            return self._handle_settings()
        if self.path == "/api/bookmarks/import":
            return self._handle_bookmark_import()
        if self.path != "/api/action":
            self.send_response(404)
            self.end_headers()
            return
        # Same-origin: anropande sida måste vara den här (tailnet-domen
        # eller lokal testlyssning). Skyddar mot andra sajters fetch-CALLs.
        origin = self.headers.get("Origin", "")
        allowed = {
            f"https://{current_host()}",
            f"http://127.0.0.1:{LOCAL_PORT}",
            f"http://localhost:{LOCAL_PORT}",
        }
        if origin not in allowed:
            self._json({"ok": False, "detail": "origin ej tillåten"}, code=403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length) or b"{}")
            entry_id, action = str(req.get("id")), req.get("action")
            if action not in ("start", "stop"):
                raise ValueError("action måste vara start|stop")
        except Exception as e:
            self._json({"ok": False, "detail": f"felaktig begäran: {e}"}, code=400)
            return
        # Styrning kräver riktig visning — i privacy- och exempel-lägen
        # får inga riktiga tjänster påverkas (t.ex. "Starta" på en
        # påhittad post i exempel-läge).
        if self.view_mode() != "real":
            self._json({"ok": False,
                        "detail": "åtgärder är avstängda utanför riktig "
                                  "visning (byt läge via Visning-menyn)"},
                       code=403)
            return
        entries, _ = cached_entries()
        entry = next((e for e in entries if e["id"] == entry_id), None)
        if entry is None or not entry["known"]:
            self._json({"ok": False, "detail": "okänd post"}, code=404)
            return
        # Konfliktregel ur registret (t.ex. "bara prod eller test
        # samtidigt"): start vägras med namn + orsak medan systern lever.
        if action == "start":
            sib = next((s for s in entries
                        if s["id"] in entry.get("conflicts_with", []) and s["alive"]),
                       None)
            if sib is not None:
                self._json({"ok": False,
                            "detail": f"regel: bara en åt gången — "
                                      f"{sib['name']} är igång; stoppa den "
                                      "först"})
                return
        ok, detail = do_action(entry, action)
        if ok:
            record_event(entry["id"], entry["name"], action, "panel",
                         detail[:120])
            _recent_panel[entry["id"]] = time.time()
        if ok:  # ge tjänsten en chans att komma upp/ner innan vi probas
            time.sleep(2.0)
            alive, pdetail = probe(entry, timeout=2.0)
            entry["alive"], entry["probe_detail"] = alive, pdetail
        self._json({"ok": ok, "detail": detail,
                    "alive": entry["alive"] if ok else None})

    def _handle_order(self):
        """Spara användarens ordning (drag-ordning) i registry.json."""
        if TOKEN and not self._authorized():
            self._json({"ok": False, "detail": "token krävs"}, code=401)
            return
        origin = self.headers.get("Origin", "")
        allowed = {
            f"https://{current_host()}",
            f"http://127.0.0.1:{LOCAL_PORT}",
            f"http://localhost:{LOCAL_PORT}",
        }
        if origin not in allowed:
            self._json({"ok": False, "detail": "origin ej tillåten"}, code=403)
            return
        if self.view_mode() != "real":
            self._json({"ok": False,
                        "detail": "ordning kan bara ändras i riktig visning"},
                       code=403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length) or b"{}")
            order = req.get("order")
            if (not isinstance(order, list)
                    or not all(isinstance(i, str) for i in order)):
                raise ValueError("order måste vara en lista av id:n")
        except Exception as e:
            self._json({"ok": False, "detail": f"felaktig begäran: {e}"},
                       code=400)
            return
        entries, _ = cached_entries()
        known = {e["id"] for e in entries}
        seen, new_order = set(), []
        for eid in order:
            if eid in known and eid not in seen:
                seen.add(eid)
                new_order.append(eid)
        # Läs först; korrupt registry.json lämnas orört (skrivs aldrig
        # över med en stub — datan kan inte återställas).
        try:
            with open(REGISTRY_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("registry.json är inte ett objekt")
        except FileNotFoundError:
            data = {}
        except Exception as e:
            self._json({"ok": False,
                        "detail": f"registry.json är korrupt: {e}"},
                       code=500)
            return
        try:
            data["order"] = new_order
            tmp = REGISTRY_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, REGISTRY_FILE)
        except OSError as e:
            self._json({"ok": False, "detail": f"Kunde inte skriva: {e}"},
                       code=500)
            return
        reload_registry()
        _probe_cache["ts"] = 0.0  # ny ordning gäller direkt (ingen cache)
        record_event("order", "Ordning", "spara", "panel",
                     f"{len(new_order)} poster ordnade")
        self._json({"ok": True, "detail": "Ordning sparad."})

    def _handle_theme(self):
        """Spara teman (inaktiva tema-id:n) i config.json. Visa/datum och
        ny-flik hanteras av /api/settings; utelämnade fält behåller sitt
        värde (bakåtkompatibelt). Skyddad som /api/order: token +
        same-origin + riktig visning. Korrupt config.json lämnas orört."""
        if TOKEN and not self._authorized():
            self._json({"ok": False, "detail": "token krävs"}, code=401)
            return
        origin = self.headers.get("Origin", "")
        allowed = {
            f"https://{current_host()}",
            f"http://127.0.0.1:{LOCAL_PORT}",
            f"http://localhost:{LOCAL_PORT}",
        }
        if origin not in allowed:
            self._json({"ok": False, "detail": "origin ej tillåten"}, code=403)
            return
        if self.view_mode() != "real":
            self._json({"ok": False,
                        "detail": "inställningar kan bara ändras i riktig visning"},
                       code=403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length) or b"{}")
            disabled = req.get("disabled")
            if (not isinstance(disabled, list)
                    or not all(isinstance(i, str) for i in disabled)):
                raise ValueError("disabled måste vara en lista av id:n")
            if ("show_date" in req
                    and not isinstance(req["show_date"], bool)):
                raise ValueError("show_date måste vara bool")
            if ("open_new_tab" in req
                    and not isinstance(req["open_new_tab"], bool)):
                raise ValueError("open_new_tab måste vara bool")
        except Exception as e:
            self._json({"ok": False, "detail": f"felaktig begäran: {e}"},
                       code=400)
            return
        known = {t["id"] for t in THEMES}
        disabled = [i for i in disabled if i in known]  # filter okända id:n
        cur_themes = (CFG.get("themes")
                      if isinstance(CFG.get("themes"), dict) else {})
        show_date = bool(req.get("show_date",
                                 cur_themes.get("show_date", True)))
        open_new_tab = bool(req.get("open_new_tab",
                                    CFG.get("open_new_tab", True)))
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("config.json är inte ett objekt")
        except FileNotFoundError:
            data = {}
        except Exception as e:
            self._json({"ok": False,
                        "detail": f"config.json är korrupt: {e}"}, code=500)
            return
        try:
            themes = (data.get("themes")
                      if isinstance(data.get("themes"), dict) else {})
            themes["disabled"] = disabled
            themes["show_date"] = show_date
            data["themes"] = themes
            data["open_new_tab"] = open_new_tab
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, CONFIG_FILE)
        except OSError as e:
            self._json({"ok": False, "detail": f"Kunde inte skriva: {e}"},
                       code=500)
            return
        CFG["themes"] = {"disabled": disabled, "show_date": show_date}
        CFG["open_new_tab"] = open_new_tab
        self._json({"ok": True, "detail": "Teman sparade."})

    def _handle_settings(self):
        """Spara faktiska panelinställningar (exponering, hostname, LAN-IP,
        visning/länkar) i config.json. Samma skydd som /api/theme: token +
        same-origin + riktig visning. Korrupt config lämnas orört."""
        global REGISTRY_FILE, OPENCODE_STATE, STATE_DIR, LOG_DIR
        global EVENTS_FILE, SAMPLES_FILE, TOKEN
        if TOKEN and not self._authorized():
            self._json({"ok": False, "detail": "token krävs"}, code=401)
            return
        origin = self.headers.get("Origin", "")
        allowed = {
            f"https://{current_host()}",
            f"http://127.0.0.1:{LOCAL_PORT}",
            f"http://localhost:{LOCAL_PORT}",
        }
        if origin not in allowed:
            self._json({"ok": False, "detail": "origin ej tillåten"}, code=403)
            return
        if self.view_mode() != "real":
            self._json({"ok": False,
                        "detail": "inställningar kan bara ändras i riktig visning"},
                       code=403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("begäran måste vara ett objekt")
            allowed = {"exposure", "hostname", "lan_ip", "local_port",
                       "show_date", "open_new_tab", "registry_file",
                       "state_dir", "opencode_state", "token",
                       "header_name", "header_mode",
                       "header_keep_prefix", "bookmarks_enabled",
                       "bookmarks_nav"}
            if not req or not any(k in allowed for k in req):
                raise ValueError("inga inställningar att spara")
            updates = {}
            if "exposure" in req:
                exposure = req["exposure"]
                if exposure not in VALID_EXPOSURE:
                    raise ValueError("exposure måste vara en av: "
                                     + ", ".join(VALID_EXPOSURE))
                updates["exposure"] = exposure
            if "hostname" in req:
                hostname = req["hostname"]
                if not isinstance(hostname, str):
                    raise ValueError("hostname måste vara text")
                hostname = hostname.strip()
                if len(hostname) > 253 or any(c.isspace() for c in hostname):
                    raise ValueError("hostname är ogiltigt")
                updates["hostname"] = hostname
            if "lan_ip" in req:
                lan_ip = req["lan_ip"]
                if not isinstance(lan_ip, str):
                    raise ValueError("lan_ip måste vara text")
                lan_ip = lan_ip.strip()
                if lan_ip:
                    import ipaddress
                    try:
                        ipaddress.ip_address(lan_ip)
                    except ValueError:
                        raise ValueError("lan_ip måste vara en giltig IP-adress")
                updates["lan_ip"] = lan_ip
            if "show_date" in req:
                if not isinstance(req["show_date"], bool):
                    raise ValueError("show_date måste vara bool")
                updates["show_date"] = req["show_date"]
            if "open_new_tab" in req:
                if not isinstance(req["open_new_tab"], bool):
                    raise ValueError("open_new_tab måste vara bool")
                updates["open_new_tab"] = req["open_new_tab"]
            if "local_port" in req:
                lp = req["local_port"]
                if (not isinstance(lp, int) or isinstance(lp, bool)
                        or not 1 <= lp <= 65535):
                    raise ValueError("local_port måste vara 1–65535")
                updates["local_port"] = lp
            for key in ("registry_file", "state_dir", "opencode_state"):
                if key in req:
                    val = req[key]
                    if not isinstance(val, str):
                        raise ValueError(f"{key} måste vara text")
                    val = val.strip()
                    if (not val or len(val) > 4096
                            or any(c in val for c in ("\n", "\r", "\x00"))):
                        raise ValueError(f"{key} är ogiltig")
                    updates[key] = val
            if "registry_file" in updates:
                candidate = _abspath(
                    updates["registry_file"]
                    if os.path.isabs(updates["registry_file"])
                    else os.path.join(PANEL_DIR, updates["registry_file"]))
                reg = _load_json(candidate)
                if not isinstance(reg, dict) or (
                        "registry" not in reg and "direct" not in reg):
                    raise ValueError("registry_file måste finnas och vara "
                                     "giltig JSON med registry/direct")
            if "token" in req:
                tok = req["token"]
                if not isinstance(tok, str):
                    raise ValueError("token måste vara text")
                tok = tok.strip()
                if len(tok) > 200 or any(c.isspace() for c in tok):
                    raise ValueError("token får inte innehålla blanksteg "
                                     "(max 200 tecken)")
                updates["token"] = tok
            if "header_name" in req:
                hn = req["header_name"]
                if not isinstance(hn, str):
                    raise ValueError("header_name måste vara text")
                hn = hn.strip()
                if len(hn) > 60 or any(ord(c) < 32 for c in hn):
                    raise ValueError("header_name är ogiltigt (max 60 tecken)")
                updates["header_name"] = hn
            if "header_mode" in req:
                hm = req["header_mode"]
                if hm not in HEADER_PROVIDERS:
                    raise ValueError("header_mode måste vara en av: "
                                     + ", ".join(HEADER_PROVIDERS))
                updates["header_mode"] = hm
            if "header_keep_prefix" in req:
                hk = req["header_keep_prefix"]
                if not isinstance(hk, bool):
                    raise ValueError("header_keep_prefix måste vara bool")
                updates["header_keep_prefix"] = hk
            if "bookmarks_enabled" in req:
                be = req["bookmarks_enabled"]
                if not isinstance(be, bool):
                    raise ValueError("bookmarks_enabled måste vara bool")
                updates["bookmarks_enabled"] = be
            if "bookmarks_nav" in req:
                bn = req["bookmarks_nav"]
                if bn not in BOOKMARKS_NAV_MODES:
                    raise ValueError("bookmarks_nav måste vara en av: "
                                     + ", ".join(BOOKMARKS_NAV_MODES))
                updates["bookmarks_nav"] = bn
        except Exception as e:
            self._json({"ok": False, "detail": f"felaktig begäran: {e}"},
                       code=400)
            return
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("config.json är inte ett objekt")
        except FileNotFoundError:
            data = {}
        except Exception as e:
            self._json({"ok": False,
                        "detail": f"config.json är korrupt: {e}"}, code=500)
            return
        try:
            themes = (data.get("themes")
                      if isinstance(data.get("themes"), dict) else {})
            if not isinstance(themes.get("disabled", []), list):
                themes["disabled"] = []
            themes.setdefault("disabled", [])
            if "show_date" in updates:
                themes["show_date"] = updates["show_date"]
            data["themes"] = themes
            bcfg = (data.get("bookmarks")
                    if isinstance(data.get("bookmarks"), dict) else {})
            if "bookmarks_enabled" in updates:
                bcfg["enabled"] = updates["bookmarks_enabled"]
            if "bookmarks_nav" in updates:
                bcfg["nav"] = updates["bookmarks_nav"]
            if bcfg:
                data["bookmarks"] = bcfg
            for key in ("exposure", "hostname", "lan_ip", "open_new_tab",
                        "local_port", "registry_file", "state_dir",
                        "opencode_state", "token", "header_name",
                        "header_mode", "header_keep_prefix"):
                if key in updates:
                    data[key] = updates[key]
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, CONFIG_FILE)
        except OSError as e:
            self._json({"ok": False, "detail": f"Kunde inte skriva: {e}"},
                       code=500)
            return
        if "exposure" in updates:
            CFG["exposure"] = updates["exposure"]
        if "hostname" in updates:
            CFG["hostname"] = updates["hostname"]
        if "lan_ip" in updates:
            CFG["lan_ip"] = updates["lan_ip"]
        if "open_new_tab" in updates:
            CFG["open_new_tab"] = updates["open_new_tab"]
        if "show_date" in updates:
            themes["show_date"] = updates["show_date"]
            CFG["themes"] = themes
        if "local_port" in updates:
            CFG["local_port"] = updates["local_port"]
        if "registry_file" in updates:
            CFG["registry_file"] = updates["registry_file"]
            if not os.environ.get("TAILNET_INDEX_REGISTRY"):
                REGISTRY_FILE = _abspath(
                    updates["registry_file"]
                    if os.path.isabs(updates["registry_file"])
                    else os.path.join(PANEL_DIR,
                                      updates["registry_file"]))
            reload_registry()
        if "state_dir" in updates:
            CFG["state_dir"] = updates["state_dir"]
            STATE_DIR = _abspath(updates["state_dir"])
            LOG_DIR = os.path.join(STATE_DIR, "logs")
            EVENTS_FILE = os.path.join(STATE_DIR, "events.jsonl")
            SAMPLES_FILE = os.path.join(STATE_DIR, "samples.jsonl")
        if "opencode_state" in updates:
            CFG["opencode_state"] = updates["opencode_state"]
            OPENCODE_STATE = _abspath(updates["opencode_state"])
        if "token" in updates:
            CFG["token"] = updates["token"]
            TOKEN = str(updates["token"])
        if "header_name" in updates:
            CFG["header_name"] = updates["header_name"]
        if "header_mode" in updates:
            CFG["header_mode"] = updates["header_mode"]
        if "header_keep_prefix" in updates:
            CFG["header_keep_prefix"] = updates["header_keep_prefix"]
        bcfg = (CFG.get("bookmarks")
                if isinstance(CFG.get("bookmarks"), dict) else {})
        if "bookmarks_enabled" in updates:
            bcfg["enabled"] = updates["bookmarks_enabled"]
            CFG["bookmarks"] = bcfg
        if "bookmarks_nav" in updates:
            bcfg["nav"] = updates["bookmarks_nav"]
            CFG["bookmarks"] = bcfg
        _host_cache["ts"] = 0.0
        _host_cache["host"] = ""
        _tsip_cache["ip"] = None
        _tsip_cache["ts"] = 0.0
        _probe_cache["ts"] = 0.0
        detail = "Inställningar sparade."
        if ("local_port" in updates
                and updates["local_port"] != LOCAL_PORT):
            detail += " local_port gäller efter omstart av panelen."
        extra_headers = {}
        if "token" in updates:
            tok = updates["token"]
            if tok:
                extra_headers["Set-Cookie"] = (
                    f"token={tok}; Max-Age=31536000; SameSite=Strict; Path=/")
            else:
                extra_headers["Set-Cookie"] = (
                    "token=; Max-Age=0; SameSite=Strict; Path=/")
        self._json({"ok": True, "detail": detail}, headers=extra_headers)
    def _handle_bookmark_import(self):
        """Importera bokmärken (preview/merge/replace) från Firefox JSON,
        Chromium Bookmarks JSON eller Netscape HTML. Skyddad som
        /api/settings: token + same-origin + riktig visning."""
        if TOKEN and not self._authorized():
            self._json({"ok": False, "detail": "token krävs"}, code=401)
            return
        origin = self.headers.get("Origin", "")
        allowed = {
            f"https://{current_host()}",
            f"http://127.0.0.1:{LOCAL_PORT}",
            f"http://localhost:{LOCAL_PORT}",
        }
        if origin not in allowed:
            self._json({"ok": False, "detail": "origin ej tillåten"}, code=403)
            return
        if self.view_mode() != "real":
            self._json({"ok": False,
                        "detail": "bokmärkesimport kräver riktig visning"},
                       code=403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > IMPORT_MAX_BYTES:
                self._json({"ok": False,
                            "detail": "filen är för stor (max 2 MB)"}, code=413)
                return
            req = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("begäran måste vara ett objekt")
            content = req.get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("content måste vara icke-tom text")
            if len(content.encode("utf-8")) > IMPORT_MAX_BYTES:
                self._json({"ok": False,
                            "detail": "filen är för stor (max 2 MB)"}, code=413)
                return
            action = req.get("action", "preview")
            if action not in ("preview", "merge", "replace"):
                raise ValueError("action måste vara preview, merge eller replace")
            filename = str(req.get("filename") or "")
        except Exception as e:
            self._json({"ok": False, "detail": f"felaktig begäran: {e}"},
                       code=400)
            return
        try:
            fmt, sections, skipped = parse_bookmark_import(filename, content)
            total = sum(len(s["bookmarks"]) for s in sections)
            if action == "preview":
                self._json({
                    "ok": True, "format": fmt, "sections": sections,
                    "count": total, "skipped": skipped,
                    "detail": (f"{total} bokmärken i {len(sections)} "
                               f"sektioner (format {fmt})"),
                })
                return
            written = write_bookmarks_import(sections, action)
            self._json({
                "ok": True, "format": fmt,
                "detail": (f"Importerade {written} bokmärken ({action}) — "
                           f"{len(sections)} sektioner."),
            })
        except ValueError as e:
            self._json({"ok": False, "detail": str(e)}, code=400)
        except Exception as e:
            self._json({"ok": False,
                        "detail": f"kunde inte importera: {e}"}, code=500)
    def log_message(self, fmt, *args):
        sys.stderr.write("[tailnet-index] %s\n" % (fmt % args))


def run_self_test():
    """Inbyggd funktionskontroll i isolerad miljö: startar en kandidat av
    panelen på egen loopback-port med temp-config/state och övar hälsa,
    startsidan, /settings (+ /theme-alias), /api/theme-sparning samt
    favicon. Rör aldrig live-config eller live-state."""
    import tempfile
    import threading
    import urllib.request
    results = []

    def check(label, ok, detail=""):
        results.append((label, bool(ok), detail))
        print(("OK   " if ok else "FAIL ") + label +
              (" — " + detail if detail and not ok else ""), flush=True)

    def fetch(url, timeout=4, data=None, headers=None):
        req = urllib.request.Request(
            url, data=data, headers=headers or {},
            method="POST" if data is not None else "GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (resp.status, resp.headers.get("Content-Type", ""),
                    resp.read())

    class _ProbeOk(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    backend = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeOk)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    proc = None
    try:
        with tempfile.TemporaryDirectory(prefix="tailnet-index-selftest-") as tmp:
            backend_port = backend.server_address[1]
            cfg_path = os.path.join(tmp, "config.json")
            reg_path = os.path.join(tmp, "registry.json")
            state_dir = os.path.join(tmp, "state")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"exposure": "local", "hostname": "localhost",
                           "local_port": 0, "state_dir": state_dir,
                           "open_new_tab": True, "token": ""}, f)
            with open(reg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "registry": {str(backend_port): {
                        "name": "Self-test", "kind": "Webb-app",
                        "desc": "Isolerad självtestbackend"}},
                    "direct": {}, "self_ports": [443, 4430],
                }, f)
            bk_path = os.path.join(tmp, "bookmarks.json")
            with open(bk_path, "w", encoding="utf-8") as f:
                json.dump({"sections": [{
                    "title": "Self-test-sektion",
                    "text": "Självtesttext",
                    "bookmarks": [{
                        "name": "Exempel",
                        "url": "https://example.com/",
                        "description": "Exempelbokmärke"}]}]}, f)
            env = dict(os.environ,
                       TAILNET_INDEX_CONFIG=cfg_path,
                       TAILNET_INDEX_REGISTRY=reg_path,
                       TAILNET_INDEX_BOOKMARKS=bk_path)
            proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "0"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, env=env)
            lines = []
            ready = threading.Event()

            def _reader():
                for line in proc.stdout:
                    lines.append(line.rstrip())
                    if "lyssnar på 127.0.0.1:" in line:
                        ready.set()

            threading.Thread(target=_reader, daemon=True).start()
            if not ready.wait(12):
                check("kandidat startar", False,
                      "; ".join(lines[-5:]) or "ingen lyssnar-rad")
                return 1
            port = None
            for ln in lines:
                mm = re.search(r"lyssnar på 127\.0\.0\.1:(\d+)", ln)
                if mm:
                    port = int(mm.group(1))
            if not port:
                check("kandidat startar", False, "port kunde inte tolkas")
                return 1
            base = f"http://127.0.0.1:{port}"
            check("kandidat startar", True, f"port {port}")
            try:
                status, _ct, body = fetch(base + "/healthz")
                check("GET /healthz",
                      status == 200 and body.strip() == b"ok",
                      f"status {status}")
            except Exception as e:
                check("GET /healthz", False, str(e))
            try:
                status, _ct, body = fetch(base + "/")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "⚙ Inställningar" in text
                      and 'href="/settings"' in text
                      and "Self-test" in text
                      and "@media (max-width: 40rem)" in text
                      and "Visa bokmärken" in text
                      and 'href="/favicon.svg"' in text
                      and 'href="/favicon.ico"' in text)
                check("GET / (panel + mobil-CSS + favicon)", ok,
                      f"status {status}")
            except Exception as e:
                check("GET / (panel + mobil-CSS + favicon)", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "<h1>Inställningar</h1>" in text
                      and 'href="/theme"' in text
                      and 'href="/settings/display"' in text
                      and 'href="/settings/server"' in text
                      and 'href="/settings/security"' in text
                      and 'href="/settings/advanced"' in text
                      and 'href="/settings/header"' in text
                      and 'href="/settings/system"' in text
                      and 'href="/settings/bookmarks"' in text
                      and "config.json" in text
                      and 'id="exposure"' not in text)
                check("GET /settings (hubb)", ok, f"status {status}")
            except Exception as e:
                check("GET /settings (hubb)", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings/display")
                text = body.decode("utf-8", "replace")
                ok = (status == 200
                      and "<h1>Visning &amp; länkar</h1>" in text
                      and 'id="show-date"' in text
                      and 'id="open-new-tab"' in text
                      and 'id="save-settings"' in text)
                check("GET /settings/display", ok, f"status {status}")
            except Exception as e:
                check("GET /settings/display", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings/server")
                text = body.decode("utf-8", "replace")
                ok = (status == 200
                      and "<h1>Server &amp; exponering</h1>" in text
                      and 'id="exposure"' in text
                      and 'id="hostname"' in text
                      and 'id="lan-ip"' in text
                      and 'id="local-port"' in text
                      and 'id="save-settings"' in text)
                check("GET /settings/server", ok, f"status {status}")
            except Exception as e:
                check("GET /settings/server", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings/security")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "<h1>Säkerhet</h1>" in text
                      and 'id="token"' in text
                      and 'id="clear-token"' in text
                      and 'id="save-settings"' in text)
                check("GET /settings/security", ok, f"status {status}")
            except Exception as e:
                check("GET /settings/security", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings/advanced")
                text = body.decode("utf-8", "replace")
                ok = (status == 200
                      and "<h1>Filer &amp; avancerat</h1>" in text
                      and 'id="registry-file"' in text
                      and 'id="state-dir"' in text
                      and 'id="opencode-state"' in text
                      and 'id="save-settings"' in text)
                check("GET /settings/advanced", ok, f"status {status}")
            except Exception as e:
                check("GET /settings/advanced", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings/header")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "<h1>Sidhuvud</h1>" in text
                      and 'id="header-name"' in text
                      and 'id="header-mode"' in text
                      and 'id="save-settings"' in text)
                check("GET /settings/header (sidhuvud)", ok,
                      f"status {status}")
            except Exception as e:
                check("GET /settings/header (sidhuvud)", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings/system")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "<h1>Systeminfo</h1>" in text
                      and "Identitet" in text and "Hårdvara" in text
                      and "/mode/privacy?next=/settings/system" in text)
                check("GET /settings/system (systeminfo)", ok,
                      f"status {status}")
            except Exception as e:
                check("GET /settings/system (systeminfo)", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings/bookmarks")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "<h1>Bokmärken</h1>" in text
                      and 'id="bookmarks-enabled"' in text
                      and 'id="bookmarks-nav"' in text
                      and 'href="/bookmarks"' in text
                      and 'id="save-settings"' in text)
                check("GET /settings/bookmarks (bokmärken)", ok,
                      f"status {status}")
            except Exception as e:
                check("GET /settings/bookmarks (bokmärken)", False, str(e))
            try:
                status, _ct, body = fetch(base + "/settings/bookmarks/import")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "<h1>Importera bokmärken</h1>" in text
                      and 'id="bm-file"' in text and 'id="bm-preview"' in text
                      and 'id="bm-merge"' in text and 'id="bm-replace"' in text)
                check("GET /settings/bookmarks/import", ok,
                      f"status {status}")
            except Exception as e:
                check("GET /settings/bookmarks/import", False, str(e))
            try:
                html_import = ('<DL><p><DT><H3>Importmapp</H3><DL><p>'
                               '<DT><A HREF="https://import.example/">Importlänk</A>'
                               '</DL><p></DL><p>')
                payload = json.dumps({"filename": "bookmarks.html",
                                      "content": html_import,
                                      "action": "preview"}).encode()
                status, _ct, body = fetch(
                    base + "/api/bookmarks/import", data=payload,
                    headers={"Content-Type": "application/json",
                             "Origin": base})
                data = json.loads(body.decode("utf-8", "replace"))
                ok = (status == 200 and data.get("ok") is True
                      and data.get("format") == "netscape-html"
                      and data.get("count") == 1
                      and data.get("sections", [{}])[0].get("title")
                      == "Importmapp")
                check("POST /api/bookmarks/import (förhandsgranskning)", ok,
                      f"status {status}")
            except Exception as e:
                check("POST /api/bookmarks/import (förhandsgranskning)",
                      False, str(e))
            try:
                status, _ct, body = fetch(base + "/bookmarks")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "Self-test-sektion" in text
                      and "Självtesttext" in text
                      and "Exempel" in text
                      and 'href="https://example.com/"' in text
                      and "Visa tjänster" in text)
                check("GET /bookmarks (sektioner + kort)", ok,
                      f"status {status}")
            except Exception as e:
                check("GET /bookmarks (sektioner + kort)", False, str(e))
            try:
                status, _ct, body = fetch(base + "/theme")
                text = body.decode("utf-8", "replace")
                ok = (status == 200 and "<h1>Teman</h1>" in text
                      and 'data-theme-id="lucia"' in text
                      and 'id="save"' in text
                      and 'id="open-new-tab"' not in text)
                check("GET /theme (teman)", ok, f"status {status}")
            except Exception as e:
                check("GET /theme (teman)", False, str(e))
            try:
                status, ct, body = fetch(base + "/favicon.svg")
                check("GET /favicon.svg",
                      status == 200 and ct.startswith("image/svg+xml")
                      and body.lstrip().startswith(b"<svg"),
                      f"status {status} ct {ct}")
            except Exception as e:
                check("GET /favicon.svg", False, str(e))
            try:
                status, ct, body = fetch(base + "/favicon.ico")
                check("GET /favicon.ico",
                      status == 200 and ct.startswith("image/x-icon")
                      and body[:4] == b"\x00\x00\x01\x00",
                      f"status {status} ct {ct}")
            except Exception as e:
                check("GET /favicon.ico", False, str(e))
            try:
                payload = json.dumps({"disabled": ["lucia"],
                                      "show_date": False,
                                      "open_new_tab": False}).encode()
                status, _ct, body = fetch(
                    base + "/api/theme", data=payload,
                    headers={"Content-Type": "application/json",
                             "Origin": base})
                data = json.loads(body.decode("utf-8", "replace"))
                with open(cfg_path, encoding="utf-8") as f:
                    saved = json.load(f)
                ok = (status == 200 and data.get("ok") is True
                      and saved.get("open_new_tab") is False
                      and saved.get("exposure") == "local"
                      and saved.get("themes", {}).get("show_date") is False)
                check("POST /api/theme (sparar config)", ok,
                      f"status {status}")
                status, _ct, body = fetch(base + "/")
                check("ny flik-inställning slår igenom",
                      b"const OPEN_NEW_TAB = false;" in body,
                      f"status {status}")
            except Exception as e:
                check("POST /api/theme (sparar config)", False, str(e))
            try:
                payload = json.dumps({"exposure": "local",
                                      "hostname": "selftest.example",
                                      "lan_ip": "",
                                      "show_date": True,
                                      "open_new_tab": True}).encode()
                status, _ct, body = fetch(
                    base + "/api/settings", data=payload,
                    headers={"Content-Type": "application/json",
                             "Origin": base})
                data = json.loads(body.decode("utf-8", "replace"))
                with open(cfg_path, encoding="utf-8") as f:
                    saved = json.load(f)
                _, _ct, page = fetch(base + "/settings/server")
                page_text = page.decode("utf-8", "replace")
                ok = (status == 200 and data.get("ok") is True
                      and saved.get("hostname") == "selftest.example"
                      and saved.get("exposure") == "local"
                      and saved.get("open_new_tab") is True
                      and saved.get("themes", {}).get("show_date") is True
                      and 'value="selftest.example"' in page_text)
                check("POST /api/settings (sparar config + syns i vyn)",
                      ok, f"status {status}")
            except Exception as e:
                check("POST /api/settings (sparar config + syns i vyn)",
                      False, str(e))
            try:
                payload = json.dumps({"header_name": "Selftest-rubrik",
                                      "header_mode": "name"}).encode()
                status, _ct, body = fetch(
                    base + "/api/settings", data=payload,
                    headers={"Content-Type": "application/json",
                             "Origin": base})
                data = json.loads(body.decode("utf-8", "replace"))
                _, _ct, home = fetch(base + "/")
                ok = (status == 200 and data.get("ok") is True
                      and b"<title>Tailnet - Selftest-rubrik</title>" in home
                      and b"id=\"title-edit\"" in home)
                check("POST /api/settings (sidhuvud + titelknapp)", ok,
                      f"status {status}")
                payload = json.dumps({"header_keep_prefix": False}).encode()
                status, _ct, body = fetch(
                    base + "/api/settings", data=payload,
                    headers={"Content-Type": "application/json",
                             "Origin": base})
                _, _ct, home = fetch(base + "/")
                ok = (status == 200
                      and b"<title>Selftest-rubrik</title>" in home)
                check("header_keep_prefix=false visar bara eget namn", ok,
                      f"status {status}")
            except Exception as e:
                check("POST /api/settings (sidhuvud + titelknapp)",
                      False, str(e))
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        backend.shutdown()
        backend.server_close()
    failed = [r for r in results if not r[1]]
    if failed:
        print(f"SELF-TEST MISSLYCKADES: {len(failed)} av {len(results)} "
              "kontroller föll", flush=True)
        return 1
    print(f"SELF-TEST OK: {len(results)} kontroller gröna", flush=True)
    return 0
def main():
    global LOCAL_PORT
    port = LOCAL_PORT
    if len(sys.argv) > 1:
        port = int(sys.argv[1])
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    LOCAL_PORT = server.server_address[1]
    print(f"[tailnet-index] lyssnar på 127.0.0.1:{LOCAL_PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--self-test", "--selftest"):
        sys.exit(run_self_test())
    main()
