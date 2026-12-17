# KLTB-17 MOMENTUM sensor hold — walk-forward (2026-12-09)

Pre-registered in `auswertungen/kltb17_sensor_hold/addendum.md` (sha256
`9d7fde1f6b95bed4db9775dcc0865a8e6f728e55d1f43ac083383bed78720704`, commit `0414ac1`)
before this run. Parent criteria are plan.md items 1–6
(`auswertungen/kltb15_henry_entries/plan.md`, sha256
`b9df7c9ea8050daca99f2af38a36423558517536ed8fd1caf659c7c543a9c190`). The plan file was not edited.
Machine output: `auswertungen/kltb17_sensor_hold/out/results.json`.

## Decision

`shadow` for henry and for default. `allow_with_conditions` is not committed.

The frozen rule grants `allow_with_conditions` only when criteria 1–6 all hold and market cap comes
from a point-in-time source and `market_block` is applied from a tape and 15m history covers every
plan fold from 2026-08-01 through 2026-12-06. None of those coverage conditions hold, and the
numeric criteria do not all hold either. The decision sleeve therefore has n = 0: a missing market
cap excludes every entry. The numbers below are the deviation sleeve that skips only that exclude.
They are labeled `mcap_not_applied` and they do not decide the mode.

## What was run

- Universe: 76 Gate USDT symbols from the KLTB-12 1h cache whose median UTC-daily quote volume in
  July 2026 was at least 600,000, plus BTC/USDT for the hold benchmark. 76 frames fetched.
- 15m: public Gate candles, pages of 999 bars, stop on "too long ago". Every file hit that limit.
  First bar 2026-08-27T20:00:00Z, last bar 2026-12-09T21:15:00Z. About 9,990 bars each.
- Sensor: committed `entry_sensor_15m` with mode forced to `active`. Parity check of spike and
  body/ATR against `MarketService.compute_15m_sensor_metrics` on the first non-BTC frame. The run
  stops on a mismatch. This run passed that check.
- Size: `resolve_sensor_usdt` on the MOMENTUM hint = 1,000 USDT (`0.30 × 4,500`, capped by
  `max_usdt_absolute`).
- Mode: `resolve_trading_mode` with grid 0.4 / momentum 0.6. Only MOMENTUM entries are kept.
  Tier comes from `volatility_tier` on the committed `volatile_altcoin` block. Coin class comes
  from `classify_coin`. No coin list was added in the script.
- Henry filters: trend SMA 3, max extension 20 %, max pump 24 h 20 % via `evaluate_trend_filter`;
  chase versus the previous completed UTC daily close at the committed chase cap (15 %); liquidity
  size ≤ 2 % of the prior 96 15m quote bars. Missing previous close excludes henry.
- Default: no trend filter and no chase. Same liquidity rule. Same missing-mcap exclude on the
  decision sleeve.
- Entry: next 15m open. The signal bar is not filled. Costs: exit/entry − 1 − 0.011.
- Book: 16 × 1,000, at most 16 open, one lot per symbol.
- Exits: T72 = 72 h time exit. S1 = safety TP +18 % before the stop, trail armed at +10 % and
  exited at max(peak × 0.94, entry × 1.06), hard stop −25 %, otherwise 14 days.
- Primary signals in [2026-08-01, 2026-12-06) that also exist in the fetched bars. Signals in
  [2026-12-06, 2026-12-09] are extra and are not in the criteria.
- Drawdown marks every 4th 15m bar of an open lot, plus the exit. It is not a bar-by-bar path.
- `gate_tradeable`, `venue_ok`, and memory flags were left unknown. `market_block` was not replayed.
- Raw MOMENTUM candidates after the sensor, the dip-buy skip, liquidity, and the mode filter: 301.

## Release harness

`python -m backtest.harness` replays a recorded order tape and the bot's exit and DCA code. It has
no generator for a new 15m sensor entry. It is not this check. This walk-forward is the check.

