# tailnet-index

[English](README.en.md) | **Svenska**

En självständig kontrollpanel för en maskins lokala tjänster: indexsida
med status (grön/röd punkt + upptid), start/stopp-menyer, händelsehistorik,
setup-diagnos och en agentkontext klar att klistra in. Stdlib-bara Python,
inga beroenden, ingen databas. Kör på **Linux, macOS och Windows**.

Roten på din domän blir ett index — inte någon enskild apps sida.

![Panelen i privacy-läge — status, start/stopp, datumchip](docs/screenshots/01-panel-privacy.png)

## Krav

- **Python 3.8 eller nyare** — stdlib bara, inget pip. (Koden testas på
  3.14; inga 3.9+-specifika funktioner används.)
- **Inget OS-specifikt krav för grundflödet.** Panelen och start/stopp
  (argv + port-/processkoll) kör på Linux, macOS och Windows utan
  systemd, plist-filer eller schemaläggare.
- **systemd (Linux) valfritt** — drift som tjänst med auto-restart. På
  macOS/Windows körs panelen direkt; autostart via launchd/Task Scheduler
  är sekundärt, aldrig ett krav.
- **Tailscale valfritt** — behövs bara för exponeringsbackendet
  `tailscale`. `local`, `lan` och `manual` fungerar utan. Binären hittas
  automatiskt (PATH först, sedan tyst OS-fallback).
- `curl` valfritt — installskriptets hälsokontroll.

## Funktioner

- **Status med upptid** — varje tjänst probas (HTTP GET mot loopback,
  5 s-cache); grön = svarar med upptid, röd = nere med "sedan". Nere-
  tjänster stannar i listan så att de kan startas.
- **Start/stopp per tjänst** — `=`-menyn kör det som är registrerat:
  systemd user-unit, eget kommando (fristående, loggat) eller SIGTERM via
  port. Kommandona kommer endast från registret, aldrig från anropet.
  `conflicts_with` i registret vägrar start medan en angiven syster
  lever — t.ex. regeln "bara prod eller test samtidigt".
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
- **Inställningar** (`/settings`) — hubb som samlar undersidorna:
  **Teman** (`/theme`), **Sidhuvud** (`/settings/header`; eget namn/
  framtida visningslägen — maskinens hostname/URL visas aldrig i rubriken),
  **Visning & länkar** (`/settings/display`), **Server & exponering**
  (`/settings/server`; även `local_port`), **Säkerhet**
  (`/settings/security`; token), **Filer & avancerat**
  (`/settings/advanced`; `registry_file`, `state_dir`, `opencode_state`)
  och **Systeminfo** (`/settings/system`; OS/hårdvara/hostname/Tailscale-URL
  bakom egen sida, med privacy-växlare på sidan och maskering av känsliga
  värden), plus hjälp (`/setup`) och en övrig config-ruta för okända nycklar
  i `config.json`. Knappen heter **⚙ Inställningar** (synlig även i
  privacy; ändringar kräver riktig visning).
- **Teman** (`/theme`) — subtil stämning: säsong-ackcent + glyph
  (🌸 ☀️ 🍂 ❄️) och särdagar (Lucia, midsommarafton/dag med flyttande
  fredagsregel, julafton, nyårsafton, May the 4th). Toggla per tema, per
  grupp eller alla; sparas till config.json. Teman visas bara i riktig +
  privacy-läge — exempel-lägena förblir rent (inbillade världar).
- **Bokmärken** (`/bookmarks`, `/settings/bookmarks`) — egna sektioner
  med sektionstext och sajter i en egen `bookmarks.json` (namn, url,
  valfri beskrivning/bild; bild kan vara URL eller fil i
  `bookmarks-assets/`). På/av + visning på huvudsidan via `bookmarks` i
  config.json: knapp (`toggle`), flikar (`tabs`) eller helt dold
  (`hidden`, nås via Inställningar). Inget bokmärkes-UI syns om listan är
  tom. Exempel: `bookmarks.example.json`. Import via
  `/settings/bookmarks/import`: Firefox JSON-backup, Chromium/Chrome
  Bookmarks och Netscape-HTML (Firefox/Chrome/Edge/Safari) — mappar blir
  sektioner (djupa mappar som "A / B"), förhandsgranska och välj lägg
  till eller ersätt.
