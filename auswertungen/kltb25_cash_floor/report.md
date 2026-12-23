# KLTB-25 cash floor — default ~10% cash vs an 18% reject

Issue #818, cash-floor part only. `risk.risk_off_exposure_limit` (PR #855) is unchanged. No tenant overlay and no `cash_policy` value was edited.

Coder: Grok. Hindsight bank `coding-agent::trading_bot` at `http://127.0.0.1:8888` on 2026-12-23:

- `memory:756f0f85-cf10-46ba-a91a-fd09f27c7e10` — epic #89: cash is a Fusion buffer (DEPLOY / STEADY / HARVEST), not a static floor. Strong market lowers the floor. Weak market raises it. DCA spendable is separate.
- `memory:6c03d3bb-aa6c-41e7-aa7f-3ddbaa2ec46e` — adaptive cash controller shipped as #90.
- `memory:c6f49996-b697-4637-8acc-c28936245531` — `spendable_dca` stays separate from the new-entry floor so DCA remains possible when entries are blocked.
- `memory:b102ee87-0713-4c4d-809d-9a75e667ef1c` — paper epoch `e20261104T095950Z`; default and henry start at 100,000 USDT.
- `memory:7c9983ef-6bed-44c5-a65f-dca319e9ef73` — describes a static cash-floor reserve. That disagrees with committed `config.json` (`cash_policy.enabled` true, `mode` adaptive). Git and `config.json` win.

`dip_henry_vs_default_2026-11-19.md` is not in this worktree. The 19.11 and 05.11 cash and NAV figures below are the ones in the KLTB-25 brief. The formula check is against current `staging` code (`a57faf60`).

## Effective floor, as the code computes it

`RiskManager._evaluate_cash_policy` calls `evaluate_cash_policy` in `risk/cash_policy.py`.

Mode (`resolve_cash_mode`), when `link_fusion_size_mult` is true (committed true):

- HARVEST if fusion `block_buys` is set, or `size_mult` < `size_mult_harvest`
- else DEPLOY if `size_mult` >= `size_mult_deploy`
- else STEADY

`floor_pct_eff` = clamp(`floor_pct_base` + regime delta + drawdown delta + recovery delta − rotation pressure, `floor_pct_min`, `floor_pct_max`).

- regime delta is `regime_deploy_delta` (DEPLOY), `regime_harvest_delta` (HARVEST), or 0 (STEADY)
- drawdown delta is `drawdown_delta` only when equity drawdown >= `risk.drawdown_throttle_pct`, else 0
- the risk-manager call does not pass recovery or rotation, so those terms are 0

`floor_abs` = basis × `floor_pct_eff` / 100. Committed `floor_basis` is `nav` (the equity just computed). `cash_floor_pct` / `cash_floor_basis` are the legacy static path and run only when `cash_policy.enabled` is false.

DCA budget target = max(`dca_buffer_usdt`, equity × `dca_buffer_pct_equity` / 100). In HARVEST that target is multiplied by `harvest_dca_buffer_mult`. With `dca_floor_haircut` 0, `compute_dual_spendable` sets the budget to `min(target, cash)` and does not subtract the floor. The docstring calls that the Phase 0 unblock. The budget is computed again on every order from current cash. Earlier DCA fills are not deducted, so successive DCA buys can spend cash through the floor down to zero. Only a new buy is held at `floor_abs` plus the budget: spendable_new = max(0, cash − `floor_abs` − budget).

The adaptive reject prints that bucket, not `cash − floor`:

`Cash floor (MODE): free $… (new|dca) (floor $… / P%, cash $…)`

`P` is `floor_pct_eff`. The same formula is commented on that message and in `docs/reference/settings-features-options.md`.

Each `execute_order` evaluates again and reads current cash (order replay in demo mode, otherwise the trade-history or exchange balance). In demo mode the replay uses filled and partial rows (`row_counts_for_replay`). An ACTIVE row does not reduce cash. `architecture.trade_intent_queue_enabled` is false, so auto orders are not queued ahead of that evaluate. The portfolio DCA plan is built from one cash read, then each buy calls `execute_order`, which evaluates again. No in-process batch approves several new buys against one cash snapshot and then fills them all.

