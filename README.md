# tailnet-index

Rotsidan för maskinens tailnet: **https://pika-miss-and-love-you.ilish-pollux.ts.net/**
— index + kontrollpanel över projekt som går att nå via Tailscale, med
status (grön/röd punkt), start/stopp-meny (`=`), serveringsinfo (`i`),
kopieringsknappar och privacy-läge. Listan visas i två kolumner när
skärmen rymmer dem.

## Varför

Roten på tailnet-domänen ska vara ett index, inte någon enskild apps —
varje projekt når via sin egen port, och sidan på roten pekar ut dem,
visar om de lever och låter dig starta dem som är nere.

## Första setup (runbook)

1. **Unit:** `cp tailnet-index.service ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now tailnet-index`
2. **Boot-start:** `loginctl enable-linger $USER` — utan linger startar user-tjänster först vid inloggning
3. **Root-proxy:** `tailscale serve --bg --https=443 http://127.0.0.1:4430`
4. **Kontroll:** öppna `https://<host>.ts.net/setup` — alla rader gröna = klart

Steg 1–3 kan även göras via setup-sidans fix-knappar (user-nivå-kommandon;
kommandot syns när musen vilar på knappen).

## Hur det fungerar

- **Serve-poster** listas live från `tailscale serve status --json` vid
  varje sidvisning — nya `serve`-poster dyker upp automatiskt. Port som
  saknas i `REGISTRY` listas som **"Okänd tjänst"** (gul) i stället för
  att döljas.
- **Direkt-bindna tjänster** (`DIRECT`) binder själv `0.0.0.0` eller
  tailnet-IP:et och når därför utan serve — URL:en byggs live från
  `tailscale ip -4` (Motor2 test, Jobseeker, Cockpit) eller från
  `~/.local/state/opencode/service.json` (OpenCode, porten väljs
  dynamiskt). Regeln: **loopback-tjänst → serve-post, `0.0.0.0`-tjänst →
  direkt** — en serve-post på samma port som en `0.0.0.0`-bindning ger
  annars EADDRINUSE i tjänsten.
- **Status**: varje post probas (HTTP GET, serve-poster mot
  `127.0.0.1:port`, 1,5 s timeout). Grön = svarar, röd = nere. Nere-
  tjänster listas kvar — de ska kunna startas. Prob går inte via
  serve-proxy:n: den svarar med eget (fel)svar även när backend är nere.
  Frontend hämtar `/api/status` var 10:e sekund.
- **Kontroller**: `=` öppnar meny med Starta/Stoppa → `POST /api/action`
  `{id, action}`. Kommandona kommer ENDAST från registret (systemd-unit,
  argv-lista eller SIGTERM till pid på porten) — aldrig från anropet.
  Same-origin-check på POST. Poster utan säkra kontroller (OpenCode —
  stopp dödar aktiva agent-sessioner; GnawRelay — agentmiljöns
  samordning; Cockpit — systemenhet kräver root; PolyStrata — okänd
  ägare) får ingen meny, bara `(i)` med förklaring.
- **`(i)`** visar hur projektet serveras: URL, mekanism, serve-/start-/
  stopp-kommandon, projektmapp och notiser. Knappen **"⧉ Kopiera
  lista"** kopierar hela listan som text och **"Kopiera info"** i
  `(i)`-overlayt kopierar den posten.
- **Visningslägen** — en axel, ett läge i taget (cookien `mode`), byggt
  via "Visning"-knappen (meny med beskrivningar; varje rad är en länk
  som servern svarar med `Set-Cookie` + redirect på — ingen JS-cookie):

  | Läge | Visas | Syfte |
  |---|---|---|
  | 👁 Riktig | allt; start/stopp aktivt | drift |
  | 🙈 Privacy | namn, kategori (`kind`), status; adresser/kommandon/hostname/notiser maskade semantiskt | skärmdumpar |
  | 🎭 Exempel 1 | samma tjänster men **fiktiva namn**, övrigt som privacy | demo utan koppling till verkligen namn |
  | 🎭 Exempel 2 | **helt fiktiv värld**: fiktiva namn, portar (4123, 5177 …), adresser på `example.com` (RFC 2606) och ett annat antal tjänster | demo där inte ens antal eller adressformat stämmer |

  I exempel-lägena visar sidan en gul banner och knappen visar aktivt
  läge — skärmdumpen vittjar själv om att allt är påhittat.
  Start/stopp kräver riktig visning (`/api/action` nekar annars), så
  "Starta" på en påhittad post påverkar ingenting. Kopieringsknapparna
  läser samma per-läge-data (fiktivt i exempel-lägena), så de kan
  aldrig kopiera något som inte renderas. Gamla `/privacy/on|off`-
  länkar mappas på nya läget. Lägesdatan byggs av `apply_view()` —
  samma funktion för sida, `/api/status` och urklipp.
