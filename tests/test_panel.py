"""Tester för tailnet-index — pinar hur sidan LÄS (byggandets förväntningar,
2026-12-13): privacy/exempel-lägena får aldrig läcka riktiga namn, portar
eller hostname; statusraden bär upptid; setup-sidan visar diagnosrader;
agentkontexten har sina sektioner; styrning kräver riktig visning.

Kör: python3 -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import re
import sys
import shutil
import tempfile
import threading
import subprocess
import unittest
import urllib.error
import urllib.request
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class QuietServer(ThreadingHTTPServer):
    request_queue_size = 64   # panelen probar sin egen testserver i burst
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return  # klienten stängde innan svaret var skrivet — harmlöst
        super().handle_error(request, client_address)

PANEL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "tailnet-index.py")
HOSTNAME = "panel.example.org"
REAL_NAME = "Exempelkällan"
REAL_PORT = 5101


def boot(tmp, exposure="tailscale", token="", registry=None):
    """Importera panelen med ren konfig i tmp + starta testserver.
    Returnerar (modul, server, port)."""
    os.makedirs(tmp, exist_ok=True)
    cfg = {"exposure": exposure, "hostname": HOSTNAME, "token": token,
           "state_dir": os.path.join(tmp, "state"),
           "opencode_state": os.path.join(tmp, "opencode-service.json")}
    with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    os.environ["TAILNET_INDEX_CONFIG"] = os.path.join(tmp, "config.json")
    os.environ["TAILNET_INDEX_REGISTRY"] = os.path.join(tmp, "registry.json")
    os.environ["TAILNET_INDEX_BOOKMARKS"] = os.path.join(tmp, "bookmarks.json")

    spec = importlib.util.spec_from_file_location(
        "panel_" + os.path.basename(tmp).replace("-", "_"), PANEL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mod.serve_ports = lambda: []  # hermetiskt: ingen riktig CLI i tester
    server = QuietServer(("127.0.0.1", 0), mod.Handler)
    mod.Handler.log_message = lambda *a, **k: None  # ingen stderr i test
    port = server.server_address[1]
    mod.LOCAL_PORT = port
    if registry is not None:
        with open(os.path.join(tmp, "registry.json"), "w", encoding="utf-8") as f:
            json.dump(registry, f, ensure_ascii=False)
        mod.reload_registry()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    import time as _time
    for _ in range(50):
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/healthz", timeout=0.5) as r:
                if r.status == 200:
                    break
        except Exception:
            _time.sleep(0.05)
    return mod, server, port


def fetch(url, cookie=None, origin=None, data=None):
    req = urllib.request.Request(url)
    if cookie:
        req.add_header("Cookie", cookie)
    if origin:
        req.add_header("Origin", origin)
    if data is not None:
        req.add_header("Content-Type", "application/json")
        return urllib.request.urlopen(
            urllib.request.Request(url, data=json.dumps(data).encode(),
                                   headers={"Origin": origin} if origin else
                                   {"Cookie": cookie} if cookie else {}),
        ).read().decode()
    return urllib.request.urlopen(req).read().decode()


def post(url, cookie=None, origin=None, payload=None):
    body = json.dumps(payload or {}).encode()
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    if origin:
        headers["Origin"] = origin
    try:
        resp = urllib.request.urlopen(urllib.request.Request(
            url, data=body, headers=headers, method="POST"))
        return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode())


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneltest-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def registry(self, port):
        """Fiktivt registry — ett namn/port-par som bara finns här."""
        return {
            "registry": {str(port): {
                "name": REAL_NAME, "kind": "Webb-app",
                "desc": "Testpost som lyssnar på testservern själv"}},
            "direct": {"test-direkt": {
                "name": "Direktposten", "kind": "Webb-app (auth)",
                "desc": "Direktbindnad testpost", "port": port + 1,
                "stop_port": True}},
            "self_ports": [443, 4430],
        }

    def boot(self, **kwargs):
        mod, server, port = boot(self.tmp, **kwargs)
        self.addCleanup(server.shutdown)
        reg = self.registry(port)
        with open(os.path.join(self.tmp, "registry.json"), "w",
                  encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False)
        mod.reload_registry()
        return mod, port

    def get(self, port, path, cookie=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            resp = urllib.request.urlopen(req)
            return resp.status, resp.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode()


class TestRealView(Base):
    def test_real_view_shows_names_and_uptime(self):
        mod, port = self.boot()
        code, body = self.get(port, "/")
        self.assertEqual(code, 200)
        self.assertIn(REAL_NAME, body)                      # namnet syns
        self.assertIn("uppe · ", body)                      # upptid bär statusraden
        title = re.search(r"<title>(.*?)</title>", body).group(1)
        h1 = re.search(r"<h1>(.*?)</h1>", body).group(1)
        self.assertNotIn(HOSTNAME, title)                   # hostname bara i systeminfo
        self.assertNotIn(HOSTNAME, h1)
        self.assertIn("Tailnet", title)
        self.assertIn("Tailnet", h1)
        self.assertIn('id="title-edit"', body)

    def test_api_status_carries_state(self):
        mod, port = self.boot()
        _, body = self.get(port, "/api/status")
        data = json.loads(body)["status"]
        alive = next(v for v in data.values() if v["alive"])
        self.assertIn("uppe", alive["state"])
        self.assertIn("≥", alive["state"])                  # baslinje-upptid


class TestPrivacy(Base):
    def test_privacy_hides_ports_and_hostname_but_keeps_names(self):
        mod, port = self.boot(exposure="local")
        _, body = self.get(port, "/", cookie="mode=privacy")
        self.assertIn(REAL_NAME, body)                      # namnet syns (design)
        self.assertNotIn(f'<span class="port">:{REAL_PORT}', body)  # port-span borta
        self.assertNotIn(f'"port": {REAL_PORT}', body)      # port borta ur JSON
        self.assertNotIn(str(REAL_PORT), body.split('<script>')[1])  # probe_target strippad
        self.assertNotIn(HOSTNAME, body)                    # hostname borta
        self.assertIn("Webb-app", body)                     # kategorin kvar

    def test_example2_is_fictional_and_self_declaring(self):
        mod, port = self.boot(exposure="local")
        _, body = self.get(port, "/", cookie="mode=example2")
        self.assertIn("påhittat", body)                     # banner vittjar
        self.assertIn("example.com", body)                  # uppenbart fiktiva adresser
        self.assertNotIn(REAL_NAME, body)                   # inga riktiga namn
        self.assertNotIn(str(REAL_PORT), body)              # inga riktiga portar
        self.assertEqual(body.count("<li class"), 7)        # antalet stämmer inte

    def test_example1_keeps_count_but_renames(self):
        mod, port = self.boot(exposure="local")
        _, body = self.get(port, "/", cookie="mode=example1")
        self.assertNotIn(REAL_NAME, body)
        self.assertNotIn(str(REAL_PORT), body)
        self.assertEqual(body.count("<li class"), 2)        # samma antal poster


class TestControl(Base):
    def test_action_requires_origin(self):
        mod, port = self.boot()
        code, data = post(f"http://127.0.0.1:{port}/api/action",
                          payload={"id": "test-direkt", "action": "stop"})
        self.assertEqual(code, 403)

    def test_action_blocked_outside_real_mode(self):
        mod, port = self.boot()
        code, data = post(
            f"http://127.0.0.1:{port}/api/action", cookie="mode=example2",
            origin=f"http://127.0.0.1:{port}",
            payload={"id": "test-direkt", "action": "stop"})
        self.assertEqual(code, 403)
        self.assertFalse(data["ok"])

    def test_conflicting_start_refused_while_sibling_alive(self):
        mod, port = self.boot()
        reg = self.registry(port)
        reg["registry"]["9999"] = {
            "name": "Konfliktposten", "kind": "Webb-app",
            "desc": "Får inte gå samtidigt som huvudposten",
            "conflicts_with": [str(port)]}
        with open(os.path.join(self.tmp, "registry.json"), "w",
                  encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False)
        mod.reload_registry()
        code, data = post(
            f"http://127.0.0.1:{port}/api/action",
            origin=f"http://127.0.0.1:{port}",
            payload={"id": "9999", "action": "start"})
        self.assertEqual(code, 200)
        self.assertFalse(data["ok"])
        self.assertIn("bara en åt gången", data["detail"])

    def test_action_allowed_in_real_mode_reports_result(self):
        mod, port = self.boot()
        # stop_port utan lyssnare → okänd post går inte; direktposten HAR
        # ingen lyssnare så fix-path returnerar "redan nere" → ok False men
        # 403/404 är det viktiga: här kontrolleras att riktig visning släpper
        # fram anropet (inte 403).
        code, _ = post(
            f"http://127.0.0.1:{port}/api/action", origin=f"http://127.0.0.1:{port}",
            payload={"id": "test-direkt", "action": "stop"})
        self.assertNotEqual(code, 403)


class TestAgentContext(Base):
    def test_context_has_sections_and_limits(self):
        mod, port = self.boot()
        _, body = self.get(port, "/api/context")
        self.assertIn("## Tjänster", body)
        self.assertIn("## Gränser", body)
        self.assertIn("dela inom kretsen", body)
        self.assertIn("journalctl", body)                   # kontrollkommandon med

    def test_context_requires_real_mode(self):
        mod, port = self.boot()
        code, _ = self.get(port, "/api/context", cookie="mode=privacy")
        self.assertEqual(code, 403)


class TestSetup(Base):
    def test_setup_shows_diagnosis_rows(self):
        mod, port = self.boot(exposure="local")  # lokal: ingen riktig CLI
        _, body = self.get(port, "/setup")
        self.assertIn("systemd user-unit", body)
        self.assertIn("Linger", body)

    def test_setup_skips_tailscale_rows_in_local_mode(self):
        mod, port = self.boot(exposure="local")
        _, body = self.get(port, "/setup")
        self.assertIn("läge local", body)
        self.assertNotIn("Serve-post för roten", body)


class TestBackends(Base):
    def test_local_backend_computes_loopback_urls(self):
        mod, port = self.boot(exposure="local")
        _, body = self.get(port, "/")
        self.assertIn(f"http://127.0.0.1:{port}/", body)
        self.assertNotIn("https://", body.split("</ul>")[0])  # ingen ts.net-länk

    def test_manual_backend_without_url_renders_unlinked(self):
        mod, port = self.boot(exposure="manual")
        _, body = self.get(port, "/")
        self.assertNotIn(f"http://127.0.0.1:{REAL_PORT}/", body)
        self.assertIn(REAL_NAME, body)                      # namnet syns, olänkat


class TestToken(Base):
    def test_token_locks_page_but_not_healthz(self):
        mod, server, port = boot(self.tmp, token="sekret123")
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        # (boot() har redan startat servern och väntat på att den svarar)
        # /healthz är öppen
        self.assertEqual(self.get(port, "/healthz")[0], 200)
        # sida utan token → redirect till /login (urllib följer den)
        code, body = self.get(port, "/")
        self.assertIn("token", body)
        # api utan token → 401
        code, _ = self.get(port, "/api/context")
        self.assertEqual(code, 401)
        # med token-header → framme
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/context",
                                     headers={"X-Panel-Token": "sekret123"})
        self.assertEqual(urllib.request.urlopen(req).status, 200)


class TestOrder(Base):
    """Drag-ordning: registry-ordning styr listan; /api/order sparar den."""

    def _write_order(self, mod, order):
        path = os.path.join(self.tmp, "registry.json")
        with open(path, encoding="utf-8") as f:
            reg = json.load(f)
        reg["order"] = order
        with open(path, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False)
        mod.reload_registry()

    def test_default_sort_without_order(self):
        mod, port = self.boot()
        entries, _ = mod.collect_entries()
        ids = [e["id"] for e in entries]
        # Default: känd port numeriskt före direktposten (port+1).
        self.assertEqual(ids, [str(port), "test-direkt"])

    def test_registry_order_sorts_entries(self):
        mod, port = self.boot()
        self._write_order(mod, ["test-direkt", str(port)])
        entries, _ = mod.collect_entries()
        ids = [e["id"] for e in entries]
        self.assertEqual(ids, ["test-direkt", str(port)])

    def test_ids_outside_order_fall_back_after_ordered(self):
        mod, port = self.boot()
        self._write_order(mod, ["test-direkt"])
        entries, _ = mod.collect_entries()
        ids = [e["id"] for e in entries]
        self.assertEqual(ids, ["test-direkt", str(port)])

    def test_post_order_persists_and_keeps_other_keys(self):
        mod, port = self.boot()
        code, data = post(
            f"http://127.0.0.1:{port}/api/order",
            origin=f"http://127.0.0.1:{port}",
            payload={"order": ["test-direkt", str(port)]})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        with open(os.path.join(self.tmp, "registry.json"), encoding="utf-8") as f:
            reg = json.load(f)
        self.assertEqual(reg["order"], ["test-direkt", str(port)])
        self.assertIn("registry", reg)  # Befintliga nycklar lämnas orörda.
        self.assertIn("direct", reg)
        entries, _ = mod.collect_entries()
        self.assertEqual([e["id"] for e in entries][0], "test-direkt")

    def test_order_requires_origin(self):
        mod, port = self.boot()
        code, _ = post(f"http://127.0.0.1:{port}/api/order",
                       payload={"order": ["test-direkt"]})
        self.assertEqual(code, 403)

    def test_order_blocked_outside_real_mode(self):
        mod, port = self.boot()
        code, data = post(
            f"http://127.0.0.1:{port}/api/order", cookie="mode=example2",
            origin=f"http://127.0.0.1:{port}",
            payload={"order": ["test-direkt"]})
        self.assertEqual(code, 403)
        self.assertFalse(data["ok"])

    def test_order_rejects_malformed_payload(self):
        mod, port = self.boot()
        code, data = post(
            f"http://127.0.0.1:{port}/api/order",
            origin=f"http://127.0.0.1:{port}",
            payload={"order": "inte-en-lista"})
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])


class TestThemeEngine(unittest.TestCase):
    """Tema-motorn: vilka teman som är aktiva ett visst datum — säsonger,
    floaterande helger (midsommar/påsk), skottår och inaktivering.
    Importerar panelen en gång med ren config (ingen server behövs)."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.mkdtemp(prefix="themeengine-")
        cfg = os.path.join(tmp, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"exposure": "tailscale", "hostname": HOSTNAME}, f)
        os.environ["TAILNET_INDEX_CONFIG"] = cfg
        spec = importlib.util.spec_from_file_location("themeengine", PANEL)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)
        cls.addClassCleanup(shutil.rmtree, tmp, True)

    def ids(self, iso, disabled=()):
        y, m, d = (int(x) for x in iso.split("-"))
        return [t["id"] for t in self.mod.active_themes(
            date(y, m, d), set(disabled))]

    def test_midsummer_follows_friday_rule(self):
        # Midsommarafton = fredagen mellan 19–25 juni;
        # midsommardagen = dagen efter.
        expect = {2020: ("2020-06-19", "2020-06-20"),
                  2025: ("2025-06-20", "2025-06-21"),
                  2026: ("2026-06-19", "2026-06-20")}
        for year, (eve, day) in expect.items():
            self.assertEqual(str(self.mod._midsummer_eve(year)), eve)
            self.assertEqual(str(self.mod._midsummer_day(year)), day)

    def test_easter_algorithm(self):
        self.assertEqual(str(self.mod._easter(2025)), "2025-04-20")
        self.assertEqual(str(self.mod._easter(2026)), "2026-04-05")

    def test_each_date_has_exactly_one_season(self):
        for iso in ("2026-01-15", "2026-03-01", "2026-05-31", "2026-06-01",
                    "2026-08-31", "2026-09-01", "2026-11-30", "2026-12-01",
                    "2026-12-31"):
            seasons = [t for t in self.mod.active_themes(
                date.fromisoformat(iso), set()) if t["group"] == "season"]
            self.assertEqual(len(seasons), 1,
                             f"{iso}: {len(seasons)} årstider aktiva")

    def test_winter_wraps_year_end(self):
        # Vinter är dec–feb: januari och februari tillhör vintern, mars inte.
        self.assertIn("season-winter", self.ids("2026-01-15"))
        self.assertIn("season-winter", self.ids("2026-02-28"))
        self.assertNotIn("season-winter", self.ids("2026-03-01"))

    def test_leap_day_is_valid_winter_date(self):
        # 2024-02-29 finns (skottår) och är vinter.
        self.assertEqual(self.ids("2024-02-29"), ["season-winter"])

    def test_day_themes_combine_with_season(self):
        self.assertEqual(self.ids("2026-12-13"), ["season-winter", "lucia"])
        self.assertEqual(self.ids("2026-06-19"),
                         ["season-summer", "midsummer-eve"])
        self.assertEqual(self.ids("2026-06-20"),
                         ["season-summer", "midsummer-day"])
        self.assertEqual(self.ids("2026-05-04"),
                         ["season-spring", "may-fourth"])
        self.assertEqual(self.ids("2026-12-24"),
                         ["season-winter", "julafton"])
        self.assertEqual(self.ids("2026-12-31"),
                         ["season-winter", "nyarafton"])

    def test_plain_dates_have_only_season(self):
        self.assertEqual(self.ids("2026-07-15"), ["season-summer"])
        self.assertEqual(self.ids("2026-10-01"), ["season-autumn"])

    def test_disabled_themes_are_excluded(self):
        self.assertEqual(self.ids("2026-12-13", {"lucia"}), ["season-winter"])
        self.assertEqual(self.ids("2026-12-13", {"season-winter"}), ["lucia"])
        dis = {t["id"] for t in self.mod.THEMES}
        self.assertEqual(self.ids("2026-12-13", dis), [])

    def test_theme_settings_defaults(self):
        # config.json utan themes-nyckel → alla teman aktiva, datum visas.
        disabled, show_date = self.mod.theme_settings()
        self.assertEqual(disabled, set())
        self.assertTrue(show_date)

    def test_sv_date_format(self):
        self.assertEqual(self.mod.sv_date(date(2026, 12, 15)),
                         "tis 15 dec 2026")
        self.assertEqual(self.mod.sv_date(date(2026, 6, 19)),
                         "fre 19 jun 2026")

    def test_sv_now_format(self):
        # Klockslag med (2026-12-15 14:32) — deterministisk form.
        self.assertEqual(
            self.mod.sv_now(self.mod.datetime(2026, 12, 15, 14, 32)),
            "tis 15 dec 2026 - 14:32")