Committed `risk` values used above (not changed here): `cash_floor_pct` 12, `cash_floor_basis` `initial`, `cash_policy` enabled, mode `adaptive`, `floor_pct_base` 12, `floor_pct_min` 5, `floor_pct_max` 25, `floor_basis` `nav`, `regime_deploy_delta` −4, `regime_harvest_delta` 6, `drawdown_delta` 4, `size_mult_deploy` 0.80, `size_mult_harvest` 0.7, `dca_buffer_usdt` 800, `dca_buffer_pct_equity` 1.5, `dca_floor_haircut` 0, `harvest_dca_buffer_mult` 0.5, `drawdown_throttle_pct` 22.0, `min_trade_usdt` 100. `moderate_deploy._rollback` still says `cash_floor 12→18`. That string is a rollback hint, not the live floor.

There is no tenant overlay file in the repo that replaces `cash_policy`. Runtime Mongo overlays were not read.

## AC-2 — 19.11 quote

Inputs from the brief: NAV 82,225.64, cash 8,245.43, quoted floor $14,795 / 18.0%.

| check | result |
| --- | --- |
| 18.0% under committed deltas, drawdown off, no recovery, no rotation | HARVEST: 12 + 6 = 18. Clamped range is 5–25, so 18 is unclamped. |
| Same inputs with drawdown on | 12 + 6 + 4 = 22.0%, which the message would print as 22.0%, not 18.0%. |
| Drawdown on at that NAV? | `drawdown_throttle_pct` is 22, not the code default 10. The 2026-12-22 default NAV export records live peak equity 101,542.16 at 2026-11-04. Drawdown vs that peak at NAV 82,225.64 is 19.02%. Versus initial 100,000 it is 17.77%. Both are under 22, so the committed throttle does not add `drawdown_delta`. The equity and peak the process actually held at 13:18 Europe/Berlin are **unbelegt** (no fusion or throttle log in this worktree). |
| Printed floor dollars for NAV 82,225.64 at 18% | 14,800.6152, which formats as **14801**, not 14795. A printed 14795 at exactly 18% implies a basis of about 82,192–82,197. That is about $30 under the stated NAV. Whether the quote and the NAV line are the same instant is **unbelegt**. |
| Legacy static floor | `cash_floor_pct` 12 on initial 100,000 is $12,000, and that message has no `/ P%`. The quoted `/ 18.0%` is the adaptive message. |
| `moderate_deploy` rollback hint | Not a live key. |
| Tenant overlay | **unbelegt**. Not required to produce 18.0% from the committed HARVEST delta. |
| Cash 8,245.43 vs that floor | 10.03% of the stated NAV. New-entry spendable in HARVEST is 0 (floor about 14,801 plus a HARVEST DCA budget of about 617). The same cash in DEPLOY (floor 8% ≈ 6,578, DCA budget ≈ 1,233) still has about $434 of new-entry spendable, above `min_trade_usdt` 100. |

18.0% on this snapshot is the HARVEST effective floor (base + harvest delta) on a NAV basis, with drawdown delta off under the committed 22% throttle and the exported peak. It is not a configured static 18% floor.

## AC-3 — 05.11 drop

Brief: cash 29,788.14 (29.6%) on 04.11 to 9,489.61 (10.0%) on 05.11, then 9.5–15.3% through 19.11.

`auswertungen/default_bt_2026-12-22/data/default_orders_filled.json` has 200 filled rows. The first stamp is 2026-11-04 16:09, after the paper epoch at 09:59, and the first rows are sells of lots bought earlier. The cash walk that matches the book is the signed `execution.usdt` of every filled row (buy subtracts, sell adds), anchored at the issue's 04.11 close of 29,788.14, applied to rows after that day. `replay_simulated_ledger` on this file does not match: it drops a sell when the buy is outside the export.

| checkpoint | replayed cash | rounds to | independent figure |
| --- | --- | --- | --- |
| end of 05.11 (ARB buy 13:45) | 9489.6094041637 | 9,489.61 | 9,489.61 (issue) |
| 19.11, before the 19:53 sell | 8245.4311421374 | 8,245.43 | 8,245.43 (issue) |
| 22.12 last fill | 20291.3310781715 | 20,291.33 | 20,291.33 (`default_nav.json` cash) |

