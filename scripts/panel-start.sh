#!/usr/bin/env bash
# Idempotent start av tailnet-index — börjar inte en till instans om något
# redan lyssnar på konfigurerad port (hälsokoll före start + after-start).
# Används av scripts/autostart.sh (cron @reboot / XDG-autostart) och för
# manuell start. systemd-vägen: kör scripts/install.sh i stället — då äger
# systemd återstarter, inte detta skript.
#
# Konventioner:
#   TAILNET_INDEX_CONFIG  överrider config.json-sökväg (dokumenterad testkonvention)
#   port                  local_port i config.json (default 4430) — enda sanningskällan
#   loggar                <state_dir>/logs/panel-stderr.log
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$(command -v python3 || true)"
if [ -z "$PY" ]; then
    echo "Fel: python3 finns inte i PATH." >&2
    exit 1
fi

CFG="${TAILNET_INDEX_CONFIG:-$REPO_DIR/config.json}"

read_cfg() {
    "$PY" - "$CFG" "$1" "$2" <<'EOF'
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
EOF
}

PORT="$(read_cfg local_port 4430)"
STATE_DIR="$(read_cfg state_dir "$HOME/.local/state/tailnet-index")"

healthz() {
    "$PY" - "$PORT" <<'EOF'
import sys, urllib.request
try:
    urllib.request.urlopen(
        "http://127.0.0.1:{}/healthz".format(sys.argv[1]), timeout=2).read()
except Exception:
    sys.exit(1)
EOF
}

if healthz; then
    echo "tailnet-index svarar redan på 127.0.0.1:$PORT — ingen ny instans startas."
    exit 0
fi

LOG_DIR="$STATE_DIR/logs"
mkdir -p "$LOG_DIR"
setsid nohup "$PY" "$REPO_DIR/tailnet-index.py" \
    >> "$LOG_DIR/panel-stderr.log" 2>&1 < /dev/null &

for _ in $(seq 1 10); do
    sleep 1
    if healthz; then
        echo "tailnet-index körs på http://127.0.0.1:$PORT/"
        exit 0
    fi
done

echo "Fel: tailnet-index svarade inte efter 10 s — se $LOG_DIR/panel-stderr.log" >&2
exit 1