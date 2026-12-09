# KLTB-17 addendum — MOMENTUM hold_override (all tenants)

Status: **pre-registration**. Hashed (`addendum.md.sha256`) and committed **before** any KLTB-17 performance number is computed. Not edited afterwards. Deviations go into the report.

Date 2026-12-09. Branch `task/kltb17-sensor-hold-policy` from `origin/staging` `8bec871`. Coder: Grok (`grok-4.7`) in Omnigent. Hindsight recall on bank `coding-agent::trading_bot`: **RECALL_FAILED** (credential-shaped payload suppressed; not a silent skip).

Parent plan, unchanged: `auswertungen/kltb15_henry_entries/plan.md`, sha256 `b9df7c9ea8050daca99f2af38a36423558517536ed8fd1caf659c7c543a9c190` (matches the diagnosis prefix `b9df7c9e…c190`). This file does not rewrite that plan. It extends K1 because the lever lives in committed config and therefore applies to every tenant, not only henry.

## Why an addendum

Plan K1 is henry-only: a sensor trigger may buy while technical analysis is HOLD (`hold_override = allow_with_conditions`), with henry's filters. Diagnosis `auswertungen/kltb15_henry_entries/diagnose_2026-12-09.md` shows the committed path that drops those triggers: `hold_override_by_mode.MOMENTUM = "block"` plus allocator weights 0.4 grid / 0.6 momentum, which resolve volatile-tier coins to MOMENTUM. `size_hint_by_mode.MOMENTUM` is unused while that block is in force. K2 (watchlist parity) is not this change.

## Candidate (frozen)

K1-MOMENTUM. A 15m entry-sensor trigger that occurs while technical analysis is HOLD and `resolve_trading_mode` is MOMENTUM is allowed. Size is `resolve_sensor_usdt` on the committed `entry_sensor_15m.size_hint_by_mode.MOMENTUM` path (`default` 0.3, absolute cap `max_usdt_absolute` 1000, `max_usdt_per_trade` 4500 from committed `config.json`). No coin names and no new numeric thresholds in strategy code. `dca_guard_below_avg` is not touched.

Two sleeves, same signals, different filters:

- **henry** — plan filters: trend SMA 3, extension at most 20%, 24h pump at most 20% (`risk.rule_switches.evaluate_trend_filter`), long mcap at least 20_000_000 or exclude when mcap is missing, order notional at most 2% of the prior 24h quote volume, chase guard at the committed `gainer_universe.chase_max_gain_from_prev_close_pct` (15) versus the previous UTC daily close. `market_block` is named in the plan and is **not replayed** (no oracle tape in the repo). A henry result that would otherwise pass is therefore **borderline**, not a pass.
- **default** — committed config: `rule_switches.trend_filter` is off (code default `enabled: false`; the key is absent from `config.json`). Sensor mcap floor is `entry_sensor_15m.market_cap_min_usd` 5_000_000. The live long-mcap check denies a missing mcap (`risk/risk_manager.py`, code `long_mcap`). Chase guard in committed config applies to `gainer_universe.chase_guard_sources` (`gate_prev_top`) only, so it is not applied to this sensor sleeve. Liquidity is the same 2% of prior 24h quote volume only when that volume is present; a missing volume excludes the entry. `market_block` is not replayed, same borderline rule as henry.

There is no point-in-time mcap file in the repo. Entries with missing mcap are excluded on both sleeves. That is the plan rule for henry and the live `long_mcap` rule for default.

## Data (frozen before the run)

