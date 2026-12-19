#!/usr/bin/env bash
# Kontrollerad uppdatering av tailnet-index — körs efter varje ändring:
#   1) syntaxkontroll + inbyggd självtest (isolerad kandidat, ingen live-effekt)
#   2) enhetstester (python3 -m unittest discover -s tests)
#   3) omstart av körande instans: systemd system-unit via sudo-grant
#      (normaldrift sedan 2026-12-18), user-unit om den finns, annars
#      manuell process på konfigurerad port (måste ägas av dig)
#   4) efterkontroll av live-panelen: /healthz, startsida, /settings,
#      /theme (teman), favicon (samma innehållskrav som självtestet)
#
# Flaggor:
#   --check   kör bara kontrollerna (1–2), rör ingen tjänst
#   --help    visa denna text
#
# Exit: 0 = grönt/uppdaterad, 1 = kontroll eller uppdatering misslyckades,
#       2 = kunde inte uppdatera live (t.ex. annan ägare) — inget stoppat.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$(command -v python3 || true)"
if [ -z "$PY" ]; then
    echo "Fel: python3 finns inte i PATH." >&2
    exit 1
fi

MODE="deploy"
for arg in "$@"; do
    case "$arg" in
        --check) MODE="check" ;;
        -h|--help)
            sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *)
            echo "Okänd flagga: $arg (se --help)" >&2
            exit 1 ;;
    esac
done

CFG_PATH="${TAILNET_INDEX_CONFIG:-$REPO_DIR/config.json}"
read_cfg() {
    "$PY" - "$CFG_PATH" "$1" "$2" <<'PY'
import json, os, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    d = {}
v = d.get(sys.argv[2])
if v is None:
    v = sys.argv[3]
if sys.argv[2] == "state_dir":
    v = os.path.expanduser(v)
print(v)
PY
}
PORT="$(read_cfg local_port 4430)"

echo "== Kontroller (kandidat, ingen live-effekt) =="
if ! "$PY" -m py_compile "$REPO_DIR/tailnet-index.py"; then
    echo "FEL: syntaxkontrollen misslyckades — inget startat/omstartat." >&2
    exit 1
fi
echo "  syntax (py_compile): OK"

if ! "$PY" "$REPO_DIR/tailnet-index.py" --self-test; then
    echo "FEL: inbyggda självtestet misslyckades — inget startat/omstartat." >&2
    exit 1
fi
echo "  inbyggt självtest: OK"

if ! (cd "$REPO_DIR" && "$PY" -m unittest discover -s tests); then
    echo "FEL: enhetstesterna misslyckades — inget startat/omstartat." >&2
    exit 1
fi
echo "  enhetstester: OK"

if [ "$MODE" = "check" ]; then
    echo "Kontroller gröna — ingen tjänst rörd (--check)."
    exit 0
fi

port_serves() {
    "$PY" - "$PORT" <<'PY'
import sys, urllib.request
try:
    urllib.request.urlopen(
        "http://127.0.0.1:{}/healthz".format(sys.argv[1]), timeout=2).read()
except Exception:
    sys.exit(1)
PY
}

