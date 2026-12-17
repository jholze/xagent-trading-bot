"""Tenant-free 15m watch list for the shared Gate pool.

The builder reads tickers and config. It does not open a tenant context and
it does not read a position book. See docs/concepts/shared-sensor-watchlist.md.
"""

from __future__ import annotations

from typing import Any, Callable

from logger import log

_MODES = ("off", "shadow", "on")
_SOURCE_RELATIVE = "relative_strength"
_SOURCE_VOLUME = "quote_volume_24h"
_RANK_BLENDED = "blended"
_KNOWN_SOURCES = (_SOURCE_RELATIVE, _SOURCE_VOLUME)


def shared_watchlist_section(sensor_cfg: dict | None) -> dict[str, Any]:
    """Normalise ``entry_sensor_15m.shared_watchlist``. Unknown mode → off."""
    raw: dict = {}
    if isinstance(sensor_cfg, dict):
        sec = sensor_cfg.get("shared_watchlist")
        if isinstance(sec, dict):
            raw = sec
    mode = str(raw.get("mode") or "off").strip().lower()
    if mode not in _MODES:
        mode = "off"
    sources_in = raw.get("seed_sources") or []
    if not isinstance(sources_in, list):
        sources_in = []
    sources = [str(item).strip() for item in sources_in if str(item).strip()]
    return {
        "mode": mode,
        "seed_sources": sources,
        "rank_by": str(raw.get("rank_by") or "").strip().lower(),
        "entry_timeframe": str(raw.get("entry_timeframe") or "").strip(),
        "min_quote_volume_24h_usdt": raw.get("min_quote_volume_24h_usdt"),
        "mover_min_change_pct": raw.get("mover_min_change_pct"),
        "mover_lookback_days": raw.get("mover_lookback_days"),
    }


def shared_watchlist_mode(sensor_cfg: dict | None) -> str:
    return str(shared_watchlist_section(sensor_cfg)["mode"])


def shared_shadow_ohlcv_budget(sensor_cfg: dict | None) -> dict[str, float | int] | None:
    """Per-cycle cap for the shadow candle pass.

    Both keys live under ``shared_watchlist``. Missing, non-positive, or
    non-numeric values mean no candle fetch. No numeric fallback is applied.
    """
    raw: dict = {}
    if isinstance(sensor_cfg, dict):
        section = sensor_cfg.get("shared_watchlist")
        if isinstance(section, dict):
            raw = section
    max_raw = raw.get("ohlcv_max_per_cycle")
    budget_raw = raw.get("ohlcv_budget_sec")
    if "ohlcv_max_per_cycle" not in raw or "ohlcv_budget_sec" not in raw:
        return None
    if isinstance(max_raw, bool) or isinstance(budget_raw, bool):
        return None
    try:
        max_n = float(max_raw)
        budget_s = float(budget_raw)
    except (TypeError, ValueError):
        return None
    if max_n <= 0 or budget_s <= 0:
        return None
    if max_n != max_n or budget_s != budget_s:
        return None
    if max_n == float("inf") or budget_s == float("inf"):
        return None
    if abs(max_n - round(max_n)) > 1e-9:
        return None
    return {
        "ohlcv_max_per_cycle": int(round(max_n)),
        "ohlcv_budget_sec": budget_s,
    }


def shared_watch_keeps_global_list(sensor_cfg: dict | None) -> bool:
    """Only ``on`` keeps the symbol when one tenant holds it.

    ``shadow`` is observe-only, so the legacy watch still clears the way ``off`` does.
    """
    return shared_watchlist_mode(sensor_cfg) == "on"


def entry_timeframe(sensor_cfg: dict | None) -> str:
    return str(shared_watchlist_section(sensor_cfg)["entry_timeframe"])


