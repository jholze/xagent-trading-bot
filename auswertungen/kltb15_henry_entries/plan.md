# KLTB-15 Pre-Registration: henry Sensor-Entries (Stand 07.12.2026, vor jedem Ergebnis)

## Kandidaten (max. 2, nur henry)
- K1 sensor_hold_allow: henry `entry_15m_vol_spike`/`15m_watch` darf bei TA-HOLD kaufen (hold_override = allow_with_conditions), mit henrys aktiven Filtern: Trend SMA3 (#828), long_mcap >= 20 M, liq_guard/venue_liquidity, chase_guard, market_block. Größe = resolve_sensor_usdt (max_usdt_absolute 1000).
- K2 watchlist_parity: henrys Sensor-Watchlist mit derselben Quelle und denselben Limits wie default (max_watched_coins 40), K1 nicht aktiv. Nur testen, wenn Punkt 0 die kleinere Watchlist als Ursache zeigt.
- Nicht erlaubt: gainer_relvol trade, mcap-Schwelle senken, Coin-Namen im Code.

## Punkt 0 (Diagnose, keine Zahl)
Exakte HOLD-Ursache bei henry belegen (Code + Log). Ist der Kandidat ein anderer, als K1/K2 beschreibt, wird der Plan nur per neuem, gehashtem Addendum VOR Ergebnissen angepasst.

## Daten und Methode
- Gate-USDT-Spot 15m/1h-Kerzen, 2026-07-01 bis 2026-12-07 (Cache KLTB-12 + Nachladen). Signal = bot-eigener Vol-Spike-Detektor des entry_sensor_15m (importiert, nicht kopiert), vol_spike_mult 3,0, EMA9, block_buy_if_rsi_4h_above 65, cooldown 2 h.
- Filter wie henry (Trend SMA3, mcap >= 20 M aus vorhandener mcap-Quelle oder Ausschluss bei fehlender mcap, Liquidität 2 % vom 24h-Volumen).
- Exits: henry-ähnlich S1 aus KLTB-13 (Trailing-TP, Safety-TP, harter Stop −25 %, 14 Tage) und 72h-Zeitausstieg als Sensitivität.
- Kosten 0,70 % Round-Trip + 0,20 % Slippage je Seite. Sleeve-Kapital 16 × 1000 USDT, max. 16 offen.
- Tenant-Ebene: henry-Ist-NAV (xagent_nav Kurve) + Kandidaten-Sleeve; Gegenfaktisch freies Cash = henry-Cash (89 %).
- Walk-forward: 30 Tage Training / 15 Tage Test, Folds ab 2026-08-01, OOS bis 2026-12-06. Kein Parameter-Grid (Kandidaten sind fix) → Freiheitsgrade: 2 Kandidaten × 2 Exit-Modelle.

## Erfolgskriterium (alles muss gelten, je Kandidat, OOS)
1. Netto nach Kosten der Kandidaten-Sleeve > 0 UND henry+Sleeve > henry-Ist UND > BTC halten im selben Fenster.
2. Max. Drawdown henry+Sleeve <= henry-Ist max DD + 2,0 Prozentpunkte (henry-Ist 4,33 %).
3. n >= 30 Entries OOS.
4. Sleeve-Netto > 0 in >= 6 von 10 Folds.
5. Unter beiden Exit-Modellen Netto > 0.
6. Nicht von einem Tag/Coin abhängig: ohne besten Tag und ohne besten Coin weiter > 0.
Erfüllt keiner: keine Änderung, Begründung dokumentieren.

## Umsetzung (nur bei Erfüllung)
- Geht es über committed config.json/Code: Issue (English, Duplikat-Check, "Existing in code", "Marcus check pending"), PR gegen staging, Coder Claude, Review Grok + Opus (andere Familie als Coder), docs/evidence mit Tabellenkopf exakt before/after, Merge nach grüner CI, Deploy-Check, release_log "Messung offen", Messung nach 5 Handelstagen.
- Geht es nur über den henry-Tenant-Body: nicht anwenden, exakte Änderung an Kay/Jens.
