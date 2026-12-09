#!/usr/bin/env python3
"""Offline coverage of the 15m watch list, old seed versus the shared rank.

Reads Gate public candles. No API key, no orders. Thresholds come from
config.json (mover_min_change_pct, mover_lookback_days, max_watched_coins,
gainer_universe min volume and universe_top_by_volume).

Writes auswertungen/kltb18_shared_watchlist/report.md and results.json.
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import certifi

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd

from data.cmc_market_cap import market_cap_from_coin, passes_market_cap_filter
from intelligence.strategy_backtest import classify_coin
from services.gainer_universe.filters import normalize_symbol, passes_spot_usdt_filter
from services.market_service import MarketService
from services.shared_sensor_watchlist import (
    coverage_stats,
    rank_shared_candidates,
    resolve_min_quote_volume,
    shared_watchlist_section,
)
from strategies.entry_sensor_15m import passes_vol_spike_prefilter

OUT_DIR = ROOT / "auswertungen" / "kltb18_shared_watchlist"
GATE = "https://api.gateio.ws/api/v4"


def _get(url: str) -> object:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "kltb18-shared-watchlist", "Accept": "application/json"},
    )
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(request, timeout=30, context=context) as response:
        return json.loads(response.read().decode("utf-8"))


def _load_config() -> dict:
    return json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


def legacy_seed_symbols(sensor_cfg: dict) -> list[str]:
    """File-order seed from data/watchlist.json. Held coins are not removed.

    Skipping held coins needs the live book. Leaving them in makes the old
    list larger, so the before coverage is an upper bound.
    """
    payload = json.loads((ROOT / "data" / "watchlist.json").read_text(encoding="utf-8"))
    coins = payload.get("coins") or []
    try:
        cap = int(sensor_cfg.get("max_watched_coins") or 0)
    except (TypeError, ValueError):
        cap = 0
    chosen: list[str] = []
    for coin in coins:
        if not isinstance(coin, dict) or not coin.get("active", True):
            continue
        symbol = str(coin.get("symbol") or "")
        if not symbol or classify_coin(symbol, coin) == "large_cap":
            continue
        ok, _reason = passes_market_cap_filter(market_cap_from_coin(coin), sensor_cfg)
        if not ok:
            continue
        chosen.append(symbol)
        if cap > 0 and len(chosen) >= cap:
            break
    return chosen


def _pair(symbol: str) -> str:
    return normalize_symbol(symbol).replace("/", "_")


def _day(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=UTC).strftime("%Y-%m-%d")


def _daily_rows(raw_rows: list) -> list[dict]:
    parsed = []
    for row in raw_rows or []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            ts = int(float(row[0]))
            quote = float(row[1] or 0)
            close = float(row[2] or 0)
            open_ = float(row[5] or 0)
        except (TypeError, ValueError):
            continue
        if ts <= 0 or close <= 0:
            continue
        parsed.append({"ts": ts, "day": _day(ts), "quote": quote, "close": close, "open": open_})
    parsed.sort(key=lambda item: item["ts"])
    out = []
    prev_close = None
    for bar in parsed:
        if prev_close and prev_close > 0:
            strength = (bar["close"] / prev_close - 1.0) * 100.0
        elif bar["open"] > 0:
            strength = (bar["close"] / bar["open"] - 1.0) * 100.0
        else:
            strength = 0.0
        out.append({**bar, "relative_strength": strength})
        prev_close = bar["close"]
    return out


def _frame_from_15m(raw_rows: list) -> pd.DataFrame:
    records = []
    for row in raw_rows or []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            ts = int(float(row[0]))
            close = float(row[2])
            high = float(row[3])
            low = float(row[4])
            open_ = float(row[5])
            base = float(row[6]) if len(row) > 6 and row[6] not in (None, "") else 0.0
        except (TypeError, ValueError, IndexError):
            continue
        if ts <= 0 or close <= 0:
            continue
        records.append(
            {
                "ts": ts,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": base,
            }
        )
    frame = pd.DataFrame.from_records(records)
    if frame.empty:
        return frame
    return frame.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)


def _fetch_universe(raw: dict, sensor_cfg: dict, floor: float | None) -> list[str]:
    universe = raw.get("gainer_universe") if isinstance(raw.get("gainer_universe"), dict) else {}
    try:
        download_cap = int(universe.get("universe_top_by_volume") or 0)
    except (TypeError, ValueError):
        download_cap = 0
    payload = _get(f"{GATE}/spot/tickers")
    rows = []
    if not isinstance(payload, list):
        return []
    for ticker in payload:
        if not isinstance(ticker, dict):
            continue
        symbol = normalize_symbol(str(ticker.get("currency_pair") or ""))
        if not passes_spot_usdt_filter(
            symbol,
            blacklist_suffixes=universe.get("blacklist_suffixes"),
            blacklist_bases=universe.get("blacklist_bases"),
            blacklist_name_keywords=universe.get("blacklist_name_keywords"),
        ):
            continue
        try:
            quote = float(ticker.get("quote_volume") or 0)
        except (TypeError, ValueError):
            quote = 0.0
        if floor is not None and quote < floor:
            continue
        rows.append((symbol, quote))
    rows.sort(key=lambda item: item[1], reverse=True)
    if download_cap > 0:
        rows = rows[:download_cap]
    return [symbol for symbol, _quote in rows]


def _membership_for_day(
    daily_by_symbol: dict[str, list[dict]],
    day: str,
    *,
    sensor_cfg: dict,
    raw: dict,
    floor: float | None,
) -> set[str]:
    section = shared_watchlist_section(sensor_cfg)
    pool = []
    for symbol, bars in daily_by_symbol.items():
        prior = [bar for bar in bars if bar["day"] < day]
        if not prior:
            continue
        bar = prior[-1]
        pool.append(
            {
                "symbol": symbol,
                "quote_volume_24h": bar["quote"],
                "relative_strength": bar["relative_strength"],
            }
        )
    ranked = rank_shared_candidates(
        pool,
        rank_by=str(section.get("rank_by") or ""),
        seed_sources=list(section.get("seed_sources") or []),
        max_coins=int(sensor_cfg.get("max_watched_coins") or 0),
        min_quote_volume=floor,
    )
    return {row["symbol"] for row in ranked}


def _trigger_flags(
    frame: pd.DataFrame,
    *,
    symbol: str,
    sensor_cfg: dict,
    before: set[str],
    membership: dict[str, set[str]],
    window_start: str,
) -> tuple[list[bool], list[bool]]:
    vol_avg = int(sensor_cfg.get("vol_avg_period") or 0)
    ema = int(sensor_cfg.get("ema_period") or 0)
    if vol_avg <= 0 or ema <= 0 or frame.empty:
        return [], []
    width = vol_avg + 30
    before_flags: list[bool] = []
    after_flags: list[bool] = []
    for index in range(width - 1, len(frame)):
        window = frame.iloc[index - width + 1 : index + 1]
        day = _day(int(window["ts"].iloc[-1]))
        if day < window_start:
            continue
        metrics = MarketService.compute_15m_sensor_metrics(
            window,
            ema_period=ema,
            vol_avg_period=vol_avg,
        )
        if not passes_vol_spike_prefilter(metrics, sensor_cfg):
            continue
        before_flags.append(symbol in before)
        after_flags.append(symbol in membership.get(day, set()))
    return before_flags, after_flags


def _movers(daily_by_symbol: dict[str, list[dict]], *, lookback: int, min_change: float, floor: float | None) -> list[dict]:
    found = []
    for symbol, bars in daily_by_symbol.items():
        if len(bars) < lookback + 1:
            continue
        window = bars[-(lookback + 1) :]
        start = window[0]["close"]
        end = window[-1]["close"]
        if start <= 0:
            continue
        change = (end / start - 1.0) * 100.0
        quotes = sorted(bar["quote"] for bar in window[1:])
        median = quotes[len(quotes) // 2] if quotes else 0.0
        if change < min_change:
            continue
        if floor is not None and median < floor:
            continue
        found.append(
            {
                "symbol": symbol,
                "change_pct": round(change, 2),
                "median_quote": round(median, 2),
            }
        )
    found.sort(key=lambda item: item["change_pct"], reverse=True)
    return found


def run(argv: list[str] | None = None) -> dict:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenants", type=int, required=True)
    parser.add_argument("--sleep", type=float, default=0.12)
    args = parser.parse_args(argv)
    if args.tenants < 1:
        raise SystemExit("tenants must be >= 1")

    raw = _load_config()
    sensor_cfg = raw.get("entry_sensor_15m") or {}
    section = shared_watchlist_section(sensor_cfg)
    try:
        lookback = int(section.get("mover_lookback_days"))
        min_change = float(section.get("mover_min_change_pct"))
    except (TypeError, ValueError):
        raise SystemExit("shared_watchlist mover_lookback_days and mover_min_change_pct are required")
    floor = resolve_min_quote_volume(sensor_cfg, raw)
    before = legacy_seed_symbols(sensor_cfg)
    print(f"legacy seed {len(before)} floor {floor} lookback {lookback} min_change {min_change}", flush=True)

    symbols = _fetch_universe(raw, sensor_cfg, floor)
    for symbol in before:
        if symbol not in symbols:
            symbols.append(symbol)
    print(f"daily universe {len(symbols)}", flush=True)
    daily: dict[str, list[dict]] = {}
    for index, symbol in enumerate(symbols, 1):
        try:
            rows = _get(f"{GATE}/spot/candlesticks?currency_pair={_pair(symbol)}&interval=1d&limit=12")
        except Exception as exc:
            print(f"daily skip {symbol}: {exc}", flush=True)
            time.sleep(args.sleep)
            continue
        parsed = _daily_rows(rows if isinstance(rows, list) else [])
        if parsed:
            daily[symbol] = parsed
        if index % 25 == 0:
            print(f"daily {index}/{len(symbols)}", flush=True)
        time.sleep(args.sleep)

    movers = _movers(daily, lookback=lookback, min_change=min_change, floor=floor)
    print(f"movers {len(movers)}", flush=True)
    if not daily:
        raise SystemExit("no daily bars")
    all_days = sorted({bar["day"] for bars in daily.values() for bar in bars})
    window_start = all_days[-(lookback + 1)] if len(all_days) > lookback else all_days[0]
    membership = {
        day: _membership_for_day(daily, day, sensor_cfg=sensor_cfg, raw=raw, floor=floor)
        for day in all_days
        if day >= window_start
    }

    before_flags: list[bool] = []
    after_flags: list[bool] = []
    per_mover = []
    for mover in movers:
        symbol = mover["symbol"]
        try:
            rows = _get(f"{GATE}/spot/candlesticks?currency_pair={_pair(symbol)}&interval=15m&limit=1000")
        except Exception as exc:
            print(f"15m skip {symbol}: {exc}", flush=True)
            time.sleep(args.sleep)
            continue
        frame = _frame_from_15m(rows if isinstance(rows, list) else [])
        b_flags, a_flags = _trigger_flags(
            frame,
            symbol=symbol,
            sensor_cfg=sensor_cfg,
            before=set(before),
            membership=membership,
            window_start=window_start,
        )
        before_flags.extend(b_flags)
        after_flags.extend(a_flags)
        per_mover.append(
            {
                **mover,
                "trigger_bars": len(b_flags),
                "on_legacy_list": sum(1 for flag in b_flags if flag),
                "on_shared_list": sum(1 for flag in a_flags if flag),
            }
        )
        time.sleep(args.sleep)

    before_stats = coverage_stats(before_flags)
    after_stats = coverage_stats(after_flags)
    tenants = int(args.tenants)
    result = {
        "window_start": window_start,
        "universe": len(symbols),
        "legacy_seed": len(before),
        "movers": len(per_mover),
        "tenants": tenants,
        "before": before_stats,
        "after": after_stats,
        "spike_jobs_per_tenant_before": before_stats["watched_trigger_bars"],
        "spike_jobs_per_tenant_after_on": after_stats["watched_trigger_bars"],
        "spike_jobs_default_after_shadow": after_stats["watched_trigger_bars"],
        "per_mover": per_mover,
        "note": (
            "Before is the file-order watchlist seed and is an upper bound "
            "(held coins were not removed, exchange-price filter not applied). "
            "After membership for a trigger day is the shared rank of the previous "
            "closed daily bar. One detected spike is one job per tenant. "
            "The plan.md fee walk-forward was not run."
        ),
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    (OUT_DIR / "report.md").write_text(_report(result, sensor_cfg, floor), encoding="utf-8")
    print(json.dumps({"before": before_stats, "after": after_stats}, indent=2), flush=True)
    return result


def _share(stats: dict) -> str:
    share = stats.get("share")
    if share is None:
        return "n/a"
    return f"{float(share) * 100:.1f} %"


def _shadow_job_sentence(result: dict) -> str:
    others = max(int(result["tenants"]) - 1, 0)
    noun = "tenant" if others == 1 else "tenants"
    return (
        "Mode `shadow` enqueues the default tenant only "
        f"({result['spike_jobs_default_after_shadow']} jobs) and logs the other "
        f"{others} cycle {noun}. "
        "Mode `on` enqueues every cycle tenant. "
        f"This run counted {result['tenants']} cycle tenants."
    )


def _report(result: dict, sensor_cfg: dict, floor: float | None) -> str:
    before = result["before"]
    after = result["after"]
    lines = [
        "# KLTB-18 shared watch list replay",
        "",
        "Gate public 1d and 15m candles. No credentials. Trigger = `passes_vol_spike_prefilter` "
        "on a window the same length as the live poll (`vol_avg_period` + 30). "
        "The plan.md walk-forward (fees, 30/15, n ≥ 30) was not run. Coverage is not a PnL claim.",
        "",
        f"Window start (UTC day): {result['window_start']}. "
        f"Universe downloaded: {result['universe']}. Legacy seed size: {result['legacy_seed']}. "
        f"Volume floor: {floor}. max_watched_coins: {sensor_cfg.get('max_watched_coins')}.",
        "",
        result["note"],
        "",
        "| Metric | before | after |",
        "| --- | --- | --- |",
        f"| Mover trigger bars | {before['trigger_bars']} | {after['trigger_bars']} |",
        f"| Trigger bars on the watch list | {before['watched_trigger_bars']} | {after['watched_trigger_bars']} |",
        f"| Share of trigger bars watched | {_share(before)} | {_share(after)} |",
        f"| Spike jobs per tenant (mode on) | {result['spike_jobs_per_tenant_before']} | {result['spike_jobs_per_tenant_after_on']} |",
        f"| Movers in the window | {result['movers']} | {result['movers']} |",
        "",
        _shadow_job_sentence(result),
        "",
        "## Per mover",
        "",
        "| symbol | change_pct | trigger_bars | on_legacy_list | on_shared_list |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in result["per_mover"]:
        lines.append(
            f"| {row['symbol']} | {row['change_pct']} | {row['trigger_bars']} | "
            f"{row['on_legacy_list']} | {row['on_shared_list']} |"
        )
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    run()