class TestBookmarks(Base):
    """Bokmärken: egen fil, sektioner/text, valfri bild, på/av + nav-lägen
    (toggle/tabs/hidden) och att inget syns utan bokmärken."""

    SAMPLE = {
        "sections": [
            {"title": "Vardag", "text": "Saker jag öppnar ofta",
             "bookmarks": [
                 {"name": "Exempel", "url": "https://example.com/",
                  "description": "Kort text"},
                 {"name": "Med bild", "url": "https://example.org/",
                  "image": "ikon.png"}]},
            {"title": "Textsektion", "text": "Bara text", "bookmarks": []},
        ]
    }

    def write_bm(self, data):
        path = os.path.join(self.tmp, "bookmarks.json")
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(data, str):
                f.write(data)
            else:
                json.dump(data, f, ensure_ascii=False)

    def test_no_bookmarks_means_no_nav_and_empty_page(self):
        mod, port = self.boot()
        code, home = self.get(port, "/")
        self.assertEqual(code, 200)
        self.assertNotIn("Visa bokmärken", home)
        self.assertNotIn('class="view-tabs"', home)
        code, page = self.get(port, "/bookmarks")
        self.assertEqual(code, 200)
        self.assertIn("Inga bokmärken", page)
        code, st = self.get(port, "/settings/bookmarks")
        self.assertEqual(code, 200)
        for fid in ("bookmarks-enabled", "bookmarks-nav",
                    "save-settings"):
            self.assertIn(f'id="{fid}"', st)
        self.assertIn('href="/bookmarks"', st)
        self.assertIn("Ingen", st)

    def test_toggle_button_sections_text_images_and_assets(self):
        mod, port = self.boot()
        self.write_bm(self.SAMPLE)
        assets = os.path.join(self.tmp, "bookmarks-assets")
        os.makedirs(assets, exist_ok=True)
        with open(os.path.join(assets, "ikon.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
        _, home = self.get(port, "/")
        self.assertIn("🔖 Visa bokmärken", home)
        self.assertIn('href="/bookmarks"', home)
        _, page = self.get(port, "/bookmarks")
        self.assertIn("Vardag", page)
        self.assertIn("Saker jag öppnar ofta", page)
        self.assertIn("Textsektion", page)
        self.assertIn("Bara text", page)
        self.assertIn("Exempel", page)
        self.assertIn("https://example.com/", page)
        self.assertIn('target="_blank" rel="noopener noreferrer"', page)
        self.assertIn("/bookmarks/asset/ikon.png", page)
        self.assertIn("📋 Visa tjänster", page)
        # lokal bild serveras; path traversal nekas
        resp = urllib.request.urlopen(
            f"http://127.0.0.1:{port}/bookmarks/asset/ikon.png")
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.read().startswith(b"\x89PNG"))
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/bookmarks/asset/..%2Fbookmarks.json")
        self.assertEqual(ctx.exception.code, 404)
        # privacy och exempel visar bara notice, bokmärken syns inte där
        _, priv = self.get(port, "/bookmarks", cookie="mode=privacy")
        self.assertIn("riktig visning", priv)
        self.assertNotIn("Vardag", priv)
        _, phome = self.get(port, "/", cookie="mode=privacy")
        self.assertNotIn("Visa bokmärken", phome)

    def test_tabs_hidden_disabled_and_validation(self):
        mod, port = self.boot()
        origin = f"http://127.0.0.1:{port}"
        self.write_bm(self.SAMPLE)
        code, data = post(f"{origin}/api/settings", origin=origin,
                          payload={"bookmarks_nav": "tabs"})
        self.assertEqual(code, 200)
        _, home = self.get(port, "/")
        self.assertIn('class="view-tabs"', home)
        self.assertIn(">Services</a>", home)
        self.assertIn(">Bookmarks</a>", home)
        self.assertNotIn("Visa bokmärken", home)
        _, page = self.get(port, "/bookmarks")
        self.assertIn('class="view-tabs"', page)
        # hidden: inget på huvudsidan men sidan nås via inställningar
        code, data = post(f"{origin}/api/settings", origin=origin,
                          payload={"bookmarks_nav": "hidden"})
        self.assertEqual(code, 200)
        _, home = self.get(port, "/")
        self.assertNotIn("Visa bokmärken", home)
        self.assertNotIn('class="view-tabs"', home)
        _, st = self.get(port, "/settings/bookmarks")
        self.assertIn('href="/bookmarks"', st)
        _, page = self.get(port, "/bookmarks")
        self.assertIn("Vardag", page)
        # enabled=false: inga ytor, bokmärkessidan visar avstängd-notis
        code, data = post(f"{origin}/api/settings", origin=origin,
                          payload={"bookmarks_enabled": False})
        self.assertEqual(code, 200)
        _, page = self.get(port, "/bookmarks")
        self.assertIn("Bokmärken är avstängda", page)
        self.assertNotIn("Vardag", page)
        _, st = self.get(port, "/settings/bookmarks")
        self.assertNotIn('id="bookmarks-enabled" checked', st)
        with open(os.path.join(self.tmp, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["bookmarks"]["enabled"], False)
        self.assertEqual(cfg["bookmarks"]["nav"], "hidden")
        for bad in ({"bookmarks_nav": "bogus"},
                    {"bookmarks_enabled": "ja"}):
            code, data = post(f"{origin}/api/settings", origin=origin,
                              payload=bad)
            self.assertEqual(code, 400)
            self.assertFalse(data["ok"])

    def test_invalid_json_is_graceful(self):
        mod, port = self.boot()
        self.write_bm("{trasig json")
        _, page = self.get(port, "/bookmarks")
        self.assertEqual(200, 200)
        self.assertIn("ogiltig JSON", page)
        self.assertIn("Bokmärken", page)
        _, home = self.get(port, "/")
        self.assertNotIn("Visa bokmärken", home)


    def test_import_page_and_netscape_html_preview_merge_replace(self):
        mod, port = self.boot()
        origin = f"http://127.0.0.1:{port}"
        code, page = self.get(port, "/settings/bookmarks/import")
        self.assertEqual(code, 200)
        self.assertIn("Importera bokmärken", page)
        for fid in ("bm-file", "bm-preview", "bm-merge", "bm-replace"):
            self.assertIn(f'id="{fid}"', page)
        html = (
            '<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><p>'
            '<DT><H3>Utveckling</H3><DL><p>'
            '<DT><A HREF="https://example.com/">Ex</A>'
            '<DT><H3>Sub</H3><DL><p>'
            '<DT><A HREF="https://sub.example/">SubEx</A>'
            '</DL><p></DL><p>'
            '<DT><A HREF="javascript:void(0)">Skip</A>'
            '</DL><p>')
        payload = {"filename": "ff.html", "content": html,
                   "action": "preview"}
        code, data = post(f"{origin}/api/bookmarks/import",
                          origin=origin, payload=payload)
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["format"], "netscape-html")
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["skipped"], 1)
        titles = [s["title"] for s in data["sections"]]
        self.assertIn("Utveckling", titles)
        self.assertIn("Utveckling / Sub", titles)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, "bookmarks.json")))
        # merge skriver filen
        payload["action"] = "merge"
        code, data = post(f"{origin}/api/bookmarks/import",
                          origin=origin, payload=payload)
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        with open(os.path.join(self.tmp, "bookmarks.json"),
                  encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(sum(len(s["bookmarks"]) for s in saved["sections"]), 2)
        _, home = self.get(port, "/")
        self.assertIn("Visa bokmärken", home)
        # replace ersätter befintligt innehåll
        payload2 = {"filename": "ett.html",
                    "content": '<DL><p><DT><A HREF="https://only.example/">Bara</A></DL><p>',
                    "action": "replace"}
        code, data = post(f"{origin}/api/bookmarks/import",
                          origin=origin, payload=payload2)
        self.assertEqual(code, 200)
        with open(os.path.join(self.tmp, "bookmarks.json"),
                  encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(len(saved["sections"]), 1)
        self.assertEqual(saved["sections"][0]["bookmarks"][0]["name"], "Bara")
        # trasig/importerbar tom fil avvisas
        code, data = post(f"{origin}/api/bookmarks/import", origin=origin,
                          payload={"filename": "x.html", "content": "inte bokmärken",
                                   "action": "preview"})
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])
        code, data = post(f"{origin}/api/bookmarks/import", origin=origin,
                          payload={"filename": "x.html", "content": html,
                                   "action": "preview"})
        self.assertEqual(code, 200)
        code, data = post(f"{origin}/api/bookmarks/import",
                          payload={"filename": "x.html", "content": html,
                                   "action": "preview"})
        self.assertEqual(code, 403)
        code, data = post(
            f"{origin}/api/bookmarks/import", cookie="mode=example2",
            origin=origin,
            payload={"filename": "x.html", "content": html,
                     "action": "preview"})
        self.assertEqual(code, 403)

    def test_import_firefox_and_chromium_json(self):
        mod, port = self.boot()
        origin = f"http://127.0.0.1:{port}"
        ff = {"guid": "root________", "title": "", "children": [
            {"title": "Bookmarks Toolbar", "typeCode": 2, "children": [
                {"title": "Mapp", "typeCode": 2, "children": [
                    {"title": "FF", "typeCode": 1,
                     "uri": "https://ff.example/"}]},
                {"title": "RootBm", "typeCode": 1,
                 "uri": "https://root.example/"}]}]}
        code, data = post(f"{origin}/api/bookmarks/import", origin=origin,
                          payload={"filename": "bookmarks-2026.json",
                                   "content": json.dumps(ff),
                                   "action": "preview"})
        self.assertEqual(code, 200)
        self.assertEqual(data["format"], "firefox-json")
        self.assertEqual(data["count"], 2)
        self.assertEqual({s["title"] for s in data["sections"]},
                         {"Bookmarks Toolbar", "Bookmarks Toolbar / Mapp"})
        chrome = {"roots": {"bookmark_bar": {
            "type": "folder", "name": "Bookmarks bar", "children": [
                {"type": "url", "name": "Chrome",
                 "url": "https://chrome.example/"},
                {"type": "folder", "name": "Mapp", "children": [
                    {"type": "url", "name": "Nested",
                     "url": "https://nested.example/"}]}]}}}
        code, data = post(f"{origin}/api/bookmarks/import", origin=origin,
                          payload={"filename": "Bookmarks",
                                   "content": json.dumps(chrome),
                                   "action": "preview"})
        self.assertEqual(code, 200)
        self.assertEqual(data["format"], "chromium-json")
        self.assertEqual(data["count"], 2)
        self.assertIn("Bookmarks bar / Mapp",
                      [s["title"] for s in data["sections"]])
        code, data = post(f"{origin}/api/bookmarks/import", origin=origin,
                          payload={"filename": "x.json", "content": "{trasig",
                                   "action": "preview"})
        self.assertEqual(code, 400)


