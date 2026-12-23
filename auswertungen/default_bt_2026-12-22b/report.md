# KLTB-22b live-candle check (stopped after Step 1)

- Date: 2026-12-23
- Coder: Grok (`grok-4.7`)
- Base: `origin/staging` `64199b7bd917dfbf6cb3fd2412c82b6ef405a094`
- Tenant: default paper fills, window of the KLTB-22 export (2026-11-04 through 2026-12-22)
- This file records the live-candle inventory and the reconstruction check. No variant was scored. No `prereg.md` was written, because the check stopped before a replay.

## Hindsight

Recall on bank `coding-agent::trading_bot` at `http://127.0.0.1:8888` (`POST /v1/default/banks/coding-agent::trading_bot/memories/recall`):

- `memory:67b1c4b0-4cad-45fb-aa92-bd93cf5ca943` — filled orders often lack the winning layer; the 15m path was described with a global 4h RSI cap of 65 and the old path `intelligence/entry_sensor_15m.py`. Git wins: the function is `strategies/entry_sensor_15m.py`, and the value passed as `rsi_4h` is `market.rsi` of the resolved coin timeframe.
- `memory:9bfc21da-c9f6-44a8-ada7-e53f3319b46d` — live job reason `entry_15m_vol_spike`.
- `memory:5fb0883f-bda4-4fde-8be2-11d5f80c1c58` — the 15m sensor honors a coin-profile soft block when mode is active.
- `memory:b102ee87-0713-4c4d-809d-9a75e667ef1c` — paper epoch `e20261104T095950Z`, default and henry start at 100,000 USDT, default keeps the 15m sensor.
- No recalled fact describes the KLTB-22 closed-bar versus forming-bar gap. The KLTB-22 report and the code below are the source for that.

## Existing in code

The live sensor does not drop the last row. It scores whatever candle the exchange returned last. On Gate that last row is the candle that is still open.

- `services/market_service.py` `compute_15m_sensor_metrics` (lines 373–413). Needs `vol_avg_period + 2` rows. Volume spike is `volume[-1] / rolling_mean(volume, vol_avg_period)[-1]`. The mean includes the last row. EMA is `talib.EMA(close, ema_period)` (committed period 9). `price_momentum` is `close[-1] > ema[-1]` and `close[-2] <= ema[-2]`. Body/ATR is `abs(close[-1] - open[-1]) / ATR(14)[-1]`. ATR includes the last row. `swing_low_5` is the min low of the last five rows, including the last row.
- `services/market_service.py` `_fetch_ohlcv` (lines 528–552) calls `ccxt.gate.fetch_ohlcv(symbol, timeframe, limit)` and does not drop a row. CCXT `parse_ohlcv` maps Gate field index 6 (base volume) to volume, the same column the KLTB-22 cache stores. A public `GET /api/v4/spot/candlesticks?currency_pair=BTC_USDT&interval=15m&limit=2` on 2026-12-23 returned the latest row with `is_closed=false` and an age under 900 seconds. That row is `iloc[-1]`.
- `services/entry_sensor_loop.py` lines 325–356. Limit is `vol_avg_period + 30` (50 with the committed period 20). The loop fetches 15m, calls `compute_15m_sensor_metrics`, then `passes_vol_spike_prefilter`. In active mode with the eval queue accepting the job, those metrics are enqueued and not recomputed (`enqueue_entry_15m_eval`).
- `services/eval_queue_runtime.py` `_process_entry_15m_job` lines 146–186. The worker uses the stashed metrics. It refetches only when the stash is empty, then calls `process_entry_sensor` with the same dict.
- `strategies/entry_sensor_15m.py` `passes_vol_spike_prefilter` lines 73–85 and `evaluate_entry_sensor_15m` lines 152–187. Gates are spike, then `rsi_4h`, then body/ATR, then `require_ema_breakout` against `metrics["price_momentum"]`. The rationale formats the spike with two decimals: `15m vol spike {spike:.2f}x` (line 207).
- `strategies/decision_engine.py` lines 293–351. Pending metrics are consumed; otherwise `fetch_15m_sensor_metrics` runs again. `rsi_4h` is `float(market.rsi)`, not a separate closed 4h series. `market.rsi` is `indicators["rsi"]` from `fetch_ohlcv_and_indicators` on the resolved coin timeframe (`build_market_context`, lines 534–628). `indicators_from_df` (lines 152–165) reads RSI, ATR, and `vol_multiplier` from `iloc[-1]` of that same fetch, which also includes the still-open bar of that timeframe. `_ohlcv_limit_for_decision` (lines 528–532) asks for 300 bars because `regime_detector.enabled` is true.
- The ticker last price is the order price (`services/signal_orchestrator.py` `process_entry_sensor`, lines 585–603). It is not written into the candle close, the spike, the body, or the EMA.
- `services/order_service.py` `_now` (lines 132–134) stores `datetime.now().isoformat()` with no timezone. `core/time_utils.py` `ledger_datetime_utc` (lines 148–169) reads a naive stamp as process-local: UTC on Railway, Europe/Berlin on this Mac. The paper bot that wrote these fills runs on Railway, so the writer clock is UTC. Both readings are reported. Created and filled times differ by seconds and fall in the same 15m bucket.
- Committed `config.json` `entry_sensor_15m` (lines 1953–1972): mode `active`, `poll_interval_sec` 20, `min_poll_gap_sec_per_coin` 20, `vol_spike_mult` 3.0, `vol_avg_period` 20, `ema_period` 9, `require_ema_breakout` false, `fakeout_min_body_atr_ratio` 0.3, `block_buy_if_rsi_4h_above` 65. The snapshot is taken on that poll, then the order `created` stamp is written when the order object is built, after the queue runs.