- **Webbläsarikon** — `favicon.svg`/`favicon.ico` (svans till vänster +
  fyra punktnoder till höger), serveras på `/favicon.svg` och
  `/favicon.ico` och länkas i alla HTML-vyer (även login/notice).
- **OpenCode-status med vägar** — `url_state`-poster kan ha `port` som
  fallback om state-filen inte kan läsas av panelanvändaren. Panelen probar
  lokal och Tailscale separat och visar t.ex. "Lokal uppe · Tailscale nere".
- **Setup & diagnos** (`/setup`) — självdiagnos av driftkraven med
  grön/röd + fix-knappar för det som går på användarnivå. Kommandona
  bakom knapparna är synliga i knapptiteln.
- **Agentkontext** (`/api/context`) — ett kuraterat markdown-kort
  (tjänstetabell, konventioner, status, gränser) att klistra in i en AI-
  agent i stället för att dela hela konfigurationen. Struktur och
  kommandon — aldrig hemligheter.
- **Loggvy** — "Visa logg" per tjänst: journal för systemd-units,
  fil för panelstartade tjänster.

## Använda panelen

Öppna `http://127.0.0.1:<local_port>/` (default 4430). Sidan är
server-renderad — ingen JavaScript behövs för grundflödet.

**Läsa status.** Varje tjänst är ett kort med en färgdot:
- 🟢 **uppe** — tjänsten svarar på en HTTP-probe mot loopback; upptid
  visas (t.ex. "uppe · 1 d 1 h").
- 🔴 **nere** — probe slog fel; "nere · sedan <tid>" visas. Nere-tjänster
  stannar i listan så att de kan startas om från panelen.

**Start/stopp.** `=`-knappen på ett kort öppnar menyn med det som är
registrerat för tjänsten: systemd-unit, eget start/stopp-kommando
(fristående, loggat) eller SIGTERM via port. Kommandona kommer alltid
från registret, aldrig från anropet. `conflicts_with` vägrar start medan
en angiven syster lever (t.ex. "bara prod eller test samtidigt").

**Hur ett projekt serveras.** `i`-knappen visar exponeringsbackenden
(tailscale serve / lokal / LAN / manuell) och URL:en bakom tjänsten.

**Visningslägen.** 👁-knappen växlar läge (ett i taget, cookies):
- **Riktig** — full detalj: hostname, adresser, kommandon.
- **Privacy** — namn + kategori + status; adresser/kommandon/hostname
  maskas med förklarande platshållare. Start/stopp nekas i detta läge.
- **Exempel 1 / 2** — fiktiva namn och världar (example.com, påhittade
  portar). Allt innehåll är påhittat — lämpligt för screenshots och
  delning utan läckage.

![Exempel 2-läget — allt innehåll är påhittat](docs/screenshots/02-panel-example.png)

**Inställningar.** ⚙-knappen (eller länken i sidfoten) öppnar
`/settings` — en hubb med korten **Teman** (`/theme`), **Sidhuvud**
(`/settings/header`: eget namn + framtida visningslägen), **Visning & länkar**
(`/settings/display`: datumchip + ny flik), **Server & exponering**
(`/settings/server`: exponering, hostname, LAN-IP, local_port), **Säkerhet**
(`/settings/security`: token), **Filer & avancerat**
(`/settings/advanced`: registry_file, state_dir, opencode_state) och
**Systeminfo** (`/settings/system`: OS/hårdvara/hostname/Tailscale-URL —
bara här, inte i sidhuvudet), plus `/setup`. Formulären sparas via
`/api/settings` (partiella uppdateringar).

**Verktygsrad.** ⧉ Kopiera lista (som text), 📊 Historik (7 dagars
tillgänglighet + händelser med källmärkning), ⇅ Ordning (dra upp/ner med mus eller touch/greppet,
sparas), 👁 Visning (växla läge).

![Temasidan — årstider, särdagar och datumchip](docs/screenshots/03-theme.png)

**Setup & diagnos.** `/setup`-sidan visar självdiagnos av driftkraven
(systemd, linger, serve-post, loggtkatalog) med grön/röd + fix-knappar
för det som går på användarnivå. Kommandona bakom knapparna syns i
knapptiteln. I skottet är sökvägar/adresser censurerade (publikt repo).