The export has no fill on 19.11 before 19:53, so the 13:18 quote window sits on that same 8,245.43. The file has 15 buys on 05.11 and zero DCA rows (sources `auto`, `cmc`, `entry_sensor_15m`, `exit_ws`, `gainer_relvol`, `lc`; signals `BUY`, `GAINER_RELVOL`, `SELL_FULL`, `SELL_STOP_FULL`, `SELL_STOP_PARTIAL`).

The issue's 10% figure means that cash is 10% of NAV, so NAV = 9,489.6094041637 / 0.10 = 94,896.094041637. At that NAV, drawdown off:

- DEPLOY new-entry stop (8% floor + 1.5% DCA budget) = 9,015.1289339555. Cash 9,489.61 is above it.
- STEADY stop (12% + 1.5%) = 12,810.9726956210. The last two 05.11 buys finish below it (BCH leaves 10,489.6094041637, ARB leaves 9,489.6094041637).
- HARVEST stop (18% + 0.75%) = 17,793.0176328069. Those same two buys finish below it.

So the 05.11 close is above the DEPLOY new-entry stop and below the STEADY and HARVEST stops at the NAV implied by the issue's 10% figure. Later small buys land on a 9.5% DEPLOY reserve of an implied NAV the order row does not store: DOT on 06.11 leaves 9,023.1394041637 (that cash / 0.095 = 94,980.4147806702) and NVDAX on 14.11 leaves 8,194.6856692577 ( / 0.095 = 86,259.8491500807). Fusion `size_mult` on each fill is still **unbelegt** (the risk snapshot has `approved`, `approved_usdt`, `size_multiplier` only). The cash path itself is the table above.

`test_execute_order_rereads_ledger_cash_and_caps_last_new_buy` sends successive new buys through `TradingService.execute_order` and the order ledger. The last ticket is capped at the spendable read from cash after the earlier fills, and the next new buy is rejected. No buy path was found that approves a new ticket from a shared stale cash snapshot. No code fix.

## DCA budget is per order

With `dca_floor_haircut` 0 the DCA budget is granted again on every order. Successive DCA buys can take cash through the floor to zero. That is the existing Phase 0 unblock in the `compute_dual_spendable` docstring, and `memory:c6f49996-b697-4637-8acc-c28936245531` keeps `spendable_dca` separate so DCA stays possible when new entries are blocked. The 05.11–22.12 export has zero DCA fills, so this path did not produce the reported cash level. This PR does not change it.

Open product question for Jens: should a DCA buy be limited by a cumulative budget or a hard cash minimum, or does spending through the floor to zero on successive DCA orders stay the intended Phase 0 unblock?

## Bug

No. About 10% cash is expected while DEPLOY is the mode (effective floor 8% of NAV, new entries exhausted once the 1.5% DCA budget is reserved). The 18% figure is the current HARVEST effective floor, not a floor the book broke. The 05.11 export, anchored at the 04.11 close, ends at 9,489.61, above the DEPLOY new-entry stop at the NAV implied by that 10% cash.

Knob, config only, not changed in this PR: raise `risk.cash_policy.floor_pct_base`, make `regime_deploy_delta` less negative, or raise `floor_pct_min`. That is Jens's tenant/config decision. `cash_floor_pct` 12 does nothing while `cash_policy.enabled` is true.

## Tests

`tests/unit/test_cash_floor_adaptive.py` (5 tests) pins the adaptive reject to `evaluate_cash_policy` for HARVEST, DEPLOY, `block_buys`, and drawdown-on, using the committed `cash_policy` object. `test_execute_order_rereads_ledger_cash_and_caps_last_new_buy` runs the cap through `TradingService.execute_order` and the order ledger. Legacy `tests/unit/test_cash_floor.py` still forces the static path and was not edited.

`./scripts/run_unit_tests.sh --parallel -q`: 7749 passed, 2 skipped, 1 xfailed, 113 subtests, exit 0, 344.45s. Ruff `E9,F821,F823` on the changed Python: pass (ruff 0.17.3).