- **Setup & diagnos** (`/setup`, endast riktig visning): självdiagnos av
  CLI, serve-root, unit (active/enabled), linger, loggkatalog — plus per-
  tjänst-kontroll att loopback-tjänster har serve-post och DIRECT-tjänster
  *inte* har (EADDRINUSE-varning). Varje rad visar tillstånd + vad
  avvikelsen betyder; fix-knappar kör bara user-nivå-kommandon som är
  hårdkodade per check-id och synliga i knapptiteln.
- **Agentkontext** (setup-sidan + `GET /api/context`, endast riktig
  visning): ett kuraterat markdown-kort med tjänstetabell (port, nås
  via, status, start/stopp-kommandon, loggkälla), konventioner
  (serve-vs-direkt-regeln), nere-just-nu och setup-läge — tänkt att
  klistras in i en agent i stället för att ge hela panelkoden eller
  saxade bitar. Innehåller struktur och kommandon, aldrig hemligheter;
  renderas synligt i ett vikbart block så människan ser exakt vad som
  delas.
- **Loggvy:** "Visa logg" i `(i)`-overlayn — systemd-units via
  `journalctl --user -u <unit>`, panelstartade tjänster via sin fil i
  `LOG_DIR`. Endast riktig visning (loggar kan innehålla känligt).
- **Historik & händelsespår** (endast riktig visning): händelser loggas
  till `~/.local/state/tailnet-index/events.jsonl` med källmärkning —
  `start`/`stopp` *(panelen)* och `blev uppe`/`blev nere` *(mätt)*;
  panelstartade fixar loggas också. Upptid bredvid "uppe" — för tjänster
  som var uppe före panelens första observation visas **"≥ X"**
  (baslinje: minst så länge, aldrig fabricerad exakthet); "nere · sedan
  …" för nere. `=`-menyn visar vem/vad som startade + 2–3 senaste
  händelser; **📊 Historik**-knappen öppnar samlad vy: tillgänglighet %
  (hjärtslag var 5:e minut), avbrott sen 7 d, senaste avbrott, upptid
  nu. Pruning automatisk: 500 händelser, hjärtslagsfil prunas när den
  växer (7-dagarsfönster i vyerna). `/api/context` innehåller
  tillgänglighet + senaste händelser. Dedup: mätta övergångar inom
  90 s efter en panel-åtgärd loggas inte dubbelt.
- **Två kolumner** på skärmar ≥ 56 rem (`@media`-fråga; enkolumns nedan).
- CLI-vägen: ny loopback-tjänst = `tailscale serve --bg --https=<port>
  http://127.0.0.1:<port>` + port i `REGISTRY` +
  `systemctl --user restart tailnet-index`. Ny direkt-tjänst = post i
  `DIRECT`. Portlistan lever i live — omstart behövs bara när registret
  ändras.

## Vägkart (tänkt, ej byggt): upptäck & adoptera

Panelen ska kunna upptäcka lyssnare utanför registret (`ss`-scan med
fingerprinting) och föreslå adoption — men enligt trappstegsmodellen,
där varje steg förtjänar nästa:

| Trappa | Innehåll | Skrivningar |
|---|---|---|
| 0 | "Okänd tjänst" för okända serve-portar | inga (live) |
| 1 | Upptäcktsvy: lyssnare utanför panelen med bevis (process, port, HTTP-avtryck) + "kopiera registry-rad" | **noll** |
| 2 | Adoptera → `registry.json` (REGISTRY ur koden), med diff + backup + ångra | reversibla |
| 3 | Exponera via serve från vyn | egna, explicita steg |

Principer: källmärkning (mätt/registrerat/gissat — gissningar visas
aldrig bland fakta), föreslå aldrig besluta, reversibelt eller inte
alls, guidande = vad → varför → konsekvens → kommando.

## Drift

- systemd user-tjänst: `tailnet-index.service` (kopieras till
  `~/.config/systemd/user/`, `systemctl --user daemon-reload && enable --now`)
- Startar vid boot: uniten är enabled **och** användaren har linger
  (`loginctl enable-linger`) — user-managern startar då vid boot, inte
  bara vid inloggning. Gäller övriga user-tjänster också.
- Lyssnar på `127.0.0.1:4430`; bakom `tailscale serve` på roten (443).
- Hälsa: `curl http://127.0.0.1:4430/healthz` → `ok`.
- Start-loggar för fristående startade tjänster:
  `~/.local/state/tailnet-index/logs/<id>.log`.

## Licens

MPL-2.0 (ekosystemets standard).