## Counterfactual sleeve (mcap not applied)

Primary window. Net is after 0.011. Drawdown is the sampled sleeve peak-to-trough as a percent of
16,000. Folds: 7 of 10 counted (2026-08-31 through 2026-11-29). 2026-08-01, 2026-08-16, and
2026-12-14 are not counted. A missing fold is not positive, so item 4 cannot pass.

| tenant | exit | n | net USDT | % of sleeve | max DD % | folds positive / counted | net without best day | net without best symbol |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| henry | S1 | 29 | −549.86 | −3.44 | 6.40 | 1 / 7 | −767.86 | −1,109.06 |
| henry | T72 | 23 | 1,739.92 | 10.87 | 16.40 | 3 / 7 | −292.36 | 442.21 |
| default | S1 | 143 | −3,464.11 | −21.65 | 34.10 | 0 / 7 | −4,024.64 | −3,979.32 |
| default | T72 | 63 | 5,162.24 | 32.26 | 24.72 | 3 / 7 | −302.97 | 414.77 |

Henry against the stored NAV curve (31 overlap days, curve ends 2026-12-04), S1 exits booked on
the exit date: Ist end 97,215.88, combo end 96,357.02, sleeve on those dates −858.86. Ist max DD
on that curve 2.78 %. Combo max DD 3.64 %. Frozen diagnosis Ist DD remains 4.33 % (cap 6.33 %).
The combo daily DD is inside the cap. The sleeve's own sampled S1 DD is 6.40 %, which is outside
the cap. Tenant + sleeve is below tenant-Ist.

Default has no NAV series in the repo. Criteria 1 and 2 are not met for default.

Plan-window BTC hold (close at 2026-08-01 to the last primary close, minus 0.011) is not
computable: Gate serves no 15m bar at or before 2026-08-01. `btc_hold_pct` in the result file is
null, so the "sleeve > BTC hold" clause fails.

Observable BTC hold, first served close 2026-08-27T20:00:00Z to the last close at or before
2026-12-06T00:00:00Z, minus 0.011: **−47.06 %**. This is not the frozen comparison. On this shorter
window the four sleeve returns are all above −47 %. That fact does not repair the missing plan
start, the missing folds, the negative S1 nets, the drawdowns, or the best-day dependence.

## Extra window (not in the criteria)

Signals with a signal time in [2026-12-06, 2026-12-09], same book rules, reported separately:

| tenant | exit | n | net USDT |
| --- | --- | --- | --- |
| henry | S1 | 4 | −88.75 |
| henry | T72 | 3 | 250.39 |
| default | S1 | 9 | −169.88 |
| default | T72 | 7 | 205.85 |

## Why the mode is shadow

| item | henry | default |
| --- | --- | --- |
| 1 net, vs Ist, vs plan BTC | S1 negative; combo below Ist; plan BTC missing | S1 negative; no Ist; plan BTC missing |
| 2 DD cap 6.33 % | S1 sleeve 6.40 %; T72 sleeve 16.40 % | no Ist DD; sleeve DD 34 % / 25 % |
| 3 n ≥ 30 | S1 29, T72 23 | S1 143, T72 63 |
| 4 ≥ 6 of 10 folds | 7 folds exist; S1 1 positive, T72 3 | 7 folds exist; S1 0, T72 3 |
| 5 both exits positive | no | no |
| 6 without best day and best symbol | T72 fails the day drop | T72 fails the day drop |
| point-in-time mcap | not applied | not applied |
| market_block tape | not replayed | not replayed |
| 15m from 2026-08-01 | starts 2026-08-27 | starts 2026-08-27 |

Committed `config.json`: `entry_sensor_15m.momentum_hold_override.default_mode` = `shadow`,
`tenant_modes` = `{}`. `hold_override_by_mode.MOMENTUM` remains `block` so a config without the
new block keeps today's behavior.