![Setup & diagnos — självdiagnos (sökvägar/adresser censurerade)](docs/screenshots/04-setup.png)

## Snabbstart

### Med installskriptet

```bash
bash scripts/install.sh          # + --linger för start vid boot
```

Skriptet är icke-destruktivt: det kopierar `config.example.json` →
`config.json` och `registry.example.json` → `registry.json` **bara om
de inte redan finns**, genererar systemd-uniten med absoluta sökvägar
(tidigare unit backupas som `tailnet-index.service.bak`), aktiverar
tjänsten och verifierar `/healthz` på konfigurerad port. Vill du styra
inställningarna först: kopiera exemplen, redigera, kör sedan skriptet —
befintliga `config.json`/`registry.json` skrivs inte över.

### Script-väg (utan systemd)

Alternativet när systemd user-sessionen inte finns eller inte fungerar
(t.ex. trasig `/run/user`):

```bash
bash scripts/autostart.sh            # cron @reboot → scripts/panel-start.sh
bash scripts/autostart.sh --xdg      # XDG-autostart (desktop-inloggning)
bash scripts/autostart.sh --status   # vad är installerat + panelhälsa
bash scripts/autostart.sh --remove   # avinstallera
```

`panel-start.sh` är idempotent: den hälsokollör `/healthz` före start och
startar aldrig en dubbellinstans (varken systemd, script eller manuell).
`autostart.sh` nekar default-install när systemd-uniten är `enabled` —
båda vägarna kapar om porten vid boot; `--force` tvingar.

Vägarna är alternativ, inte tillägg: systemd ger auto-restart vid fel
(`Restart=on-failure`), script-vägen ger boot-start utan systemd.
tailscaled är system-tjänst och startas alltid av systems systemd.

### Kontrollerad uppdatering

Efter varje ändring av panelen — kör den kontrollerade uppdateringen
(ingen halvfärdig deploy):

```bash
bash scripts/update.sh           # kontroller → omstart → efterkontroll
bash scripts/update.sh --check   # bara kontrollerna, rör ingen tjänst
```

`update.sh` vägrar röra live-panelen om någon gate faller. Det inbyggda
självtestet (`python3 tailnet-index.py --self-test`) startar en isolerad
kandidat på egen port med temp-config/state och övar `/healthz`,
startsidan (inkl. mobil-CSS och favicon-länkar), `/settings` (hubb),
`/settings/display`, `/settings/server`, `/settings/security`,
`/settings/advanced`, `/settings/header`, `/settings/system`,
`/theme` (teman), `/favicon.svg`/`.ico` samt `/api/settings`- och
`/api/theme`-sparningen.
Därefter körs enhetstesterna. Först om allt är grönt startas tjänsten om
(systemd-unit om den finns, annars manuell process på konfigurerad port —
måste ägas av dig; annars avbryts allt utan att stoppa något) och
live-versionen efterkontrolleras mot samma krav.

### Manuellt

1. `cp config.example.json config.json` och redigera (se nedan).
2. `cp registry.example.json registry.json` och fyll i dina tjänster.
3. Skapa `~/.config/systemd/user/tailnet-index.service`:

   ```ini
   [Unit]
   Description=Tailnet-index — kontrollpanel för maskinens tjänster
   After=network-online.target
   StartLimitIntervalSec=120
   StartLimitBurst=3

   [Service]
   Type=simple
   ExecStart=/usr/bin/env python3 /absolut/sokvag/tailnet-index.py
   Restart=on-failure
   RestartSec=3

   [Install]
   WantedBy=default.target
   ```

   (Mall: `tailnet-index.service` i repot. Skriv **ingen portargument**
   i ExecStart — `local_port` i config.json är enda sanningskällan.)
4. `systemctl --user daemon-reload && systemctl --user enable --now tailnet-index`
5. Start vid boot: `loginctl enable-linger $USER`
6. Öppna `http://127.0.0.1:4430/` (eller din `local_port`) och
   kontrollera `/setup`.

### macOS och Windows

Panelen och grundflödet (start/stopp via argv + port-/processkoll) kör
direkt — inget systemd, ingen plist, ingen schemaläggare krävs:

```bash
python3 tailnet-index.py     # macOS
python tailnet-index.py      # Windows
```

