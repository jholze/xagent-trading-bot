# KLTB-12 — Pre-registered backtest: burst/cluster limit for henry `gainer_relvol`

Status: **pre-registration**. Written and hashed (`plan.md.sha256`) and committed locally **before** any
candle data was fetched and before any result was computed. Nothing in this file may be changed after the
commit; deviations are listed in the report as such.

Date: 2026-12-04, branch `task/kltb12-burst-limit-bt` (from `origin/staging` 21efaa2).
Author: Claude Code session (model `claude-opus-5-5`).

## 0. What was already known before this plan (no result peeking beyond this)

- The brief's facts: henry `gainer_relvol` 22 evaluable buys, 0 positive at 72h, median −7.1 %, cluster on
  2026-11-23 (9 buys 13:37–15:41 Berlin after a BTC spike, all negative at 24h/72h).
- The henry fill tape was pulled (xagent MCP, read-only, `orders tenant=henry hours=700 statuses=filled
  limit=200`): 54 fills, **22 `gainer_relvol` buys** (2026-11-05 … 2026-12-01). Only symbols, times,
  sizes and fill prices were looked at, no outcomes computed. Paper fill slippage is visible in the tape:
  execution price = request price × 1.002 on buys, × 0.998 on sells.
- Consequence fixed now: on real fills n = 22 < 30, so **Part A cannot pass the n ≥ 30 gate**; Part B
  (signal replay on candles) is the deciding test.

## 1. Spike definition (exactly as in the bot)

Code read: `services/gainer_universe/relvol_pure.py::detect_ignition_at_t` (pure candle detector),
`services/gainer_signal/relvol_tracker.py::RelvolTracker.evaluate` (production WS ticker path, same rule on
24h-ticker deltas), `services/gainer_signal/bot_http.py` (RelVol consume path),
`services/gainer_universe/relvol_shadow.py::size_usdt_for_signal`, `risk/risk_manager.py`
(`relvol_min_trade_usdt`). Committed `config.json` `gainer_relvol_shadow`: `mult 10`, `win 12`,
`cooldown_hours 8`, `min_ign_qvol 5000`, `baseline_floor 100`, `min_nonzero 0.25`, `require_green true`,
`max_open 8`, `max_buys_per_day 8`, `participation 0.02`, `max_pct_of_vol_24h 0.02`, mode `trade`;
`risk.relvol_min_trade_usdt 1000`; `max_usdt_per_trade 4500`.

Replay spike at closed 1h bar `t` of a pair = the bot's own function `detect_ignition_at_t` (imported, not
copied) on Gate quote volume (`qvol_gate_rest`, candle field 1), opens, closes, with the config values
above, plus the 8h per-symbol cooldown as in `find_signals_ccxt`. Signal time = bar close (open_ts + 1h).

**Tradable spike** (the unit counted for K and the candidate for a buy) = replay spike that also passes the
reproducible bot-side gates before caps:
- pair is `*/USDT`, not a leverage token (`is_leverage_symbol`), base not a stablecoin;
- size = `size_usdt_for_signal(qvol_1h=qvol[t], abs_vol_24h=sum(qvol[t-23..t]), cfg(mode=trade),
  max_usdt_per_trade=4500)` ≥ 1000 USDT (`relvol_min_trade_usdt`).
- The `max_pct_24h` extension cap is **not** applied: the production WS path sends `pct_24h = 0.0`, so the
  cap never fires in production.

Not reproducible on candles (documented limitation, not modelled): `long_mcap` guard, venue order-book gate,
coin-facts memory gate, risk size multiplier, intra-hour timing of the WS path, pairs delisted before
2026-12-04 (survivorship).

## 2. Rule family (grid fixed now, nothing added later)

Burst active at candidate time `t` ⇔ number of **distinct symbols** with a tradable spike whose signal time is
in `(t − W, t]` (candidate included) is ≥ K.

Cap: if burst active and the number of executed `gainer_relvol` buys with entry time in `(t − W, t]` is ≥ N,
the candidate is skipped.

Grid: N ∈ {1, 2, 3} × W ∈ {2h, 4h, 6h} × K ∈ {3, 5} = **18 variants**. Plus:
- `baseline` = current henry rule (no burst cap) = "henry-Ist" proxy in Part B;
- `off` = `gainer_relvol` off (no trades, PnL 0, DD 0).

