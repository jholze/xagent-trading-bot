# Pre-Registration: Default Walk-Forward Backtest (a) entry_sensor_15m & (b) #818 RISK_OFF Exposure Limit

- Date: 2026-12-22 (Europe/Berlin)
- Author: Kay · Lead Trading Bot
- Base commit: origin/staging 304568590a351dc46c03c45a560410466d38ee58
- Tenant under test: default (paper, initial capital 100,000 USDT, epoch 2026-11-04)
- Immutable rule: This file and its SHA256 must NOT be edited after backtest execution begins.

## 1. Data & Execution Model
- Window: 2026-11-04 00:00 UTC to 2026-12-22 15:00 UTC (48 days).
- Walk-Forward splits:
  - Chronological IS / OOS:
    - In-Sample (IS): 2026-11-04 00:00 UTC .. 2026-11-25 23:59 UTC (22 days)
    - Out-of-Sample (OOS): 2026-11-26 00:00 UTC .. 2026-12-22 15:00 UTC (26 days)
  - Rolling 12-day folds (overfit / regime-stability check):
    - F1: 2026-11-04 .. 2026-11-16
    - F2: 2026-11-16 .. 2026-11-28
    - F3: 2026-11-28 .. 2026-12-10
    - F4: 2026-12-10 .. 2026-12-22
- Input ledger data (read-only snapshot exported 2026-12-22):
  - default_orders_filled.json (200 filled orders: 96 buys incl. 76 entry_sensor_15m, 104 sells, 2026-11-04..2026-12-22)
  - default_lots.json (48 open lots)
  - default_nav.json (49 daily NAV points, NAV 66,943.42, return -33.06%, max DD 35.19%)
- Market data: Gate.io public 15m & 1h & 1d OHLCV candles (no lookahead; only closed bars prior to decision timestamp).
- Real bot exit rules (identical across Baseline and all Variants):
  - Simulate using the repo's real exit rules from origin/staging (exit_rotation profile rot_mid, trailing take profit, trailing stop, hard stop loss, RSI sell, exit_sensor rules where applicable on 15m/1h bars).
- Costs:
  - Primary cost model: 0.70% round-trip (0.35% per side: fees + slippage).
  - Stress cost model (robustness): 1.10% round-trip (0.55% per side).
- Benchmarks:
  - BTC Buy & Hold starting at 100,000 USDT cash with identical cost model (PR #834 semantics).
  - Baseline A0 / B0 replayed through the exact same exit & cost engine (apples-to-apples).

## 2. Part (a): Stricter entry_sensor_15m Entries on default
Motivation: Tuesday filter audits (4 consecutive weeks through 2026-12-22) show entry_sensor_15m fills on default are persistently negative (median 72h -5.31% in week of 2026-12-22; 76 of 96 epoch buys come from entry_sensor_15m).
Constraint: Only existing config parameters or clean config-driven knobs — NO hardcoded coin names or magic numbers in code.

Fixed variant grid (evaluated on actual default entry_sensor_15m candidates + 15m/4h/1d Gate candles at decision time, keeping non-sensor buys unchanged):
- A0 (Baseline / Ist): vol_spike_mult=3.0, fakeout_min_body_atr_ratio=0.30, require_ema_breakout=false, block_buy_if_rsi_4h_above=65, no BTC RISK_OFF gate.
- A1 (EMA Breakout): require_ema_breakout=true (existing config knob in config.json / strategies/entry_sensor_15m.py).
- A2 (Stricter Volume + Body + EMA): vol_spike_mult=4.0, fakeout_min_body_atr_ratio=0.45, require_ema_breakout=true.
- A3 (Stricter 4h RSI + EMA): require_ema_breakout=true, block_buy_if_rsi_4h_above=58.
- A4 (BTC Regime / RISK_OFF Gate): block entry_sensor_15m buys when BTC 1d closed bar < SMA20 (config-driven: block_in_risk_off=true, btc_regime_sma_days=20).
- A5 (Combined A1 + A4): require_ema_breakout=true AND block_in_risk_off=true (BTC 1d closed bar < SMA20).

Acceptance criteria for Part (a):
1. Out-of-Sample (2026-11-26..2026-12-22) AND Full Window (2026-11-04..2026-12-22) at 0.70% costs:
   - Measurably better net return (>= +1.5 pp vs. A0) AND/OR smaller Max DD (>= 1.5 pp reduction vs. A0 with net return >= A0).
2. Robustness / Overfit check:
   - Outperforms or matches A0 in at least 3 of 4 rolling 12-day folds.
   - Still beats A0 under 1.10% stress costs.
   - Trade count reported transparently; if a variant blocks >90% of trades because the entire window is RISK_OFF, explicitly verify behavior in any RISK_ON sub-bars and note the limitation.

## 3. Part (b): #818 RISK_OFF Exposure Limit / Earlier De-Risking on default
Motivation: default entered the 04.-05.12. crash 70.8% invested (47 positions) and hit a new Max DD of 35.19% on 2026-12-14 (target <= 34.31%).
Constraint: Config-driven (e.g. risk.risk_off_exposure_limit with enabled kill-switch), respects position_locks and min_sell_notional_usdt, NO hardcoded coin names or magic numbers in code.

Mechanism:
- Regime signal: RISK_OFF when BTC 1d closed bar < SMA20 (or repo's market_oracle/regime signal on closed bars, no lookahead).
- When in RISK_OFF and invested_ratio = positions_mtm / nav > max_exposure_pct:
  - Rank open unlocked positions with hold_age >= min_hold_hours (24h) by unrealized PnL % ascending (weakest first).
  - Trim positions (full close or partial trim_fraction) until invested_ratio <= max_exposure_pct (max 1 trim pass per 4h/1d bar to avoid churn).
  - All standard exit rules (TP, trailing stop, hard stop, RSI sell) remain identical.

Fixed variant grid:
- B0 (Baseline / Ist): no RISK_OFF exposure cap.
- B1: max_exposure_pct=0.50, trim_fraction=1.0 (full close weakest unlocked lots, min_hold_hours=24).
- B2: max_exposure_pct=0.40, trim_fraction=1.0 (full close weakest unlocked lots, min_hold_hours=24).
- B3: max_exposure_pct=0.50, trim_fraction=0.50 (partial 50% trim weakest unlocked lots, min_hold_hours=24).
- B4: max_exposure_pct=0.35, trim_fraction=1.0, hysteresis_hours=24 (sustained RISK_OFF >= 24h, min_hold_hours=24).

Acceptance criteria for Part (b):
1. Full Window (2026-11-04..2026-12-22) AND OOS (2026-11-26..2026-12-22) at 0.70% costs:
   - Smaller Max DD (>= 2.0 pp reduction vs. B0, AND full-window Max DD <= 34.31%) WITH net return after costs NOT worse than B0 (net_return(Bi) >= net_return(B0)).
2. Robustness / Overfit check:
   - Holds under 1.10% stress costs.
   - Does not degrade net return vs. B0 in more than 1 of 4 rolling 12-day folds.

## 4. Combined Check & Implementation Gate
- If both (a) and (b) have passing winners, also report the combined (best A + best B) portfolio metrics to check interaction.
- Only passing part(s) proceed to a PR against staging (own branch/worktree, unit tests green, English PR with "Existing in code", pre-reg SHA256, evidence report, and NON-GROK + OPUS review required before merge).
- Failing part(s) are rejected and NOT coded into staging.
