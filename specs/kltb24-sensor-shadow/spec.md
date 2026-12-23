# KLTB-24 — entry_sensor_15m shadow variants

Rev 0. 2026-12-23. Frozen before the build on this branch.

The live `entry_sensor_15m` decision stays the committed gates. Named
variants in config are scored on the same metrics and stored. They do not
place, size, or block an order.

## Acceptance criteria

AC1. The trading fields of `evaluate_entry_sensor_15m` (triggered, action,
confidence_boost, rationale, shadow_only, volume_spike_ratio, size_mult)
are byte-identical with `shadow_variants` on and off. The call does not
mutate `cfg` or `metrics`, and it does not write a file.
Test: `test_trading_fields_byte_identical_with_shadow_on_or_off`.

AC2. Variant thresholds come from config. A1 (`require_ema_breakout` true)
blocks when price momentum is false and the live flag is false. A2
(`vol_spike_mult` 4.0, `fakeout_min_body_atr_ratio` 0.45,
`require_ema_breakout` true) blocks a 3.5 spike while the live 3.0 gate
passes. The first failing gate is the one recorded.
Test: `test_a1_blocks_missing_ema_and_a2_blocks_lower_spike`.

AC3. Only the JSON boolean `true` enables variants. Any other `enabled`
value yields no rows and no record.
Test: `test_kill_switch_off_records_nothing`.

AC4. A prefilter failure, which never calls `evaluate_entry_sensor_15m`,
writes one row with `rsi_checked` false. A full evaluate that reaches the
gates writes `rsi_checked` true.
Test: `test_prefilter_record_skips_rsi`.

AC5. A sensor order keeps `sensor_shadow` on `entry_lineage` through
`stamp_decision_on_order`, `decision_lineage_from_order`,
`lineage_from_mapping`, `public_lineage`, and `copy_decision_lineage`.
Existing rsi stays. Secret-like keys are dropped. An order that is not an
`entry_sensor_15m` order does not receive the snapshot.
Test: `test_lineage_keeps_sensor_shadow_and_rsi`.

AC6. A 15m job whose effective mode is not `active` still returns
`{"action": "HOLD", "symbol": <symbol>, "normalized_action": "HOLD"}` and
logs one INFO line `entry_sensor_15m skip tenant=<id> symbol=<symbol>: mode=<mode>`.
A second call inside `inactive_skip_log_interval_sec` does not log again.
A missing interval does not log. The skip is not a shadow row.
Test: `test_inactive_skip_is_rate_limited`, `test_worker_skip_hold_unchanged`.

AC7. `tools/sensor_shadow_report.py` reports, per variant, real buys the
variant would have blocked. Outcome is prorated sell `pnl` plus open
mark-to-market `(current_price - average_entry) * amount`. Lot
`realized_pnl` is not added. A real HOLD is not a blocked buy.
Test: `test_report_blocked_buy_outcome`.

AC8. When the 15m frame has a `ts` column, the metrics include `candle_open`
and `candle_still_open`. Width is the gap between the last two timestamps.
A value at or above 1e11 is milliseconds. A frame without `ts` gains neither
key.
Test: `test_candle_still_open_from_bar_width`.

AC9. Committed `config.json` ships A1 and A2 at the KLTB-22 values, with
`shadow_variants.enabled` true and `inactive_skip_log_interval_sec` present.
Live gate values stay 3.0 / 0.3 / false / 65.
Test: `test_committed_config_pins_a1_a2`.

## Evidence

Before: no shadow rows, and a non-active sensor job returned HOLD with no
log. After: the tests above, plus one local replay record in
`docs/evidence/<pr>.md`. The trading fields in AC1 are the before/after
metric. No backtest number is claimed. The variants are not applied to orders.

## Rev 1 — measurement fixes (2026-12-23)

Rev 0 stays. These criteria cover the observe path only. Trading fields
stay the Rev 0 result.

AC10. An open lot built by `lot_lineage_record` keeps `sensor_shadow`. The
report also joins `entry_lineage.entry_order_id` to the buy id, so a lot
without the snapshot still gets open mark-to-market. An open lot with no
price is counted and is not given a mark.
Test: `test_open_lot_mtm_comes_from_lot_lineage_record`.

AC11. A hold row is written at most once per tenant, symbol, and candle
while `dedupe_holds` is true, and again when the failing gate changes.
Sensor-triggered rows go to `buy_log`. `max_bytes` stays within the 2 MB
rotation tail. A missing rotation limit logs one WARNING.
Test: `test_hold_dedupe_and_buy_file`, `test_missing_rotation_limits_warn_once`.

AC12. `sensor_triggered` and `shadow_only` are separate from `final_action`.
`final_action` is the engine action. A real buy is a row matched to a
filled order. Unmatched triggered rows are counted apart. Backtests and
`pause_shadow_publish` do not write.
Test: `test_attach_requires_symbol_and_tenant_and_skips_backtest`,
`test_report_cli_reads_order_snapshot_without_jsonl`.

AC13. `candle_still_open` uses the frame's fetch time. `metrics_at` is that
time in UTC. An unknown clock stores null. A timestamp that cannot be
converted does not raise and does not invent a closed candle.
Test: `test_candle_flag_uses_fetch_time_and_null_when_unknown`,
`test_bad_candle_ts_does_not_raise`.

AC14. Gate rationale text is pinned at each live boundary. An engine run
with variants off, on, and a publisher that raises returns the same action,
rationale, confidence, and size. A snapshot is attached only when the
symbol and tenant match.
Test: `test_gate_boundaries_pin_live_rationale`,
`test_engine_decision_identical_with_shadow_off_on_and_raising`.

AC15. A tenant turns variants off by setting `shadow_variants.enabled` to
false. Omitting the block inherits it, because tenant config is deep-merged.
Test: the settings reference states that. `test_committed_config_pins_a1_a2`
pins the new keys.

## Rev 2 — dedupe key, unmatched candles, explicit backtest pause (2026-12-23)

Rev 0 and Rev 1 stay. These criteria cover the observe path only.

AC16. A hold is one row per tenant, symbol, and candle while the variant
failing-gate names stay the same. A change in the numeric rationale is not
a new row. A different gate name is a new row. The dedupe slot is one entry
per tenant and symbol, and it is stored only after the JSONL append
succeeds. A failed append is retried.
Test: `test_hold_dedupe_and_buy_file`,
`test_hold_dedupe_remembers_after_a_successful_write`.

AC17. `unmatched` counts distinct tenant, symbol, and candle among
sensor-triggered rows that have no filled order. Repeat evaluations of the
same candle add one. `real_buys` and `would_block` stay per matched order.
Test: `test_unmatched_counts_one_candle_once`.

AC18. `XAccountBacktester._evaluate_bot_strategy` calls
`pause_shadow_publish` around `evaluate_with_market`. There is no stack
filename check. A publish attempted inside that call does not write.
Test: `test_x_account_backtester_pauses_shadow_publish`.
