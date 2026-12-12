# tailnet-index

Rotsidan för maskinens tailnet: **https://pika-miss-and-love-you.ilish-pollux.ts.net/**
listar alla projekt som exponerats via `tailscale serve`, med länkar.

## Varför

Roten på tailnet-domänen ska vara ett index, inte någon enskild apps —
varje projekt når via sin egen port (`:5055`, `:8080`, …), och sidan på
roten pekar ut dem.

## Hur det fungerar

- `tailnet-index.py` (stdlib-bara Python) listar portarna LEVANDE från
  `tailscale serve status --json` vid varje sidvisning — nya `serve`-
  poster dyker upp automatiskt, döda försvinner. Ingen doc-drift.
- Portar som saknas i `REGISTRY` i `tailnet-index.py` listas som
  **"Okänd tjänst"** (gul markerad) i stället för att döljas — då vet man
  att registret ska uppdateras av den som exponerade tjänsten.
- CLI-vägen: ny tjänst = `tailscale serve --bg --https=<port> http://127.0.0.1:<port>`
  + lägg till porten i `REGISTRY` + `systemctl --user restart tailnet-index`
  (omstart behövs bara när REGISTRY ändras — portlistan är live).

## Drift

- systemd user-tjänst: `tailnet-index.service` (kopieras till
  `~/.config/systemd/user/`, `systemctl --user daemon-reload && enable --now`)
- Lyssnar på `127.0.0.1:4430`; bakom `tailscale serve` på roten (443).
- Hälsa: `curl http://127.0.0.1:4430/healthz` → `ok`.

## Licens

MPL-2.0 (ekosystemets standard).
