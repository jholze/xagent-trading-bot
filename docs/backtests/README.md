# Backtest harness (`backtest/harness`)

One command replays the bot's **own** exit and DCA code over the recorded order
tape on public hourly candles and writes a markdown + JSON report here:

```bash
python -m backtest.harness \
  --data /path/to/railway_export \        # orders_v2_filled_alltime.jsonl, positions_current.jsonl, tenant_configs.jsonl (read-only exports)
  --candles /path/to/candle-cache \       # <tf>/<BASE>_<QUOTE>.json
  --fetch \                               # fill the cache from Gate public OHLCV (ccxt, no keys)
  --scenarios a,b,c,d --cost-tier base    # or stress / hard_stress
```

Paper research only. The harness never imports an exchange client with keys,
never writes to Mongo or Redis, and never places orders.

## What it simulates

| Part | Source of truth in the run |
|---|---|
| Hard stop full / partial, DCA grace, widening | `strategies/dca.py` `evaluate_long_hard_stop` + `effective_stop_loss_thresholds`, loaded from the work tree or any git ref (`policy.load_module`) on a simulated clock |
| Partial size | `strategies/positions.py` `sell_fraction_for_signal` |
| Partial size guard (cap, min position, min notional) | same order as `RiskManager`, tenant `risk` limits |
| #738 escalation of a rejected hard partial | policy switch `escalate_rejected_hard_partial` |
| Locks | `positions.lock.locked_at` + `no_auto_sell` block stop sells from that time |
| Entries, adds, trail/TP/rotation/manual sells | recorded tape (`dca_mode="tape"`), or the real `should_dca` on bar indicators (`dca_mode="rule"`) |
| Fees and slippage | `tools/hypothesis_protocol.py` cost model (0.2 % taker per side, class slippage, stress tiers) |
| Stop fill price | min(bar open, max(stop level, bar low)) minus slippage |

Two modes:

* **book** - each window starts from the tape's own lot state at the window
  start (marked at the first open) and ends at the window end. Used for exit
  and DCA changes on the existing book.
* **entries** - lots entered inside a window run until the end of the tape.
  Used for entry filters and sizing.

## Statistics and verdict (release framework rule 4)

* Walk-forward: three disjoint windows; a candidate must beat the baseline on
  return on invested capital in at least 2 of 3.
* Deflated Sharpe (Bailey & Lopez de Prado 2014) on the daily excess return
  (candidate minus baseline), deflated for `N_TRIALS = 12` candidate variants
  per harness run; must be > 0.5. Same formula as `tools/entry_filter_replay.py`
  (tested for equality).
* PBO by CSCV (Bailey, Borwein, Lopez de Prado, Zhu) over all variants of a
  scenario, 8 blocks, 70 splits.
* Moving-block bootstrap (block 5 days, 2000 resamples, fixed seed) 95 % CI of
  the daily excess return; must exclude 0 for GO.
* Guardrails: share of open lots <= -20 %, max drawdown, capital in losing
  lots. Worse by more than 1 % relative = KILL.

GO = all of the above. OBSERVE = windows won but DSR or CI short. KILL =
fewer than 2 windows or a guardrail worse. Bug fixes (rule 5) get an
informational verdict.

## Why not an off-the-shelf framework

| Framework | License | Why not here |
|---|---|---|
| backtesting.py | AGPL-3.0 | single instrument, no multi-lot DCA, no partial-sell guard, no tenant state |
| vectorbt | Apache-2.0 + Commons Clause (PRO proprietary) | vectorized signals; path-dependent lot state (grace, widening, one partial per lot, locks) has to be re-coded |
| backtrader | GPL-3.0 | unmaintained since 2021, needs a strategy rewrite |
| freqtrade backtesting / hyperopt | GPL-3.0 | needs the bot rewritten as `IStrategy`, own wallet and trade model |
| nautilus_trader | LGPL-3.0 | high-fidelity event engine, but again a full port of strategy and risk code |
| jesse | MIT (live plugin paid) | own strategy API, same rewrite |

