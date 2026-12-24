# tailnet-index

**English** | [Svenska](README.md)

A self-contained control panel for a machine's local services: an index
page with status (green/red dot + uptime), start/stop menus, event
history, setup diagnostics, and an agent context ready to paste in.
Stdlib-only Python, no dependencies, no database. Runs on **Linux, macOS
and Windows**.

The root of your domain becomes an index — not some single app's page.

![The panel in privacy mode — status, start/stop, date chip](docs/screenshots/01-panel-privacy.png)

## Requirements

- **Python 3.8 or newer** — stdlib only, no pip. (Tested on 3.14; no
  3.9+-specific functions are used.)
- **No OS-specific requirement for the core flow.** The panel and
  start/stop (argv + port/process check) run on Linux, macOS and Windows
  without systemd, plist files, or schedulers.
- **systemd (Linux) optional** — service operation with auto-restart. On
  macOS/Windows the panel runs directly; autostart via launchd/Task
  Scheduler is secondary, never a requirement.
- **Tailscale optional** — only needed for the `tailscale` exposure
  backend. `local`, `lan` and `manual` work without it. The binary is
  found automatically (PATH first, then a silent OS fallback).
- `curl` optional — the install script's health check.

## Features

- **Status with uptime** — each service is probed (HTTP GET to loopback,
  5 s cache); green = answering with uptime, red = down with "since".
  Down services stay in the list so they can be started.
- **Start/stop per service** — the `=` menu runs what is registered:
  systemd user unit, its own command (detached, logged) or SIGTERM via
  port. Commands come only from the registry, never from the request.
  `conflicts_with` in the registry refuses a start while a given sister
  is alive — e.g. the rule "only prod or test at the same time".
- **Event history with source labeling** — `start`/`stop` *(panel)*,
  `came up`/`went down` *(measured)*. The menu shows who/what started it
  and the recent events; the 📊 button shows aggregated availability
  (7 days). Raw data is pruned automatically (500 events; heartbeat every
  5 minutes with an age limit).
- **Display modes** — one axis, one mode at a time: 👁 Real · 🙈 Privacy
  (name + category + status; addresses/commands/hostname masked with
  explanatory placeholders) · 🎭 Example 1 (fictional names, same
  services) · 🎭 Example 2 (a wholly fictional world including ports,
  addresses on `example.com` and counts). Masking is done server-side and
  applies to the page, embedded JSON and API — the copy buttons can never
  copy anything that is not rendered.
- **Settings** (`/settings`) — hub gathering the subpages:
  **Teman** (`/theme`), **Sidhuvud** (`/settings/header`; custom name after
  "Tailnet -" with a checkbox to keep the prefix or not, future display
  modes — machine hostname/URL never appears in the header),
  **Visning & länkar** (`/settings/display`), **Server & exponering**
  (`/settings/server`; also `local_port`), **Säkerhet**
  (`/settings/security`; token), **Filer & avancerat**
  (`/settings/advanced`; `registry_file`, `state_dir`, `opencode_state`)
  and **Systeminfo** (`/settings/system`; OS/hardware/hostname/Tailscale
  URL behind its own page, with a privacy toggle on the page and masking of
  sensitive values), plus help (`/setup`) and an "Övrig config" box for
  unknown keys in `config.json`. The button is labelled
  **⚙ Inställningar** (visible in privacy too; changes require real view).
