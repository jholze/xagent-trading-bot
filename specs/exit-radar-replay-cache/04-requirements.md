# Exit-radar replay cache and k3 warning de-duplication

Rev 1, 2026-12-28. Frozen before the build.

Rev 2, 2026-12-28. The memo fingerprint hashes every counting-order
document and the tenant config, not a partial stamp. AC2 also covers
`execution.fee_unknown`, `order_type`, short leverage on the order,
request, and execution, and partial-collapse identity
(`exchange_order_id`, `id`, `client_order_id`) with `timestamps.updated`
left unchanged. Acceptance:
`test_fee_unknown_flip_invalidates_replay_cache`,
`test_order_type_change_invalidates_replay_cache`,
`test_short_leverage_change_invalidates_replay_cache`,
`test_exchange_order_id_change_invalidates_partial_collapse`,
`test_ledger_identity_change_invalidates_partial_collapse`.
Rev 1 stays in force for AC1 and AC3–AC6.

Paper only. No change to TP, stop, trailing, or holding-time decisions.

## Problem

`xagent-exit-radar` reloads every tenant book on each refresh.
`load_positions` rebuilds amounts by replaying the full order blob.
When orders have not changed, that replay is identical work. The k3
path also logs the same `#656` WARNING on every reload.

## Acceptance criteria

**AC1.** Replaying the same counting orders for one `(tenant, scope)` a
second time returns a positions snapshot identical to the first cached
replay. Compared with a fresh uncached replay, amounts, average entry,
DCA fields, cycle window, and order-derived peaks match. The existing
replay field `trail_peak_reanchored_at` is stamped with the rebuild
clock and is not a decision input. Acceptance:
`test_cached_replay_matches_uncached_snapshot`.

**AC2.** A new fill, a changed fill amount, or a changed
`timestamps.updated` invalidates the memo and the next snapshot matches
a fresh uncached replay. Acceptance: `test_order_change_invalidates_replay_cache`.

**AC3.** Cache-only fields (`recent_high`, lock, peaks stored on the
positions document) are still merged on every `load_positions`, even
when the order replay is served from the memo. Acceptance:
`test_cache_peak_change_is_visible_without_new_orders`.

**AC4.** Exit evaluation (TP, stop, trailing, holding time) on lots
built from the cached replay is identical to evaluation on lots built
from a fresh replay of the same orders. Acceptance:
`test_exit_signals_identical_cached_and_uncached`.

**AC5.** The k3 `#656` WARNING for an unchanged tenant/lot/state is
emitted once. A later change of that warning text logs again. The
boolean cycle-change result is unchanged. Acceptance:
`test_k3_warning_logs_once_until_state_changes`.

**AC6.** No coin name and no strategy parameter is hardcoded in the
production change. Acceptance: review of the diff.

## Metric

cProfile cumulative time of `replay_simulated_ledger` and wall time per
synthetic exit-radar cycle (two `load_positions` calls, 14 symbols),
before and after, same fixture.
