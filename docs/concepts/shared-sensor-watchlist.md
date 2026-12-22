# Shared 15m sensor watch list (KLTB-18)

Rev 0, 2026-12-09. One Gate pool, one watch list, one spike detection. Tenants decide later, each on its own book.

## Problem

`_entry_sensor_tenants()` returns only the default tenant (`services/entry_sensor_loop.py`). The poll runs inside `tenant_cycle_context`, reads that book, and `clear_watch` drops the global symbol when that tenant holds it. A satellite never gets its own poll. It only receives `enqueue_eval_for_watchers` after the default prefilter. The default seed is the setup-mode watchlist capped by `max_watched_coins`.

Polling each tenant was rejected on purpose. The loop docstring names three hazards:

1. A satellite poll deletes the default tenant's global watch (`clear_watch` is global).
2. The loop thread can open a sensor BUY on a satellite book (`_active_trigger` → `process_entry_sensor`).
3. Entering `tenant_cycle_context` reloads the book and can drop an unflushed `time_profit_exit_done` marker, so the same lot exits twice.

## Decision

`entry_sensor_15m.shared_watchlist.mode`:

| mode | poll | who can get a spike job | book reads on the loop thread |
|---|---|---|---|
| `off` | today's `_poll_once` inside the default tenant only | today's path | today's path |
| `shadow` | today's default-tenant poll, plus one tenant-free pass that only logs | nobody; the log names every active cycle tenant | none |
| `on` | one tenant-free pass over the shared list | `enqueue_entry_15m_eval` for every active cycle tenant | none |

`off` is today's behaviour. Rev 0 commits `shadow`. The replay in `auswertungen/kltb18_shared_watchlist/report.md` (window start 2026-12-02 UTC) raised the watched-trigger share from 0.0 % (0/135) to 29.6 % (40/135). The plan.md fee walk-forward was not run, so this revision does not set `on`. Rollback is `mode=off` plus revert of the merge SHA.

The list is ranked from the shared Gate ticker pool by config only: `seed_sources`, `rank_by` (`relative_strength`, `quote_volume_24h`, or `blended`), `max_watched_coins`, and the existing `gainer_universe.min_volume_usdt_24h` unless `shared_watchlist.min_quote_volume_24h_usdt` is set. No coin names and no rank limits in the seeder. `min_poll_gap_sec_per_coin` and `shadow_price_fetch_*` stay the poll budgets. The shadow candle pass also stops at `shared_watchlist.ohlcv_max_per_cycle` and `ohlcv_budget_sec` (Rev 2).

An open position skips that tenant inside the eval worker. It does not `clear_watch`. A filled buy does not `clear_watch` while this mode is `shadow` or `on`. Webhook rows already on the list stay until TTL; the seed only fills free slots.

Fan-out still uses `enqueue_eval_for_watchers`. The loop calls it with `bind_books=False`, so the enqueue does not enter `tenant_cycle_context`. Tenant work stays in `process_eval_job`, which already wraps the job in `tenant_cycle_context`. The sensor `mode` (`active` / `shadow`) is unchanged: a shadow sensor still does not enqueue a buy.

KLTB-17 (hold policy) is a separate branch. This diff does not edit `decision_engine.py` or `sensor_entry_policy.py`. More spike jobs on `on` means more chances for that policy to allow a buy. Kill criterion: set `mode=off` if a book reload on the sensor thread reappears, if the loop thread places a buy, or if the next 7-day replay does not raise the watched-trigger share above the old seed.

## Acceptance

AC1. The ranker and seeder do not read positions or enter a tenant context. Test: `test_builder_does_not_touch_books_or_tenant_context`.

AC2. `mode=off` still polls only the default tenant through `_poll_once`. The same binding holds for `shadow`, the committed mode. Tests: `test_mode_off_polls_only_default`, and M-i / NR1 / the loop-start test parametrized over `off` and `shadow`.

AC3. One spike in `on` enqueues every active cycle tenant, and the enqueue does not bind books. Test: `test_fanout_reaches_every_tenant_without_binding_books`.

AC4. One tenant's open position does not clear the shared watch. Test: `test_one_tenant_position_does_not_clear_shared_watch`.

AC5. The shared poll never calls `process_entry_sensor`. Test: `test_shared_poll_does_not_buy`.