Öppna `http://127.0.0.1:4430/`. Tailscale-hämtas automatiskt (PATH +
tyst app-fallback på båda plattformarna). Start/stopp-kontroll använder
samma argv + port-koll som på Linux — den huvudsakliga vägen på alla OS.

Autostart är valfritt och sekundärt (aldrig ett krav för grundflödet):
- **macOS:** en launchd-LaunchAgent i `~/Library/LaunchAgents/` med
  `ProgramArguments` + `RunAtLoad`.
- **Windows:** Task Scheduler (`schtasks /Create /TN "TailnetIndex"
  /TR "python C:\path\tailnet-index.py" /SC ONLOGON /F`) eller
  start-mappen.

bash-skripten (`install.sh`, `autostart.sh`) är Linux/macOS-vägar
(bash + cron/systemd); på Windows används manuell start eller Task
Scheduler ovan. En Python-installer för Windows-drift är ett kommande steg.

Tester: `python3 -m unittest discover -s tests`

## Konfiguration

### config.json

Alla nycklar är valfria (defaults tillämpas).

| Nyckel | Default | Betydelse |
|---|---|---|
| `exposure` | `tailscale` | hur externa URL:er beräknas — se backends nedan |
| `hostname` | `""` | externt hostname; tomt = härleds ur serve-status (tailscale-läget) eller `localhost` |
| `local_port` | `4430` | panelens egen lyssnarport |
| `state_dir` | `~/.local/state/tailnet-index` | händelser, loggar och state |
| `opencode_state` | `~/.local/state/opencode/service.json` | default state-fil för poster med `url_state`; `~` expanderas som panelanvändaren — använd absolut sökväg om filen ligger hos annan användare |
| `lan_ip` | `""` | LAN-IP för `lan`-backenden; tomt = auto-detekterad |
| `token` | `""` | valfri token — se säkerhetsmodell |
| `registry_file` | `registry.json` | sökväg till registret; relativ = bredvid panelen |
| `themes` | `{"disabled": [], "show_date": true}` | tema-inställningar — skrivs via `/theme`-sidan, inte för hand |
| `open_new_tab` | `true` | öppna tjänstelänkar i ny flik — ställs in (och skrivs) via `/settings/display` |
| `header_name` | `""` | eget namn i sidhuvud/flik (tomt = Tailnet) — `/settings/header` eller ✎-knappen |
| `header_mode` | `name` | visningsläge för sidhuvudet; provider-krok för framtida lägen (t.ex. ordspråk/hjälptext) |
| `header_keep_prefix` | `true` | visa `Tailnet - Namn` (true) eller bara `Namn` (false) |
| `bookmarks` | `{"enabled": true, "nav": "toggle"}` | bokmärkesfunktion på/av + visning på huvudsidan (`toggle`/`tabs`/`hidden`) — skrivs via `/settings/bookmarks` |

Webb-UI:t ändrar `exposure`, `hostname`, `lan_ip`, `local_port`,
`token`, `registry_file`, `state_dir`, `opencode_state`,
`themes.show_date`, `open_new_tab`, `header_name`, `header_mode` och
`header_keep_prefix` via `/settings`-undersidorna samt teman via `/theme`.
`local_port` gäller
först efter omstart av panelen. Maskinens hostname/Tailscale-URL visas i
sidhuvudet aldrig — bara på `/settings/system`.

Avancerat: `TAILNET_INDEX_CONFIG` och `TAILNET_INDEX_REGISTRY`
överrider sökvägarna (används av testerna).

### registry.json — loopback vs direct

Två sorters poster, valet avgör hur panelen når tjänsten:

- **`registry` — loopback-tjänster.** Tjänsten lyssnar på loopback eller
  ligger bakom en proxy. Panelen probas `127.0.0.1:<port>`; exponering
  utåt sköts av exponeringsbackenden (tailscale serve, LAN, manuell
  proxy). Fält: `name`, `kind`, `desc` + kontroll `unit` *eller*
  `start`/`stop` *eller* `stop_port`; valfritt `repo`, `cwd`,
  `note`, `conflicts_with`.
- **`direct` — tjänster som binder `0.0.0.0`/tailnet-IP själva.**
  Nås direkt utåt — ingen serve-post på samma port (ger EADDRINUSE i
  tjänsten). Samma fält + `port` (eller `url_state` för URL som läses
  live ur en state-fil med `url` + `pid`); `scheme` om inte http;
  per-post `url` överrider alltid den beräknade URL:en. En `url_state`-post
  får även sitt `url` (`http://127.0.0.1:<port>`) översatt till
  exponeringsbackendens URL (Tailscale/Local/LAN), och dess dynamiska port
  räknas inte som en okänd serve-post.