- Signal: import `MarketService.compute_15m_sensor_metrics` and `evaluate_entry_sensor_15m`. Do not copy the detector. A one-symbol parity check must match the imported metric function on the last bar or the run stops.
- Public Gate spot candles only. No API key. No Mongo write.
- **15m limit, measured before this addendum was hashed, not a performance result.** `GET /spot/candlesticks?interval=15m` from 2026-07-01 returned `Candlestick too long ago. Maximum 10000 points ago are allowed`. One page ending 2026-12-09T00:00Z returned 1000 bars from 2026-11-28T14:15Z. 10_000 × 15m is about 104 days. The plan window from 2026-08-01 is not fully observable on public 15m. The fetch takes the earliest page Gate will serve through 2026-12-09T23:59Z and records the first bar. Bars that Gate does not serve are not invented.
- Universe, point-in-time: symbols in the KLTB-12 1h cache (`BASE_USDT.json`) whose median UTC-daily quote volume over 2026-07-01..2026-07-31 is at least 600_000. That floor is the diagnosis "realistic" volume floor, fixed here, not tuned after results. BTC/USDT is loaded for the hold benchmark and is not forced into the sleeve.
- 1h cache is used only for that July universe filter and for BTC if 15m BTC is short. Entries and exits use 15m.
- Technical HOLD: no open sleeve position. Volatile profile buys on `volatile_altcoin` (`buy_regime` both, `rsi_buy_low` 28, `rsi_buy_high` 48, `volume_multiplier` 1.15, `reversal_volume_multiplier` 0.95), read from config at runtime. With no stored `last_rsi`, `TechnicalRSIStrategy` sets `last_rsi` to the current RSI, so a reversal buy does not fire. A dip buy (close at or below lower Bollinger × 1.01, RSI inside the band, volume multiplier at least the config value) on the closed 1h bar containing the signal is technical BUY and is **not** a K1 entry (the hold policy does not block an existing BUY). Indicators are the closed 1h bar only.
- Trading mode: `resolve_trading_mode` with committed allocator weights grid 0.4 / momentum 0.6, `defensive_mode` false, tier from `volatility_tier` on the committed `volatile_altcoin` block (ATR% and 24h range/change from closed 1h bars, no source points). Only MOMENTUM entries are the candidate. Historical regime labels are not reconstructed.
- Sensor gates inside the imported function: `vol_spike_mult` 3.0, `vol_avg_period` 20, `ema_period` 9, `require_ema_breakout` false, 4h RSI at most 65 from the last closed 4h bar, `fakeout_min_body_atr_ratio` 0.3, cooldown 2h after the previous trigger on that symbol. `gate_tradeable` and `venue_ok` are left unknown (the function does not reject unknown). Memory flags are omitted.
- Entry fill: open of the next 15m bar. Same-bar fill is not used.
- Exits, both required, same order as KLTB-13 S1 (take-profit / trail checked before the stop on a bar):
  - `T72`: exit at the close of the 15m bar that reaches 72h, else the last close.
  - `S1`: safety target +18% (high touches → exit at +18%); trail arms when a high reaches +10%, then a low at or below peak × 0.94 exits at max(peak × 0.94, entry × 1.06); hard stop −25% (low touches → exit at −25%); else exit at 14 days or the last close.
- Costs: net = exit/entry − 1 − 0.011 (0.70% round trip + 0.20% slippage per side). Same constant as KLTB-13. Funding is not applicable (spot).
- Book: 16 × 1000 USDT sleeve, at most 16 open, one open lot per symbol. No extra daily cap (the plan states 16 open, not a daily count).
- Walk-forward folds, non-overlapping 15-day test windows, train 30 days with **no parameter search**. The ten starts anchored at 2026-08-01 are 2026-08-01, 08-16, 08-31, 09-15, 09-30, 10-15, 10-30, 11-14, 11-29 and 12-14. The 2026-12-14 window starts after the OOS end 2026-12-06, so it has no primary entries and is not positive. The 2026-11-29 window runs only until 2026-12-06 (7 days). A fold counts only when every day of its test interval that lies inside the primary OOS has 15m data. Missing folds are not positive.
- Primary OOS entries: signal time in `[2026-08-01, 2026-12-06)` and inside the fetched 15m range. Entries with signal time in `[2026-12-06, 2026-12-09]` are an extra report and do not enter the criteria.
- BTC hold: BTC close at the primary window start to the last primary close, minus 0.011. Henry-Ist max DD stays the frozen 4.33%. Henry NAV curve on disk ends 2026-12-04 (`auswertungen/kltb13_relvol_shadow/data/henry_nav_curve.json`). No default NAV series is in the repo. Default criteria 1 and 2 are therefore not met.

## Criteria (plan.md 1–6, not loosened)

Applied per tenant, on the primary OOS, both exit models where a criterion says so.

1. Sleeve net after costs > 0, and tenant+sleeve > tenant-Ist, and sleeve > BTC hold, on the compared window. Henry-Ist comparison uses the overlap of the NAV curve and the primary window. Default has no NAV series, so this item is not met for default.
2. Max drawdown of tenant+sleeve <= tenant-Ist max DD + 2.0 percentage points. Henry-Ist is 4.33%, so the cap is 6.33%. The sleeve's own peak-to-trough on the primary window must also be within that cap. Default has no Ist DD, so this item is not met for default.
3. n >= 30 primary entries.
4. Sleeve net > 0 in at least 6 of the 10 plan folds. A fold with no data is not positive. Fewer than 10 observable folds cannot satisfy "6 of 10".
5. Net > 0 under both `T72` and `S1`.
6. Still > 0 after dropping the best Berlin calendar day and, separately, the best symbol.

`allow_with_conditions` for a tenant only if items 1–6 all hold **and** mcap was applied from a point-in-time source **and** `market_block` was applied from a tape **and** the 15m history covers every plan fold from 2026-08-01 through 2026-12-06. Anything short of that is borderline or a fail. Borderline or fail → committed mode `shadow` for **both** tenants (would-buy log, no order). No Mongo tenant body is written.

The release harness `python -m backtest.harness` replays a recorded order tape and the bot's exit/DCA code. It has no entry-sensor signal generator. It is not the check. This walk-forward is the check.

## Outputs

`auswertungen/kltb17_sensor_hold/`: this file, `addendum.md.sha256`, `bt_sensor_hold.py`, `out/results.json`, `report.md`. Candle files stay local and are not committed. A manifest of sha256 per fetched file is committed.
