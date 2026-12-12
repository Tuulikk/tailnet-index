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
- **Två kolumner** på skärmar ≥ 56 rem (`@media`-fråga; enkolumns nedan).
- CLI-vägen: ny loopback-tjänst = `tailscale serve --bg --https=<port>
  http://127.0.0.1:<port>` + port i `REGISTRY` +
  `systemctl --user restart tailnet-index`. Ny direkt-tjänst = post i
  `DIRECT`. Portlistan lever i live — omstart behövs bara när registret
  ändras.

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
