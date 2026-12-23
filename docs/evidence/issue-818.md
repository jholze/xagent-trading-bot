# KLTB-22 evidence (#818)

Pre-registration: `auswertungen/default_bt_2026-12-22/prereg.md`

SHA256: `24844e9ec78a74a3cfae778d3731569629a7492213729b6911d0181981447c37`

Hindsight recall at the first session start: `RECALL_FAILED` (credential-shaped payload suppressed). Not a silent skip. The follow-up recall on bank `coding-agent::trading_bot` returned memory:4b38de31-cd61-4d28-970f-5af9bf1a1911, memory:e925c913-9480-42a2-aeed-954d34d7639b, and memory:89dab376-07a9-42f8-9919-6cfee16381f8. The Opus R2 follow-up returned memory:9d63e6e2-a02e-48f6-a978-96e16960888f, memory:d4866b22-21ec-46d1-b4a9-2dce5d4544d2, memory:e925c913-9480-42a2-aeed-954d34d7639b, memory:afe61cf0-bf82-46dd-805e-3656c889e13f, and memory:dcda86c1-50c2-4ec4-980d-37280c730215. The Opus R3 follow-up returned memory:f0eb1fe3-4e41-43f2-82bb-d5442a3a4e2f, memory:9d63e6e2-a02e-48f6-a978-96e16960888f, memory:c1a76938-8e2f-4bb0-9e7f-67c47c69f359, memory:d4866b22-21ec-46d1-b4a9-2dce5d4544d2, memory:8970d88a-5ed6-4735-9fa7-2d83009cf0e8, memory:dcda86c1-50c2-4ec4-980d-37280c730215, memory:4b38de31-cd61-4d28-970f-5af9bf1a1911, and memory:be4ed4ed-c01b-44b4-a9d4-ce34d9aec9f7. None of those memories is this trim. Git, `AGENTS.md`, and committed `config.json` stay the source of truth. This file is the money-path evidence (`docs/evidence/issue-818.md`). The duplicate `docs/evidence/kltb22_default_bt_818.md` was removed. The review gate matches `issue-<id>.md` when the PR cites `#818`.

Coder model: grok.

Paper replay of the default tenant, 2026-11-04 through 2026-12-22, cash 100,000 USDT. Exits are resimulated. The baseline is that replay (A0 equals B0), not the live NAV export (−33.06%, max DD 35.19%).

Issue #818 is the open cash-floor investigation (default cash near 10% while rejects quote 18% of NAV). It is not an exposure-limit spec. The pre-registration labels part (b) as #818. This change adds that pre-registered B4 rule as a default-off shadow. The cycle does not sell. It does not change `cash_policy`.

## Existing in code

