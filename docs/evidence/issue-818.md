# KLTB-22 evidence (#818)

Pre-registration: `auswertungen/default_bt_2026-12-22/prereg.md`

SHA256: `24844e9ec78a74a3cfae778d3731569629a7492213729b6911d0181981447c37`

Hindsight recall at the first session start: `RECALL_FAILED` (credential-shaped payload suppressed). Not a silent skip. The follow-up recall on bank `coding-agent::trading_bot` returned memory:4b38de31-cd61-4d28-970f-5af9bf1a1911, memory:e925c913-9480-42a2-aeed-954d34d7639b, and memory:89dab376-07a9-42f8-9919-6cfee16381f8. None of those memories is this trim. Git, `AGENTS.md`, and committed `config.json` stay the source of truth.

Coder model: grok.

Paper replay of the default tenant, 2026-11-04 through 2026-12-22, cash 100,000 USDT. Exits are resimulated. The baseline is that replay (A0 equals B0), not the live NAV export (−33.06%, max DD 35.19%).

Issue #818 is the open cash-floor investigation (default cash near 10% while rejects quote 18% of NAV). It is not an exposure-limit spec. The pre-registration labels part (b) as #818. This change adds that pre-registered B4 rule as a default-off shadow. The cycle does not sell. It does not change `cash_policy`.

## Existing in code

Before this change, `evaluate_entry_sensor_15m` already read `vol_spike_mult`, `fakeout_min_body_atr_ratio`, `require_ema_breakout`, and `block_buy_if_rsi_4h_above`. Committed sensor values stay 3.0 / 0.3 / false. `sensor_entry_policy` is the MOMENTUM hold override (`default_mode` shadow). `position_capacity.risk_off_cap_to_base` caps the slot ceiling and does not trim invested ratio. `cash_policy` is the adaptive cash floor. `slot_eviction.plan_slot_eviction` frees one slot for a new entry (#111). `market_policy_fusion` is not a BTC daily SMA20 trim. `short_admission.max_exposure_pct` is a short ceiling. No `risk.risk_off_exposure_limit` block existed. Related open issues: #784 (BTC regime filter for entries), #94 (weak-market exits).

## Decision

Part (a) passes numerically. Best variant A2. It is not implemented. The score uses the last closed 15m bar before the fill. That bar does not match the live spike rationale (median absolute difference 2.80, 0 of 59 within 0.15). A2 blocks 75 of 76 sensor buys on that bar. Shipping the A2 thresholds would gate a different candle.

Part (b) B4 passes the pre-registered numbers and is shipped as a default-off shadow. Cap 0.35, full trim, 24h minimum hold, 24h hysteresis stay in config. `enabled` is false, `mode` is `shadow`, and `tenants` is empty. The cycle logs a would-trim only when enabled is true, mode is shadow, and the active tenant is in that list. It places no sell. Config cannot turn the sell on. B1 fails (OOS drawdown cut 1.95pp and the 1.10% stress). B2 and B3 also pass the numbers; B4 has the better full-window net and the lower full-window drawdown. Those two are not the shipped rule. A4 blocks 70 of 76 sensor buys. The only RISK_ON daily span is 2026-11-05 00:00 UTC through 2026-11-06 00:00 UTC.

The replay is a fixed-buy tape. Entries are the 96 filled default buys. At 0.70%, `skipped_cash_0.70` is 0 and `entries_0.70` is 96 for A0 and for B1–B4, so the trim did not change which historical buys happened. Stored trim counts at 0.70% are B1 6, B2 9, B3 13, and B4 11 (`trims_0.70`, `exits_0.70.risk_off_trim`). Individual trim dates are not in `out/results.json`. The 1.10% trim counts are not stored. Do not invent dates.

`parse_utc` and the runtime entry clock use `core.time_utils.ledger_datetime_utc`. Naive stamps are process-local. The published result table was computed by reading those stamps as UTC and is not recomputed. On this Mac that offset is about one hour (Europe/Berlin, UTC+1 in this window). On a UTC host the same naive string is UTC.

The replay hysteresis clock starts at the first in-window 4h close. Production dates the streak from the close time of the first closed daily bar in the current consecutive RISK_OFF run.

Kill switch: `enabled` false, or `tenants` `[]`. `places_real_orders` true skips the pass. Rollback does not change `entry_sensor_15m`. Open shorts are outside the long invested ratio and are not trim candidates.

## Before / after

Replay metrics. Before is A0/B0. After is B4. Costs are round-trip.

| metric | before | after |
| --- | --- | --- |
| Full net % at 0.70% | -21.94 | -13.14 |
| Full max DD % at 0.70% | 23.77 | 14.33 |
| OOS net % at 0.70% | -6.63 | -3.92 |
| OOS max DD % at 0.70% | 10.11 | 6.00 |
| Full net % at 1.10% | -22.36 | -13.59 |
| Full max DD % at 1.10% | 24.07 | 14.67 |
| OOS net % at 1.10% | -6.84 | -4.12 |
| OOS max DD % at 1.10% | 10.13 | 6.02 |
| Folds with net more than 0.05pp worse than baseline at 0.70% | 0 | 0 |
| Trades (full, both costs) | 96 | 96 |
| `entry_sensor_15m` vol_spike_mult / require_ema_breakout / fakeout_min_body_atr_ratio | 3.0 / false / 0.3 | 3.0 / false / 0.3 |
| `risk.risk_off_exposure_limit` | absent | present, enabled false, mode shadow, tenants empty, cap 0.35, full trim, hold 24h, hysteresis 24h. No sells. |

Full walk-forward table: `auswertungen/default_bt_2026-12-22/report.md`.

Combined A2+B4 at 0.70% was full net −10.52% and max DD 10.91% (21 trades). It is a report check only. A2 is not in the code, so the combined path is not what this change ships.

BTC buy and hold at 0.70% was net −41.83% and max DD 48.92%. It is not a pass gate.

`owner-approved` is not set on this pull request. The money-path unit job stays red until Jens or Kay adds that label. Do not merge before a non-Grok review and the Claude Opus final review.
