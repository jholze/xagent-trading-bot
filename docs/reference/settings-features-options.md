# Settings, features, options (agent reference)

Diátaxis **reference** for coding/ops agents. Humans still use [README.md](../../README.md) and [DOCUMENTATION.md](../../DOCUMENTATION.md).

## How to use

1. Read the generated tables: [settings-features-options.generated.md](settings-features-options.generated.md).
2. Confirm the value in committed `config.json` (this branch / `staging` = paper). Tenant overlays and Railway env can differ — never invent env secrets; never run `railway variables`.
3. Find behaviour in code (`core/config.py`, `notifications/telegram_commands/`, strategy modules).
4. Before research, analysis, or filing a ticket: also follow the **Docs + Hindsight** rule in [AGENTS.md](../../AGENTS.md).

## Shorts sandbox and testnet route keys (#826)

These keys are not in committed `config.json`. The generated tables only list committed keys, so they are described here.

| key | default | meaning |
| --- | --- | --- |
| `shorts.sandbox_expiry_v220.execution_budget_seconds` | absent | Non-negative int. Seconds reserved for executing a cover of a sandbox-tagged short (`sandbox_path = v220_paper`). Used only if `reconcile_budget_seconds` is also set. With both set, runtime cover is due at `min(entry + 4h, 20:00 Europe/Berlin) - (execution + reconcile)`. |
| `shorts.sandbox_expiry_v220.reconcile_budget_seconds` | absent | Non-negative int. Seconds reserved for reconciling that cover. Used only together with the key above. If either key is absent, the lot's own stamped budgets apply. If the lot has none, it is `buffer_unknown` and is covered as overdue. |
| `shorts.testnet_futures.strict_route` | absent (off) | Literal `true` only. Runs the #804 route guard before testnet SHORT/COVER and (#831) before every `execution/recovery.py` startup read. With it on, a SHORT/COVER needs the #830 ModeProof (the adapter's own isolated `set_leverage` result plus a fresh `fetch_position` readback, max age `shorts.testnet_futures.paper_start.mode_proof_max_age_seconds`, ceiling 60 s) and the dedicated testnet key names below; a recovery read needs a testnet sandbox client, the pinned host on every private API base and a no-redirect session. Any denial: no order or read is sent; recovery aborts for that tenant/scope (`RecoveryFailed`, cycle skipped). Off leaves the existing adapter and recovery paths unchanged. |
| `shorts.testnet_futures.api_key_env` | absent → `GATE_TESTNET_API_KEY` | #830. Env var *name* (never the value) of the dedicated Gate testnet API key. Used only in testnet mode with `strict_route: true`; then the testnet client signs with it instead of `live.api_key_env`. Denied (`testnet_credentials_unknown`) if the name is empty or the env var is unset/empty; denied (`testnet_env_aliases_live`) if the name equals `live.api_key_env` / `live.api_secret_env` or the value equals a live value. Values are compared in process, never logged or returned. |
| `shorts.testnet_futures.api_secret_env` | absent → `GATE_TESTNET_API_SECRET` | #830. Env var *name* of the dedicated testnet API secret. Same rules as `api_key_env`; key and secret names must differ. |

## Oracle regime score (`rule_switches.oracle_score`, #835)

Continuous score in [-1, 1] from the market-oracle feature poll. Numbers live only in committed `config.json` under `rule_switches.oracle_score`. They are the design table in issue comment 7185819947. The code reads that block. It does not recompute `MarketDataClient.fetch_features` and it does not start a Santiment fetch.

Mode comes from the in-memory tenant-effective config. No disk read and no Mongo read on the buy path. Order: `tenant_mode_override` when that key is set, else `tenant_modes[<tenant_id>]`, else `default_mode`. The committed key is `default_mode`, not `mode`. A save-back of the merged config cannot pin an override, and a copied `mode` key is ignored. Only the literals `off`, `shadow` and `enforce` are modes. Anything else, including `true`, `on`, `yes` and `1`, is `off`. A blank override falls through. Committed `default_mode` is `off`. Committed `tenant_modes.henry` is `shadow`. Henry's existing `trend_filter` values are not in this block and are not changed (`sma_days` 3, `max_extension_pct` 20, `max_pump_24h_pct` 20).