Before this change, `evaluate_entry_sensor_15m` already read `vol_spike_mult`, `fakeout_min_body_atr_ratio`, `require_ema_breakout`, and `block_buy_if_rsi_4h_above`. Committed sensor values stay 3.0 / 0.3 / false. `sensor_entry_policy` is the MOMENTUM hold override (`default_mode` shadow). `position_capacity.risk_off_cap_to_base` caps the slot ceiling and does not trim invested ratio. `cash_policy` is the adaptive cash floor. `slot_eviction.plan_slot_eviction` frees one slot for a new entry (#111). `market_policy_fusion` is not a BTC daily SMA20 trim. `short_admission.max_exposure_pct` is a short ceiling. No `risk.risk_off_exposure_limit` block existed. Related open issues: #784 (BTC regime filter for entries), #94 (weak-market exits).

## Decision

Part (a) is not implemented. The published walk-forward table read naive ledger stamps as UTC. On that run the median absolute spike difference was 2.80, 0 of 59 fills were within 0.15, and A2 was the best part (a). Those part (a) figures are superseded.

Clock-correct rerun on this Mac (`core.time_utils.ledger_datetime_utc`, process zone Europe/Berlin), 0.70% costs, full window only. Spike compared on 59 sensor fills: median absolute difference 0.5115, 21 of 59 within 0.15. Full-window net: A0 −21.94% (96 trades), A1 −16.92% (27 trades, blocks 69 of 76 sensor buys), A2 −16.95% (20 trades, blocks 76 of 76), A3 −16.93% (24 trades, blocks 72 of 76), A4 −18.11% (27 trades, blocks 69 of 76), A5 −16.95% (20 trades, blocks 76 of 76). A1 is the best part (a) on that rerun. The scored bar is still not the live spike bar for most fills. `entry_sensor_15m` stays at 3.0 / false / 0.3. This rerun did not recompute the 1.10% columns or the part (a) OOS and fold columns.

Part (b) B4 passes the pre-registered numbers and is shipped as a default-off shadow. Cap 0.35, full trim, 24h minimum hold, 24h hysteresis stay in config. `enabled` is false, `mode` is `shadow`, and `tenants` is empty. On an eval boundary the cycle logs one `risk_off_exposure summary` line (reason, long invested ratio, cash, would-trim count, unpriced count), including a skip or an empty plan, and one `risk_off_exposure would_trim` line per chosen lot. It places no sell. There is no sell function. Config cannot turn a sell on. A missing or empty candle set logs `reason=regime_unknown` and does not mark the 4h boundary, so a later cycle inside the slack window retries. A candle-fetch exception logs `reason=regime` and also retries. A genuine risk-on still logs `reason=risk_on` and marks the boundary. An unpriced long is not reported as ratio 0 or `reason=none`. The summary then says `invested_ratio=na` and `unpriced=N`. When nothing is trimmed the reason is `unpriced`. B1 fails (OOS drawdown cut 1.95pp and the 1.10% stress). B2 and B3 also pass the numbers; B4 has the better full-window net and the lower full-window drawdown. Those two are not the shipped rule. The only RISK_ON daily span in the published run is 2026-11-05 00:00 UTC through 2026-11-06 00:00 UTC.

The replay is a fixed-buy tape. Entries are the 96 filled default buys. At 0.70%, `skipped_cash_0.70` is 0 and `entries_0.70` is 96 for A0 and for B1–B4, so the trim did not change which historical buys happened. Stored trim counts at 0.70% are B1 6, B2 9, B3 13, and B4 11 (`trims_0.70`, `exits_0.70.risk_off_trim`).

Reproduced on this Mac by printing `t_close` where `simulate()` counts a trim, 0.70% costs, B4: 11 trims, all at 2026-11-07 00:00 UTC. All 11 are in-sample (before 2026-11-26). Out-of-sample trims: 0. That instant is inside fold F1 (2026-11-04 through 2026-11-16) and before F2. The published OOS net, OOS drawdown, and later-fold gains are carry-over from that one in-sample event. They are not new trims in those windows. On the same rerun, B4 full net is −13.14% and max DD is 14.33%; OOS net is −3.92% and OOS max DD is 6.00%. That matches the published 0.70% B4 row at two decimals. The same B4 replay at 1.10% also counts 11 trims, all at 2026-11-07 00:00 UTC, and none out of sample. This evidence does not support enabling a sell mode.

`parse_utc` and the runtime entry clock use `core.time_utils.ledger_datetime_utc`. Naive stamps are process-local. The published result table was computed by reading those stamps as UTC and the file is not rewritten. The clock-correct table is `auswertungen/default_bt_2026-12-22/addendum.md` (Europe/Berlin, UTC+1 in this window). `run_walkforward.py` rewrites `report.md` and does not rewrite that file. On a UTC host the same naive string is UTC.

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

Full walk-forward table: `auswertungen/default_bt_2026-12-22/report.md`. Clock-correct part (a) table: `auswertungen/default_bt_2026-12-22/addendum.md`.

Combined A2+B4 at 0.70% was full net −10.52% and max DD 10.91% (21 trades). It is a report check only. A2 is not in the code, so the combined path is not what this change ships.

BTC buy and hold at 0.70% was net −41.83% and max DD 48.92%. It is not a pass gate.

`owner-approved` is not set on this pull request. The money-path unit job stays red until Jens or Kay adds that label. Do not merge before a non-Grok review and the Claude Opus final review.

## KLTB-25 cash floor (same issue, no behaviour change)

Investigation only. `cash_policy` values, tenant overlays, and `risk.risk_off_exposure_limit` are unchanged. The adaptive reject in `risk/risk_manager.py` now has the effective-floor formula in a comment. Tests: `tests/unit/test_cash_floor_adaptive.py`. Write-up: `auswertungen/kltb25_cash_floor/report.md`.

About 10% cash is the DEPLOY outcome (base 12 + deploy delta −4 = 8% of NAV, plus the 1.5% DCA budget). A quoted 18.0% is HARVEST (12 + 6) with drawdown delta off. The check does not sell back up to that quote.

The 200 filled rows in `auswertungen/default_bt_2026-12-22/data/default_orders_filled.json` reconcile to the cent when each row's `execution.usdt` is signed (buy subtracts, sell adds) and the walk starts at the issue's 04.11 close of 29,788.14. End of 05.11 is 9,489.61. Cash before the 19.11 19:53 sell is 8,245.43. The 22.12 last fill is 20,291.33, the same cash as `default_nav.json`. The file has zero DCA fills. At the NAV implied by the issue's 10% figure, the 05.11 close sits above the DEPLOY new-entry stop and below the STEADY and HARVEST stops. Fusion `size_mult` on each fill is still unbelegt.

The DCA budget is granted again on every order (`compute_dual_spendable`, Phase 0 unblock, `dca_floor_haircut` 0). Successive DCA buys can spend cash through the floor to zero. Only new buys are held above the floor. Behaviour is unchanged. Whether a cumulative DCA cap is wanted is an open product question in `auswertungen/kltb25_cash_floor/report.md`.

| metric | before | after |
| --- | --- | --- |
| Adaptive floor formula | `evaluate_cash_policy` only | same formula, commented on the adaptive reject |
| `risk.cash_policy` / `cash_floor_pct` | committed staging values | unchanged |
| 05.11 cash vs the order export | replay from 100,000 USDT | anchored at 29,788.14; 9,489.61 to the cent |
| DCA budget | one reserve that may use cash at the floor | same code; per order, not cumulative; export had zero DCA fills |
| New-buy cap | one evaluate caps at `spendable_new` | unchanged; `execute_order` plus the order ledger pins the cap and the next reject |
| Reject text | `Cash floor (MODE): free $… (new\|dca) (floor $… / P%, cash $…)` | same text |
| `risk.risk_off_exposure_limit` | shadow, enabled false, tenants empty | unchanged |
| Unit suite `./scripts/run_unit_tests.sh --parallel -q` | 7749 passed, 2 skipped, 1 xfailed (113 subtests) | 7749 passed, 2 skipped, 1 xfailed (113 subtests), exit 0, 344.45s |
| Ruff `E9,F821,F823` on changed Python | pass (ruff 0.17.3) | pass (ruff 0.17.3) |