All of them test a **copy** of the strategy. Every recent loss came from the
bot's own exit/DCA/guard interaction, which a copy would not reproduce. The
harness therefore runs the real modules (and older versions straight from git)
and keeps the statistics small and auditable. Methods borrowed from the
literature, not the libraries: walk-forward / OOS, CSCV-PBO, deflated Sharpe,
block bootstrap, explicit cost tiers.

## Buy & Hold benchmark, monthly returns, entry timing (2026-11-03)

Idea from Jesse 3.6 ("did your strategy really beat buy and hold?"). Module
`backtest/harness/benchmark.py`; every variant of a scenario run by
`python -m backtest.harness` gets a "Buy & Hold comparison" section in the
markdown report and a `benchmark` block in the JSON. Informational only: it
does not change the GO / OBSERVE / KILL rules above.

Acceptance criteria (pinned in `tests/unit/test_backtest_benchmark.py`):

* AC1 Capital base = peak deployed capital of the run (same denominator as
  `max_dd_pct`), or a fixed `--benchmark-capital`.
* AC2 Strategy equity = capital base + cumulative PnL, sampled at every UTC day
  boundary and at the window end; PnL booked at the horizon (final
  liquidation) lands in the last sample. The engine PnL curve is
  mark-to-market at liquidation value, the same marking as the B&H legs.
* AC3 Buy & Hold splits the capital base equally across the basket at the open
  of the first 1h bar at or after the window start; entry pays the engine's
  fee + slippage. The window-start point and any point before a leg's entry
  bar opens remain at cash; every subsequent mark is liquidation value net of
  fee + slippage. Symbols without a bar within one day of the start are
  excluded and listed.
* AC4 Baskets are configurable: fixed symbols (`--benchmark-symbols`, default
  BTC only) and an equal-weight basket of the symbols the run traded
  (`--no-traded-basket` turns it off). Per-symbol returns are kept.
* AC5 Per series: return %, PnL, max drawdown % (peak-to-trough of equity over
  peak equity), Sharpe (daily equity returns, x sqrt(365)), excess return in
  percentage points, "beats on Sharpe".
* AC6 Positive / negative / flat calendar months (UTC), partial first and last
  month flagged.
* AC7 Entry timing: lots entered inside the window by hour of day and weekday,
  in UTC and Europe/Berlin, with count, hit rate, mean lot return and PnL.
  Naive timestamps are rejected.

Read the comparison with care:

* Buy & Hold is fully invested from the first hour; the bot usually is not.
  The capital base is the bot's peak deployment, so a bot that sits in cash
  most of the time is compared with a fully invested basket of the same size.
* The traded basket has hindsight: it holds every coin the bot traded at any
  time in the window, from the window start. It is a reference for "the
  bot's universe", not a tradable alternative.
* Max DD here is on daily samples of capital + PnL; `RunMetrics.max_dd_pct`
  (hourly, over peak deployed capital) is unchanged and stays the guardrail.

## Known limits

* Tape mode keeps recorded adds and non-stop sells; a policy that changes
  *when* the bot adds needs `dca_mode="rule"` (indicators RSI14, BB20, ATR14 on
  1h; funding and BTC underperformance are not available offline and score 0).
* Survivorship: only coins the bot traded are in the universe; delisted pairs
  without public candles are skipped and counted (`skipped_no_candles`).
* Tenant configs come from the latest export; values changed since then are
  not seen.
* The positions export is a single snapshot; the report prints how many open
  lots the tape and the export agree on.

## Long walk-forward + DCA caps (2026-11-01)
`python -m backtest.harness.longwf` (full: proxy entries Jan 2025 - Oct 2026 + tape) or `--tape-only` (recorded entries W1-W3, random gate baselines). Candles from `BT_LONG` (default /workspace/bt-data/candles_long, public Gate.io; 1h before ~2025-09-10 synthesised from 4h). Reports: 2026-11-01-longwf-dcacap.md, 2026-11-01-dcacap-tape.md. Use `--procs 2` (each worker holds ~1.3 GB of candles).