| key | committed | meaning |
| --- | --- | --- |
| `rule_switches.oracle_score.default_mode` | `off` | Used when the tenant has no `tenant_mode_override` and no `tenant_modes` entry. `off`: trend filter unchanged and no extra score I/O. `shadow`: same decision, plus one `oracle_score_shadow` log line and a bounded `obs_oracle_score_shadow` enqueue. `enforce`: trend filter uses the score's `sma_days` and `max_extension_pct` only. At `s >= sma_off_at` the SMA condition is skipped via a keyword argument (never a `trend_filter` config key) and extension is measured on `sma_floor` bars. |
| `rule_switches.oracle_score.tenant_mode_override` | absent | The only tenant override key. Set it on a tenant body to force one mode. |
| `rule_switches.oracle_score.tenant_modes` | `{"henry": "shadow"}` | Used when `tenant_mode_override` is absent or blank. |
| `rule_switches.oracle_score.half_life_sec` | `21600` | EMA half-life. Alpha is `1 - 0.5^(dt/half_life)` from the real gap between polls. |
| `rule_switches.oracle_score.max_gap_sec` | `21600` | A longer gap resets the EMA to the raw score. |
| `rule_switches.oracle_score.stale_after_sec` | `2400` | Older than this, enforce uses the fixed tenant filter (never the score). This is the default heartbeat (1800s) plus two default polls (300s each), so it is longer than the real push interval. The oracle pushes whenever `oracle_score.ts` advances, which is every successful poll. |
| `rule_switches.oracle_score.history_retain_sec` | `2592000` | Score history (`obs_oracle_score`) older than this is dropped. Mongo history is best-effort on a background thread. `serverSelection`, socket and connect timeouts are each `mongo_timeout_ms`. |
| `rule_switches.oracle_score.history_min_interval_sec` | `300` | Minimum spacing between history rows. |
| `rule_switches.oracle_score.mongo_timeout_ms` | `2000` | Per-call Mongo timeout for the history writer. The poll does not wait on it. |
| `rule_switches.oracle_score.redis_timeout_sec` | `0.5` | Socket and connect timeout for the EMA restart key `market_oracle:score_state`. |
| `rule_switches.oracle_score.persist_error_interval_sec` | `300` | The first failed persist logs ERROR. Later failures log at most once per this interval. |
| `rule_switches.oracle_score.components` | 7 entries | `m24` is a blend: `(0.7·btc_ret_24h_pct + 0.3·eth_ret_24h_pct) / 4`, weight 0.25. `m4` is `btc_ret_4h_pct / 2`, weight 0.15. `m1` is `btc_ret_1h_pct / 1.5`, weight 0.05. `trend` is `btc_trend_4h`, weight 0.20. `breadth` is `(breadth_pct_green - 0.5) / 0.25`, weight 0.25. `funding` is `-(btc_funding_rate_pct - 0.01) / 0.04`, weight 0.05. `sentiment` is `santiment_composite`, weight 0.05. Each result is clipped to [-1, 1]. A missing blend leg drops that component. Missing components are dropped and the remaining weights are renormalised. |
| `rule_switches.oracle_score.components` sentiment | configured, not filled | `market_policy_fusion` sentiment is a regime-bucket lookup, and the Santiment composite is not on the oracle feature poll. The oracle process does not import fusion and does not start a Santiment call, so this component stays missing. |
| `rule_switches.oracle_score.mapping` | formula coefficients | Relative to the tenant's own base, so `s = 0` reproduces that base. `sma_tight_days` 50, `sma_neg_span` 0.8, `sma_pos_span` 0.6, `sma_floor` 2, `sma_off_at` 0.8, `extension_slope` 0.5, `floor_base` 2, `floor_exponent` 1, `size_round_up_frac` 0.5. Lengths use half-up rounding. |

`s < 0`: `sma_days = round_half_up(base · (50 / base) ^ min(-s / 0.8, 1))`. `0 <= s < 0.8`: `sma_days = max(2, round_half_up(base - (base - 1) · min(s / 0.6, 1)))`. `s >= 0.8`: the SMA condition is off. Half-up is `floor(x + 0.5)`, not Python's banker's `round` (`round(2.5)` is 2; half-up is 3). `max_extension_pct = base · (1 + 0.5 · s)`. Long mcap floor and liquidity floor are `base · 2^(-s)`. Size below `min_trade` may be rounded up when the shortfall is within `0.5 · max(s, 0)` of the minimum; that fraction is logged only. `max_pump_24h_pct` is not mapped. For `s <= 0`, a mapped SMA shorter than the tenant base, or an extension wider than the tenant base, is clamped back to the base.

The fixed decision fetches `sma_days + 10` bars. The score variant fetches separately. A failed or short extra fetch only drops the score check. It does not change the decision, including in enforce. A null raw score publishes nothing new. The EMA restart state is Redis (`market_oracle:score_state`). Mongo history does not block the poll. The oracle service's Mongo URI was not read (`railway variables` is not run); history stays best-effort.

A missing or stale score, and any score exception, leave the buy on the fixed tenant filter. The oracle poll still publishes its snapshot when the score step fails.

## Regime-gated climax shorts (`shorts.climax_fade.regime_gate`, `shorts.trend_short_shadow`, #836)

The gate applies to climax-fade **opens** only. Cover, stop, and time doors are unchanged. Thresholds, `exclude_symbols`, and `size_factor` are unchanged. `shorts.enabled`, `shorts.auto_after_sell`, and `shorts.allow_live` are unchanged.

The smoothed score comes from the #835 reader (`read_published_score`). Freshness is `score_is_fresh` on that block's `ts` (advanced on every successful poll) against the in-memory `rule_switches.oracle_score.stale_after_sec` (committed `2400`). The gate does not read the config file, does not recompute the score, and does not use the Redis EMA state.