pid_on_port() {
    "$PY" -B - "$REPO_DIR/tailnet-index.py" "$PORT" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("tailnet_index", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(mod.pid_on_port(int(sys.argv[2])) or "")
PY
}

pid_owner_matches() {
    "$PY" -B - "$1" <<'PY'
import os, subprocess, sys
pid = int(sys.argv[1])
try:
    if os.path.isdir("/proc"):
        uid = os.stat("/proc/{}".format(pid)).st_uid
    else:
        out = subprocess.run(["ps", "-o", "uid=", "-p", str(pid)],
                             capture_output=True, text=True)
        uid = int(out.stdout.strip())
except Exception:
    sys.exit(2)
sys.exit(0 if uid == os.getuid() else 1)
PY
}

check_live() {
    "$PY" - "$PORT" "$CFG_PATH" <<'PY'
import json, sys, time, urllib.request
port = sys.argv[1]
try:
    token = json.load(open(sys.argv[2], encoding="utf-8")).get("token", "")
except Exception:
    token = ""
headers = {"Cookie": "token={}".format(token)} if token else {}
base = "http://127.0.0.1:{}".format(port)
deadline = time.time() + 12
while True:
    try:
        with urllib.request.urlopen(base + "/healthz", timeout=2) as r:
            if r.status == 200 and r.read().strip() == b"ok":
                break
    except Exception:
        pass
    if time.time() > deadline:
        print("  FAIL /healthz svarar inte efter 12 s", flush=True)
        sys.exit(1)
    time.sleep(0.3)

def get(path):
    req = urllib.request.Request(base + path, headers=headers)
    with urllib.request.urlopen(req, timeout=3) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read()

checks = []
status, _ct, body = get("/")
text = body.decode("utf-8", "replace")
checks.append(("startsida (Inställningar + mobil-CSS + favicon)", (
    status == 200 and "⚙ Inställningar" in text
    and 'href="/settings"' in text
    and "@media (max-width: 40rem)" in text
    and 'href="/favicon.svg"' in text
    and 'href="/favicon.ico"' in text)))
status, _ct, body = get("/settings")
text = body.decode("utf-8", "replace")
checks.append(("/settings (hubb)", (
    status == 200 and "<h1>Inställningar</h1>" in text
    and 'href="/theme"' in text and 'href="/settings/display"' in text
    and 'href="/settings/server"' in text
    and 'href="/settings/security"' in text
    and 'href="/settings/advanced"' in text
    and 'href="/settings/header"' in text
    and 'href="/settings/system"' in text
    and 'href="/settings/bookmarks"' in text and "config.json" in text)))
status, _ct, body = get("/settings/display")
text = body.decode("utf-8", "replace")
checks.append(("/settings/display (Visning & länkar)", (
    status == 200 and "Visning &amp; länkar" in text
    and 'id="show-date"' in text and 'id="open-new-tab"' in text)))
status, _ct, body = get("/settings/server")
text = body.decode("utf-8", "replace")
checks.append(("/settings/server (Server & exponering)", (
    status == 200 and "Server &amp; exponering" in text
    and 'id="exposure"' in text and 'id="hostname"' in text
    and 'id="lan-ip"' in text and 'id="local-port"' in text)))
status, _ct, body = get("/settings/security")
text = body.decode("utf-8", "replace")
checks.append(("/settings/security (Säkerhet)", (
    status == 200 and "<h1>Säkerhet</h1>" in text
    and 'id="token"' in text and 'id="clear-token"' in text)))
status, _ct, body = get("/settings/advanced")
text = body.decode("utf-8", "replace")
checks.append(("/settings/advanced (Filer & avancerat)", (
    status == 200 and "Filer &amp; avancerat" in text
    and 'id="registry-file"' in text and 'id="state-dir"' in text
    and 'id="opencode-state"' in text)))
status, _ct, body = get("/settings/header")
text = body.decode("utf-8", "replace")
checks.append(("/settings/header (Sidhuvud)", (
    status == 200 and "<h1>Sidhuvud</h1>" in text
    and 'id="header-name"' in text and 'id="header-mode"' in text)))
status, _ct, body = get("/settings/system")
text = body.decode("utf-8", "replace")
checks.append(("/settings/system (Systeminfo)", (
    status == 200 and "<h1>Systeminfo</h1>" in text
    and "Identitet" in text and "Hårdvara" in text
    and "/mode/privacy?next=/settings/system" in text)))
status, _ct, body = get("/settings/bookmarks")
text = body.decode("utf-8", "replace")
checks.append(("/settings/bookmarks (Bokmärken)", (
    status == 200 and "<h1>Bokmärken</h1>" in text
    and 'id="bookmarks-enabled"' in text
    and 'id="bookmarks-nav"' in text and 'href="/bookmarks"' in text
    and 'href="/settings/bookmarks/import"' in text)))
status, _ct, body = get("/settings/bookmarks/import")
text = body.decode("utf-8", "replace")
checks.append(("/settings/bookmarks/import", (
    status == 200 and "<h1>Importera bokmärken</h1>" in text
    and 'id="bm-file"' in text and 'id="bm-preview"' in text)))
status, _ct, body = get("/bookmarks")
text = body.decode("utf-8", "replace")
checks.append(("/bookmarks (sida)", (
    status == 200 and "Bokmärken" in text and "/settings" in text)))
status, _ct, body = get("/theme")
text = body.decode("utf-8", "replace")
checks.append(("/theme (Teman)", (
    status == 200 and "<h1>Teman</h1>" in text
    and 'data-theme-id="lucia"' in text and 'id="save"' in text)))
status, ct, body = get("/favicon.svg")
checks.append(("/favicon.svg", (
    status == 200 and ct.startswith("image/svg+xml")
    and body.lstrip().startswith(b"<svg"))))
status, ct, body = get("/favicon.ico")
checks.append(("/favicon.ico", (
    status == 200 and ct.startswith("image/x-icon")
    and body[:4] == b"\x00\x00\x01\x00")))

ok = True
for name, passed in checks:
    print(("  OK   " if passed else "  FAIL ") + name, flush=True)
    ok = ok and passed
if not ok:
    sys.exit(1)
print("  live: alla efterkontroller gröna", flush=True)
PY
}

echo "== Omstart =="
if command -v systemctl >/dev/null 2>&1 && \
   { systemctl is-active --quiet tailnet-index 2>/dev/null || \
     systemctl is-enabled --quiet tailnet-index 2>/dev/null; }; then
    echo "  systemd system-unit: restartar tailnet-index.service (sudo-grant) …"
    if ! sudo -n systemctl restart tailnet-index.service; then
        echo "FEL: omstart av system-uniten misslyckades — inget stoppat." >&2
        echo "     Förväntas /etc/sudoers.d/tailnet-index-restart:" >&2
        echo "     opencode ALL=(root) NOPASSWD: /usr/bin/systemctl restart tailnet-index.service" >&2
        exit 2
    fi
elif command -v systemctl >/dev/null 2>&1 && \
   { systemctl --user is-active --quiet tailnet-index 2>/dev/null || \
     systemctl --user is-enabled --quiet tailnet-index 2>/dev/null; }; then
    echo "  systemd user-unit: restartar tailnet-index.service …"
    if ! systemctl --user restart tailnet-index.service; then
        echo "FEL: systemctl --user restart misslyckades — kontrollera enheten." >&2
        exit 1
    fi
else
    if port_serves; then
        PID="$(pid_on_port)"
        if [ -z "$PID" ]; then
            echo "FEL: porten $PORT svarar men processen kan inte identifieras (ägare/behörighet)." >&2
            echo "     Inget stoppat. Kör som tjänstens ägare eller via systemd-uniten." >&2
            exit 2
        fi
        if ! pid_owner_matches "$PID"; then
            echo "FEL: panel-processen (pid $PID) ägs av annan användare — inget stoppat." >&2
            echo "     Kör uppdateringen som rätt användare eller starta om via systemd." >&2
            exit 2
        fi
        echo "  manuell instans (pid $PID): skickar SIGTERM …"
        kill -TERM "$PID" 2>/dev/null || true
        for _ in $(seq 1 50); do
            kill -0 "$PID" 2>/dev/null || break
            sleep 0.1
        done
        if kill -0 "$PID" 2>/dev/null; then
            echo "FEL: gammal process (pid $PID) svarade inte på SIGTERM — inget nytt startat." >&2
            exit 1
        fi
        bash "$REPO_DIR/scripts/panel-start.sh"
    else
        echo "  ingen instans svarar på :$PORT — startar ny via panel-start.sh …"
        bash "$REPO_DIR/scripts/panel-start.sh"
    fi
fi

echo "== Efterkontroll (live :$PORT) =="
if ! check_live; then
    echo "EFTERKONTROLL MISSLYCKADES — kontrollera panelen/loggen; nya instansen kör eventuellt i halvfärdigt skick." >&2
    exit 1
fi
echo "Uppdatering klar — panelen kör senaste koden på :$PORT."
