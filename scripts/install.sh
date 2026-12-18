#!/usr/bin/env bash
# AVVECKLAD för drift (2026-12-18): tjänsten körs som SYSTEM-unit
# (tailnet-index-system.service → /etc/systemd/system/tailnet-index.service).
# Detta skript installerar user-unit under $HOME — används inte i drift.
#
# Icke-destruktiv installation av tailnet-index:
# - kopierar config.example.json → config.json och registry.example.json →
#   registry.json bara om de inte redan finns
# - genererar systemd user-uniten med absoluta sökvägar (befintlig unit
#   backupas som tailnet-index.service.bak)
# - aktiverar och startar tjänsten
# - verifierar /healthz på konfigurerad port
# Användning: bash scripts/install.sh [--linger]
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="$UNIT_DIR/tailnet-index.service"
WITH_LINGER=0
if [ "${1:-}" = "--linger" ]; then WITH_LINGER=1; fi

# --- Förutsättningar ---
PY="$(command -v python3 || true)"
if [ -z "$PY" ]; then
    echo "Fel: python3 finns inte i PATH." >&2
    exit 1
fi
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)'; then
    echo "Fel: Python 3.8 eller nyare krävs (hittades: $("$PY" --version 2>&1))." >&2
    exit 1
fi

# --- Konfig och register: kopiera bara om de inte finns ---
copy_if_missing() {
    if [ -e "$2" ]; then
        echo "  $2 finns redan — lämnas orört."
    else
        cp "$1" "$2"
        echo "  Skapade $2 av $(basename "$1")."
    fi
}
echo "Konfig och register:"
copy_if_missing "$REPO_DIR/config.example.json" "$REPO_DIR/config.json"
copy_if_missing "$REPO_DIR/registry.example.json" "$REPO_DIR/registry.json"

if ! "$PY" -c 'import json, sys; json.load(open(sys.argv[1], encoding="utf-8"))' \
        "$REPO_DIR/config.json"; then
    echo "Fel: config.json är inte giltig JSON." >&2
    exit 1
fi

cfg_get() {
    "$PY" -c 'import json, sys; d = json.load(open(sys.argv[1], encoding="utf-8")); print(d.get(sys.argv[2], sys.argv[3]))' \
        "$REPO_DIR/config.json" "$1" "$2"
}
PORT="$(cfg_get local_port 4430)"
EXPOSURE="$(cfg_get exposure tailscale)"

# --- systemd user-unit (absoluta sökvägar; ExecStart dubbelciterad för rymder enligt
#     systemd.syntax(7); WorkingDirectory utelämnad — panelen löser config/registry
#     via __file__, så cwd är irrelevent; befintlig backupas) ---
echo "Systemd-unit:"
mkdir -p "$UNIT_DIR"
if [ -e "$UNIT" ]; then
    cp "$UNIT" "$UNIT.bak"
    echo "  Backupade befintlig unit till $UNIT.bak"
fi
cat > "$UNIT" <<EOF
[Unit]
Description=Tailnet-index — kontrollpanel för maskinens tjänster
After=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=3

[Service]
Type=simple
ExecStart="$PY" "$REPO_DIR/tailnet-index.py"
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
echo "  Genererade $UNIT (ExecStart dubbelciterad — rymd-säkra sökvägar)."

# Förkontroll: svarar något redan på porten får enheten inte binda
# (EADDRINUSE → Restart=on-failure → start-limit → tjänsten dör). Undantag:
# uniten kör redan (install.sh omkörs) — restart nedan hanterar det.
port_serves() {
    "$PY" - "$PORT" <<'EOF'
import sys, urllib.request
try:
    urllib.request.urlopen("http://127.0.0.1:{}/healthz".format(sys.argv[1]),
                           timeout=2).read()
except Exception:
    sys.exit(1)
EOF
}
if ! systemctl --user is-active --quiet tailnet-index && port_serves; then
    echo "  Fel: något svarar redan på 127.0.0.1:$PORT — enheten kan inte binda" >&2
    echo "  medan en annan instans lyssnar. Stoppa den först" >&2
    echo "  (hitta processen: ss -tlnp | grep ':$PORT')." >&2
    exit 1
fi

systemctl --user daemon-reload
systemctl --user enable tailnet-index
systemctl --user restart tailnet-index
echo "  Tjänsten aktiverad och (om)startad."

if [ "$WITH_LINGER" = "1" ]; then
    loginctl enable-linger "$USER"
    echo "  Linger aktiverat — tjänsten startar vid boot."
else
    echo "  Tips: för start vid boot, kör 'loginctl enable-linger $USER' (eller kört med --linger)."
fi

# --- Hälsokontroll på konfigurerad port ---
if command -v curl >/dev/null 2>&1; then
    echo "Hälsokontroll (127.0.0.1:$PORT/healthz):"
    if curl -fsS --retry 10 --retry-connrefused --retry-delay 1 \
            "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
        echo "  /healthz OK — panelen kör på http://127.0.0.1:$PORT/"
    else
        echo "  /healthz svarade inte — kontrollera: systemctl --user status tailnet-index" >&2
        exit 1
    fi
else
    echo "  (curl saknas — hälsokontroll hoppar över)"
fi

if [ "$EXPOSURE" = "tailscale" ]; then
    echo ""
    echo "Tailscale-läge: öppna /setup och kontrollera raden 'Serve-post för"
    echo "roten (443)' — sidan har en fix-knapp om posten saknas."
fi

echo ""
echo "Klart. Nästa steg:"
echo "  1. Redigera $REPO_DIR/config.json och $REPO_DIR/registry.json vid behov"
echo "  2. Öppna http://127.0.0.1:$PORT/ och kontrollera /setup"