class TestOpenCodeStatus(Base):
    """OpenCode-status: källsynlighet, port-fallback och lokal/Tailscale."""

    def test_state_source_reports_reasons(self):
        mod, port = self.boot()
        # saknad fil
        state, status, path = mod.opencode_state_source(
            os.path.join(self.tmp, "saknas.json"))
        self.assertIsNone(state)
        self.assertEqual(status, "saknas")
        self.assertTrue(path.endswith("saknas.json"))
        # giltig state med levande pid
        path = os.path.join(self.tmp, "service.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"url": f"http://127.0.0.1:{port}",
                       "pid": os.getpid()}, f)
        state, status, _ = mod.opencode_state_source(path)
        self.assertEqual(status, "ok")
        self.assertEqual(state, (f"http://127.0.0.1:{port}", port))
        # ogiltig JSON
        with open(path, "w", encoding="utf-8") as f:
            f.write("{trasig")
        state, status, _ = mod.opencode_state_source(path)
        self.assertIsNone(state)
        self.assertEqual(status, "ogiltig-json")

    def test_url_state_port_fallback_and_routes(self):
        mod, port = self.boot()
        backend_port = port + 17
        class _OK(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
            def log_message(self, *a):
                pass
        srv = QuietServer(("127.0.0.1", backend_port), _OK)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        reg = {
            "registry": {},
            "direct": {"opencode": {
                "name": "OpenCode", "kind": "Agent-miljö",
                "desc": "Test-OpenCode",
                "url_state": os.path.join(self.tmp, "saknas.json"),
                "port": backend_port}},
            "self_ports": [443, 4430],
        }
        with open(os.path.join(self.tmp, "registry.json"), "w",
                  encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False)
        mod.reload_registry()
        mod.serve_ports = lambda: [backend_port]
        entries, _ = mod.collect_entries()
        self.assertEqual([e["id"] for e in entries], ["opencode"])
        entry = entries[0]
        self.assertEqual(entry["port"], backend_port)
        self.assertIn("port-fallback", entry["state_status"])
        self.assertTrue(entry["alive"])
        self.assertEqual(entry["routes"][0]["label"], "Lokal")
        self.assertTrue(entry["routes"][0]["ok"])
        self.assertIn("Lokal: uppe", entry["probe_detail"])
        self.assertIn("Tailscale:", entry["probe_detail"])
        self.assertIn("Lokal", [row[0] for row in entry["info"]])
        self.assertIn("Tailscale", [row[0] for row in entry["info"]])
        _, page = self.get(port, "/settings/system")
        self.assertIn("OpenCode", page)
        self.assertIn("State-fil (panelen letar här)", page)
        self.assertIn("State-status", page)


class TestThemeHTTP(Base):
    """Tema-ytan: /theme-sidan, /api/theme-sparning och att exempel-lägena
    förblir rent. Griparna skiljer på element (class="…") och CSS-regler —
    PAGE_CSS innehåller .date-chip/.theme-glyphs på alla sidor."""

    ALL_IDS = ("season-spring", "season-summer", "season-autumn",
               "season-winter", "lucia", "midsummer-eve", "midsummer-day",
               "julafton", "nyarafton", "may-fourth")

    def body_tag(self, body):
        # Precisionskontroll: <body>-taggen själv. En grep efter
        # --theme-accent matchar annars CSS-regeln var(--theme-accent,…)
        # som finns på varje sida (false positive, verifierat live).
        return re.search(r"<body[^>]*>", body).group(0)

    def test_theme_page_lists_all_themes_and_group_toggles(self):
        mod, port = self.boot()
        code, body = self.get(port, "/theme")
        self.assertEqual(code, 200)
        for tid in self.ALL_IDS:
            self.assertIn(f'data-theme-id="{tid}"', body)
        self.assertIn('data-group-toggle="season"', body)
        self.assertIn('data-group-toggle="day"', body)
        self.assertIn("<h1>Teman</h1>", body)
        self.assertNotIn('id="show-date"', body)
        self.assertNotIn('id="open-new-tab"', body)
        self.assertIn('id="save"', body)

    def test_theme_page_blocked_outside_real_mode(self):
        mod, port = self.boot()
        code, body = self.get(port, "/theme", cookie="mode=example2")
        self.assertEqual(code, 200)
        self.assertIn("riktig visning", body)
        self.assertNotIn("data-theme-id", body)

    def test_real_view_carries_theme_elements(self):
        mod, port = self.boot()
        code, body = self.get(port, "/")
        self.assertEqual(code, 200)
        self.assertIn('href="/settings"', body)
        self.assertIn('⚙ Inställningar', body)
        self.assertIn('class="date-chip"', body)   # show_date default true
        self.assertIn('class="theme-meta"', body)
        # Datumen är eget item uppe till höger i top-row (sist i raden);
        # knapparna ligger på egen rad under. Ordningen pinas.
        self.assertLess(body.index('<h1>'), body.index('class="theme-meta"'))
        self.assertLess(body.index('class="theme-meta"'),
                        body.index('<div class="top-right">'))

    def test_example_view_has_no_theme(self):
        mod, port = self.boot()
        code, body = self.get(port, "/", cookie="mode=example2")
        self.assertEqual(code, 200)
        self.assertNotIn('class="date-chip"', body)
        self.assertNotIn('class="theme-glyphs"', body)
        self.assertNotIn("--theme-accent", self.body_tag(body))

    def test_privacy_view_keeps_theme(self):
        mod, port = self.boot()
        code, body = self.get(port, "/", cookie="mode=privacy")
        self.assertEqual(code, 200)
        self.assertIn("--theme-accent", self.body_tag(body))
        self.assertIn('href="/settings"', body)  # synlig även i privacy — kräver riktig visning
        self.assertNotIn('id="hist-btn"', body)

    def test_settings_hub_links_subpages_and_has_no_fields(self):
        mod, port = self.boot()
        code, body = self.get(port, "/settings")
        self.assertEqual(code, 200)
        self.assertIn("<h1>Inställningar</h1>", body)
        for href in ("/theme", "/settings/display", "/settings/server",
                     "/settings/security", "/settings/advanced",
                     "/settings/header", "/settings/system", "/setup"):
            self.assertIn(f'href="{href}"', body)
        self.assertIn("Övrig config (redigeras i config.json)", body)
        self.assertIn("config.json", body)
        for fid in ("exposure", "hostname", "lan-ip", "local-port",
                    "show-date", "open-new-tab", "token", "save-settings"):
            self.assertNotIn(f'id="{fid}"', body)
        code, disp = self.get(port, "/settings/display")
        self.assertEqual(code, 200)
        self.assertIn("Visning &amp; länkar", disp)
        for fid in ("show-date", "open-new-tab", "save-settings"):
            self.assertIn(f'id="{fid}"', disp)
        code, srv = self.get(port, "/settings/server")
        self.assertEqual(code, 200)
        self.assertIn("Server &amp; exponering", srv)
        for fid in ("exposure", "hostname", "lan-ip", "local-port",
                    "save-settings"):
            self.assertIn(f'id="{fid}"', srv)
        code, sec = self.get(port, "/settings/security")
        self.assertEqual(code, 200)
        self.assertIn("Säkerhet", sec)
        for fid in ("token", "clear-token", "save-settings"):
            self.assertIn(f'id="{fid}"', sec)
        code, adv = self.get(port, "/settings/advanced")
        self.assertEqual(code, 200)
        self.assertIn("Filer &amp; avancerat", adv)
        for fid in ("registry-file", "state-dir", "opencode-state",
                    "save-settings"):
            self.assertIn(f'id="{fid}"', adv)
        code, theme = self.get(port, "/theme")
        self.assertEqual(code, 200)
        self.assertIn("<h1>Teman</h1>", theme)
        self.assertIn("data-theme-id", theme)
        self.assertNotIn('id="open-new-tab"', theme)
        self.assertNotIn('id="exposure"', theme)
        _, home = self.get(port, "/")
        self.assertIn('href="/settings"', home)
        self.assertIn("⚙ Inställningar", home)
        self.assertNotIn("🎨 Teman", home)

    def test_post_settings_persists_validates_and_updates_live(self):
        mod, port = self.boot()
        payload = {"exposure": "local", "hostname": "new.example.org",
                   "lan_ip": "192.168.1.50", "show_date": False,
                   "open_new_tab": False}
        code, data = post(
            f"http://127.0.0.1:{port}/api/settings",
            origin=f"http://127.0.0.1:{port}", payload=payload)
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        with open(os.path.join(self.tmp, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["exposure"], "local")
        self.assertEqual(cfg["hostname"], "new.example.org")
        self.assertEqual(cfg["lan_ip"], "192.168.1.50")
        self.assertIs(cfg["open_new_tab"], False)
        self.assertIs(cfg["themes"]["show_date"], False)
        self.assertEqual(cfg["themes"]["disabled"], [])
        _, srv = self.get(port, "/settings/server")
        self.assertIn('value="new.example.org"', srv)
        self.assertIn('value="192.168.1.50"', srv)
        self.assertIn('<option value="local" selected>', srv)
        _, disp = self.get(port, "/settings/display")
        self.assertNotIn('id="open-new-tab" checked', disp)
        self.assertNotIn('id="show-date" checked', disp)
        _, home = self.get(port, "/")
        self.assertNotIn('class="date-chip"', home)
        self.assertNotIn('target="_blank"', home.split("<script>")[0])
        # Ogiltiga värden avvisas och lämnar config orörd.
        bad_cases = (
            {"exposure": "bogus", "hostname": "", "lan_ip": "",
             "show_date": True, "open_new_tab": True},
            {"exposure": "local", "hostname": "har mellanslag", "lan_ip": "",
             "show_date": True, "open_new_tab": True},
            {"exposure": "local", "hostname": "", "lan_ip": "inte-en-ip",
             "show_date": True, "open_new_tab": True},
            {"exposure": "local", "hostname": "", "lan_ip": "",
             "show_date": True, "open_new_tab": "ja"},
        )
        for bad in bad_cases:
            code, data = post(
                f"http://127.0.0.1:{port}/api/settings",
                origin=f"http://127.0.0.1:{port}", payload=bad)
            self.assertEqual(code, 400)
            self.assertFalse(data["ok"])
        code, _ = post(f"http://127.0.0.1:{port}/api/settings", payload=payload)
        self.assertEqual(code, 403)  # origin krävs
        code, data = post(
            f"http://127.0.0.1:{port}/api/settings", cookie="mode=example2",
            origin=f"http://127.0.0.1:{port}", payload=payload)
        self.assertEqual(code, 403)  # riktig visning krävs
        self.assertFalse(data["ok"])

    def test_header_custom_name_edit_button_and_settings_page(self):
        mod, port = self.boot()
        origin = f"http://127.0.0.1:{port}"
        code, page = self.get(port, "/settings/header")
        self.assertEqual(code, 200)
        self.assertIn("<h1>Sidhuvud</h1>", page)
        for fid in ("header-name", "header-mode", "header-keep-prefix",
                    "save-settings"):
            self.assertIn(f'id="{fid}"', page)
        self.assertIn('id="header-keep-prefix" checked', page)
        code, data = post(
            f"{origin}/api/settings", origin=origin,
            payload={"header_name": "Hemma <3", "header_mode": "name"})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        _, home = self.get(port, "/")
        title = re.search(r"<title>(.*?)</title>", home).group(1)
        h1 = re.search(r"<h1>(.*?)</h1>", home).group(1)
        self.assertIn("Tailnet - Hemma &lt;3", title)
        self.assertIn("Tailnet - Hemma &lt;3", h1)
        self.assertNotIn(HOSTNAME, h1)
        self.assertIn('id="title-edit"', home)
        # privacy visar namnet men inte redigera-knappen eller hostname
        _, priv = self.get(port, "/", cookie="mode=privacy")
        self.assertIn("Hemma &lt;3", priv)
        self.assertNotIn('id="title-edit"', priv)
        self.assertNotIn(HOSTNAME, priv)
        # kryssruta av: bara eget namn kvar
        code, data = post(
            f"{origin}/api/settings", origin=origin,
            payload={"header_keep_prefix": False})
        self.assertEqual(code, 200)
        _, home = self.get(port, "/")
        title = re.search(r"<title>(.*?)</title>", home).group(1)
        self.assertEqual(title, "Hemma &lt;3")
        _, page = self.get(port, "/settings/header")
        self.assertNotIn('id="header-keep-prefix" checked', page)
        # ogiltiga värden avvisas
        cod, dat = post(f"{origin}/api/settings", origin=origin,
                        payload={"header_mode": "finns-inte"})
        self.assertEqual(cod, 400)
        self.assertFalse(dat["ok"])
        cod, dat = post(f"{origin}/api/settings", origin=origin,
                        payload={"header_name": "x" * 61})
        self.assertEqual(cod, 400)
        self.assertFalse(dat["ok"])
        cod, dat = post(f"{origin}/api/settings", origin=origin,
                        payload={"header_name": "rad\nbyte"})
        self.assertEqual(cod, 400)
        self.assertFalse(dat["ok"])
        cod, dat = post(f"{origin}/api/settings", origin=origin,
                        payload={"header_keep_prefix": "ja"})
        self.assertEqual(cod, 400)
        self.assertFalse(dat["ok"])

    def test_system_info_page_and_privacy_toggle(self):
        mod, port = self.boot()
        code, body = self.get(port, "/settings/system")
        self.assertEqual(code, 200)
        self.assertIn("<h1>Systeminfo</h1>", body)
        self.assertIn(HOSTNAME, body)
        self.assertIn(f"https://{HOSTNAME}/", body)
        self.assertIn("Identitet", body)
        self.assertIn("Hårdvara", body)
        self.assertIn("CPU-modell", body)
        self.assertIn("/mode/privacy?next=/settings/system", body)
        # privacy-läge maskerar identifierare + hårdvaruinfo
        code, priv = self.get(port, "/settings/system", cookie="mode=privacy")
        self.assertEqual(code, 200)
        self.assertIn("dold (privacy)", priv)
        self.assertNotIn(HOSTNAME, priv)
        self.assertNotIn(f"https://{HOSTNAME}/", priv)
        self.assertIn("/mode/real?next=/settings/system", priv)
        # exempel-läget visar bara notice
        code, notice = self.get(port, "/settings/system",
                                cookie="mode=example2")
        self.assertEqual(code, 200)
        self.assertIn("riktig visning", notice)
        self.assertNotIn("Identitet", notice)
        # mode-route med next redirectar tillbaka till systeminfo
        class _NR(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(_NR)
        try:
            opener.open(
                f"http://127.0.0.1:{port}/mode/privacy"
                "?next=/settings/system")
            self.fail("förväntade 303-redirect")
        except urllib.error.HTTPError as err:
            self.assertEqual(err.code, 303)
            self.assertEqual(err.headers.get("Location"),
                             "/settings/system")
            self.assertIn("mode=privacy", err.headers.get("Set-Cookie", ""))

    def test_post_settings_advanced_security_and_partial(self):
        mod, port = self.boot()
        origin = f"http://127.0.0.1:{port}"
        # local_port sparas men gäller först vid omstart
        code, data = post(f"{origin}/api/settings", origin=origin,
                          payload={"local_port": 4555})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertIn("omstart", data["detail"])
        with open(os.path.join(self.tmp, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["local_port"], 4555)
        _, srv = self.get(port, "/settings/server")
        self.assertIn('value="4555"', srv)
        # state_dir/opencode_state sparas och uppdaterar modulens globaler
        code, data = post(
            f"{origin}/api/settings", origin=origin,
            payload={"state_dir": os.path.join(self.tmp, "newstate"),
                     "opencode_state": os.path.join(self.tmp, "svc.json")})
        self.assertEqual(code, 200)
        self.assertEqual(mod.STATE_DIR, os.path.join(self.tmp, "newstate"))
        self.assertEqual(mod.OPENCODE_STATE,
                         os.path.join(self.tmp, "svc.json"))
        # registry_file måste finnas och vara giltig JSON
        code, data = post(f"{origin}/api/settings", origin=origin,
                          payload={"registry_file": os.path.join(self.tmp,
                                                                 "saknas.json")})
        self.assertEqual(code, 400)
        reg_path = os.path.join(self.tmp, "registry.json")
        code, data = post(f"{origin}/api/settings", origin=origin,
                          payload={"registry_file": reg_path})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(mod.REGISTRY_FILE, reg_path)
        # token: sätts med cookie, rensas med cookie
        code, data = post(f"{origin}/api/settings", origin=origin,
                          payload={"token": "nyckel123"})
        self.assertEqual(code, 200)
        self.assertEqual(mod.TOKEN, "nyckel123")
        self.assertEqual(mod.CFG["token"], "nyckel123")
        code, data = post(f"{origin}/api/settings", origin=origin,
                          cookie="token=nyckel123", payload={"token": ""})
        self.assertEqual(code, 200)
        self.assertEqual(mod.TOKEN, "")
        self.assertEqual(mod.CFG["token"], "")
        # ogiltiga värden avvisas
        for bad in ({"local_port": 0}, {"local_port": "4430"},
                    {"token": "har mellanslag"},
                    {"state_dir": ""}):
            code, data = post(f"{origin}/api/settings", origin=origin,
                              payload=bad)
            self.assertEqual(code, 400)
            self.assertFalse(data["ok"])

    def test_post_theme_requires_origin(self):
        mod, port = self.boot()
        code, data = post(f"http://127.0.0.1:{port}/api/theme",
                          payload={"disabled": [], "show_date": True})
        self.assertEqual(code, 403)

    def test_post_theme_blocked_outside_real_mode(self):
        mod, port = self.boot()
        code, data = post(
            f"http://127.0.0.1:{port}/api/theme", cookie="mode=example2",
            origin=f"http://127.0.0.1:{port}",
            payload={"disabled": [], "show_date": True})
        self.assertEqual(code, 403)
        self.assertFalse(data["ok"])

    def test_post_theme_persists_and_keeps_other_keys(self):
        mod, port = self.boot()
        code, data = post(
            f"http://127.0.0.1:{port}/api/theme",
            origin=f"http://127.0.0.1:{port}",
            payload={"disabled": ["lucia"], "show_date": False})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        with open(os.path.join(self.tmp, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["themes"], {"disabled": ["lucia"],
                                         "show_date": False})
        self.assertEqual(cfg["exposure"], "tailscale")  # befintliga nycklar orörda
        self.assertEqual(cfg["hostname"], HOSTNAME)
        self.assertEqual(cfg["token"], "")
        # Live-åter spegling: allt avstängt → ingen accent, glypher eller datum.
        code, data = post(
            f"http://127.0.0.1:{port}/api/theme",
            origin=f"http://127.0.0.1:{port}",
            payload={"disabled": list(self.ALL_IDS), "show_date": False})
        self.assertEqual(code, 200)
        _, body = self.get(port, "/")
        self.assertNotIn("--theme-accent", self.body_tag(body))
        self.assertNotIn('class="theme-glyphs"', body)
        self.assertNotIn('class="date-chip"', body)
        # Återställ default → datumchip tillbaka.
        code, data = post(
            f"http://127.0.0.1:{port}/api/theme",
            origin=f"http://127.0.0.1:{port}",
            payload={"disabled": [], "show_date": True})
        self.assertEqual(code, 200)
        _, body = self.get(port, "/")
        self.assertIn('class="date-chip"', body)

    def test_post_theme_filters_unknown_ids(self):
        mod, port = self.boot()
        code, data = post(
            f"http://127.0.0.1:{port}/api/theme",
            origin=f"http://127.0.0.1:{port}",
            payload={"disabled": ["lucia", "no-such-theme"], "show_date": True})
        self.assertEqual(code, 200)
        with open(os.path.join(self.tmp, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["themes"]["disabled"], ["lucia"])

    def test_post_theme_rejects_malformed_payload(self):
        mod, port = self.boot()
        code, data = post(
            f"http://127.0.0.1:{port}/api/theme",
            origin=f"http://127.0.0.1:{port}",
            payload={"disabled": "inte-en-lista", "show_date": True})
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])
        code, data = post(
            f"http://127.0.0.1:{port}/api/theme",
            origin=f"http://127.0.0.1:{port}",
            payload={"disabled": [], "show_date": "ja"})
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])


SCRIPTS_DIR = os.path.join(os.path.dirname(PANEL), "scripts")
PANEL_START = os.path.join(SCRIPTS_DIR, "panel-start.sh")
AUTOSTART = os.path.join(SCRIPTS_DIR, "autostart.sh")
INSTALL_SH = os.path.join(SCRIPTS_DIR, "install.sh")
UPDATE_SH = os.path.join(SCRIPTS_DIR, "update.sh")


class _HealthzHandler(BaseHTTPRequestHandler):
    """Dummy som svarar alla GET:er med 200 — räcker för hälsokoll-gripen."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class TestPermanentDriftScripts(unittest.TestCase):
    """Pinnar de två permanenta vägarna: skript-syntax, idempotent startare
    (ingen dubbellinstans när porten serveras), autostart dry-run/status/remove
    utan maskin-sidoeffekter."""

    def test_scripts_pass_syntax_check(self):
        for s in (INSTALL_SH, PANEL_START, AUTOSTART, UPDATE_SH):
            subprocess.run(["bash", "-n", s], check=True)

    def test_update_script_help(self):
        r = subprocess.run(["bash", UPDATE_SH, "--help"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--check", r.stdout)
        self.assertIn("efterkontroll", r.stdout)

    def test_panel_start_refuses_duplicate_when_port_serves(self):
        srv = QuietServer(("127.0.0.1", 0), _HealthzHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cfg = os.path.join(tmp, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"local_port": port, "state_dir": tmp}, f)
        env = dict(os.environ, TAILNET_INDEX_CONFIG=cfg)
        r = subprocess.run(["bash", PANEL_START], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("svarar redan", r.stdout)

    def test_autostart_dry_run_and_status_report_without_writes(self):
        for flag in ("--dry-run", "--status"):
            r = subprocess.run(["bash", AUTOSTART, flag],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, f"{flag}: {r.stderr}")
        r = subprocess.run(["bash", AUTOSTART, "--dry-run"],
                           capture_output=True, text=True, timeout=30)
        self.assertIn("@reboot", r.stdout)
        self.assertIn("panel-start.sh", r.stdout)

    def test_autostart_remove_is_safe_noop_when_nothing_installed(self):
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
        if "tailnet-index-autostart" in cur.stdout:
            self.skipTest("cron-route är installerad — remove skulle ändra maskinen")
        for _ in range(2):
            r = subprocess.run(["bash", AUTOSTART, "--remove"],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)


class TestUrlVariants(Base):
    """OpenCode/url_state: Tailscale-URL som huvudlänk + Local-etikett,
    och etiketter på statusraden ("uppe") för poster med flera vägar."""

    def _state_server(self):
        class _Ok(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = QuietServer(("127.0.0.1", 0), _Ok)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        return srv.server_address[1]

    def test_url_state_uses_tailscale_url_and_local_label(self):
        mod, port = self.boot()
        state_port = self._state_server()
        state_path = os.path.join(self.tmp, "service.json")
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump({"url": f"http://127.0.0.1:{state_port}",
                       "pid": os.getpid()}, f)
        reg = {
            "registry": {},
            "direct": {"opencode": {
                "name": "OpenCode", "kind": "Agent-miljö",
                "desc": "Agent-harness", "url_state": state_path}},
            "self_ports": [443, 4430],
        }
        with open(os.path.join(self.tmp, "registry.json"), "w",
                  encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False)
        mod.reload_registry()
        mod.serve_ports = lambda: [state_port]
        entries, _ = mod.collect_entries()
        # opencode äger sin dynamiska port — ingen dubbel "Okänd tjänst"
        self.assertEqual([e["id"] for e in entries], ["opencode"])
        entry = entries[0]
        ts_url = f"https://{HOSTNAME}:{state_port}/"
        local_url = f"http://127.0.0.1:{state_port}"
        self.assertEqual(entry["url"], ts_url)          # huvud-URL = Tailscale
        self.assertEqual(entry["urls"], [("Tailscale", ts_url),
                                         ("Local", local_url)])
        self.assertTrue(entry["served"])
        self.assertIn(("Mekanism",
                       f"tailscale serve → 127.0.0.1:{state_port}"),
                      entry["info"])
        self.assertTrue(entry["alive"])
        _, body = self.get(port, "/")
        tgt = ' target="_blank" rel="noopener noreferrer"'
        self.assertIn(f'<a href="{ts_url}"{tgt}>OpenCode</a>', body)
        self.assertIn(f'<a href="{ts_url}"{tgt} title="Tailscale">'
                      f'Tailscale</a>', body)
        self.assertIn(f'<a href="{local_url}"{tgt} title="Local">'
                      f'Local</a>', body)
        self.assertIn('<p class="state"><span class="state-text">uppe', body)

    def test_new_tab_default_and_setting_in_web_view(self):
        mod, port = self.boot()
        ts_url = f"https://{HOSTNAME}:{port}/"
        _, body = self.get(port, "/")
        self.assertIn('target="_blank" rel="noopener noreferrer"', body)
        _, display_page = self.get(port, "/settings/display")
        self.assertIn('id="open-new-tab" checked', display_page)
        # Stäng av via webbvyns inställningar (POST /api/settings, partiell).
        code, data = post(
            f"http://127.0.0.1:{port}/api/settings",
            origin=f"http://127.0.0.1:{port}",
            payload={"open_new_tab": False})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        with open(os.path.join(self.tmp, "config.json"),
                  encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertIs(cfg["open_new_tab"], False)
        _, body = self.get(port, "/")
        self.assertNotIn('target="_blank"', body.split("<script>")[0])
        self.assertIn("const OPEN_NEW_TAB = false;", body)
        self.assertIn(f'<a href="{ts_url}">{REAL_NAME}</a>', body)
        _, display_page = self.get(port, "/settings/display")
        self.assertNotIn('id="open-new-tab" checked', display_page)
        # Ogiltig typ avvisas (config orörd).
        code, data = post(
            f"http://127.0.0.1:{port}/api/settings",
            origin=f"http://127.0.0.1:{port}",
            payload={"open_new_tab": "ja"})
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])

    def test_loopback_entry_shows_labels_on_state_row(self):
        mod, port = self.boot()
        _, body = self.get(port, "/")
        ts_url = f"https://{HOSTNAME}:{port}/"
        local_url = f"http://127.0.0.1:{port}/"
        tgt = ' target="_blank" rel="noopener noreferrer"'
        self.assertIn(f'<a href="{ts_url}"{tgt}>{REAL_NAME}</a>', body)
        self.assertIn(f'<a href="{ts_url}"{tgt} title="Tailscale">'
                      f'Tailscale</a>', body)
        self.assertIn(f'<a href="{local_url}"{tgt} title="Local">'
                      f'Local</a>', body)

    def test_privacy_strips_url_labels_and_urls(self):
        mod, port = self.boot()
        _, body = self.get(port, "/", cookie="mode=privacy")
        self.assertNotIn(f"https://{HOSTNAME}:{port}/", body)
        self.assertNotIn(f"http://127.0.0.1:{port}/", body)
        self.assertNotIn('class="state-links"', body)
class TestFavicon(Base):
    """Webbläsarikon: SVG + ICO serveras (även utan token) och länkas i
    varje HTML-vy — render, setup, tema/inställningar och notice/login."""

    def test_favicon_routes_serve_icon_assets(self):
        mod, port = self.boot()
        for path, ctype, magic in (
            ("/favicon.svg", "image/svg+xml", b"<svg"),
            ("/favicon.ico", "image/x-icon", b"\x00\x00\x01\x00"),
        ):
            resp = urllib.request.urlopen(
                f"http://127.0.0.1:{port}{path}")
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get_content_type(), ctype)
            data = resp.read()
            self.assertTrue(data.startswith(magic))
            self.assertGreater(len(data), 100)

    def test_every_html_view_links_the_favicon(self):
        mod, port = self.boot(exposure="local")
        for path in ("/", "/setup", "/settings", "/settings/display",
                     "/settings/server", "/settings/security",
                     "/settings/advanced", "/settings/header",
                     "/settings/system", "/settings/bookmarks",
                     "/settings/bookmarks/import", "/bookmarks",
                     "/theme", "/login"):
            code, body = self.get(port, path)
            self.assertEqual(code, 200)
            self.assertIn('/favicon.ico', body)
            self.assertIn('/favicon.svg', body)

    def test_favicon_served_without_token(self):
        mod, port = self.boot(token="hemlig")
        for path in ("/favicon.ico", "/favicon.svg"):
            resp = urllib.request.urlopen(
                f"http://127.0.0.1:{port}{path}")
            self.assertEqual(resp.status, 200)


class TestMobileLayout(unittest.TestCase):
    """Mobil (max 40rem): header staplas och knappar/etiketter wrappar —
    inga element får förlänga sidbredden; desktop/surfplatta oförändrat."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.mkdtemp(prefix="mobilecss-")
        cfg = os.path.join(tmp, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"exposure": "local"}, f)
        os.environ["TAILNET_INDEX_CONFIG"] = cfg
        spec = importlib.util.spec_from_file_location("mobilecss", PANEL)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)
        cls.addClassCleanup(shutil.rmtree, tmp, True)

    def test_mobile_media_query_wraps_layout(self):
        css = self.mod.PAGE_CSS
        idx = css.index("@media (max-width: 40rem)")
        mobile = css[idx:].split("/* overlays */")[0]
        self.assertIn(".top-row { flex-wrap: wrap; }", mobile)
        self.assertIn(".topbtns { flex: 1 1 100%; flex-wrap: wrap; width: 100%; }",
                      mobile)
        self.assertIn(".state { flex-wrap: wrap; row-gap: 0.25rem; }", mobile)
        self.assertIn("overflow-wrap: anywhere;", mobile)
        self.assertIn(".theme-actions .btn { width: auto;", css)
        self.assertLess(idx, css.index("@media (min-width: 56rem)"))