- **Themes** (`/theme`) — subtle mood: season accent + glyph
  (🌸 ☀️ 🍂 ❄️) and special days (Lucia, Midsummer's Eve/Day with the
  moving Friday rule, Christmas Eve, New Year's Eve, May the 4th). Toggle
  per theme, per group, or all; saved to config.json. Themes show only in
  real + privacy mode — the example modes stay clean (invented worlds).
- **Bookmarks** (`/bookmarks`, `/settings/bookmarks`) — custom sections
  with section text and sites in a separate `bookmarks.json` (name, url,
  optional description/image; image can be a URL or a file in
  `bookmarks-assets/`). On/off + how they appear on the main page via
  `bookmarks` in config.json: button (`toggle`), tabs (`tabs`) or hidden
  (`hidden`, reachable via Settings). No bookmark UI appears when the list
  is empty. Example: `bookmarks.example.json`. Import at
  `/settings/bookmarks/import`: Firefox JSON backup, Chromium/Chrome
  Bookmarks and Netscape HTML (Firefox/Chrome/Edge/Safari) — folders become
  sections (nested folders as "A / B"), preview first then merge or replace.
- **Browser icon** — `favicon.svg`/`favicon.ico` (tail on the left + four
  dot nodes on the right), served at `/favicon.svg` and `/favicon.ico`
  and linked in every HTML view (including login/notice).
- **OpenCode status with routes** — `url_state` entries can have `port`
  as a fallback if the panel user cannot read the state file. The panel
  probes local and Tailscale separately and shows e.g. "Lokal uppe ·
  Tailscale nere".
- **Setup & diagnostics** (`/setup`) — self-diagnosis of the drift
  requirements with green/red + fix buttons for what works at user level.
  The commands behind the buttons are visible in the button title.
- **Agent context** (`/api/context`) — a curated markdown card (service
  table, conventions, status, limits) to paste into an AI agent instead
  of sharing the whole configuration. Structure and commands — never
  secrets.
- **Log view** — "Show log" per service: journal for systemd units, file
  for panel-started services.

## Using the panel

Open `http://127.0.0.1:<local_port>/` (default 4430). The page is
server-rendered — no JavaScript is needed for the core flow.

**Reading status.** Each service is a card with a color dot:
- 🟢 **up** — the service answers an HTTP probe to loopback; uptime is
  shown (e.g. "up · 1 d 1 h").
- 🔴 **down** — the probe failed; "down · since <time>" is shown. Down
  services stay in the list so they can be restarted from the panel.

**Start/stop.** The `=` button on a card opens the menu with what is
registered for the service: systemd unit, its own start/stop command
(detached, logged) or SIGTERM via port. Commands always come from the
registry, never from the request. `conflicts_with` refuses a start while
a given sister is alive (e.g. "only prod or test at the same time").

**How a project is served.** The `i` button shows the exposure backend
(tailscale serve / local / LAN / manual) and the URL behind the service.

**Display modes.** The 👁 button switches mode (one at a time, cookies):
- **Real** — full detail: hostname, addresses, commands.
- **Privacy** — name + category + status; addresses/commands/hostname
  masked with explanatory placeholders. Start/stop is denied in this mode.
- **Example 1 / 2** — fictional names and worlds (example.com, invented
  ports). All content is invented — suitable for screenshots and sharing
  without leakage.

![Example 2 mode — all content is invented](docs/screenshots/02-panel-example.png)

**Settings.** The ⚙ button (or the footer link) opens `/settings` — a
hub with the cards **Teman** (`/theme`), **Visning & länkar`
(`/settings/display`: date chip + new tab) and **Server & exponering**
(`/settings/server`: exposure, hostname, LAN IP), plus `/setup` and an
"Övrig config (redigeras i config.json)" box for settings not yet editable
in the web UI. Forms save via `/api/settings`.

**Tool row.** ⧉ Copy list (as text), 📊 History (7 days of availability
+ events with source labeling), ⇅ Order (drag up/down with mouse or
  touch/grip, saved), 👁 View
(switch mode).

![The theme page — seasons, special days and date chip](docs/screenshots/03-theme.png)

**Setup & diagnostics.** The `/setup` page shows self-diagnosis of the
drift requirements (systemd, linger, serve root, log directory) with
green/red + fix buttons for what works at user level. The commands behind
the buttons are visible in the button title. In the screenshot, paths/
addresses are censored (public repo).

![Setup & diagnostics — self-diagnosis (paths/addresses censored)](docs/screenshots/04-setup.png)

## Quick start

### With the install script

```bash
bash scripts/install.sh          # + --linger for start at boot
```

The script is non-destructive: it copies `config.example.json` →
`config.json` and `registry.example.json` → `registry.json` **only if
they do not already exist**, generates the systemd unit with absolute
paths (a previous unit is backed up as `tailnet-index.service.bak`),
activates the service and verifies `/healthz` on the configured port. If
you want to control the settings first: copy the examples, edit, then run
the script — existing `config.json`/`registry.json` are not overwritten.

### Script route (without systemd)

The alternative when the systemd user session is missing or not working
(e.g. broken `/run/user`):

```bash
bash scripts/autostart.sh            # cron @reboot → scripts/panel-start.sh
bash scripts/autostart.sh --xdg      # XDG autostart (desktop login)
bash scripts/autostart.sh --status   # what is installed + panel health
bash scripts/autostart.sh --remove   # uninstall
```

`panel-start.sh` is idempotent: it health-checks `/healthz` before start
and never starts a second instance (neither systemd, script, nor manual).
`autostart.sh` refuses the default install when the systemd unit is
`enabled` — both routes would grab the port at boot; `--force` overrides.

The routes are alternatives, not additions: systemd gives auto-restart on
error (`Restart=on-failure`), the script route gives boot start without
systemd. tailscaled is a system service and is always started by the
system's systemd.

### Controlled update

After each change to the panel — run the controlled update (no
half-finished deploy):

```bash
bash scripts/update.sh           # checks → restart → post-check
bash scripts/update.sh --check   # checks only, touches no service
```

`update.sh` refuses to touch the live panel if any gate fails. The
built-in self-test (`python3 tailnet-index.py --self-test`) starts an
isolated candidate on its own port with a temp config/state and exercises
`/healthz`, the start page (including mobile CSS and favicon links),
`/settings` (hub), `/settings/display`, `/settings/server`,
`/settings/security`, `/settings/advanced`, `/settings/header`,
`/settings/system`, `/theme` (themes), `/favicon.svg`/`.ico` and
`/api/settings` + `/api/theme` persistence. Then the unit tests run. Only when everything
is green is the service restarted (systemd unit if present, otherwise the
manual process on the configured port — it must be owned by you; otherwise
everything aborts without stopping anything) and the live version is
post-checked against the same requirements.

### Manually

1. `cp config.example.json config.json` and edit (see below).
2. `cp registry.example.json registry.json` and fill in your services.
3. Create `~/.config/systemd/user/tailnet-index.service`:

   ```ini
   [Unit]
   Description=Tailnet-index — control panel for the machine's services
   After=network-online.target
   StartLimitIntervalSec=120
   StartLimitBurst=3

   [Service]
   Type=simple
   ExecStart=/usr/bin/env python3 /absolute/path/tailnet-index.py
   Restart=on-failure
   RestartSec=3

   [Install]
   WantedBy=default.target
   ```

   (Template: `tailnet-index.service` in the repo. Write **no port
   argument** in ExecStart — `local_port` in config.json is the single
   source of truth.)
4. `systemctl --user daemon-reload && systemctl --user enable --now tailnet-index`
5. Start at boot: `loginctl enable-linger $USER`
6. Open `http://127.0.0.1:4430/` (or your `local_port`) and check
   `/setup`.

### macOS and Windows

The panel and the core flow (start/stop via argv + port/process check)
run directly — no systemd, no plist, no scheduler required:

```bash
python3 tailnet-index.py     # macOS
python tailnet-index.py      # Windows
```

Open `http://127.0.0.1:4430/`. Tailscale is fetched automatically (PATH +
silent app fallback on both platforms). Start/stop control uses the same
argv + port check as on Linux — the primary path on every OS.

Autostart is optional and secondary (never required for the core flow):
- **macOS:** a launchd LaunchAgent in `~/Library/LaunchAgents/` with
  `ProgramArguments` + `RunAtLoad`.
- **Windows:** Task Scheduler (`schtasks /Create /TN "TailnetIndex"
  /TR "python C:\path\tailnet-index.py" /SC ONLOGON /F`) or the Start-up
  folder.

The bash scripts (`install.sh`, `autostart.sh`) are Linux/macOS routes
(bash + cron/systemd); on Windows, use manual start or Task Scheduler
above. A Python installer for Windows drift is a future step.

Tests: `python3 -m unittest discover -s tests`

## Configuration

### config.json

All keys are optional (defaults apply).

| Key | Default | Meaning |
|---|---|---|
| `exposure` | `tailscale` | how external URLs are computed — see backends below |
| `hostname` | `""` | external hostname; empty = derived from serve status (tailscale mode) or `localhost` |
| `local_port` | `4430` | the panel's own listen port |
| `state_dir` | `~/.local/state/tailnet-index` | events, logs and state |
| `opencode_state` | `~/.local/state/opencode/service.json` | default state file for entries with `url_state`; `~` expands as the panel user — use an absolute path if the file belongs to another user |
| `lan_ip` | `""` | LAN IP for the `lan` backend; empty = auto-detected |
| `token` | `""` | optional token — see security model |
| `registry_file` | `registry.json` | path to the registry; relative = next to the panel |
| `themes` | `{"disabled": [], "show_date": true}` | theme settings — written via the `/theme` page, not by hand |
| `open_new_tab` | `true` | open service links in a new tab — set (and written) via `/settings/display` |
| `header_name` | `""` | custom name in header/tab (empty = Tailnet) — `/settings/header` or the ✎ button |
| `header_mode` | `name` | header display mode; provider hook for future modes (e.g. quote/help) |
| `header_keep_prefix` | `true` | show `Tailnet - Name` (true) or just `Name` (false) |
| `bookmarks` | `{"enabled": true, "nav": "toggle"}` | bookmark feature on/off + main-page surface (`toggle`/`tabs`/`hidden`) — written via `/settings/bookmarks` |

The web UI changes `exposure`, `hostname`, `lan_ip`, `local_port`,
`token`, `registry_file`, `state_dir`, `opencode_state`,
`themes.show_date`, `open_new_tab`, `header_name` and `header_mode`
via `/settings` subpages, and themes via `/theme`. `local_port` takes
effect on the next panel restart. Machine hostname/Tailscale URL never
appears in the header — only on `/settings/system`.

Advanced: `TAILNET_INDEX_CONFIG` and `TAILNET_INDEX_REGISTRY` override the
paths (used by the tests).

### registry.json — loopback vs direct

Two kinds of entries; the choice determines how the panel reaches the
service:

- **`registry` — loopback services.** The service listens on loopback or
  sits behind a proxy. The panel probes `127.0.0.1:<port>`; exposure
  outward is handled by the exposure backend (tailscale serve, LAN,
  manual proxy). Fields: `name`, `kind`, `desc` + control `unit` *or*
  `start`/`stop` *or* `stop_port`; optional `repo`, `cwd`, `note`,
  `conflicts_with`.
- **`direct` — services that bind `0.0.0.0`/tailnet IP themselves.**
  Reached directly outward — no serve entry on the same port (would give
  EADDRINUSE in the service). Same fields + `port` (or `url_state` for a
  URL read live from a state file with `url` + `pid`); `scheme` if not
  http; per-entry `url` always overrides the computed URL. A `url_state`
  entry also has its `url` (`http://127.0.0.1:<port>`) translated to the
  exposure backend's URL (Tailscale/Local/LAN), and its dynamic port is
  not listed as an unknown serve entry.

Short example (full: `registry.example.json`):

```json
{
  "registry": {
    "5000": {
      "name": "My web app", "kind": "Web app",
      "desc": "Loopback service behind a proxy",
      "unit": "my-webapp.service"
    }
  },
  "direct": {
    "my-api": {
      "name": "My API", "kind": "API service",
      "desc": "Binds 0.0.0.0 itself",
      "port": 8200, "unit": "my-api.service"
    }
  },
  "self_ports": [443, 4430]
}
```

`self_ports` — the ports the panel itself uses (the panel's `local_port`
and the serve root 443) and are excluded from the entry list, so the
panel does not manage itself.

URL labels: an entry reachable in more than one way shows clickable
labels at the far right of the status line (`uppe`) — `Tailscale`,
`Local` (and `LAN` in lan mode) — each linking to its own URL. The main
link (the service name) defaults to the Tailscale URL when that route
exists.

The start/stop controls: `unit` = `systemctl --user start/stop`;
`start`/`stop` = argv array (executable with absolute path, no shell);
`stop_port` = SIGTERM to the process on the port. `cwd` and `repo` may
contain `~` (expanded).

## Exposure backends

| Backend | URL per service | Tailscale-specific rows in /setup |
|---|---|---|
| `tailscale` | `https://<ts-hostname>:<port>/` | shown (serve root, serve entries) |
| `local` | `http://127.0.0.1:<port>/` | skipped |
| `lan` | `http://<lan_ip>:<port>/` (auto-detected if `lan_ip` empty) | skipped |
| `manual` | per-entry `url` (nginx, caddy, tunnel — the panel does not need to know) | skipped |

The rule behind it: a loopback service needs a proxy to be reached
outward; a service that binds `0.0.0.0` is already reached directly — a
proxy entry on the same port gives `EADDRINUSE` in the service. The panel
follows this rule automatically.

## Security model

- The panel is **not login-controlled** in the default mode — it is built
  to sit behind a perimeter (VPN/tailnet) and is controlled via
  same-origin posts. Set `token` in config.json if the panel should sit
  more openly: `/login?token=…` sets a cookie, `X-Panel-Token` or
  `Authorization: Bearer` work for API calls.
- Start/stop requires display mode **real** — in privacy/example modes
  actions are denied.
- Agent context and logs are real view only.
- The card contains structure and commands, never passwords — secrets
  should live in each service's own configuration.

## Operation

- **Two permanent routes:** systemd user unit (recommended —
  `scripts/install.sh`; auto-restart on error) or script starter
  (`scripts/autostart.sh` → cron @reboot/XDG autostart — boot without
  systemd). Both use the idempotent `scripts/panel-start.sh`.
- systemd route: start at boot requires linger
  (`loginctl enable-linger $USER`).
- Health: `curl http://127.0.0.1:<local_port>/healthz` → `ok` (the port
  comes from config.json; healthz is open even with a token set).
- **Update:** `bash scripts/update.sh` (checks → restart → post-check);
  `--check` runs only the checks without touching the service. Built-in
  self-test: `python3 tailnet-index.py --self-test`.
- Panel-started services log to `<state_dir>/logs/<id>.log`; systemd
  units are journalled (`journalctl --user -u <unit>`).
- Changes in `registry.json` are read on panel restart.
- Events and heartbeat: `<state_dir>/events.jsonl` and `samples.jsonl`
  (pruned to 500/5000 entries).

## Troubleshooting

- **The panel does not start:** `systemctl --user status tailnet-index`
  and `journalctl --user -u tailnet-index -n 30`. Check that ExecStart
  points to the absolute path to `tailnet-index.py` and the right python3.
- **Not reachable via the ts.net address:** `/setup` → the "Serve entry
  for the root" row → the fix button (`tailscale serve --bg --https=443 …`).
- **The service dies at boot:** linger is missing —
  `loginctl enable-linger $USER`.
- **Banner "registry missing/broken":** `registry.json` is gone or
  invalid JSON — compare against `registry.example.json`.
- **Port 4430 in use:** set `local_port` in config.json and make sure the
  unit does not send a port argument (config.json applies).
- **Token set and forgotten:** reset `token` in config.json and restart —
  there is no recovery deliberately.
- **Service shows red but is running:** the panel probes
  `127.0.0.1:<port>` — if the service binds another interface/port, set
  `port`/`url` in the registry.

## License

MPL-2.0.