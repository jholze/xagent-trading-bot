# KLTB-18 shared watch list replay

Gate public 1d and 15m candles. No credentials. Trigger = `passes_vol_spike_prefilter` on a window the same length as the live poll (`vol_avg_period` + 30). The plan.md walk-forward (fees, 30/15, n ≥ 30) was not run. Coverage is not a PnL claim.

Window start (UTC day): 2026-12-02. Universe downloaded: 107. Legacy seed size: 27. Volume floor: 500000.0. max_watched_coins: 40.

Before is the file-order watchlist seed and is an upper bound (held coins were not removed, exchange-price filter not applied). After membership for a trigger day is the shared rank of the previous closed daily bar. One detected spike is one job per tenant. The plan.md fee walk-forward was not run.

| Metric | before | after |
| --- | --- | --- |
| Mover trigger bars | 135 | 135 |
| Trigger bars on the watch list | 0 | 40 |
| Share of trigger bars watched | 0.0 % | 29.6 % |
| Spike jobs per tenant (mode on) | 0 | 40 |
| Movers in the window | 5 | 5 |

Mode `shadow` enqueues the default tenant only (40 jobs) and logs the other 1 cycle tenant. Mode `on` enqueues every cycle tenant. This run counted 2 cycle tenants.

## Per mover

| symbol | change_pct | trigger_bars | on_legacy_list | on_shared_list |
| --- | --- | --- | --- | --- |
| STRK/USDT | 75.66 | 10 | 0 | 0 |
| POWER/USDT | 58.69 | 36 | 0 | 4 |
| PIEVERSE/USDT | 47.47 | 32 | 0 | 27 |
| SOMI/USDT | 41.45 | 35 | 0 | 7 |
| ALGO/USDT | 19.14 | 22 | 0 | 2 |