| key | committed | meaning |
| --- | --- | --- |
| `shorts.climax_fade.regime_gate.mode` | `enforce` | `off`: the score is not read and opens behave as before. `shadow`: a failing check logs `climax_fade_regime_gate would_block` and the open still runs. `enforce`: the open runs only when the smoothed score exists, is fresh, and is `<= max_score`. Otherwise the open returns before the 4h fetch and logs `climax_fade_regime_gate blocked symbol=… s=… age_s=… max=… reason=…` once per symbol per closed 4h bar. The mode is `off` only when the key is absent or the block is missing. A present value that is not `off`, `shadow`, or `enforce`, including null, `""`, and false, is `enforce`. |
| `shorts.climax_fade.regime_gate.max_score` | `-0.2` | Upper bound on the smoothed score for an open. `-0.2` is the lower edge of the neutral bucket. A missing or non-finite value does not open in `enforce`. |
| `shorts.trend_short_shadow.enabled` | `true` | Observe only. Literal `true` only. Evaluated once per closed bar on symbols `process_coin` already scans. Never calls `execute_order` and never takes a slot. |
| `shorts.trend_short_shadow.fast_hours` | `48` | Fast EMA length in hours. The span in bars is `fast_hours / timeframe hours` (48/4 = 12). |
| `shorts.trend_short_shadow.slow_hours` | `480` | Slow EMA length in hours. The span in bars is `slow_hours / timeframe hours` (480/4 = 120). |
| `shorts.trend_short_shadow.timeframe` | `4h` | Only `4h` is accepted. Any other value disables the shadow and logs one `trend_short_shadow disabled … reason=only_4h` WARNING. |
| `shorts.trend_short_shadow.warmup_mult` | `3` | Closed bars required = `warmup_mult * slow span` (3 × 120 = 360). The fetch asks for one extra row (361) and drops the forming candle. |
| `shorts.trend_short_shadow.round_trip_cost_pct` | `0.7` | Round-trip cost in percent stored on each `obs_trend_short_shadow` row (0.70%). A later job uses it for the 72h outcome. |
| `shorts.trend_short_shadow.no_data_retries` | `2` | After a None or empty frame, the same closed bar is fetched again this many times before it is cached. `0` caches on the first miss. The `no_data` line is logged once. |

A cross of the fast EMA below the slow EMA logs `trend_short_shadow would_open symbol=… close=… ema_fast=… ema_slow=… s=… n_bars=…` and writes `obs_trend_short_shadow` (the row includes `n_bars`) only when the closed-bar count is at least the configured warmup. A cross above logs `would_cover`. Climax `exclude_symbols` are still logged, with `excluded=true`. The EMA state is recomputed from the fetched window. A None or empty frame logs `trend_short_shadow no_data` once per symbol per closed bar. That bar is fetched again until `no_data_retries` further misses have happened, then it is not fetched again that bar. A frame whose latest closed bar is the expected bar but shorter than the warmup is not fetched again that bar, and the cross does not count. A raising fetch logs `trend_short_shadow error` once per symbol per closed bar and does not raise.

## Santiment sidecar quota (`xagent-santiment` env, #840, #844)

These are environment variables of the sidecar (`services/santiment/sidecar/config.py`), not `config.json` keys, so the generated tables do not list them. SanAPI counts every GraphQL query as one call, per account, and resets the monthly quota at 00:00:00 UTC on the 1st. The lean profile spends 4 calls per poll; the full profile 10, or 12 with `SANTIMENT_LEVERAGE_RESEARCH_FALLBACK`.

