# KLTB-13 — Ergebnis: henry `gainer_relvol` aus / nur Shadow

Stand 2026-12-04, Branch `task/kltb13-relvol-shadow` (ab `origin/staging` 21efaa2). Session: Claude Code,
Modell `claude-opus-5-5`.

- Pre-Registration: `plan.md`, sha256 `d9979cb2bb03907ddaffbb658933f36220067c004de92a24166a7826dae56662`,
  Commit `68640f6`, vor jeder KLTB-13-Zahl.
- Skript `bt_relvol_off.py`, Ergebnis `out/results.json`. Daten:
  - henry-NAV-Kurve und Fill-Tape: xagent-MCP, nur lesend;
  - Gate-1h-Kerzen der 18 relvol-Symbole plus BTC bis 2026-12-04 08:00 UTC: Manifest `data/candles_parta_manifest.json`;
  - Replay auf dem KLTB-12-Kerzencache (Manifest auf Branch `task/kltb12-burst-limit-bt`).
- Hindsight-Recall ok: memory:45a90671-1b33-459c-909b-0fda09c6f377 (#589 RelVol-Sizing),
  memory:ee096ed1-588f-4187-83e5-dc357b1aacc0 (Shadow-Modus-Muster auf Staging).

## Regel

henry nimmt keine `gainer_relvol`-Käufe mehr, die Signale werden nur noch protokolliert (Shadow).
Alle anderen henry-Entries bleiben unverändert, der default-Tenant ebenfalls.

## Teil A: ganzer henry-Tenant, reale Fills, 04.11. → 04.12. (22 Käufe, n < 30, nur Information + Richtung)

| | Netto USDT | Netto % | max DD (Tageskurve) |
|---|---|---|---|
| henry-Ist (mit relvol) | −2 781 | −2,78 % | 2,78 % |
| henry ohne relvol, Ledger-Kosten | −457 | −0,46 % | 0,77 % |
| henry ohne relvol, 0,70 % RT + Slippage | −383 | −0,38 % | 0,71 % |
| BTC halten | −38 227 | −38,2 % | – |

relvol-Beitrag bis 04.12.: −2 324 USDT (Ledger) bzw. −2 399 USDT (Brief-Kosten). Ohne die Lots vom 23.11.
bleibt er negativ: −1 180 bzw. −1 231 USDT. Am Ende sind 8 relvol-Lots offen (INJ, TAO, KAS, DOT, XRP, PAXG,
ON, BCH), das stimmt mit `xagent_lots` überein.

## Teil B: Replay-Walk-forward, relvol-Sleeve (aktuelle Regel), OOS 01.07.–28.11., 10 Folds

| Detektor / Exit | n | Netto USDT | Netto % Sleeve | max DD USDT | negative Folds |
|---|---|---|---|---|---|
| WS-Nachbau, 72h | 400 | −44 111 | −122,5 % | 47 554 | 8/10 |
| WS-Nachbau, S1 (henry-ähnlich TP/Trail/Stop) | 160 | −12 062 | −33,5 % | 17 795 | 6/10 |
| WS-Nachbau, S2 (TP 5 % / Stop 5 %) | 970 | −31 163 | −86,6 % | 32 921 | 10/10 |
| Kerzen-Detektor, 72h | 397 | −35 746 | −99,3 % | 56 631 | 9/10 |
| Kerzen-Detektor, S1 | 165 | −15 297 | −42,5 % | 17 532 | 9/10 |
| Kerzen-Detektor, S2 | 1 122 | −31 486 | −87,5 % | 32 978 | 10/10 |
| relvol aus | 0 | 0 | 0 % | 0 | – |
| BTC halten (gleiches Fenster) | – | – | +0,4 % | – | – |

Ohne den schlechtesten Einstiegstag (WS-Nachbau) bleibt es negativ: 72h −39 758, S1 −9 713, S2 −29 735 USDT.

## Kriterium (vorab, alles muss gelten)

| | Bedingung | Ergebnis |
|---|---|---|
| K1 | NAV ohne ≥ NAV mit, beide Kostensichten | ja (+2 324 / +2 399 USDT) |
| K2 | DD ohne ≤ DD mit | ja (0,77 % vs 2,78 %) |
| K3 | Replay 72h OOS < 0, ≥ 6/10 Folds negativ, n ≥ 30 | ja (8/10, n 400) |
| K4 | auch unter S1 und S2 negativ | ja |
| K5 | nicht ein Tag (ohne 23.11. bzw. ohne schlechtesten Tag) | ja |
| K6 | Kerzen-Detektor 72h ebenfalls negativ | ja |

**Entscheidung: Kriterium erfüllt → henry `gainer_relvol` auf Shadow (Schritt 4).**

## Abweichung vom Plan (offen benannt)

D1. Zuordnung realisierter Verkäufe: Laut Plan zählen nur Verkäufe mit `exit_lineage` als relvol. Verkäufe vor
etwa dem 18.11. haben aber noch keine Lineage. Bereits verkaufte relvol-Lots wären dadurch als offen zu
Marktpreisen gerechnet worden (15 statt 8 offene Lots). Korrektur: Verkäufe ohne Lineage werden per FIFO je
Symbol den davor gekauften offenen relvol-Lots zugeordnet. Rest unter 1 % der Kaufmenge gilt als Gebühren-Staub.
Unabhängige Kontrolle: danach sind genau die 8 Lots offen, die `xagent_lots` meldet.
Die streng planmäßige Variante steht als `partA_plan_strict` in `results.json` und erfüllt das Kriterium ebenso.
Dort liegt henry ohne relvol am 04.12. bei +228 / +279 USDT gegenüber dem Start (Ledger- / Brief-Kosten). Das sind
+3 009 / +3 060 USDT mehr als henry-Ist (−2 781 USDT); der Drawdown beträgt 1,57 % / 1,56 % statt 2,78 %.

## Mehrfachtest / Freiheitsgrade

2 Detektoren × 3 Exit-Modelle × 2 Kostensichten + 2 Ausschlüsse, keine Parametersuche. Jede Prüfung muss
gelten, zusätzliche Prüfungen erschweren also nur „aus“. Nicht blind: Die 72h-Ergebnisse von Teil B waren
aus KLTB-12 bekannt (im Plan §0 vermerkt). Neu und vorab festgelegt waren Tenant-Ebene, S1/S2, Fold-Vorzeichen
und Ausschlüsse.

## Grenzen

Teil A ist ein Monat mit BTC −38 %, henry-Ist und „ohne“ liegen beide im Minus. Der Vorteil ist der vermiedene
relvol-Verlust, kein positiver Ertrag. Das Gegenfaktische nimmt an, dass das frei gewordene Kapital ungenutzt
geblieben wäre: keine Ersatz-Entries, keine Slot-Effekte. S1 bildet henrys Exit-Stack nur näherungsweise ab
(Trailing-TP, Safety-TP, harter Stop −25 %, 14 Tage); TP wird im Bar vor dem Stop geprüft, das begünstigt relvol.
Der Tenant-Body von henry liegt in Mongo `tenant_configs` und wurde hier nicht gelesen.

## RelvolTracker-Befund (nur dokumentiert, nicht behoben)

Der WS-Pfad misst `qv24(t) − qv24(t−1h)` = `q[t] − q[t−24]` statt Stundenvolumen und feuert damit auch auf
Large Caps. Für den Shadow-Schalter ist kein Fix nötig. Der Befund wird im Issue erwähnt, aber nicht behoben.

## Was „Shadow“ für henry konkret heißt (Nachtrag nach Review PR #846, N4)

Im Shadow-Modus lehnt der Consume-Pfad das Signal mit `relvol_disabled` (409) ab, bevor gesized oder geordert wird.
Die einzige Spur je Tenant ist die INFO-Zeile `gainer_relvol reject <symbol>: relvol_disabled mode=shadow …`.
Preis, Faktor oder qvol werden für henry **nicht** gespeichert. `gainer_relvol_shadow.jsonl` schreibt nur der
OHLCV-Scan, und der ist aus. Eine spätere Neubewertung für henry muss sich daher auf die Fills des default-Tenants
oder auf den Signal-Service stützen. Der Signal-Service zählt jeden abgelehnten henry-Push als fehlgeschlagenen Push.