AC6. The shared loop does not enter `tenant_cycle_context`, so an unflushed `time_profit_exit_done` marker stays. Test: `test_shared_loop_does_not_reload_books`.

AC7. Ranked size never exceeds `max_watched_coins`, and a shared poll does not leave a tenant context behind. Tests: `test_rank_never_exceeds_config_max`, `test_shared_poll_leaks_no_tenant_context`.

## Evidence

Share of configured mover-trigger bars that fell on the watch list, old seed versus shared seed, plus spike jobs per tenant. Method and numbers: `auswertungen/kltb18_shared_watchlist/report.md`. Trading effect is not claimed here. The plan.md walk-forward (fees 0.70 % round trip, 0.20 % slippage per side, 30/15, n ≥ 30) stays the bar before calling the sleeve profitable. K2 in that plan is watch-list parity, which this mode measures as coverage, not as PnL.

## Rev 1 (2026-12-09) — shadow is observe-only

Kay review B1. Rev 0's shadow row is superseded. `off` and `shadow` both run today's default-tenant poll and seed (`_poll_once`, `resolve_market_cap_usd`, same `watch_15m_state`). Shadow also builds the shared rank in memory and spike-detects it without writing that state and without enqueue. A spike logs `15m shared shadow <symbol>: would_watch / would_fan_out tenants=[...]` and one `obs_shared_watch_shadow` row. Only `on` enqueues, and only `on` keeps the global symbol when one tenant holds it.

AC8. For the same inputs, shadow and off produce the same enqueue calls and the same watch symbols. The shadow pass still logs the would-fan-out line and the obs row, and it does not enqueue the shared-list symbol. Test: `test_shadow_matches_off_enqueue_and_watch`.

`test_shadow_enqueues_default_only` asserted the Rev 0 behaviour (shadow enqueues the default tenant). That assertion is replaced because B1 forbids any enqueue from shadow. `test_shared_loop_on_a_fresh_thread_does_not_bind` now pins mode `on`, which is the path that must not enter `tenant_cycle_context`.

K2 was run after addendum `14728c8`. The imported criteria function returned pass false for henry and for default. `on` stays uncommitted. Numbers: `docs/evidence/852.md`.

## Rev 2 (2026-12-17) — shadow candle budget

Opus review B1. The shadow pass runs on the legacy sensor thread after `_run_legacy_poll` and before the interval wait. It was fetching 15m candles for every ranked symbol. Each cycle now fetches at most `shared_watchlist.ohlcv_max_per_cycle` symbols and starts no further fetch once `ohlcv_budget_sec` is spent. Both values come from config. Missing or invalid values fetch nothing. A symbol whose candles the legacy poll already requested in that cycle is skipped. A cursor walks the remaining symbols on the next cycle so the cap does not stay on the head of the list. Committed values match `shadow_price_fetch_max_per_poll` and `shadow_price_fetch_budget_s`. One in-flight fetch can finish after the deadline. `on` is unchanged and stays uncommitted.

AC9. A shadow cycle's candle calls stay within `ohlcv_max_per_cycle`, stop when `ohlcv_budget_sec` is spent, and do not repeat a symbol the legacy poll fetched this cycle. Tests: `test_shadow_ohlcv_respects_symbol_budget_and_skips_legacy`, `test_shadow_ohlcv_stops_at_time_budget`.

## Rev 3 (2026-12-22) — shadow CMC cache is not the paper-buy cache

Opus review of #854. Shadow still resolves a cap (`resolve_market_cap_usd`, unknown and below the 5M floor are skipped). The lookup uses `fail_namespace="shadow"`. It may read the shared positive cache. It does not write that cache or the shared failure cache. A shadow HTTP or network miss cannot make `risk_manager` deny `long_mcap` on a later paper BUY. The CMC call starts only while `ohlcv_budget_sec` remains, and its timeout is the time left. The committed budget is 5 seconds. The default CMC timeout of 12 seconds does not apply on this path. One in-flight candle may still finish after the deadline. `on` and the legacy poll keep the shared cache.

AC10. A shadow lookup failure leaves the shared failure cache empty, and the next paper BUY's market-cap check can still approve when CMC then returns a cap above the floor. A candle that spends the 5 second budget does not start that lookup. Tests: `test_shadow_cmc_failure_does_not_block_paper_buy`, `test_shadow_mcap_does_not_start_after_ohlcv_budget`.
