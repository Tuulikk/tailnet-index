#!/usr/bin/env bash
# Script-väg för permanent drift — knyper scripts/panel-start.sh till OS:
#   default:    cron @reboot (fungerar vid boot UTAN inloggning, UTAN root)
#   --xdg:      XDG-autostart (~/.config/autostart/tailnet-index.desktop,
#               desktop-inloggning)
#   --remove:   ta bort cron-post + desktop-fil
#   --status:   visa vad som är installerat + panelens hälsa
#   --dry-run:  visa planen, rör inget
#   --force:    installera trots att systemd-uniten är enabled
#
# Varför neka default när systemd-uniten är enabled: vid boot kapar båda
# vägarna om porten — systemd startar enheten, cron kör panel-start.sh.
# panel-start.sh är idempotent (hälsokoll) så cron dubbelstartar inte om
# systemd hunnit upp, men omvänt ordning får systemd att faila med
# EADDRINUSE. En väg i taget; systemd föredras (auto-restart vid fel).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STARTER="$REPO_DIR/scripts/panel-start.sh"
MARKER="# tailnet-index-autostart"
CRON_LINE="@reboot $STARTER >> $HOME/.local/state/tailnet-index/logs/autostart.log 2>&1 $MARKER"
DESKTOP="$HOME/.config/autostart/tailnet-index.desktop"

MODE="install"
WANT_XDG=0
FORCE=0
for arg in "$@"; do
    case "$arg" in
        --xdg)      WANT_XDG=1 ;;
        --remove)   MODE="remove" ;;
        --status)   MODE="status" ;;
        --dry-run)  MODE="dry-run" ;;
        --force)    FORCE=1 ;;
        --cron)     WANT_XDG=0 ;;
        -h|--help)
            sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "Okänd flagga: $arg (se --help)" >&2; exit 1 ;;
    esac
done

systemd_enabled() { systemctl --user is-enabled tailnet-index >/dev/null 2>&1; }

panel_health() {
    command -v curl >/dev/null 2>&1 && \
        curl -fsS --max-time 2 "http://127.0.0.1:4430/healthz" >/dev/null 2>&1
}

# --- status ---
if [ "$MODE" = "status" ]; then
    echo "systemd-unit:   $(systemctl --user is-enabled tailnet-index 2>/dev/null || echo 'ej installerad')"
    echo "systemd-aktiv:  $(systemctl --user is-active  tailnet-index 2>/dev/null || echo '—')"
    if crontab -l 2>/dev/null | grep -qF -- "$MARKER"; then
        echo "cron @reboot: installerad"
    else
        echo "cron @reboot: ej installerad"
    fi
    if [ -f "$DESKTOP" ]; then
        echo "XDG-autostart: $DESKTOP"
    else
        echo "XDG-autostart: ej installerad"
    fi
    if panel_health; then
        echo "panel:        svarar på http://127.0.0.1:4430/healthz"
    else
        echo "panel:        svarar inte"
    fi
    exit 0
fi

# --- remove ---
if [ "$MODE" = "remove" ]; then
    cur="$(crontab -l 2>/dev/null || true)"
    if printf '%s\n' "$cur" | grep -qF -- "$MARKER"; then
        printf '%s\n' "$cur" | grep -vF -- "$MARKER" | crontab -
        echo "Borttagen: cron @reboot-post."
    else
        echo "Ingen cron-post att ta bort."
    fi
    if [ -f "$DESKTOP" ]; then
        rm -f "$DESKTOP"
        echo "Borttagen: $DESKTOP"
    else
        echo "Ingen desktop-fil att ta bort."
    fi
    exit 0
fi

# --- konfliktdetektion (install/dry-run) ---
CONFLICT=0
if systemd_enabled && [ "$FORCE" != 1 ]; then
    CONFLICT=1
fi

if [ "$MODE" = "dry-run" ]; then
    echo "Plan (inget skrivs):"
    echo "  cron @reboot-post:  $CRON_LINE"
    echo "  XDG-fil:            $DESKTOP"
    if [ "$WANT_XDG" = 1 ]; then
        echo "  flagga --xdg aktiv: desktop-fil + cron-post skrivs"
    else
        echo "  läge cron (default): cron-post skrivs"
    fi
    if [ "$CONFLICT" = 1 ]; then
        echo "  VARNING: systemd-unit tailnet-index är enabled — install nekas"
        echo "           utan --force (båda vägarna kapar om porten vid boot)."
    fi
    exit 0
fi

# --- install ---
if [ "$CONFLICT" = 1 ]; then
    echo "Nekar: systemd-unit tailnet-index är enabled — då äger systemd boot." >&2
    echo "Script-vägen är alternativet NÄR systemd user-session inte finns/funkar." >&2
    echo "Vill du ändå ha båda (risk: portkap vid boot), kör med --force." >&2
    exit 1
fi

if [ "$WANT_XDG" = 1 ]; then
    mkdir -p "$HOME/.config/autostart"
    cat > "$DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Name=Tailnet-index
Comment=Kontrollpanel för maskinens tjänster
Exec=$STARTER
X-GNOME-Autostart-enabled=true
EOF
    echo "Installerad: XDG-autostart $DESKTOP"
else
    cur="$(crontab -l 2>/dev/null || true)"
    if printf '%s\n' "$cur" | grep -qF -- "$MARKER"; then
        echo "cron-post finns redan — lämnas orört."
    else
        mkdir -p "$HOME/.local/state/tailnet-index/logs"
        { [ -n "$cur" ] && printf '%s\n' "$cur"; printf '%s\n' "$CRON_LINE"; } | crontab -
        echo "Installerad: cron @reboot → panel-start.sh (idempotent hälsokoll)."
    fi
fi
echo "Nästa steg: kontrollera med scripts/autostart.sh --status"