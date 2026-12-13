# tailnet-index

En självständig kontrollpanel för en maskins lokala tjänster: indexsida
med status (grön/röd punkt + upptid), start/stopp-menyer, händelsehistorik,
setup-diagnos och en agentkontext klar att klistra in. Stdlib-bara Python,
inga beroenden, ingen databas.

Roten på din domän blir ett index — inte någon enskild apps sida.

## Funktioner

- **Status med upptid** — varje tjänst probas (HTTP GET mot loopback,
  5 s-cache); grön = svarar med upptid, röd = nere med "sedan". Nere-
  tjänster stannar i listan så att de kan startas.
- **Start/stopp per tjänst** — `=`-menyn kör det som är registrerat:
  systemd user-unit, eget kommando (fristående, loggat) eller SIGTERM via
  port. Kommandona kommer endast från registret, aldrig från anropet.
- **Händelsehistorik med källmärkning** — `start`/`stopp` *(panelen)*,
  `blev uppe`/`blev nere` *(mätt)*. Menyn visar vem/vad som startade och
  de senaste händelserna; 📊-knappen visar samlad tillgänglighet (7
  dagar). Rådata prunas automatiskt (500 händelser; hjärtslag var 5:e
  minut med åldersgräns).
- **Visningslägen** — en axel, ett läge i taget: 👁 Riktig · 🙈 Privacy
  (namn + kategori + status; adresser/kommandon/hostname maskade med
  förklarande platshållare) · 🎭 Exempel 1 (fiktiva namn, samma
  tjänster) · 🎭 Exempel 2 (helt fiktiv värld inklusive portar, adresser
  på `example.com` och antal). Maskningen görs på servern och gäller
  sidan, inbäddad JSON och API — kopieringsknapparna kan aldrig kopiera
  något som inte renderas.
- **Setup & diagnos** (`/setup`) — självdiagnos av driftkraven med
  grön/röd + fix-knappar för det som går på användarnivå. Kommandona
  bakom knapparna är synliga i knapptiteln.
- **Agentkontext** (`/api/context`) — ett kuraterat markdown-kort
  (tjänstetabell, konventioner, status, gränser) att klistra in i en AI-
  agent i stället för att dela hela konfigurationen. Struktur och
  kommandon — aldrig hemligheter.
- **Loggvy** — "Visa logg" per tjänst: journal för systemd-units,
  fil för panelstartade tjänster.

## Kom igång

1. `cp config.example.json config.json` och redigera (se nedan).
2. `cp registry.example.json registry.json` och fyll i dina tjänster.
3. `cp tailnet-index.service ~/.config/systemd/user/ && systemctl --user
   daemon-reload && systemctl --user enable --now tailnet-index`
4. Start vid boot: `loginctl enable-linger $USER`
5. Öppna `http://127.0.0.1:4430/` och kontrollera `/setup`.

Tester: `python3 -m unittest discover -s tests`

## Konfiguration

`config.json`:

| Nyckel | Betydelse |
|---|---|
| `exposure` | `tailscale` · `local` · `lan` · `manual` — avgör hur externa URL:er beräknas |
| `hostname` | externt hostname (tomt = härleds ur serve-status i tailscale-läget) |
| `local_port` | panelens egen lyssnarport (default 4430) |
| `state_dir` | var händelser/loggar/state bor (default `~/.local/state/tailnet-index`) |
| `token` | valfri — sätts den krävs den för allt utom `/healthz` |
| `registry_file` | sökväg till registret (default `registry.json` vid panelen) |

`registry.json` (schema och exempel: `registry.example.json`):

- `registry` — loopback-tjänster (typiskt exponerade via en proxy):
  `name`, `kind`, `desc` samt kontroll: `unit` **eller** `start`/`stop`
  **eller** `stop_port`; valfritt `repo`, `cwd`, `note`.
- `direct` — tjänster som binder `0.0.0.0`/offentligt IP själva: samma
  fält + `port` (eller `url_state` för URL som läses live ur en annan
  tjänsts state-fil); `scheme` om inte http; per-post `url` överrider
  alltid.

## Exponeringsbackends

| Backend | URL per tjänst | Tailscale-specifika rader i /setup |
|---|---|---|
| `tailscale` | `https://<ts-hostname>:<port>/` | visas (serve-root, serve-poster) |
| `local` | `http://127.0.0.1:<port>/` | hoppas över |
| `lan` | `http://<lan-ip>:<port>/` | hoppas över |
| `manual` | per-post `url` (nginx, caddy, tunnel — panelen behöver inte veta) | hoppas över |

Regeln bakom: en loopback-tjänst behöver en proxy för att nås utåt; en
tjänst som binder `0.0.0.0` nås redan direkt — en proxy-post på samma
port ger `EADDRINUSE` i tjänsten. Panelen följer den regeln
automatiskt.

## Säkerhetsmodell

- Panelen **styrs inte av inloggning** i defaultläget — den är byggd
  för att ligga bakom en perimeter (VPN/tailnet) och kontrolleras
  via same-origin-postningar. Sätt `token` i config.json om panelen
  ska ligga öppnare: `/login?token=…` sätter cookie, `X-Panel-Token`
  eller `Authorization: Bearer` fungerar för API-anrop.
- Start/stopp kräver visningsläget **riktig** — i privacy/exempel-lägen
  nekas åtgärder.
- Agentkontext och loggar är endast riktig visning.
- Kortet innehåller struktur och kommandon, aldrig lösenord —
  hemligheter ska ligga i respektive tjänsts egen konfiguration.

## Drift

- systemd user-unit; start vid boot kräver linger
  (`loginctl enable-linger $USER`).
- Hälsa: `curl http://127.0.0.1:4430/healthz` → `ok`.
- Panelstartade tjänster loggar till `<state_dir>/logs/<id>.log`.
- Ändringar i `registry.json` läses om vid omstart av panelen.

## Licens

MPL-2.0.
