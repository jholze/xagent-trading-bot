# Evidence KLTB-18 shared 15m watch list

Spec: `docs/concepts/shared-sensor-watchlist.md` (Rev 0). Money path: no.
Touched code is `services/entry_sensor_loop.py`, `services/eval_queue_runtime.py`,
and `services/shared_sensor_watchlist.py`. The `config.json` key is
`entry_sensor_15m`, which is outside `ci/money_paths.json` `key_prefixes`.
Paper only. `dca_guard_below_avg` is untouched.

## Coverage replay

Offline Gate public candles. Script: `scripts/replay_shared_sensor_watchlist.py`
(`--tenants 2`). Report: `auswertungen/kltb18_shared_watchlist/report.md`.
Window start 2026-12-02 UTC. Universe downloaded: 107 after the volume floor
(`gainer_universe.min_volume_usdt_24h` = 500000). Legacy seed size: 27.
`max_watched_coins`: 40. Movers: 5 pairs at or above `mover_min_change_pct` 15
over `mover_lookback_days` 7. Trigger = `passes_vol_spike_prefilter` on a
window of `vol_avg_period` + 30 bars, the same length as the live poll.

before = file-order setup watchlist. That count is an upper bound: held coins
were not removed and the exchange-price filter was not applied.
after = shared rank of the previous closed daily bar (`rank_by=relative_strength`).
One detected spike is one job per tenant.

| Metric | before | after |
| --- | --- | --- |
| Mover trigger bars | 135 | 135 |
| Trigger bars on the watch list | 0 | 40 |
| Share of trigger bars watched | 0.0 % | 29.6 % |
| Spike jobs per tenant (mode on) | 0 | 40 |
| Movers in the window | 5 | 5 |

Committed mode is `shadow`: 40 real jobs on the default tenant, and the other
1 cycle tenant logged only (this run counted 2 cycle tenants). Mode `on` would
enqueue every cycle tenant. The plan.md walk-forward (fees 0.70 % round trip,
0.20 % slippage per side, windows 30/15, n ≥ 30) was not run. Coverage is not
a PnL claim.

One mover (10 trigger bars, the largest 7-day change in this window) had 0 of
those bars on the shared list: daily relative strength did not place it in the
top 40 on those days. Rank was not retuned after that miss.

## Unit tests

`PYTEST_DB_SUFFIX=kltb18suite ./scripts/run_unit_tests.sh --parallel` on this worktree: 7528 passed, 1 skipped, 1 xfailed, 0 failed (87 s). `find data -newer marker -type f` printed nothing. `ruff check --select E9,F821,F823` on the changed Python files passed.

## Rollback

`entry_sensor_15m.shared_watchlist.mode=off` restores today's default-tenant
poll. Kill criterion: a book reload on the sensor thread, a buy from the loop
thread, or the next 7-day replay failing to beat the old watched-trigger share.
`on` stays a one-key flip after KLTB-17, because it multiplies spike jobs onto
every cycle tenant.