KLTB-22 scored the last closed 15m bar (open + 900 seconds at or before the fill). That bar is the previous row, not `iloc[-1]`, whenever the fetch includes the open candle. The live path does not do that.

## What was compared

Source: `auswertungen/default_bt_2026-12-22/data/default_orders_filled.json` (copied with the KLTB-22 export; not modified there).

- 96 buys. 76 have `source == entry_sensor_15m`.
- 59 of those 76 have `entry_lineage` with a rationale spike (`15m vol spike X.XXx`), `rsi`, `volume_factor`, and `extended.atr_pct`.
- 17 have no `entry_lineage` and no stored spike, RSI, or volume factor. They cannot match a stored field.

`volume_factor` is `SignalAnalysis.vol_multiplier` (`decision_engine.py` line 2031, `entry_lineage.py` lines 230–232): mean of the last four timeframe volumes divided by the 20-bar rolling mean at `iloc[-1]`. It is not the 15m spike. The top-level lineage `atr_pct` is null on all 59; the measured value sits in `extended.atr_pct`.

Candles: the KLTB-22 Gate 15m cache (read only). Finer bars: public Gate 5m, cached under `data/gate_5m/`. Gate rejects anything older than 10,000 points. On 2026-12-23 that is about seven days of 1m and 5m from 2026-11-18 13:08 UTC. Eight of the 59 spike orders are before that 5m cutoff. The 1m series does not cover the window, so the forming bar was rebuilt from 5m (three slots per 15m). A strict bar uses only 5m slots that had already closed at `created`. A prorated bar adds `elapsed/300` of the current 5m volume. A full bar includes that 5m slot's whole volume (up to five minutes past the decision).

Spike parity uses `MarketService.compute_15m_sensor_metrics` on the 49 closed 15m bars before `created` plus that rebuilt row. A hit within 0.05 is the tolerance used for the 80% line (the rationale itself is rounded to 0.01).

## Match rate

| clock of the naive `created` stamp | candle | compared | median abs spike error | within 0.05 | within 0.15 |
| --- | --- | ---: | ---: | ---: | ---: |
| UTC (Railway writer) | last closed 15m | 59 | 2.802 | 0 / 59 (0%) | 0 / 59 (0%) |
| UTC | completed 15m bucket that contains `created` | 59 | 2.935 | 0 / 59 | 0 / 59 |
| UTC | 5m forming, prorated | 51 | 3.375 | 0 / 51 | 0 / 51 |
| Europe/Berlin (`ledger_datetime_utc` on this Mac) | last closed 15m | 59 | 0.511 | 16 / 59 (27.1%) | 21 / 59 (35.6%) |
| Europe/Berlin | completed 15m bucket that contains `created` | 59 | 0.932 | 9 / 59 (15.3%) | 11 / 59 (18.6%) |
| Europe/Berlin | 5m forming, strict | 38 | 1.947 | 3 / 38 (7.9%) | 7 / 38 (18.4%) |
| Europe/Berlin | 5m forming, prorated | 51 | 1.857 | 8 / 51 (15.7%) | 16 / 51 (31.4%) |
| Europe/Berlin | 5m forming, full current 5m | 51 | 1.478 | 8 / 51 (15.7%) | 10 / 51 (19.6%) |

The Berlin closed-bar row is the KLTB-22 addendum (21 of 59 within 0.15, median 0.511). Quote volume instead of base volume does not change the UTC closed-bar median (2.805).

Same orders, coin-timeframe indicators versus the stored lineage (last closed aggregated bar):

| field | UTC median abs | UTC within a tight band | Berlin median abs | Berlin within a tight band |
| --- | ---: | ---: | ---: | ---: |
| `rsi` (band 0.5) | 5.90 | 2 / 59 (3.4%) | 5.05 | 3 / 59 (5.1%) |
| `volume_factor` (band 0.05) | 0.253 | 8 / 59 (13.6%) | 0.329 | 7 / 59 (11.9%) |
| `extended.atr_pct` (band 0.05) | 2.00 | 0 / 59 | 2.18 | 0 / 59 |

Counting the 17 buys with no stored field as non-matches would put every rate at or below 59/76 (77.6%) even if all 59 had matched. They did not.

## Why this stops

The best reconstruction is 16 of 59 spikes within 0.05 (27%). That is below 80%. The 5m forming candle, which is the live `iloc[-1]` row as far as retained public OHLCV can rebuild it, is worse than the last closed bar. RSI, volume factor, and ATR percent from the same decision miss the same way, so the miss is not a spike-formula quirk. `compute_15m_sensor_metrics` has used this ratio since `a2e11fe` (2026-06-29).

A variant replay on these candles would gate a different bar from the one that produced the stored `15m vol spike` text. The task says to stop when the match rate is under 80%. No A0–A5 run, no pre-registration, no config change, no pull request.

Scripts: `auswertungen/default_bt_2026-12-22b/match_forming.py` (5m forming check, writes `out/forming_match.json`). The 15m closed-bar and lineage-field checks are one-shot against the KLTB-22 cache and `MarketService.compute_15m_sensor_metrics`.
