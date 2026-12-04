# KLTB-12 — Ergebnis: Burst/Cluster-Limit für henry `gainer_relvol`

Stand 2026-12-04, Branch `task/kltb12-burst-limit-bt`. Session: Claude Code, Modell `claude-opus-5-5`.

- Pre-Registration: `plan.md`, sha256 `b01a936e5319902c9077712bdbd09ce2df4038edb8234b4e3f88254b39422ddd`,
  lokal committet als `84e4e48`, **bevor** Kerzen geladen oder Ergebnisse berechnet wurden.
- Skript: `bt_burst_limit.py`. Ergebnisse: `out/results.json` (vorregistriert), `out/results_posthoc_ws.json` (post-hoc).
- Daten: henry-Fills über xagent-MCP lesend (`orders henry hours=700 statuses=filled`, 54 Fills, 22 `gainer_relvol`-Käufe).
  Gate-Spot-1h-Kerzen öffentlich, 1545 handelbare `*_USDT`-Paare, 2026-05-31 → 2026-12-04. Der Kerzen-Cache ist nicht
  im Git (zu groß), sein sha256-Manifest ist es (`data/candles_manifest.json`).
- Hindsight-Recall (Bank `coding-agent::trading_bot`) ok, Bezug: memory:45a90671-1b33-459c-909b-0fda09c6f377
  (#589: RelVol-Sizing, Floor $1000), memory:fa0ff17f-1528-4477-9b71-4059026a7214 (#253: Signifikanz-Rahmen).

## Regel (vorregistriert)

Burst aktiv, wenn in `(t−W, t]` mindestens K verschiedene Coins einen handelbaren Spike haben. Spike = bot-eigene
Funktion `detect_ignition_at_t` mit den Config-Werten mult 10, win 12, cooldown 8h, min 5000, plus Größe nach
`size_usdt_for_signal` ≥ $1000. Bei aktivem Burst höchstens N `gainer_relvol`-Käufe je W.
Grid N∈{1,2,3} × W∈{2,4,6h} × K∈{3,5} = 18 Varianten, plus „aus“: **19 Regelvarianten** (Mehrfachtest).
Ausstieg 72h, Kosten 0,70 % Round-Trip + 0,20 % Slippage je Seite. Sleeve-Kapital 8 × $4500 = $36 000.
Walk-forward: 30 Tage Training / 15 Tage Test, 10 Folds, OOS 2026-07-01 → 2026-11-28.

## Ergebnis Teil B (Replay, entscheidend), OOS netto nach Kosten

| Variante | n | Netto USDT | Netto % Sleeve | max DD % | Trefferquote |
|---|---|---|---|---|---|
| henry-Ist-Proxy (kein Limit) | 397 | −35 746 | −99,3 % | 157,3 % | 30,5 % |
| WF-Selektor (OOS) | 396 | −27 459 | −76,3 % | 80,2 % | 28,3 % |
| bester Fixwert N1_W2h_K5 | 398 | −23 333 | −64,8 % | 121,4 % | 31,2 % |
| schlechtester Fixwert N1_W4h_K5 | 396 | −48 806 | −135,6 % | 136,4 % | 24,7 % |
| `gainer_relvol` aus | 0 | 0 | 0 % | 0 % | – |
| BTC halten (gleiches Fenster) | – | +152 | +0,4 % | 53,5 % | – |

Alle 18 Varianten: `out/results.json` → `partB_72h.fixed_oos`. Selektor besser als Ist in 6 von 10 Folds.

## Teil A (reale henry-Fills, n = 22 → nicht belastbar)

| Variante | n | Netto 72h USDT | Median | positiv |
|---|---|---|---|---|
| henry-Ist (alle 22) | 22 | −2 777 | −7,15 % | 0 |
| N1_W2h_K5 (überspringt 8, davon 7 vom 23.11.) | 14 | −1 821 | −5,01 % | 0 |
| BTC halten 05.11.–04.12. | – | −34,4 % auf Sleeve | – | – |

Teil A bestätigt die Evidenz des Briefs (0/22 positiv, Median −7,1 %). Das Limit hätte den 23.11.-Cluster weitgehend
gekappt, aber die übrigen Käufe sind genauso negativ.

## Kriterium

| # | Bedingung | Ergebnis |
|---|---|---|
| 1a | OOS netto > henry-Ist | ja (−76,3 % vs −99,3 %) |
| 1b | OOS netto > BTC halten | **nein** (−76,3 % vs +0,4 %) |
| 2 | max DD ≤ henry-Ist | ja |
| 3 | n ≥ 30 | ja (396) |
| 4 | Mehrzahl der Folds besser | ja (6/10) |
| 5 | Robustheit (Nachbar auch besser) | ja |
| 6 | Teil A nicht schlechter | ja |

**Entscheidung: Kriterium nicht erfüllt → kein Umbau, kein Issue, kein PR.**

Begründung: Ein Limit reduziert nur Verluste einer Quelle, die in jeder Variante stark negativ ist. Keine Variante
schlägt BTC halten oder „aus“. Dazu kommt: der Burst-Zustand ist fast immer aktiv (Anteil der Kandidaten mit Burst:
W2h/K5 43 %, W6h/K3 98,5 %). Die Regel wirkt also als allgemeines Kauf-Ratenlimit, nicht als Cluster-Filter.

## Post-hoc (nicht vorregistriert, nicht entscheidungsrelevant)

Validierung in Teil A: der vorregistrierte Kerzen-Detektor trifft nur **1 der 22** realen Käufe (±3h). Grund: der
Produktionspfad `RelvolTracker` (WS) misst nicht das Stundenvolumen, sondern `qv24(t) − qv24(t−1h)` = `q[t] − q[t−24]`
und feuert damit auch auf Large Caps (SOL, XRP, DOT, PAXG). Nachbau aus Kerzen (`KLTB12_DETECTOR=ws`): trifft 11/22.
Ergebnis gleiche Richtung, Kriterium ebenfalls nicht erfüllt:
Ist −122,5 %, Selektor −117,0 %, bester Fix N1_W4h_K5 −79,5 %, BTC +0,4 %; Selektor besser nur in 4/10 Folds.
Sensitivität 24h-Ausstieg (beide Detektoren): ebenfalls alle Varianten deutlich negativ.

## Grenzen

Nicht nachgebaut: `long_mcap`-Guard, Orderbuch-/Venue-Gate, Coin-Facts-Gate, Risk-Size-Multiplikator, henrys reale
Exits (TP/Stops/age_loss_exit). Statt dessen fester 72h-Ausstieg. Survivorship: nur heute handelbare Paare.
Der Selektor setzt Trades verschiedener Varianten über Fold-Grenzen zusammen, dadurch können kurzzeitig mehr als 8
Lots offen sein. Der Teil-A-BCH-Kauf (01.12.) endet etwa 3,5h vor 72h, weil die Kerzen am 04.12. 00:00 UTC enden.
Der finale Lauf rechnet die Größe aus dem auf Cent gerundeten qvol, Abweichung zu v1 ≤ $0,01 je Kennzahl.

## Hinweis für Kay (außerhalb dieses Tickets)

Die Daten sprechen eher für eine Prüfung „`gainer_relvol` für henry aus bzw. nur Shadow“ als für ein Limit.
Das wäre ein eigenes Ticket mit eigener Pre-Registration und gehört nicht zu KLTB-12.
