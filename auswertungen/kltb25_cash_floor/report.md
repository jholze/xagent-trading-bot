# KLTB-25 cash floor — default ~10% cash vs an 18% reject

Issue #818, cash-floor part only. `risk.risk_off_exposure_limit` (PR #855) is unchanged. No tenant overlay and no `cash_policy` value was edited.

Coder: Grok. Hindsight bank `coding-agent::trading_bot` at `http://127.0.0.1:8888` on 2026-12-23:

- `memory:756f0f85-cf10-46ba-a91a-fd09f27c7e10` — epic #89: cash is a Fusion buffer (DEPLOY / STEADY / HARVEST), not a static floor. Strong market lowers the floor. Weak market raises it. DCA spendable is separate.
- `memory:6c03d3bb-aa6c-41e7-aa7f-3ddbaa2ec46e` — adaptive cash controller shipped as #90.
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

DCA budget = max(`dca_buffer_usdt`, equity × `dca_buffer_pct_equity` / 100). In HARVEST that budget is multiplied by `harvest_dca_buffer_mult`. With `dca_floor_haircut` 0 the DCA budget may use cash at the floor. A new buy's spendable is max(0, cash − `floor_abs` − DCA budget).

The adaptive reject prints that bucket, not `cash − floor`:

`Cash floor (MODE): free $… (new|dca) (floor $… / P%, cash $…)`

`P` is `floor_pct_eff`. The same formula is commented on that message and in `docs/reference/settings-features-options.md`.

Each `execute_order` evaluates again. Cash for simulated trading is replayed from filled (and partial) orders (`row_counts_for_replay`). An ACTIVE row does not reduce cash. `architecture.trade_intent_queue_enabled` is false, so auto orders are not queued ahead of that evaluate. The portfolio DCA plan is built from one cash read, then each buy calls `execute_order`, which evaluates again. No in-process batch approves several new buys against one cash snapshot and then fills them all.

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

10% of the implied NAV (9,489.61 / 0.10 = 94,896) sits next to the DEPLOY new-entry stop, not the HARVEST floor:

- DEPLOY floor 8% of that NAV ≈ 7,592. Plus the 1.5% DCA budget (≈ 1,423, above the 800 USDT absolute buffer) the new-entry spendable hits 0 at about 9.5% cash.
- STEADY stops new entries near 12% + 1.5% = 13.5% cash.
- HARVEST stops new entries near 18% + 0.75% = 18.75% cash.

Cash that settled near 9.5–10% and then only quoted 18% once mode was HARVEST matches spending under DEPLOY, then a higher floor that blocks new buys and does not sell. A new-entry path that spent through an 18% floor would have stopped near 19% cash.

`auswertungen/default_bt_2026-12-22/data/default_orders_filled.json` has 200 filled rows (15 buys on 05.11). Replaying them from 100,000 USDT ends 05.11 near 77,333, not 9,489.61. The export is not the full book. Fusion `size_mult` on each 05.11 fill is not on the order risk snapshot (`approved`, `approved_usdt`, `size_multiplier` only). Fill-by-fill proof of the then-effective mode is **unbelegt**.

The code path that does run: one evaluate caps a new buy at `spendable_new`. After that fill, cash equals `floor_abs` + the DCA budget, which is at or above the floor, and the next new buy is rejected. Test: `test_each_call_reads_current_cash_and_one_fill_stays_above_floor`. No buy path was found that approves a new ticket from a shared stale cash snapshot. No code fix.

## Bug

No. About 10% cash is expected while DEPLOY is the mode (effective floor 8% of NAV, new entries exhausted once the 1.5% DCA budget is reserved). The 18% figure is the current HARVEST effective floor, not a floor the book broke.

Knob, config only, not changed in this PR: raise `risk.cash_policy.floor_pct_base`, make `regime_deploy_delta` less negative, or raise `floor_pct_min`. That is Jens's tenant/config decision. `cash_floor_pct` 12 does nothing while `cash_policy.enabled` is true.

## Tests

`tests/unit/test_cash_floor_adaptive.py` (5 tests) pins the adaptive reject to `evaluate_cash_policy` for HARVEST, DEPLOY, `block_buys`, and drawdown-on, using the committed `cash_policy` object. Legacy `tests/unit/test_cash_floor.py` still forces the static path and was not edited.

`./scripts/run_unit_tests.sh --parallel -q`: 7749 passed, 2 skipped, 1 xfailed, 113 subtests, exit 0, 523s. Ruff 0.17.3 `E9,F821,F823` on `risk/risk_manager.py` and the new test file: pass.