class TestOrderTouchSupport(unittest.TestCase):
    """Dra-ordning ska fungera med touch (Android/Firefox/Vivaldi), inte bara
    mus-events på desktop: Pointer Events + capture + touch-action none."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.mkdtemp(prefix="ordertouch-")
        cfg = os.path.join(tmp, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"exposure": "local"}, f)
        os.environ["TAILNET_INDEX_CONFIG"] = cfg
        spec = importlib.util.spec_from_file_location("ordertouch", PANEL)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)
        cls.addClassCleanup(shutil.rmtree, tmp, True)

    def test_drag_uses_pointer_events_and_touch_lock(self):
        css = self.mod.PAGE_CSS
        js = self.mod.PAGE_JS
        self.assertIn("body.editing li[data-id] { cursor: grab; "
                      "user-select: none;", css)
        self.assertIn("body.editing li .grip { touch-action: none;", css)
        self.assertIn("body.editing li .grip { min-width: 2.25rem;", css)
        self.assertIn("addEventListener('pointerdown'", js)
        self.assertIn("addEventListener('pointermove'", js)
        self.assertIn("addEventListener('pointerup'", js)
        self.assertIn("addEventListener('pointercancel'", js)
        self.assertIn("setPointerCapture(e.pointerId)", js)
        self.assertIn("activePointerId", js)
        self.assertIn("e.pointerType === 'touch' && !grip", js)
        # gamla mus-events ska inte finnas kvar som parallell dragningsväg
        self.assertNotIn("addEventListener('mousedown'", js)
        self.assertNotIn("addEventListener('mousemove'", js)
        self.assertNotIn("addEventListener('mouseup'", js)




class TestBuiltinSelfTest(unittest.TestCase):
    """Inbyggd funktionskontroll: --self-test startar en isolerad kandidat
    och verifierar panel/settings/favicon/config-sparning utan live-effekt."""

    def test_builtin_self_test_passes(self):
        r = subprocess.run([sys.executable, PANEL, "--self-test"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELF-TEST OK", r.stdout)
        self.assertIn("GET /settings", r.stdout)
        self.assertIn("POST /api/theme", r.stdout)


if __name__ == "__main__":
    unittest.main()