**Multiple testing:** 18 cap variants + `off` = 19 rule variants against the baseline (plus the walk-forward
selector). No p-values are claimed; a Bonferroni-style reading would need α = 0.05/19 ≈ 0.0026. Robustness
criterion 5 below is the guard against a lucky grid point.

## 3. Part B — signal replay (deciding test)

Data: Gate public REST `/api/v4/spot/candlesticks`, interval 1h, all currently tradable `*_USDT` spot pairs
(non-leverage, non-stable base), 2026-05-31 00:00 UTC → 2026-12-04 00:00 UTC (first day = detector
warm-up). BTC_USDT from the same source. The raw data are cached under `data/` with a sha256 manifest.

Portfolio simulation (per variant, continuous over the whole period, hourly event order):
- Candidates at the same signal time are processed in descending `factor` (qvol/baseline), then symbol.
- Bot caps (all variants incl. baseline): symbol already open in the sleeve → skip; open relvol lots ≥ 8 →
  skip; relvol buys on the same Berlin calendar day ≥ 8 → skip. Then the variant's burst cap.
- Entry: signal bar close. Size: the tradable-spike size above (risk multiplier = 1).
- Exit: **time exit 72h after entry** at that bar's close (target of Jens: hold top gainers long enough).
  No stop / TP modelled (henry's exit stack is not reproducible on candles). Sensitivity only (not part of
  the decision): 24h time exit.
- Costs: 0.70 % round-trip fees + 0.20 % slippage per side (paper fill model seen in the tape) ⇒
  `net_ret = P_exit / P_entry − 1 − 0.011`.
- Last entry 2026-11-28 23:00 UTC so every 72h exit lies inside the data.

Metrics: sleeve capital C = max_open × max_usdt_per_trade = 8 × 4500 = 36 000 USDT. Net PnL (USDT) =
Σ size × net_ret; return % = net PnL / C. Max drawdown from the hourly mark-to-market sleeve equity (open lots
at bar close minus the exit-side cost), in USDT and % of C. BTC hold: C in BTC over the same window, 1.10 %
round-trip cost, DD from hourly closes.

Walk-forward: test folds k = 0..9, test_k = [2026-07-01 + 15k d, +15 d) (last fold ends 2026-11-28), train_k =
the 30 days before test_k. Selector: on train_k, pick the variant (18 cap variants or `baseline`) with the
highest net PnL; ties → `baseline`, then larger N, then larger K, then smaller W. Apply it to test_k: trades of
that variant (from its continuous simulation) with entry in test_k. OOS = union of the 10 test folds
(2026-07-01 → 2026-11-28 entries).

## 4. Part A — real henry fills (information, n = 22)

The 22 real `gainer_relvol` buys, real execution price and real USDT size. Outcome = 72h time exit at the
close of the 1h bar containing fill time + 72h, `net = P_exit × 0.998 / P_exec − 1 − 0.007` (buy slippage is
already in P_exec). henry-Ist = all 22. Variant = keep/skip each buy in time order with the same rule; K counts
distinct symbols with a replay tradable spike (signal time in `(t − W, t]`) united with the real relvol buy
symbols in `(t − W, t]`; N counts kept real buys in `(t − W, t]`. BTC hold over 2026-11-05 → 2026-12-04.
Validation (reported, never used for tuning): share of the 22 real buys that have a replay spike of the same
symbol within ±3h.

## 5. Success criterion (fixed now; **all** must hold, else no code change)

On Part B OOS (walk-forward selector):
1. OOS net return after costs > baseline (henry-Ist proxy) **and** > BTC hold over the same OOS window.
2. OOS max drawdown ≤ baseline max drawdown.
3. n ≥ 30 executed buys in OOS.
4. Selector net PnL > baseline net PnL in the majority of test folds (≥ 6 of 10; equal = not better).
5. Robustness: the best fixed variant over the full OOS window must beat the baseline, and at least one grid
   neighbour (one parameter one step away) must also beat the baseline. A lone positive grid point fails.
6. Part A (real fills): the best fixed Part-B variant must not be worse than henry-Ist on the 22 real buys.
   (Part A alone is "nicht belastbar" because n = 22 < 30.)

If any criterion fails: decision "kein Umbau", reason documented in `report.md`. No issue, no PR.
If all hold: English GitHub issue (duplicate check), PR against `staging` only, review gate per AGENTS.md.

## 6. Outputs

`auswertungen/kltb12_burst_limit/`: `plan.md`, `plan.md.sha256`, `bt_burst_limit.py`, `data/` (fills JSON,
candle cache manifest), `out/results.json`, `report.md`.