**Budget enforced in code (#844).** Env values can only lower the call rate. The sidecar computes effective values at start-up and uses them everywhere: loop sleep, next poll, hold and tick math, projection.

- effective poll = `max(POLL_INTERVAL_SEC, budget-derived, SANTIMENT_MIN_POLL_INTERVAL_SEC)`. The hard minimum is 60 s.
- budget-derived = `ceil(31 d / floor((SANTIMENT_MONTHLY_CALL_BUDGET − 1) / calls_per_poll))`. This keeps the 31-day projection strictly below the budget. Lean with budget 4500 gives 2,383 s. Full gives 7,162 s (12 calls) or 5,966 s (10 calls).
- effective ttl = `max(SNAPSHOT_TTL_SEC, 2 × effective poll)`.
- effective heartbeat = `min(HEARTBEAT_SEC, effective ttl)`, so held or unmeasured re-pushes stay inside the bot freshness window.

Each env value that is overridden logs one WARNING at start-up, with the reason: `budget`, `floor` or `ttl`. Example, the staging env after #841 (`POLL_INTERVAL_SEC=1800`, `SNAPSHOT_TTL_SEC=3600`): effective poll 3600 s (floor), ttl 7200 s, 2,976 calls/month.

**Trade-off:** a budget-derived poll above 3600 s (full profile, or a small budget) also raises the ttl. The bot then acts on Santiment data up to 2 × ttl old, about 8 h for the full profile at budget 4500. `fail_closed` is unchanged: after the hold window the unmeasured snapshot is still published.

| env | default | meaning |
| --- | --- | --- |
| `POLL_INTERVAL_SEC` | `3600` (was `1800`) | Configured poll interval, minimum 60. Only a lower bound: the effective poll is the max with the budget-derived interval and the floor (#844). Lean at 3600 s: 4 × 744 polls (31-day month) = 2,976 calls/month. At 1800 s it was 5,952, above the ~5,000 quota. |
| `SANTIMENT_MIN_POLL_INTERVAL_SEC` | `3600` | Floor for the effective poll interval (#844). `0` = no floor; the budget is still enforced. |
| `SNAPSHOT_TTL_SEC` | `2 × POLL_INTERVAL_SEC` (`7200`, was `3600`) | `ttl_sec` written into each snapshot, minimum 300. Effective ttl = `max(SNAPSHOT_TTL_SEC, 2 × effective poll)` (#844); an override is logged. The bot (`services/santiment/store.py::snapshot_is_fresh`) treats a snapshot as fresh while `now - as_of <= 2 × ttl_sec`. Trade-off: that window grows from 2 h to 4 h at the defaults, so the bot can act on Santiment data up to 4 h old (up to 3 missed hourly polls). A stale snapshot is not by itself "degraded": with committed `santiment_risk_fail_open: true` a stale layer is dropped, and next to a fresh oracle fusion is **not** degraded. The sidecar therefore never lets a held snapshot go stale (see `SANTIMENT_HOLD_MAX_AGE_SEC`). |
| `SANTIMENT_HOLD_MAX_AGE_SEC` | `2 × SNAPSHOT_TTL_SEC` (`14400`) | Max age of the last good snapshot the sidecar keeps publishing while polls are rate-limited, unmeasured or failing. Always capped at `2 × ttl_sec − HOLD_SAFETY_SEC` (bot freshness window minus a 900 s safety margin, #843), so the effective default is 13,500 s (2 × 7,200 − 900). The margin covers push latency, the 120 s degraded-push retry, the 300 s cold-start retry and clock skew. The sidecar computes the snapshot age with its own clock; the bot checks freshness with its own clock against the same `as_of`. Both are expected to be NTP-synced, and any skew of more than a few seconds eats into the margin. `0` disables holding. After the window the sidecar publishes a fresh `measured: false` snapshot (pre-#840 behaviour): the Santiment layer stays active + unmeasured, fusion is `degraded`, and with `risk.fail_closed_guards = deny` new longs are denied. |
| `SANTIMENT_MONTHLY_CALL_BUDGET` | `4500` | Monthly call budget of the sidecar. Enforced: the effective poll keeps the 31-day projection strictly below it (#844). `0`, negative or unparseable values fall back to 4500; the budget cannot be disabled. Other users of the same Santiment account (e.g. DCA-sniper enrichment) are not counted. |
| `HEARTBEAT_SEC` | `3600` | Push interval for unchanged snapshots. Effective value = `min(HEARTBEAT_SEC, effective ttl)` (#844). |
| `SANTIMENT_RATE_LIMIT_BACKOFF_SEC` | `7200` | First sleep after a 429 whose reset time is unknown. Doubles per consecutive 429. No longer a cap for a known reset. |
| `SANTIMENT_RATE_LIMIT_MAX_BACKOFF_SEC` | `3024000` (35 days) | Ceiling for any rate-limit sleep. Never below `SANTIMENT_RATE_LIMIT_BACKOFF_SEC`. |
| `SANTIMENT_RATE_LIMIT_RESET_MARGIN_SEC` | `120` | Added to a known reset time before the next poll. |

On HTTP 429 the client reads the reset from `x-ratelimit-reset`, then `Retry-After`, then `x-ratelimit-reset-{month,hour,minute}`, but only for a window whose `x-ratelimit-remaining-<window>` is `<= 0` (longest exhausted window first), then the body text. Values can be seconds, epoch seconds/ms or an HTTP-date; non-finite or negative values are ignored. The body text is parsed as `Try again in N seconds`, also with compound units. It also reads `x-ratelimit-remaining-*` / `x-ratelimit-limit-*` on every response. Known reset: the sidecar sleeps until reset + margin. Unknown reset but monthly exhaustion (`x-ratelimit-remaining-month <= 0`, or the body mentions "month"): it sleeps until the next calendar month start UTC + margin. Otherwise it backs off exponentially. Every sleep is bounded by the ceiling. The resume time is logged once per 429 in UTC.

Last good snapshot: a cycle that is rate-limited, unmeasured or fails does not publish a new unmeasured snapshot while a measured one exists and is younger than the hold window. The sidecar keeps that snapshot with its original `as_of`, `ttl_sec` and `measured`, and adds `held: true`, `hold_reason` (`rate_limited` / `unmeasured` / `poll_error`) and `age_sec`. It is re-pushed on the heartbeat only, never with a new timestamp. After the hold window, and on cold start, the sidecar publishes the unmeasured snapshot as before. During a long rate-limit sleep (e.g. until the month start) the sidecar wakes every `min(HEARTBEAT_SEC, SNAPSHOT_TTL_SEC)` and at the end of the hold window. These wakes make no API call. They re-push the held snapshot, or a fresh `measured: false` snapshot, so the bot never sees a stale Santiment layer during an outage. A failed unmeasured push is retried after 120 s, inside the 900 s safety margin. The first good poll after a hold or an unmeasured phase is pushed at once, even if the regime is unchanged. Poll exceptions: on cold start (no good snapshot yet) the first one is retried after 300 s without publishing anything. Otherwise the first one backs off one poll interval, later ones double up to `SANTIMENT_RATE_LIMIT_BACKOFF_SEC`. Both cases then take the hold / unmeasured path.

`/health` adds `measured` (false while holding), `current_cycle_measured`, `holding_last_good`, `hold_reason`, `last_good_as_of`, `last_good_age_sec`, `rate_limited`, `consecutive_rate_limits`, `rate_limit_resume_at`, `rate_limit_source`, `quota`, `projected_monthly_calls` and `monthly_call_budget`. It also adds `timing`: configured and effective poll / ttl / heartbeat, budget-derived poll, floor, hold window, bot freshness window, calls per poll, projected calls and budget (#844). The start-up line prints `poll=<effective>s (configured …s, budget-derived …s, floor …s) ttl=<effective>s (configured …s) heartbeat=… hold_max_age=… hold_window=… projected_calls_month=… budget=…`.

## Per-tenant RelVol mode (`gainer_relvol_shadow.tenant_modes`, #842)

`gainer_relvol_shadow.mode` is one value for every tenant, and a tenant body in Mongo `tenant_configs` replaces it (henry's body sets `mode: "trade"`, see `scripts/patch_henry_gainer_catch_v1.py`). The per-tenant keys below are resolved in `services/gainer_universe/relvol_shadow.py::relvol_shadow_config`. The tenant id comes from the caller or the active tenant context; the consume route `/internal/gainer-signal` runs inside `tenant_cycle_context(<tenant_id>)`.

| key | committed | meaning |
| --- | --- | --- |
| `gainer_relvol_shadow.tenant_modes` | `{"henry": "shadow"}` | Tenant id → `off`, `shadow` or `trade`. Keys match case-insensitively. A value outside the three literals (`on`, `true`, `1`, typos) is `shadow`. A blank or null value falls through to `mode`. A present `tenant_modes` that is not a dict is `shadow` for every tenant. Tenants not listed use `mode` (default tenant: `trade`, unchanged). |
| `gainer_relvol_shadow.tenant_mode_override` | absent | Not committed. Set on a tenant body to force that tenant's mode. Same value rules. Wins over `tenant_modes`. |

Order: `tenant_mode_override` > `tenant_modes[<tenant>]` > `mode`. Env `GAINER_RELVOL_ENABLED` still has the last word on `enabled`. Env `GAINER_RELVOL_MODE` has the last word on `mode` only when no tenant mode resolved. With a tenant mode it can only tighten (`off` < `shadow` < `trade`), so a global env `trade` does not lift henry's `shadow`.

`shadow` and `off` on the consume path: the bot rejects the RelVol signal with `relvol_disabled` (409) before sizing and before any order, and logs `gainer_relvol reject <symbol>: relvol_disabled mode=<mode> enabled=<bool>`. That INFO line is the only per-tenant trace. No price, factor or qvol is stored for the tenant. `gainer_relvol_shadow.jsonl` is written only by the OHLCV scan, which is off (`bot_ohlcv_scan: false`). The signal service counts each rejected push as a failed push. The OHLCV path (`try_execute_relvol_buy`) re-checks the mode per tenant and returns `not_trade_mode`.

Mongo override risk: the tenant body is deep-merged over `config.json`. A body that sets `gainer_relvol_shadow.tenant_mode_override: "trade"` or `gainer_relvol_shadow.tenant_modes.henry: "trade"` puts henry back on `trade`. A body-level `mode: "trade"` does not. Neither committed patch script writes the two keys. The henry body was not read for #842. Proof after the staging deploy: a `relvol_disabled mode=shadow` reject line for `tenant_id=henry`.

Known gap (follow-up, not in #842): if `relvol_shadow_config` raises, `services/gainer_signal/bot_http.py::_relvol_cfg` falls back to the raw block (`mode: "trade"`) without the tenant mode.

## Per-tenant MOMENTUM sensor hold (`entry_sensor_15m.momentum_hold_override`, #851)

`hold_override_by_mode.MOMENTUM` remains `block`. `resolve_momentum_hold_mode` (`strategies/sensor_entry_policy.py`) returns none when `momentum_hold_override` is absent or blank, and `hold_override_mode` then uses that remaining value. The new block applies only when the resolved trading mode is MOMENTUM. The tenant id is the caller argument, or `core.tenant_context.resolve_tenant_id()` when the caller passes none.

| key | committed | meaning |
| --- | --- | --- |
| `entry_sensor_15m.momentum_hold_override.default_mode` | `shadow` | `block`, `shadow`, or `allow_with_conditions` for every tenant that is not listed. A value outside those three literals is `block`. A blank or null value falls through. |
| `entry_sensor_15m.momentum_hold_override.tenant_modes` | `{}` | Tenant id → the same three literals. Keys match case-insensitively. A present `tenant_modes` that is not a dict is `block` for every tenant. A blank tenant value falls through to `default_mode`. |
| `entry_sensor_15m.momentum_hold_override.tenant_mode_override` | absent | Not committed. Set on a tenant body to force that tenant. Same value rules. Wins over `tenant_modes`. |

Order: `tenant_mode_override` > `tenant_modes[<tenant>]` > `default_mode`. `shadow` writes one `sensor_hold_would_buy` INFO line and one `obs_sensor_hold` row (`services/observe_streams.mirror_record`) and places no order. `allow_with_conditions` sizes through `resolve_sensor_usdt` and `size_hint_by_mode.MOMENTUM` (committed default 0.30, max 0.35, absolute cap `max_usdt_absolute`). `block` writes `sensor_hold_block` and places no order. A log or obs failure is swallowed. The buy path does not raise.

Committed `shadow` for both tenants follows the KLTB-17 addendum (`auswertungen/kltb17_sensor_hold/addendum.md`). The walk-forward did not meet plan criteria 1–6 together with a point-in-time market cap, a market-block tape, and 15m history from 2026-08-01. Report: `docs/backtests/2026-12-09-kltb17-sensor-hold.md`.

Mongo: a tenant body that replaces `entry_sensor_15m` and omits this block falls back to `hold_override_by_mode.MOMENTUM` = `block`. This change writes no tenant body.

## Shadow filter variants (`entry_sensor_15m.shadow_variants`, KLTB-24)

The live gates stay the committed values (`vol_spike_mult` 3.0, `fakeout_min_body_atr_ratio` 0.3, `require_ema_breakout` false, `block_buy_if_rsi_4h_above` 65). `shadow_variants` scores extra gate sets on the same metrics and writes an observe row. It does not change the buy, the size, or the hold.

| key | committed | meaning |
| --- | --- | --- |
| `entry_sensor_15m.shadow_variants.enabled` | `true` | Kill switch. Only the JSON boolean `true` turns the variants on. |
| `entry_sensor_15m.shadow_variants.variants` | A1, A2 | Each item has `name` and any of `vol_spike_mult`, `fakeout_min_body_atr_ratio`, `require_ema_breakout`, `block_buy_if_rsi_4h_above`. A key the item omits stays at the live config. |
| `entry_sensor_15m.shadow_variants.max_bytes` | `2000000` | Rotate a shadow JSONL when the file is larger. This matches the 2 MB tail `maybe_rotate_jsonl` reads. A missing or invalid pair logs one WARNING and still appends. |
| `entry_sensor_15m.shadow_variants.keep_lines` | `2000` | Lines kept after a rotation. At the measured row size this fits in the 2 MB tail. |
| `entry_sensor_15m.shadow_variants.dedupe_holds` | `true` | Only the JSON boolean `true` writes a hold at most once per tenant, symbol, and candle, and again when a variant's failing gate name changes. The numeric rationale is not a new row. One memory slot per tenant and symbol, stored after the append succeeds. |
| `entry_sensor_15m.shadow_variants.hold_log` | `entry_sensor_shadow_variants.jsonl` | Hold and prefilter rows. |
| `entry_sensor_15m.shadow_variants.buy_log` | `entry_sensor_shadow_variants_buy.jsonl` | Rows whose sensor gates triggered. Kept apart from hold volume. |
| `entry_sensor_15m.inactive_skip_log_interval_sec` | `300` | Minimum seconds between INFO lines for one tenant and symbol whose mode is not `active`. A missing or invalid value means no line. |

A1 sets `require_ema_breakout` true. A2 sets `vol_spike_mult` 4.0, `fakeout_min_body_atr_ratio` 0.45, and `require_ema_breakout` true. Hold rows and sensor-triggered rows are separate JSONL files. The same snapshot is on the decision audit (`sensor_shadow`) and on `entry_lineage.sensor_shadow` when the sensor order is placed. `tools/sensor_shadow_report.py` treats that order snapshot as the durable source and joins it to paper fills by `record_id` or by `entry_lineage.entry_order_id`. A real buy is a filled order. Sensor-triggered rows with no fill count once per tenant, symbol, and candle (`unmatched`). Backtests call `pause_shadow_publish` around `evaluate_with_market` and do not write. `candle_still_open` uses the cache fetch time (`metrics_at`). An unknown clock is null.

A 15m job skipped because the effective mode is not `active` logs `entry_sensor_15m skip tenant=<id> symbol=<symbol>: mode=<mode>` at INFO. That skip is not a shadow row. Python does not fill these numbers. `apply_effective_config` deep-merges, so a tenant body that replaces `entry_sensor_15m` and omits `shadow_variants` inherits the block. A tenant turns the variants off by setting `shadow_variants.enabled` to false.

## RISK_OFF exposure limit (`risk.risk_off_exposure_limit`, KLTB-22 / #818)

On each closed eval bar, while the configured daily regime is RISK_OFF and has been RISK_OFF for `hysteresis_hours`, the pass picks the weakest unlocked long until the long invested ratio is at or under `max_exposure_pct`. Long mark is `qty * price` for lots whose side is not `short`. Open shorts are left out of that mark and are never trim candidates. Cash is the figure the book loader returns. One pass, weakest unrealized percent first. A partial whose slice is under `risk.min_sell_notional_usdt` is skipped, not upgraded to a full close. Locked lots (`auto_sell_blocked`) and lots younger than `min_hold_hours` are skipped. Missing entry time is skipped.

The cycle does not place that sell. There is no sell function and no apply mode. `mode` must be the exact string `shadow` (case-insensitive). Any other value, including a missing mode, is off. An injected execute callable is ignored.

On each evaluated boundary the cycle logs one `risk_off_exposure summary` INFO line: tenant, reason, long invested ratio, cash, the would-trim count, and `unpriced`. The same line is written when the pass skips or finds nothing (`tenant`, `mode`, `real_orders`, `execution_mode`, `regime`, `regime_unknown`, `risk_on`, `book`, `cash`, `unpriced`, `none`). Ratio and cash are `na` when the book was not read. `unpriced` is `na` then, and `0` when every long lot has a positive price. A long with quantity above zero and a missing or non-positive price increments `unpriced`. Open shorts are not counted. When `unpriced` is above zero the logged ratio is `na`, because a priced-only ratio would understate the book. If that book also has no would-trim, the reason is `unpriced`, not `none` and not ratio 0. A chosen lot also logs one `risk_off_exposure would_trim` line. `enabled` false, a bad config, a cycle outside the slack window, and a repeat call in the same window do not log.

The pass runs only when `enabled` is true, `mode` is `shadow`, and the active tenant id is in `tenants`. A missing list, an empty list, a blank tenant id, or a tenant that is not in the list is off before any candle fetch. Membership is case-insensitive. Python does not special-case a tenant name. Committed `tenants` is `["default"]`. That tenant reaches the candle fetch and can log `would_trim`. Any other tenant, including henry, stops before the fetch. It logs one skip summary with `reason=tenant` and does not read the book or place an order.

The regime symbol, timeframe, bar length, and SMA length are the keys below. Python does not fill them in. A missing key fails closed with no log. Unknown cash or a book failure logs one summary and does not sell. A candle fetch that raises logs `reason=regime`. Missing or empty candles, where the regime is unknown, log `reason=regime_unknown` instead of `risk_on`. Neither of those two sets the boundary mark, so a later cycle inside the slack window runs the pass again and can log again. `places_real_orders` true always skips the pass, including when `refuse_real_orders` is false. Kill switch: `enabled` false, or `tenants` set to `[]`. That does not change `entry_sensor_15m`.

`eval_slack_sec` is how long after the closed bar the cycle may still run the pass. Committed `update_interval` is 120 seconds; 600 seconds still binds the decision to that closed bar when a cycle overruns. The "already ran this bar" mark is process-local. A restart inside the slack window can run the pass again. The mark is set when the summary is logged for a skip or a completed read (`tenant`, `mode`, `real_orders`, `execution_mode`, `risk_on`, `book`, `cash`, `unpriced`, `none`, `shadow`), so that boundary logs once. A regime data failure does not set it (`regime`, `regime_unknown`), so the same window can log more than once. A cycle outside the slack window does not set it. `enabled` false and a bad config do not set it. A log failure is swallowed. A lock-check error treats that lot as locked, so it is not selected.

Ledger entry stamps go through `core.time_utils.ledger_datetime_utc`. A naive stamp is process-local wall clock (Europe/Berlin on the operator Mac, UTC on a Railway host). Aware `Z` stamps stay UTC.

Hysteresis uses the close time of the first closed regime bar in the current consecutive RISK_OFF streak (recomputed from candles). The KLTB-22 replay clock instead started at the first in-window 4h close, so a regime that was already off before the window waited about 24h from the window start. Production can log a would-trim on the first closed eval bar once the daily streak is already `hysteresis_hours` old.

Issue #818 is the cash-floor investigation. This block is the pre-registered part (b) exposure limit the KLTB-22 brief labels #818. It does not change `cash_policy` or `position_capacity`.

| key | committed | meaning |
| --- | --- | --- |
| `risk.risk_off_exposure_limit.enabled` | `true` | Master switch. `false` logs nothing and sells nothing. |
| `risk.risk_off_exposure_limit.mode` | `shadow` | Only `shadow` logs the summary and any would-trim lines. Any other value logs one skip summary and sells nothing. |
| `risk.risk_off_exposure_limit.tenants` | `["default"]` | Tenant ids that may log a would-trim. Missing or empty is off for every tenant. |
| `risk.risk_off_exposure_limit.max_exposure_pct` | `0.35` | Gross invested-ratio cap. Must be strictly between 0 and 1. |
| `risk.risk_off_exposure_limit.trim_fraction` | `1.0` | Fraction of the chosen lot sold each step. `1.0` is a full close. A value under 1 skips the lot when `notional * fraction` is below the min sell. |
| `risk.risk_off_exposure_limit.min_hold_hours` | `24` | Lots younger than this are not trimmed. |
| `risk.risk_off_exposure_limit.hysteresis_hours` | `24` | RISK_OFF must have lasted this long. `0` trims on the first RISK_OFF bar. |
| `risk.risk_off_exposure_limit.eval_interval_sec` | `14400` | Closed-bar spacing. The pass runs only near a multiple of this value. |
| `risk.risk_off_exposure_limit.eval_slack_sec` | `600` | Seconds after that boundary in which a cycle may still run the pass. |
| `risk.risk_off_exposure_limit.regime_symbol` | `BTC/USDT` | Symbol whose closed bars define the regime. |
| `risk.risk_off_exposure_limit.regime_timeframe` | `1d` | Timeframe passed to the candle fetch. |
| `risk.risk_off_exposure_limit.regime_bar_sec` | `86400` | A bar is closed when `open_ts + regime_bar_sec <= now`. |
| `risk.risk_off_exposure_limit.sma_days` | `20` | SMA length. RISK_OFF iff the last close is strictly under that SMA. |
| `risk.risk_off_exposure_limit.regime_lookback_bars` | `60` | How many regime bars to fetch. Must be at least `sma_days`. |
| `risk.risk_off_exposure_limit.max_trims_per_pass` | `40` | Cap on sells in one pass. |
| `risk.risk_off_exposure_limit.refuse_real_orders` | `true` | Documents the real-order refusal. The runtime also refuses when this is false and `places_real_orders` is true. |
| `risk.risk_off_exposure_limit.min_sell_notional_usdt` | absent | Omitted. The loader copies `risk.min_sell_notional_usdt` (committed 300). If both are missing the block does not run. |

Rollback: set `enabled` to false, or set `tenants` to `[]`. Neither places a sell. The cycle cannot be switched into a sell mode.

The paper log lines are INFO. The bracket clock is `observability.display_timezone` (committed `Europe/Berlin`), not UTC. `tools/risk_off_exposure_shadow_report.py` reads that zone from `--config` and writes `timestamp_utc`.

`risk_off_exposure summary tenant=<id> reason=<reason> invested_ratio=<ratio|na> cash=<cash|na> would_trim=<n> unpriced=<n|na>`

`risk_off_exposure would_trim tenant=<id> symbol=<symbol> timeframe=<tf> fraction=<0.0000> price=<0.00000000> unreal_pct=<0.0000>`

`invested_ratio` is the long exposure. The cap is not on the line. The tool stamps `risk.risk_off_exposure_limit.max_exposure_pct` from the config file you pass. Quantity is not on the line. The comparison below is per unit of the base asset. A dollar figure joins the paper ledger lot for that symbol and timeframe at `timestamp_utc`, read-only.

On 2027-01-06, pass the paper log, this config (or the config that was running, so the cap is the one that produced the rows), `--as-of 2027-01-06T00:00:00Z`, `--round-trip-cost 0.007`, and a JSON map of later prices. The KLTB-22 replay treated 0.70% as a round trip (0.35% per side). The tool applies that split only to the fraction you pass. For each would-trim, trim proceeds are `decision_price * (1 - side)` and hold proceeds are `later_price * (1 - side)`. `later_price` is the mark or the realized exit at the as-of. The tool does not place an order.

## Adaptive cash floor (`risk.cash_policy`)

The buy reject `Cash floor (MODE): free $… (new|dca) (floor $… / P%, cash $…)` is the adaptive path in `RiskManager._cash_floor_blocked`. `P` is `floor_pct_eff` from `risk/cash_policy.py`, not `risk.cash_floor_pct`.

`floor_pct_eff` is `clamp(floor_pct_base + regime_delta + drawdown_delta, floor_pct_min, floor_pct_max)`. `regime_delta` is `regime_deploy_delta` in DEPLOY, `regime_harvest_delta` in HARVEST, and 0 in STEADY. Mode is HARVEST when fusion `block_buys` is set or `size_mult` is below `size_mult_harvest`, DEPLOY when `size_mult` is at least `size_mult_deploy`, otherwise STEADY. Fusion `size_mult` and `block_buys` drive that mode when `link_fusion_size_mult` is true (otherwise `size_mult` is 1.0 and `block_buys` is ignored). `drawdown_delta` is added only when equity drawdown is at least `risk.drawdown_throttle_pct`. The risk-manager call does not pass `recovery_floor_delta` or rotation pressure. `floor_abs` is `basis * floor_pct_eff / 100`. Committed `floor_basis` is `nav` (current equity). The legacy keys `cash_floor_pct` and `cash_floor_basis` apply only when `cash_policy.enabled` is false.

`free` is the bucket for that buy. A new buy keeps `floor_abs` plus the DCA budget: `max(dca_buffer_usdt, equity * dca_buffer_pct_equity / 100)`, multiplied by `harvest_dca_buffer_mult` in HARVEST. With `dca_floor_haircut` 0 that budget is `min(target, cash)` and the floor is not subtracted (`compute_dual_spendable`, Phase 0 unblock). The budget is computed again on every order from current cash. It is not reduced by earlier DCA fills, so successive DCA buys can spend cash through the floor down to zero. Only new buys are held at `floor_abs` plus the budget. Each `execute_order` reads current cash again (order replay in demo mode, otherwise the trade-history or exchange balance). The check does not sell to rebuild cash, so a HARVEST quote can sit above cash that was spent while DEPLOY used a lower floor.

`moderate_deploy._rollback` text that mentions `cash_floor 12→18` is a rollback hint. It is not the live static key.

Committed numbers are the `risk.cash_policy` object in `config.json`. Python does not replace them.

## Regenerating

```bash
python3 scripts/generate_settings_reference.py
```

CI workflow `docs-settings-freshness` fails if the generated file is stale.

## README defaults caveat

The README “Wichtige Defaults” table historically drifted from `config.json`. Prefer this reference and the committed JSON. Do not copy README numbers into tickets without re-reading `config.json` on the target branch.

## Hindsight note (2026-11-05)

Bank `coding-agent::trading_bot` held stale process memory (pre–2026-11-04 lead/merge story). Prefer `AGENTS.md` + this reference for process and settings. Query Hindsight for lessons/decisions, then verify against git/`config.json`. Omnigent MCP for bot account `trading-bot` does **not** expose Hindsight tools; use the Hindsight coding-agent tools or local HTTP API on the Mac.
