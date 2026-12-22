# Addendum (clock-correct rerun, 2026-12-22)

This file is the part (a) clock-correct spot check. `run_walkforward.py` rewrites `report.md` and does not rewrite this file. It did not rewrite `out/results.json`.

`parse_utc` uses `ledger_datetime_utc`. This rerun used that clock on a Europe/Berlin process. Part (a) full window at 0.70% only.

| item | reproduced |
| --- | --- |
| Spike fills compared | 59 |
| Median absolute spike difference | 0.5115 |
| Fills within 0.15 of the live spike | 21 of 59 |
| A0 full net / max DD / trades | -21.94 / 23.77 / 96 |
| A1 full net / max DD / trades | -16.92 / 18.19 / 27 |
| A2 full net / max DD / trades | -16.95 / 17.80 / 20 |
| A3 full net / max DD / trades | -16.93 / 18.09 / 24 |
| A4 full net / max DD / trades | -18.11 / 19.04 / 27 |
| A5 full net / max DD / trades | -16.95 / 17.80 / 20 |
| Best part (a) | A1 |
| Sensor buys blocked | A1 69, A2 76, A3 72, A4 69, A5 76, of 76 |
| B4 0.70% full net / max DD | -13.14 / 14.33 |
| B4 0.70% OOS net / max DD | -3.92 / 6.00 |
| B4 trim timestamps, 0.70% and 1.10% | 11 trims, all 2026-11-07 00:00 UTC, 0 out of sample |

Part (a) stays unshipped. The 1.10% and OOS columns in `report.md` are the published naive-as-UTC run, not this addendum, except the B4 0.70% full and OOS pair, which matched at two decimals.

`parse_utc` uses `core.time_utils.ledger_datetime_utc`. Naive ledger stamps are process-local (Europe/Berlin on this Mac, UTC+1 in this window; UTC on a Railway host). The published `out/results.json` still reads those stamps as UTC. This addendum is the clock-correct spot check and does not replace that file.

The replay hysteresis clock starts at the first in-window 4h close while RISK_OFF is true. A regime that was already off before 2026-11-04 waits about 24h from the window start. Production dates the streak from the close time of the first closed daily bar in the current consecutive RISK_OFF run. A streak that is already 24h old can log a would-trim on the first closed 4h bar. The two clocks can differ by up to one 4h bar plus any pre-window streak.