Kort exempel (fullständigt: `registry.example.json`):

```json
{
  "registry": {
    "5000": {
      "name": "Min webbapp", "kind": "Webb-app",
      "desc": "Loopback-tjänst bakom proxy",
      "unit": "min-webbapp.service"
    }
  },
  "direct": {
    "min-api": {
      "name": "Min API", "kind": "API-tjänst",
      "desc": "Binder 0.0.0.0 själva",
      "port": 8200, "unit": "min-api.service"
    }
  },
  "self_ports": [443, 4430]
}
```

`self_ports` — de portar panelen själv använder (panelens `local_port`
och serve-roten 443) och utesluts från postlistan, så panelen inte
hanterar sig själv.

URL-etiketter: en post som går att nå på flera sätt visar klickbara
etiketter längst till höger på statusraden (`uppe`) — `Tailscale`,
`Local` (och `LAN` i lan-läget) — där varje etikett länkar till sin egen
URL. Huvudlänken (tjänstens namn) defaultar till Tailscale-URL:en när
den vägen finns.

Start/stopp-kontrollerna: `unit` = `systemctl --user start/stop`;
`start`/`stop` = argv-array (executable med absolut sökväg, ingen
shell); `stop_port` = SIGTERM till processen på porten. `cwd` och
`repo` får innehålla `~` (expanderas).

## Exponeringsbackends

| Backend | URL per tjänst | Tailscale-specifika rader i /setup |
|---|---|---|
| `tailscale` | `https://<ts-hostname>:<port>/` | visas (serve-root, serve-poster) |
| `local` | `http://127.0.0.1:<port>/` | hoppas över |
| `lan` | `http://<lan_ip>:<port>/` (auto-detekterad om `lan_ip` tomt) | hoppas över |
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

- **Två permanenta vägar:** systemd user-unit (rekommenderas —
  `scripts/install.sh`; auto-restart vid fel) eller script-startare
  (`scripts/autostart.sh` → cron @reboot/XDG-autostart — boot utan
  systemd). Båda använder den idempotenta `scripts/panel-start.sh`.
- systemd-vägen: start vid boot kräver linger
  (`loginctl enable-linger $USER`).
- Hälsa: `curl http://127.0.0.1:<local_port>/healthz` → `ok` (porten
  kommer från config.json; healthz är öppen även med token satt).
- **Uppdatering:** `bash scripts/update.sh` (kontroller → omstart →
  efterkontroll); `--check` kör bara kontrollerna utan att röra tjänsten.
  Inbyggt självtest: `python3 tailnet-index.py --self-test`.
- Panelstartade tjänster loggar till `<state_dir>/logs/<id>.log`;
  systemd-units journalas (`journalctl --user -u <unit>`).
- Ändringar i `registry.json` läses om vid omstart av panelen.
- Händelser och hjärtslag: `<state_dir>/events.jsonl` och
  `samples.jsonl` (prunade till 500/5000 poster).

## Felsökning

- **Panelen startar inte:** `systemctl --user status tailnet-index` och
  `journalctl --user -u tailnet-index -n 30`. Kontrollera att ExecStart
  pekar på absolut sökväg till `tailnet-index.py` och rätt python3.
- **Inte nåbar via ts.net-adressen:** `/setup` → raden "Serve-post för
  roten" → fix-knappen (`tailscale serve --bg --https=443 …`).
- **Tjänsten dör vid boot:** linger saknas — `loginctl enable-linger $USER`.
- **Banner "registry saknas/trasig":** `registry.json` är borta eller
  ogiltig JSON — jämför mot `registry.example.json`.
- **Porten 4430 upptagen:** sätt `local_port` i config.json och se till
  att uniten inte skickar ett portargument (config.json gäller).
- **Token satt och glömt:** nollställ `token` i config.json och starta
  om — ingen återställning finns medvetet.
- **Tjänst visar rött men kör:** panelen probas `127.0.0.1:<port>` —
  binder tjänsten annat interface/port, sätt `port`/`url` i registret.

## Licens

MPL-2.0.