def resolve_min_quote_volume(
    sensor_cfg: dict | None,
    raw_config: dict | None = None,
) -> float | None:
    """Volume floor from the shared block, else the gainer-universe floor.

    No floor is invented here. Missing keys mean no volume cut.
    """
    explicit = shared_watchlist_section(sensor_cfg).get("min_quote_volume_24h_usdt")
    if explicit is not None and explicit != "":
        try:
            return float(explicit)
        except (TypeError, ValueError):
            return None
    raw = raw_config if isinstance(raw_config, dict) else {}
    universe = raw.get("gainer_universe")
    if not isinstance(universe, dict):
        return None
    floor = universe.get("min_volume_usdt_24h")
    if floor is None or floor == "":
        return None
    try:
        return float(floor)
    except (TypeError, ValueError):
        return None


def _effective_rank_by(rank_by: str, seed_sources: list[str]) -> str:
    sources = [name for name in seed_sources if name in _KNOWN_SOURCES]
    if not sources:
        return ""
    if rank_by == _RANK_BLENDED and len(sources) >= 2:
        return _RANK_BLENDED
    if rank_by in sources:
        return rank_by
    return sources[0]


def _as_float(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    return number


def rank_shared_candidates(
    rows: list[dict] | None,
    *,
    rank_by: str,
    seed_sources: list[str] | None,
    max_coins: int,
    min_quote_volume: float | None,
) -> list[dict]:
    """Return a unique ranked list, never longer than ``max_coins``.

    ``max_coins`` <= 0 yields an empty list. Rows under the volume floor,
    or with no symbol, are dropped. The function is pure.
    """
    try:
        cap = int(max_coins)
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0:
        return []
    chosen = _effective_rank_by(str(rank_by or ""), list(seed_sources or []))
    if not chosen:
        return []

    by_symbol: dict[str, dict] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        quote = _as_float(row.get("quote_volume_24h"))
        if min_quote_volume is not None and quote < float(min_quote_volume):
            continue
        strength = _as_float(row.get("relative_strength"))
        current = by_symbol.get(symbol)
        candidate = {
            "symbol": symbol,
            "quote_volume_24h": quote,
            "relative_strength": strength,
        }
        if current is None or (strength, quote) > (
            current["relative_strength"],
            current["quote_volume_24h"],
        ):
            by_symbol[symbol] = candidate
    pool = list(by_symbol.values())
    if not pool:
        return []

    if chosen == _RANK_BLENDED:
        by_strength = sorted(pool, key=lambda item: item["relative_strength"], reverse=True)
        by_volume = sorted(pool, key=lambda item: item["quote_volume_24h"], reverse=True)
        strength_rank = {item["symbol"]: index for index, item in enumerate(by_strength)}
        volume_rank = {item["symbol"]: index for index, item in enumerate(by_volume)}
        pool.sort(
            key=lambda item: (
                strength_rank[item["symbol"]] + volume_rank[item["symbol"]],
                -item["relative_strength"],
                -item["quote_volume_24h"],
                item["symbol"],
            )
        )
    elif chosen == _SOURCE_VOLUME:
        pool.sort(
            key=lambda item: (-item["quote_volume_24h"], -item["relative_strength"], item["symbol"])
        )
    else:
        pool.sort(
            key=lambda item: (-item["relative_strength"], -item["quote_volume_24h"], item["symbol"])
        )
    return pool[:cap]


def rows_from_tickers(
    tickers: dict | None,
    *,
    universe_cfg: dict | None = None,
) -> list[dict]:
    """Map a Gate ticker payload to rank rows. Reuses the spot-USDT filter."""
    from services.gainer_universe.filters import normalize_symbol, passes_spot_usdt_filter

    cfg = universe_cfg if isinstance(universe_cfg, dict) else {}
    suffixes = cfg.get("blacklist_suffixes")
    bases = cfg.get("blacklist_bases")
    keywords = cfg.get("blacklist_name_keywords")
    out: list[dict] = []
    for raw_symbol, ticker in (tickers or {}).items():
        if not isinstance(ticker, dict):
            continue
        symbol = normalize_symbol(str(raw_symbol))
        if not passes_spot_usdt_filter(
            symbol,
            blacklist_suffixes=suffixes if isinstance(suffixes, list) else None,
            blacklist_bases=bases if isinstance(bases, list) else None,
            blacklist_name_keywords=keywords if isinstance(keywords, list) else None,
        ):
            continue
        quote = ticker.get("quoteVolume")
        info = ticker.get("info") if isinstance(ticker.get("info"), dict) else {}
        if quote is None:
            quote = info.get("quote_volume") or info.get("quoteVolume")
        if quote is None:
            last = _as_float(ticker.get("last"))
            base_vol = _as_float(ticker.get("baseVolume"))
            quote = last * base_vol if last > 0 else 0.0
        pct = ticker.get("percentage")
        if pct is None:
            pct = info.get("change_percentage") or info.get("change") or 0
        out.append(
            {
                "symbol": symbol,
                "quote_volume_24h": _as_float(quote),
                "relative_strength": _as_float(pct),
            }
        )
    return out


def coverage_stats(watched_flags: list[bool]) -> dict[str, float | int | None]:
    """Share of trigger bars that were on the watch list. Empty → share None."""
    total = len(watched_flags)
    hits = sum(1 for flag in watched_flags if flag)
    share = (hits / total) if total else None
    return {
        "trigger_bars": total,
        "watched_trigger_bars": hits,
        "share": share,
    }


def seed_ranked_rows(sensor_cfg: dict, rows: list[dict] | None, *, raw_config: dict | None = None) -> int:
    """Fill free watch slots from ranked rows. Never reads a book."""
    from strategies import watch_15m_state

    section = shared_watchlist_section(sensor_cfg)
    timeframe = str(section.get("entry_timeframe") or "")
    if not timeframe:
        log("15m shared seed skipped: entry_timeframe missing", "WARNING")
        return 0
    try:
        max_coins = int(sensor_cfg.get("max_watched_coins") or 0)
    except (TypeError, ValueError):
        max_coins = 0
    try:
        ttl_hours = float(sensor_cfg.get("watch_ttl_hours"))
    except (TypeError, ValueError):
        log("15m shared seed skipped: watch_ttl_hours missing", "WARNING")
        return 0
    ranked = rank_shared_candidates(
        rows,
        rank_by=str(section.get("rank_by") or ""),
        seed_sources=list(section.get("seed_sources") or []),
        max_coins=max_coins,
        min_quote_volume=resolve_min_quote_volume(sensor_cfg, raw_config),
    )
    watch_15m_state.prune_ttl()
    added = 0
    for row in ranked:
        if watch_15m_state.max_watched_reached(max_coins):
            break
        symbol = row["symbol"]
        if watch_15m_state.is_watched(symbol):
            continue
        watch_15m_state.set_watch(
            symbol,
            timeframe,
            reason="shared_watchlist",
            ttl_hours=ttl_hours,
        )
        added += 1
    return added


def load_rank_rows(
    sensor_cfg: dict,
    raw_config: dict | None = None,
    *,
    ticker_fetcher: Callable[[], dict] | None = None,
) -> list[dict]:
    """Load ticker rows. A fetch error leaves the current watch list untouched."""
    fetcher = ticker_fetcher or _default_ticker_fetcher
    try:
        tickers = fetcher()
    except Exception as exc:
        log(f"15m shared seed ticker fetch failed: {exc}", "WARNING")
        return []
    if not isinstance(tickers, dict):
        return []
    universe: dict = {}
    if isinstance(raw_config, dict) and isinstance(raw_config.get("gainer_universe"), dict):
        universe = raw_config["gainer_universe"]
    return rows_from_tickers(tickers, universe_cfg=universe)


def seed_shared_from_config(
    sensor_cfg: dict,
    *,
    raw_config: dict | None = None,
    rows: list[dict] | None = None,
    ticker_fetcher: Callable[[], dict] | None = None,
) -> int:
    if rows is None:
        rows = load_rank_rows(sensor_cfg, raw_config, ticker_fetcher=ticker_fetcher)
    return seed_ranked_rows(sensor_cfg, rows, raw_config=raw_config)


def _default_ticker_fetcher() -> dict:
    from services.gainer_universe.scanner import fetch_gate_tickers

    payload = fetch_gate_tickers()
    return payload if isinstance(payload, dict) else {}
