# GTW MCP-issue-logg — tailnet-index

> Per §35.2: GTW-friktion loggas här — en omväg är tillåten, en tyst omväg är ett fel.

## 2026-12-15 — composite-check nekar valid `_handle_theme`-insert (false positive)

- **Symptom:** `quick_replace` som insertade metoden `_handle_theme` (~60 rader,
  ren Python inuti klassen `Handler` — samma mönster som den intilliggande
  `_handle_order`) nekades med: "composite check refused the edit: Traceback
  (most recent call last)". Filen som HELHET påstods inte passera python-checkern.
  Nekad både vid combined-script (3 edits) och vid ensam retry.
- **Mätning:** Filen compilterade felfritt (`py_compile: OK`) med E1+E2 skrivna
  men UTAN E3 — alltså var composite-checkens påstående om helheten fel. Samma
  new_string via `edit`-verktyget skrevs direkt och `py_compile` godkände
  resultatet; alla 47 tester gröna därefter.
- **Omväg (1):** `edit`-verktyget med whole-method-insert + `py_compile`-verifiering
  efteråt. En omväg, logfilegd här.
- **Mönster:** stora inserts (>~50 rader) i klassmetod-position tycks trigga
  composite-checkens "Traceback"-fel — inte syntax i new_string utan checken
  själv. För stora inserts: `edit`-verktyget + extern syntaxverifiering, eller
  dela i mindre chunkar.
- **Status:** open — rapporterat som MCP-issue, ej fixat av egen hand.