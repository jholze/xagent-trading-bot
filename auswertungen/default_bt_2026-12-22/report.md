# KLTB-22 default walk-forward (entry_sensor_15m and #818 exposure)

- Pre-registration: `auswertungen/default_bt_2026-12-22/prereg.md`
- SHA256: `24844e9ec78a74a3cfae778d3731569629a7492213729b6911d0181981447c37`
- Hindsight recall at session start: `RECALL_FAILED` (credential-shaped payload suppressed). Not a silent skip.
- Coder model: grok
- Base: origin/staging `304568590a351dc46c03c45a560410466d38ee58`. Replay uses that tree's exit rules.

## Existing in code

- `strategies/entry_sensor_15m.py`: `evaluate_entry_sensor_15m` and `passes_vol_spike_prefilter` already read `vol_spike_mult`, `fakeout_min_body_atr_ratio`, `require_ema_breakout`, and `block_buy_if_rsi_4h_above`. Committed `entry_sensor_15m` is mode `active`, vol_spike_mult 3.0, fakeout 0.3, require_ema_breakout false, block_buy_if_rsi_4h_above 65. There is no `block_in_risk_off` or `btc_regime_sma_days` key.
- `strategies/sensor_entry_policy.py`: MOMENTUM hold override (`resolve_momentum_hold_mode`, `apply_sensor_hold_policy`). Committed `default_mode` is `shadow` (#851 / KLTB-17). That is a hold log, not an entry-quality gate.
- `strategies/decision_engine.py`: calls `evaluate_entry_sensor_15m` and merges exit candidates. A hard stop is forced to priority 7. Trailing take profit, trailing stop, profit-max lifetime, and the exit sensor are separate candidates. The highest priority wins.
- `services/market_service.py`: `compute_15m_sensor_metrics` (volume spike, body/ATR, EMA9 cross), `compute_exit_metrics_15m`, `compute_exit_metrics_1h`. The replay checks parity against `compute_15m_sensor_metrics` before scoring variants.
- `services/exit_rotation.py`: `rot_mid` overlays trailing-take-profit arm 10, min gain 6, floor 6, and profit-max lifetime `max_hours` 48. Committed `exit_rotation.profile` is `rot_mid` and enabled.
- `strategies/sell_profile.py`: open lots take sell keys from `volatile_altcoin` or `stable_altcoin` (`apply_position_sell_overlay`). The replay uses those blocks plus the rot_mid overlay. Tier comes from the buy's `entry_lineage.volatility_tier` when it is set, otherwise `intelligence/volatility_classifier.volatility_tier` on the closed bars at the fill.
- `strategies/dca.py`: `evaluate_long_hard_stop`. Full stop is `stop_loss_pct` (committed global 50). Volatile `partial_stop_pct` is 25. Stable uses `partial_stop_ratio` 0.67 times the full stop. Loss must be strictly greater than the threshold.
- `strategies/trailing_take_profit.py`, `strategies/trailing_stop.py`, `strategies/profit_max_lifetime.py`, `strategies/exit_sensor.py`, RSI level sells in `strategies/technical_rsi_bb.py`. The orchestrator sizes with the execution label: `sell_fraction_for_signal("SELL_20")` is 0.2 and `SELL_30` is 0.3. Committed `sell_policy.rotation.profit_exit_full_close` and `sell_policy.indicator_regime.rsi_full_close` (tenant `default`) then upgrade those profit sells to a full close. `trail_exclusive` drops structure exit-sensor reasons once trailing take profit is armed; RSI and the 1h rollover stay because `trail_allow_rsi` is true. A partial whose slice is under `risk.min_sell_notional_usdt` (300), or whose lot is under `min_position_usdt_for_partial_sell` (500), becomes a full sell when the lot itself clears 300. Hard partial stops stay at 0.5.
- `risk/position_capacity.py`: dynamic max-open slot ceiling. `risk_off_cap_to_base` pulls the ceiling back to base in RISK_OFF. It does not cap invested ratio and it does not trim lots.
- `risk/cash_policy.py`: adaptive cash floor. Not an exposure trim.
- `risk/slot_eviction.py`: `plan_slot_eviction` frees one slot so a new entry can fit (#111). Not a regime exposure cap.
- `services/market_policy_fusion.py`: fuses oracle and Santiment regime for size and deny. Not a BTC daily SMA20 entry block and not a book trim.
- `strategies/short_admission.py`: `max_exposure_pct` is a short-admission ceiling, not a long-book RISK_OFF trim.
- `backtest/harness/benchmark.py`: `buy_and_hold` (PR #834) starts in cash, buys the first bar open at or after the window, and marks open quantity net of the side cost. BTC buy-and-hold in this run uses that rule with the round-trip split into two equal sides.
- Issues: #818 is open and is the cash-floor investigation (default cash near 10% while rejects quote 18% of NAV). It is not an exposure-limit spec. The pre-registration labels part (b) as #818. #784 (open) is a market-wide BTC regime filter for entries, related to A4, not this parameter grid. #94 (open) is weak-market exits, not this trim. #111 (open) is slot eviction for one new entry. Before this change, no `risk.risk_off_exposure_limit` block existed.

## Method

Entries are the 96 filled default buys from 2026-11-04 through 2026-12-22. Non-sensor buys stay in every part (a) variant. A0 keeps every sensor buy (the live book already passed the committed gates). A1–A5 drop a sensor buy only when the stricter delta fails on the last closed 15m bar before the fill, the last closed 4h RSI, or the last closed BTC daily bar versus its SMA20. A missing metric fails that stricter check.
Exits are resimulated on closed 15m bars for every variant, including A0 and B0. Higher timeframes are complete buckets of those 15m bars (a 1h/4h/1d bar exists only when every constituent 15m bar is present and closed). 15m candles are Gate public candles, seeded from the KLTB-17 cache and extended through 2026-12-22 15:00 UTC. Warm-up starts 2026-10-10.
Costs are 0.35% per side at the 0.70% round trip and 0.55% per side at 1.10%. Buy quantity is notional times (1 − side cost) / fill price. Open marks and sells multiply by (1 − side cost). Cash starts at 100,000 USDT. A buy is skipped when cash is short.
Part (b) checks invested ratio (gross position mark / (cash + gross mark)) on each closed 4h bar. In RISK_OFF it trims the weakest unlocked lot held at least 24h until the ratio is at or under the cap, one pass per 4h bar. B4 also waits until RISK_OFF has lasted 24h. No ledger lot was locked (`lock` is null on all 48 open lots) and the fill export has no lock history, so no lot was treated as locked.
Applied sell-policy flags from committed config: profit_exit_full_close=True, rsi_full_close=True, trail_exclusive=True, trail_allow_rsi=True.
Not in the exit engine: fixed take-profit tiers, Bollinger and volume-dump sells, oracle climax, entry_guard early-sell blocks, stagnant rotation, tail-idle, ladder terminal, and DCA grace. The same omissions apply to every variant.
Pass rules follow prereg.md. Part (a) stress "beats" means, on both Full and OOS at 1.10%, return is at least 0.05pp better, or max DD is at least 0.05pp lower with return not worse. The 0.05pp floor ignores float ties. Part (b) "holds" means the 2.0pp DD cut, the 34.31% full-window cap, and return not worse, all still true at 1.10% on Full and (for the 2.0pp and the return) on OOS. A fold degrades when its net return is more than 0.05pp below the baseline. That floor is float noise. Part (b) allows at most one such fold.

## Reconstruction check

- Sensor buys: 76. Spike compared with the live rationale: 59. Median absolute spike difference: 2.80. P90: 5.16.
- Rationale lines that say EMA9 breakout: 7. Of those, reconstructed momentum true: 1.
- Sensor buys in RISK_OFF / RISK_ON / unknown: 70 / 6 / 0.
- Sensor buys blocked: {"A0": 0, "A1": 69, "A2": 75, "A3": 71, "A4": 70, "A5": 75}.

A4 blocks more than 90% of sensor buys. RISK_ON spans (closed daily bars) and whether any sensor buy landed in them are listed under risk_on_spans in results.json. The only RISK_ON span is 2026-11-05 00:00 UTC through 2026-11-06 00:00 UTC. A4 keeps the 6 sensor buys in that span and blocks the other 70.

The scored bar is the last closed 15m bar before the fill (the bar whose open plus 900 seconds is at or before the fill). That is the pre-registered rule. It does not match the live spike rationale. The median absolute spike difference is 2.80. Zero of the 59 compared fills are within 0.15. The bar that contains the fill, the neighboring bars, and quote volume versus base volume stay near that error. Created time and filled time fall in the same 15m bar. A search for a closed bar within 6 hours whose spike matches the rationale to two decimals hits 9 of 59, and the lag is not a fixed offset. The live sensor can read a forming or cached candle. This replay does not. The decision bar is not moved to chase the rationale.

A2 blocks 75 of 76 sensor buys on that closed bar and keeps 1 sensor buy plus the 20 non-sensor buys (21 trades). The numeric rule passes. Those thresholds are not shipped. They would gate a different candle from the one the live sensor used. Committed `entry_sensor_15m` stays at vol_spike_mult 3.0, require_ema_breakout false, and fakeout_min_body_atr_ratio 0.3.

## BTC buy and hold

| cost | net % | max DD % | end equity |
| --- | ---: | ---: | ---: |
| 0.70% | -41.83 | 48.92 | 58174.49 |
| 1.10% | -42.06 | 48.92 | 57941.21 |

The live default NAV export is context only (66,943.42, −33.06%, max DD 35.19%). A0 is the replay baseline, not that export. Exits are resimulated, so A0 will not match the live path.

## Results

| variant | cost | full net % | full max DD % | OOS net % | OOS max DD % | IS net % | trades | closed | win % | PF | folds net≥base |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A0 | 0.70% | -21.94 | 23.77 | -6.63 | 10.11 | -16.48 | 96 | 57 | 78.95 | 0.33 | 4/4 |
| A0 | 1.10% | -22.36 | 24.07 | -6.84 | 10.13 | -16.74 | 96 | 57 | 71.93 | 0.29 | 4/4 |
| A1 | 0.70% | -17.42 | 18.32 | -4.11 | 6.02 | -13.95 | 27 | 12 | 75.00 | 0.07 | 4/4 |
| A1 | 1.10% | -17.63 | 18.42 | -4.15 | 6.00 | -14.14 | 27 | 12 | 58.33 | 0.05 | 4/4 |
| A2 | 0.70% | -16.95 | 17.80 | -3.98 | 5.80 | -13.57 | 21 | 8 | 75.00 | 0.05 | 4/4 |
| A2 | 1.10% | -17.14 | 17.88 | -4.01 | 5.79 | -13.74 | 21 | 8 | 50.00 | 0.03 | 4/4 |
| A3 | 0.70% | -17.36 | 18.33 | -4.02 | 6.02 | -13.96 | 25 | 11 | 72.73 | 0.07 | 4/4 |
| A3 | 1.10% | -17.56 | 18.43 | -4.06 | 6.00 | -14.14 | 25 | 11 | 54.55 | 0.05 | 4/4 |
| A4 | 0.70% | -17.95 | 18.88 | -4.28 | 6.30 | -14.35 | 26 | 10 | 80.00 | 0.07 | 4/4 |
| A4 | 1.10% | -18.15 | 18.99 | -4.30 | 6.29 | -14.54 | 26 | 10 | 60.00 | 0.05 | 4/4 |
| A5 | 0.70% | -17.31 | 18.18 | -4.12 | 5.97 | -13.82 | 21 | 7 | 71.43 | 0.05 | 4/4 |
| A5 | 1.10% | -17.49 | 18.27 | -4.15 | 5.96 | -14.00 | 21 | 7 | 42.86 | 0.03 | 4/4 |
| B1 | 0.70% | -17.93 | 19.17 | -5.60 | 8.16 | -13.13 | 96 | 59 | 76.27 | 0.40 | 3/4 |
| B1 | 1.10% | -18.36 | 19.49 | -5.79 | 8.17 | -13.41 | 96 | 59 | 69.49 | 0.36 | 3/4 |
| B2 | 0.70% | -14.27 | 15.60 | -4.43 | 6.84 | -10.35 | 96 | 60 | 75.00 | 0.67 | 4/4 |
| B2 | 1.10% | -14.72 | 15.93 | -4.62 | 6.85 | -10.64 | 96 | 60 | 68.33 | 0.58 | 4/4 |
| B3 | 0.70% | -17.73 | 18.91 | -5.21 | 7.73 | -13.27 | 96 | 59 | 76.27 | 0.36 | 3/4 |
| B3 | 1.10% | -18.17 | 19.23 | -5.41 | 7.75 | -13.55 | 96 | 59 | 69.49 | 0.31 | 3/4 |
| B4 | 0.70% | -13.14 | 14.33 | -3.92 | 6.00 | -9.62 | 96 | 63 | 71.43 | 0.35 | 4/4 |
| B4 | 1.10% | -13.59 | 14.67 | -4.12 | 6.02 | -9.92 | 96 | 63 | 65.08 | 0.31 | 4/4 |

B0 equals A0 (same buys, same exits, no exposure cap).

### Fold nets at 0.70%

| variant | F1 | F2 | F3 | F4 |
| --- | ---: | ---: | ---: | ---: |
| A0 | -12.23 | -4.77 | -5.07 | -1.71 |
| A1 | -10.62 | -3.53 | -3.23 | -1.07 |
| A2 | -10.36 | -3.41 | -3.08 | -1.08 |
| A3 | -10.62 | -3.54 | -3.23 | -0.98 |
| A4 | -10.89 | -3.70 | -3.37 | -1.09 |
| A5 | -10.53 | -3.50 | -3.19 | -1.10 |
| B1 | -10.05 | -3.48 | -3.79 | -1.83 |
| B2 | -7.94 | -2.59 | -3.18 | -1.30 |
| B3 | -10.18 | -3.50 | -3.43 | -1.79 |
| B4 | -7.58 | -2.37 | -2.72 | -1.10 |

## Verdict

- Part (a) A1: PASS ({"full_0.70": true, "oos_0.70": true, "folds": 4, "stress_1.10": true})
- Part (a) A2: PASS ({"full_0.70": true, "oos_0.70": true, "folds": 4, "stress_1.10": true})
- Part (a) A3: PASS ({"full_0.70": true, "oos_0.70": true, "folds": 4, "stress_1.10": true})
- Part (a) A4: PASS ({"full_0.70": true, "oos_0.70": true, "folds": 4, "stress_1.10": true})
- Part (a) A5: PASS ({"full_0.70": true, "oos_0.70": true, "folds": 4, "stress_1.10": true})
- Part (b) B1: REJECT ({"full_0.70": true, "oos_0.70": false, "folds_worse": 1, "stress_1.10": false})
- Part (b) B2: PASS ({"full_0.70": true, "oos_0.70": true, "folds_worse": 0, "stress_1.10": true})
- Part (b) B3: PASS ({"full_0.70": true, "oos_0.70": true, "folds_worse": 1, "stress_1.10": true})
- Part (b) B4: PASS ({"full_0.70": true, "oos_0.70": true, "folds_worse": 0, "stress_1.10": true})
- Best passing A: A2. Best passing B: B4.
- Part (a) is a numeric pass on the published naive-as-UTC table and is not implemented. That part (a) ranking is superseded by the clock-correct addendum below. Part (b) B4 is the implementation, shadow-only and default-off. Combined A2+B4 below is a report check only.

### Combined A2 + B4

| cost | full net % | full max DD % | OOS net % | OOS max DD % | trades |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0.70% | -10.52 | 10.91 | -2.23 | 3.14 | 21 |
| 1.10% | -10.74 | 11.04 | -2.26 | 3.16 | 21 |

## What is implemented

Part (a) is not implemented. The table above is the published naive-as-UTC run. On that run A2 was the best part (a), the median absolute spike difference was 2.80, and 0 of 59 fills were within 0.15. Those part (a) figures are superseded. See the addendum. `entry_sensor_15m` stays at 3.0 / false / 0.3.

Part (b) B4 is in `risk.risk_off_exposure_limit` as a default-off shadow. Committed values: `enabled` false, `mode` `shadow`, `tenants` `[]`, cap 0.35, full trim, 24h hold, 24h hysteresis. On an eval boundary the cycle logs one `risk_off_exposure summary` line (reason, long invested ratio, cash, would-trim count), including a skip or an empty plan, and one `risk_off_exposure would_trim` line per chosen lot. That happens only when `enabled` is true, `mode` is `shadow`, and the active tenant id is in `tenants`. A missing or empty list is off for every tenant. The cycle places no sell. There is no sell function and no config mode that turns a sell on. `places_real_orders` true skips the pass. Kill switch: `enabled` false, or `tenants` `[]`. The regime symbol, timeframe, bar length, SMA length, and the other numbers are config keys. Issue #818 remains the cash-floor investigation. This block is the pre-registered part (b) that the brief labels #818.

The replay is a fixed-buy tape. Entries are the 96 filled default buys from 2026-11-04 through 2026-12-22. Variants do not re-decide entries. At 0.70%, `skipped_cash_0.70` is 0 and `entries_0.70` is 96 for A0 and for B1–B4, so the trim did not change which historical buys happened. A trim only changes exits of that tape.

At 0.70% the stored trim counts are B1 6, B2 9, B3 13, B4 11 (`trims_0.70` and `exits_0.70.risk_off_trim`). Reproduced by printing `t_close` where `simulate()` counts a trim: all 11 B4 trims at 0.70%, and all 11 at 1.10%, fall at 2026-11-07 00:00 UTC. All of them are in-sample. Out-of-sample trims: 0. That instant is inside F1 and before F2. The published OOS and later-fold gains are carry-over from that one event. This evidence does not support enabling a sell mode.

## Addendum (clock-correct rerun, 2026-12-22)

`parse_utc` uses `ledger_datetime_utc`. This rerun used that clock on a Europe/Berlin process. It did not rewrite `out/results.json`. Part (a) full window at 0.70% only.

| item | reproduced |
| --- | --- |
| Spike fills compared | 59 |
| Median absolute spike difference | 0.5115 |
| Fills within 0.15 of the live spike | 21 of 59 |
| A0 full net / max DD / trades | -21.94 / 23.77 / 96 |
| A1 full net / max DD / trades | -16.92 / 18.19 / 27 |
| A2 full net / max DD / trades | -16.95 / 17.80 / 20 |
| A3 full net / max DD / trades | -16.93 / 18.09 / 24 |
| A4 full net / max DD / trades | -18.11 / 19.04 / 27 |
| A5 full net / max DD / trades | -16.95 / 17.80 / 20 |
| Best part (a) | A1 |
| Sensor buys blocked | A1 69, A2 76, A3 72, A4 69, A5 76, of 76 |
| B4 0.70% full net / max DD | -13.14 / 14.33 |
| B4 0.70% OOS net / max DD | -3.92 / 6.00 |
| B4 trim timestamps, 0.70% and 1.10% | 11 trims, all 2026-11-07 00:00 UTC, 0 out of sample |

Part (a) stays unshipped. The 1.10% and OOS columns in the table above are the published naive-as-UTC run, not this addendum, except the B4 0.70% full and OOS pair, which matched at two decimals.

`parse_utc` uses `core.time_utils.ledger_datetime_utc`. Naive ledger stamps are process-local (Europe/Berlin on this Mac, UTC+1 in this window; UTC on a Railway host). The published `out/results.json` still reads those stamps as UTC. The addendum above is the clock-correct spot check and does not replace that file.

The replay hysteresis clock starts at the first in-window 4h close while RISK_OFF is true. A regime that was already off before 2026-11-04 waits about 24h from the window start. Production dates the streak from the close time of the first closed daily bar in the current consecutive RISK_OFF run. A streak that is already 24h old can log a would-trim on the first closed 4h bar. The two clocks can differ by up to one 4h bar plus any pre-window streak.

