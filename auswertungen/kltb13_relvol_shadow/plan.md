# KLTB-13 — Pre-registration: henry `gainer_relvol` off / shadow-only (whole henry tenant)

Status: **pre-registration**. Hashed (`plan.md.sha256`) and committed locally **before** any KLTB-13 number is
computed. Not edited afterwards; deviations go into `report.md` as deviations.

Date 2026-12-04, branch `task/kltb13-relvol-shadow` (from `origin/staging` 21efaa2). Session: Claude Code,
model `claude-opus-5-5`. Continues KLTB-12 (branch `task/kltb12-burst-limit-bt`, commits 84e4e48 / 1b83f67, pushed).

## 0. Known before this plan (honest list; this test is NOT blind on these)

- KLTB-12 Part B results with the **72h time exit** for both detectors are known: the relvol sleeve with the
  current caps was strongly negative over the OOS window (candle detector −99.3 % of sleeve capital; WS emulation
  −122.5 %). Part A: 22 real relvol buys, 0 positive at 72h, median −7.15 %.
- Not yet computed: anything at **tenant level** (NAV with vs without relvol), per-fold signs of the baseline
  sleeve, the TP/stop exit sensitivities, the single-day exclusions.
- Read already (read-only, xagent MCP): henry NAV daily curve 2026-11-01 … 2026-12-04 (epoch start 2026-11-04,
  NAV 99 997.11; 2026-12-04 NAV 97 215.88), open lots (8 relvol lots open: INJ, TAO, KAS, DOT, XRP, PAXG, ON, BCH),
  the 700h filled-order tape (sells carry `exit_lineage.allocations[].entry_source`). Only looked at, no relvol
  contribution computed.

## 1. Part A — whole henry tenant, real ledger, 2026-11-04 → 2026-12-04 (information-heavy, n = 22)

henry-Ist: daily NAV curve from `xagent_nav` (current epoch, 31 points), saved as `data/henry_nav_curve.json`.

Counterfactual "ohne relvol": `NAV_ohne(d) = NAV_mit(d) − C(d)`, all other henry entries unchanged.
`C(d)` = relvol contribution up to the end of day `d`:
- realized: for every filled sell, the sell `pnl` × (qty of allocations with `entry_source == gainer_relvol` /
  total allocated qty); unlinked qty is not counted as relvol;
- open remainder of each relvol buy (buy amount − linked sold qty): marked at the Gate 1h close of the last bar
  of day `d` (UTC; for 2026-12-04 the latest closed bar), minus cost basis.

Two cost views, the decision uses the one **less favourable to "aus"** (the higher C):
- `ledger`: realized = ledger pnl; open: `amount × close − (buy usdt + recorded fee share)` with exit cost
  0.2 % fee + 0.2 % slippage.
- `brief`: every relvol lot recomputed from fill prices (which already contain the 0.2 % paper slippage) with
  0.35 % fee per side (0.70 % round trip); open lots exit at `close × 0.998` then 0.35 % fee.

Max drawdown: on the daily curve, peak seeded at the start NAV. BTC hold: 99 997.11 USDT in BTC from
2026-11-04 23:00 UTC close to the 2026-12-04 latest close, 1.10 % round-trip cost (reporting, not a criterion).

## 2. Part B — replay walk-forward (KLTB-12 data, deciding on n)

Candle cache, universe, sizing, bot caps, costs (0.70 % + 2 × 0.20 %), sleeve capital 36 000 USDT and the 10
folds (test 15 d from 2026-07-01, train 30 d) exactly as KLTB-12 `plan.md` §3. No burst cap: the relvol sleeve
is the current rule. "aus" = 0 trades, PnL 0, DD 0.

Detectors: **primary = WS emulation** (`RelvolTracker.evaluate` on candles: `max(0, q[t] − q[t−24])` vs the
median of the same value over the 12 prior hours, floor 100, mult 10, min 5000, close ≥ open, 8h cooldown; it
matched 11/22 real buys). Consistency = the KLTB-12 pre-registered candle detector (`detect_ignition_at_t`).

Exit models (fixed now; within one bar TP/trail is checked **before** the stop, which favours relvol):
- `T72`: time exit 72h (KLTB-12).
- `S1` henry-like, from committed `config.json` `volatile_altcoin`: safety TP +18 % (bar high touches → exit at
  +18 %); trailing TP armed when the high reaches +10 %, then exit when a bar low ≤ peak × 0.94, at
  max(peak × 0.94, entry × 1.06); hard stop −25 % (bar low touches → exit at −25 %); else time exit 14 days.
- `S2` tight: TP +5 %, stop −5 %, else time exit 72h.
Last entry 2026-11-28 23:00 UTC; trades still open at the data end (S1) are closed at the last close.

## 3. Success criterion ("relvol aus" for henry). **All** must hold

K1. Part A: `NAV_ohne(2026-12-04) ≥ NAV_mit(2026-12-04)` in both cost views.
K2. Part A: max DD of `NAV_ohne` ≤ max DD of `NAV_mit`.
K3. Part B primary, `T72`: relvol sleeve OOS net after costs < 0 overall **and** < 0 in ≥ 6 of 10 folds; n ≥ 30.
K4. Exit robustness: primary detector OOS net < 0 overall under `S1` **and** `S2` as well.
K5. Not one day: Part A `C(2026-12-04)` without the 2026-11-23 relvol lots is still < 0 (both cost views);
    Part B primary: OOS net without the worst entry day (Berlin calendar day, by PnL) is still < 0 for T72, S1, S2.
K6. Consistency: candle detector, `T72`, OOS net < 0 overall.

Degrees of freedom: 2 detectors × 3 exit models × 2 cost views + 2 exclusions; no parameter search. Because every
check must hold, extra checks can only make "aus" harder to accept. 22 real buys < 30 ⇒ Part A is information
plus a direction check; n ≥ 30 comes from Part B.

If K1–K6 hold: English issue (duplicate check, "Existing in code", "Marcus check pending"), shadow-only switch for
henry via a config/code path (existing `mode: shadow` preferred, no hard-coded coins/values, default tenant
unchanged, no tenant reset, paper only), tests, regenerated settings docs, PR against `staging`, then stop.
If not: no issue, no PR, reason in `report.md`, result branch committed and pushed.

## 4. Outputs

`auswertungen/kltb13_relvol_shadow/`: `plan.md`, `plan.md.sha256`, `data/` (NAV curve, fills copy, candle manifest
for the fresh symbol candles), `bt_relvol_off.py`, `out/results.json`, `report.md`.
