# KLTB-18 addendum — K2 watchlist parity

Status: **pre-registration**. Hashed (`addendum.md.sha256`) and committed **before** any K2 performance number is computed. Not edited afterwards. Deviations go into the report.

Date 2026-12-09. Branch `task/kltb18-shared-watchlist`. Coder: Grok (`grok-4.7`). Parent plan, unchanged: `auswertungen/kltb15_henry_entries/plan.md`, sha256 `b9df7c9ea8050daca99f2af38a36423558517536ed8fd1caf659c7c543a9c190`. This file does not rewrite that plan.

## Why an addendum

Plan K2 is watch-list parity: henry's sensor watch list uses the same source and the same limit as default (`max_watched_coins` 40). K1 (MOMENTUM hold override) is not active. The coverage replay is not this check. `shared_watchlist.mode=on` is not committed unless the imported criteria function returns pass for henry and for default.

## Candidate (frozen)

K2-WATCHLIST. The signal generator, henry filter, default filter, costs, exits, book, folds, and criteria function are `auswertungen/kltb17_sensor_hold/bt_sensor_hold.py` at commit `0b16386257947e1aee5383ab9e15ecac05e376e8` on `task/kltb17-sensor-hold-policy`. The file is imported. `criteria` is not copied and not edited.

The only added filter is list membership at the signal's UTC day:

- **before** — `legacy_seed_symbols` in `scripts/replay_shared_sensor_watchlist.py` (file-order `data/watchlist.json`, skip `large_cap`, sensor mcap filter, cap `max_watched_coins`). One static set. Held coins stay in (upper bound). No live book.
- **after** — `rank_shared_candidates` on the previous closed UTC day. Relative strength is that day's close-to-close return. Quote volume is that day's quote volume. `rank_by`, `seed_sources`, and `max_watched_coins` come from committed `entry_sensor_15m`. The symbol universe is the KLTB-17 universe (July median quote-volume floor already applied by that script). No coin names are added here.

Rows are that script's MOMENTUM candidates (technical dip-buy skipped, liquidity applied). Henry rows also pass `_pass_henry`. Default rows are that script's default set. K1 is not switched on: this run does not set `hold_override` to `allow_with_conditions`.

## Method (frozen)

Same as the imported script: net = exit/entry − 1 − 0.011 (0.70 % round trip + 0.20 % slippage per side); walk-forward 30/15 on that script's folds; primary window `[2026-08-01, 2026-12-06)`; both exit models `T72` and `S1`. Criteria 1–6 are the return value of `bt_sensor_hold.criteria`, unchanged. A missing market cap, a missing `market_block` tape, and 15m history that does not cover 2026-08-01 stay failures inside that function. `on` is committed only if `criteria` returns pass for henry and for default on the **after** sleeve. Otherwise the committed mode stays `shadow`, and shadow does not enqueue.

Candle files stay in the KLTB-17 cache. They are not copied and not refetched for this run.

## Outputs

This file, `addendum.md.sha256`, then after the run `out/k2_results.json` and the K2 section of `report.md`. Evidence table header cells are `before` and `after` in `docs/evidence/852.md`.
