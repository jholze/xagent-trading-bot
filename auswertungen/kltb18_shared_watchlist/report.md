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

The row "Spike jobs per tenant (mode on)" is the count mode `on` would enqueue. Rev 1 does not enqueue from `shadow`. This coverage replay counted 2 cycle tenants.

## Per mover

| symbol | change_pct | trigger_bars | on_legacy_list | on_shared_list |
| --- | --- | --- | --- | --- |
| STRK/USDT | 75.66 | 10 | 0 | 0 |
| POWER/USDT | 58.69 | 36 | 0 | 4 |
| PIEVERSE/USDT | 47.47 | 32 | 0 | 27 |
| SOMI/USDT | 41.45 | 35 | 0 | 7 |
| ALGO/USDT | 19.14 | 22 | 0 | 2 |

## K2 walk-forward

Pre-registered in `addendum.md` (sha256 `b4064d1dc87fe652b76b5b7a31ea1d7bcfd1a835618bbb7d655875b1bcf7d647`, commit `14728c8`) before this run. The addendum was not edited after. Parent plan sha256 `b9df7c9ea8050daca99f2af38a36423558517536ed8fd1caf659c7c543a9c190`.

Script imported, not copied: `auswertungen/kltb17_sensor_hold/bt_sensor_hold.py` at `0b16386257947e1aee5383ab9e15ecac05e376e8`. `criteria` is that function. Driver: `bt_k2.py`. Machine output: `out/k2_results.json`.

Universe 76 frames from the KLTB-17 cache (no refetch). Raw MOMENTUM rows: henry 53, default 301. Legacy seed size 27. Those 27 names contained none of the raw rows, so the before sleeve has n = 0. After is the shared rank of the previous closed UTC day, cap 40.

Costs 0.011. Primary window and folds are the imported script's. `criteria` returned pass false for henry and for default on the after sleeve. `shared_watchlist.mode` stays `shadow`. `on` is not committed.

| Metric | before | after |
| --- | --- | --- |
| Henry rows on the list | 0 | 41 |
| Henry S1 n | 0 | 21 |
| Henry S1 net USDT | 0 | -1061.86 |
| Henry S1 max DD % of sleeve | 0.0 | 8.2802 |
| Henry T72 n | 0 | 18 |
| Henry T72 net USDT | 0 | -450.33 |
| Default rows on the list | 0 | 129 |
| Default S1 n | 0 | 71 |
| Default S1 net USDT | 0 | -4686.54 |
| Default S1 max DD % of sleeve | 0.0 | 32.4057 |
| Default T72 n | 0 | 38 |
| Default T72 net USDT | 0 | -1222.3 |
| Criteria pass | false | false |
