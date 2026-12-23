"""Fast 15m poll loop — volume sensor only, same position/risk path as 4h/1h."""

from __future__ import annotations

import threading
import time

from core.actions import is_buy
from core.config import get_bot_config
from data_manager import load_effective_watchlist
from logger import log
from price_fetcher import get_gate_prices_batch, get_prices_batch
from strategies.entry_sensor_15m import (
    ENTRY_SENSOR_SOURCE,
    evaluate_entry_sensor_15m,
    passes_vol_spike_prefilter,
    set_pending_sensor_metrics,
)
from strategies.positions import get_position, is_open_position
from strategies import watch_15m_state

_loop_thread: threading.Thread | None = None
_stop_event = threading.Event()
_last_poll_at: dict[str, float] = {}
_last_watch_seed_at: float = 0.0
_last_shadow_seed_at: float = 0.0
_last_shadow_poll_at: dict[str, float] = {}
_shadow_ranked: list[dict] = []
# Symbols whose 15m candles the legacy poll already requested this cycle.
_legacy_ohlcv_symbols: set[str] = set()
# Next slice of the shadow list. The per-cycle cap must not freeze on the head.
_shadow_fetch_cursor = 0
_WATCH_SEED_INTERVAL_SEC = 600.0
_OBS_SHARED_WATCH_SHADOW = "obs_shared_watch_shadow"


def _sensor_coins():
    """R2: unified sensor universe (WQE-aware)."""
    try:
        from services.watchlist_quality.universe import get_sensor_watch_coins
        from core.config import get_bot_config

        return get_sensor_watch_coins(get_bot_config().raw)
    except Exception:
        return [c for c in load_effective_watchlist() if c.get("active", True)]


def _coin_by_symbol(symbol: str, entry: dict | None = None) -> dict | None:
    for coin in _sensor_coins():
        if coin.get("symbol") == symbol and coin.get("active", True):
            return coin
    if entry and watch_15m_state.is_webhook_watch(entry):
        return {
            "symbol": symbol,
            "timeframe": str(entry.get("timeframe") or "4h"),
            "active": True,
        }
    return None


def _min_poll_gap_sec(cfg: dict) -> float:
    return float(cfg.get("min_poll_gap_sec_per_coin", cfg.get("poll_interval_sec", 20)))


def _should_poll_symbol(symbol: str, cfg: dict, now: float | None = None) -> bool:
    now = now if now is not None else time.monotonic()
    if cfg.get("webhook_priority_poll", True) and watch_15m_state.consume_priority_poll(symbol):
        _last_poll_at[symbol] = now
        return True
    gap = _min_poll_gap_sec(cfg)
    last = _last_poll_at.get(symbol, 0.0)
    if now - last < gap:
        return False
    _last_poll_at[symbol] = now
    return True


def _sort_watched_for_poll(watched: list[dict]) -> list[dict]:
    def _key(entry: dict) -> tuple[int, str]:
        webhook = 0 if watch_15m_state.is_webhook_watch(entry) else 1
        return (webhook, str(entry.get("symbol") or ""))

    return sorted(watched, key=_key)


def reset_poll_state_for_tests() -> None:
    """Drop poll timestamps and stop a leftover loop thread (pytest workers)."""
    global _last_watch_seed_at, _last_shadow_seed_at, _loop_thread, _shadow_ranked
    global _shadow_fetch_cursor
    _stop_event.set()
    thread = _loop_thread
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    _loop_thread = None
    _last_poll_at.clear()
    _last_shadow_poll_at.clear()
    _legacy_ohlcv_symbols.clear()
    _shadow_ranked = []
    _shadow_fetch_cursor = 0
    _last_watch_seed_at = 0.0
    _last_shadow_seed_at = 0.0
    _stop_event.clear()


def _shared_watchlist_mode(cfg: dict | None = None) -> str:
    from services.shared_sensor_watchlist import shared_watchlist_mode

    if cfg is None:
        cfg = get_bot_config().entry_sensor_15m_config
    return shared_watchlist_mode(cfg)


def _maybe_seed_shared(cfg: dict, *, force: bool = False) -> int:
    """Rank the shared pool into free watch slots. No book, no tenant context."""
    global _last_watch_seed_at
    from core.tenant_context import current_tenant_context

    if current_tenant_context() is not None:
        log("15m shared seed refused: tenant context is set", "ERROR")
        return 0
    now = time.monotonic()
    if not force and now - _last_watch_seed_at < _WATCH_SEED_INTERVAL_SEC:
        return 0
    from services.shared_sensor_watchlist import seed_shared_from_config

    added = seed_shared_from_config(cfg, raw_config=get_bot_config().raw)
    _last_watch_seed_at = now
    return added


def _maybe_seed_watches(cfg: dict, *, force: bool = False) -> int:
    global _last_watch_seed_at
    # Shadow keeps today's seed. Only ``on`` writes the shared list into the watch.
    if _shared_watchlist_mode(cfg) == "on":
        return _maybe_seed_shared(cfg, force=force)
    if "watchlist" not in (cfg.get("setup_modes") or []):
        return 0
    now = time.monotonic()
    if not force and now - _last_watch_seed_at < _WATCH_SEED_INTERVAL_SEC:
        return 0
    added = watch_15m_state.seed_from_watchlist(cfg)
    _last_watch_seed_at = now
    return added


def _note_prefilter_shadow(symbol: str, metrics: dict | None, cfg: dict) -> None:
    """A prefilter miss never reaches evaluate(). Record the gates it did run."""
    try:
        from services.entry_sensor_shadow import note_prefilter_hold

        note_prefilter_hold(symbol=symbol, metrics=metrics, cfg=cfg)
    except Exception as exc:
        log(
            f"entry_sensor_15m shadow prefilter failed {symbol}: {exc}",
            "WARNING",
        )


def _shadow_log(
    symbol: str,
    coin: dict,
    price: float,
    metrics: dict,
    cfg: dict,
    market_svc,
    *,
    price_source: str,
    sensor_policy_source: str,
    price_batch: dict | None = None,
    candidate_cache: dict | None = None,
    market_cap_usd: float | None = None,
    quote_volume_24h_usdt: float | None = None,
) -> None:
    """Shadow annotation uses live 4h RSI — not the snapshot stored at set_watch."""
    tf = str(coin.get("timeframe") or "4h")
    indicators = market_svc.fetch_indicators(symbol, tf, price) or {}
    rsi_4h = float(indicators.get("rsi", 45))
    result = evaluate_entry_sensor_15m(
        watched=True,
        metrics=metrics,
        cfg=cfg,
        rsi_4h=rsi_4h,
        hours_since_reject=watch_15m_state.hours_since_sensor_reject(symbol),
        tech_already_buy=False,
    )
    if result.triggered:
        from services.shadow_signal_log import log_shadow_trigger

        raw = get_bot_config().raw
        log_shadow_trigger(
            symbol=symbol,
            timeframe=tf,
            price=price,
            price_source=price_source,
            rationale=result.rationale,
            action=result.action,
            sensor_policy_source=sensor_policy_source,
            config_raw=raw,
            price_batch=price_batch,
            candidate_cache=candidate_cache,
            market_cap_usd=market_cap_usd,
            quote_volume_24h_usdt=quote_volume_24h_usdt,
            sensor_cfg=cfg,
            atr_pct=indicators.get("atr_pct"),
            range_24h_pct=indicators.get("range_24h_pct"),
            change_24h_pct=indicators.get("change_24h_pct"),
        )
    elif result.rationale:
        log(f"15m sensor shadow skip {symbol}: {result.rationale}", "INFO")
    try:
        from services.entry_sensor_shadow import publish_from_result

        publish_from_result(
            symbol=symbol,
            metrics=metrics,
            cfg=cfg,
            rsi_4h=rsi_4h,
            sensor=result,
            final_action="HOLD",
        )
    except Exception as exc:
        log(f"entry_sensor_15m shadow record failed {symbol}: {exc}", "WARNING")


def _has_open_position(symbol: str, coin: dict) -> bool:
    tf = str(coin.get("timeframe") or "4h")
    try:
        return is_open_position(get_position(symbol, tf))
    except Exception as e:
        # Fail closed. "No position" would hand the symbol to
        # process_entry_sensor. execute_if_needed only skips that buy when
        # its own get_position raises; once this thread has tenant context
        # that second skip does not run, so an unreadable book must count
        # as present.
        log(
            f"15m sensor position check failed {symbol} {tf}: {e} "
            "(treating as open, no new entry)",
            "ERROR",
        )
        return True


def _entry_sensor_tenants() -> list[str]:
    """Default tenant only. Used when ``shared_watchlist.mode`` is off or shadow.

    Polling satellites used to delete the default tenant's global watch, open
    sensor BUYs on satellite books, and reload a book on this thread (which
    can drop an unflushed ``time_profit_exit_done`` marker). Mode ``on`` does
    not call this function. It detects each spike once, outside any tenant
    context, and lets the eval worker decide per tenant. Shadow runs this
    path unchanged and only logs the shared list beside it.
    """
    from core.tenant_context import DEFAULT_TENANT

    return [DEFAULT_TENANT]


def _cycle_tenant_ids() -> list[str]:
    from core.tenant_context import DEFAULT_TENANT, multi_tenant_enabled
    from core.tenant_routing import iter_price_cycle_tenants

    if not multi_tenant_enabled():
        return [DEFAULT_TENANT]
    return list(iter_price_cycle_tenants())


def _active_trigger(orchestrator, symbol: str, coin: dict, price: float, metrics: dict) -> None:
    """Hand off fresh 15m metrics; entry-only path — never sell from this loop."""
    if _has_open_position(symbol, coin):
        watch_15m_state.clear_watch(symbol)
        return

    set_pending_sensor_metrics(symbol, metrics)
    try:
        outcome = orchestrator.process_entry_sensor(
            coin, price, sensor_metrics=metrics, quiet=True,
        )
    except Exception as e:
        log(f"15m sensor execute failed for {symbol}: {e}", "ERROR")
        watch_15m_state.record_sensor_reject(symbol)
        return

    sources = outcome.get("sources") or []
    executed = bool(outcome.get("executed"))
    if executed and ENTRY_SENSOR_SOURCE in sources and is_buy(outcome.get("action", "")):
        watch_15m_state.clear_watch(symbol)
        log(
            f"15m sensor active buy executed for {symbol}: "
            f"action={outcome.get('action')} sources={sources}",
            "INFO",
        )
        return

    if ENTRY_SENSOR_SOURCE in sources and not executed:
        watch_15m_state.record_sensor_reject(symbol)
        log(
            f"15m sensor buy blocked for {symbol}: "
            f"action={outcome.get('action')} msg={outcome.get('trade_message', '')}",
            "INFO",
        )


def _poll_once(orchestrator) -> None:
    cfg = get_bot_config().entry_sensor_15m_config
    if not cfg.get("enabled", True):
        return

    watch_15m_state.prune_ttl()
    watched = watch_15m_state.list_watched()
    if not watched:
        _maybe_seed_watches(cfg, force=True)
        watched = watch_15m_state.list_watched()
    else:
        _maybe_seed_watches(cfg)
    try:
        from services.shadow_signal_log import open_signal_symbols

        extra_symbols = open_signal_symbols()
    except Exception as exc:
        log(f"shadow_log_error symbols: {exc}", "WARNING")
        extra_symbols = []
    if not watched and not extra_symbols:
        return

    watched = _sort_watched_for_poll(watched) if watched else []
    symbols = [w["symbol"] for w in watched]
    gate_only = cfg.get("gate_only", cfg.get("exchange_only", True))
    ex = get_bot_config().exchange
    price_source = "gate_spot_last" if gate_only else "fallback"
    # Watched symbols only. Off-watchlist shadow signals are priced after the
    # active triggers, in their own try, and never via this batch.
    prices: dict = {}
    if symbols:
        prices = get_gate_prices_batch(symbols) if gate_only else get_prices_batch(symbols)
    try:
        if not watched:
            return
        candidate_cache: dict = {}
        try:
            from services.shadow_signal_log import candidate_info_from_coin

            raw_cfg = get_bot_config().raw
            for entry in watched:
                sym = entry["symbol"]
                coin_for_cache = _coin_by_symbol(sym, entry) or {}
                candidate_cache[sym] = candidate_info_from_coin(sym, coin_for_cache, raw_cfg)
        except Exception as exc:
            log(f"shadow_log_error candidates: {exc}", "WARNING")
            candidate_cache = {}
        market_svc = orchestrator.market
        vol_avg_period = int(cfg.get("vol_avg_period", 20))
        ema_period = int(cfg.get("ema_period", 9))
        ohlcv_limit = vol_avg_period + 30
        poll_now = time.monotonic()
        mode = str(cfg.get("mode", "shadow")).strip().lower()

        for entry in watched:
            symbol = entry["symbol"]
            if not _should_poll_symbol(symbol, cfg, poll_now):
                continue

            coin = _coin_by_symbol(symbol, entry)
            if not coin:
                continue

            if _has_open_position(symbol, coin):
                watch_15m_state.clear_watch(symbol)
                continue

            price = float(prices.get(symbol) or 0)
            if price <= 0:
                if gate_only:
                    log(f"15m sensor skip {symbol}: not on {ex}", "INFO")
                continue

            _legacy_ohlcv_symbols.add(str(symbol))
            df = market_svc.fetch_ohlcv(symbol, "15m", ohlcv_limit)
            metrics = market_svc.compute_15m_sensor_metrics(
                df,
                ema_period=ema_period,
                vol_avg_period=vol_avg_period,
            )
            if not passes_vol_spike_prefilter(metrics, cfg):
                _note_prefilter_shadow(symbol, metrics, cfg)
                continue

            from data.cmc_market_cap import passes_market_cap_filter, resolve_market_cap_usd

            mcap = resolve_market_cap_usd(symbol, coin)
            mcap_ok, mcap_reason = passes_market_cap_filter(mcap, cfg)
            if not mcap_ok:
                log(f"15m sensor skip {symbol}: {mcap_reason}", "INFO")
                continue

            cooldown_h = float(cfg.get("cooldown_after_reject_hours", 2))
            hours_since = watch_15m_state.hours_since_sensor_reject(symbol)
            if hours_since is not None and hours_since < cooldown_h:
                continue

            # Global bias (oracle + santiment) sensor_policy: block / shadow.
            effective_mode = mode
            sensor_policy_source = "mode"
            try:
                from services.market_policy_fusion import get_global_market_bias

                bias = get_global_market_bias()
                if bias.get("apply_sensor_policy") and bias.get("active"):
                    pol = str(bias.get("sensor_policy") or "active").lower()
                    if pol == "block":
                        log(
                            f"15m sensor skip {symbol}: market {bias.get('regime')} "
                            f"[{bias.get('source')}] sensor_policy=block",
                            "INFO",
                        )
                        continue
                    if pol == "shadow":
                        effective_mode = "shadow"
                        sensor_policy_source = "global_bias"
            except Exception:
                pass

            if effective_mode == "active":
                from bus.eval_queue import eval_queue_enabled
                from services.eval_queue_runtime import enqueue_entry_15m_eval

                tf = str(coin.get("timeframe") or "4h")
                if eval_queue_enabled():
                    if enqueue_entry_15m_eval(symbol, tf, metrics=metrics):
                        continue
                    set_pending_sensor_metrics(symbol, metrics)
                _active_trigger(orchestrator, symbol, coin, price, metrics)
            else:
                try:
                    cached_vol = (candidate_cache.get(symbol) or {}).get("quote_volume_24h_usdt")
                    _shadow_log(
                        symbol,
                        coin,
                        price,
                        metrics,
                        cfg,
                        market_svc,
                        price_source=price_source,
                        sensor_policy_source=sensor_policy_source,
                        price_batch=prices,
                        candidate_cache=candidate_cache,
                        market_cap_usd=mcap,
                        quote_volume_24h_usdt=cached_vol,
                    )
                except Exception as exc:
                    log(f"shadow_log_error {symbol}: {exc}", "WARNING")
    finally:
        _shadow_exit_prices(prices, watched, cfg, price_source)


def _shadow_exit_prices(prices: dict, watched: list, cfg: dict, price_source: str) -> None:
    """Single-ticker exit prices after this poll's triggers. Errors stay here."""
    try:
        from services.shadow_signal_log import (
            check_open_exits,
            fill_offwatch_signal_prices,
            note_poll_clock,
        )

        note_poll_clock()
        priced = fill_offwatch_signal_prices(
            prices,
            watchlist={w["symbol"] for w in watched},
            sensor_cfg=cfg,
        )
        check_open_exits(
            priced,
            price_source=price_source,
            watchlist={w["symbol"] for w in watched},
        )
    except Exception as exc:
        log(f"shadow_log_error exit: {exc}", "WARNING")


def _coin_from_watch_entry(entry: dict, cfg: dict) -> dict | None:
    from services.shared_sensor_watchlist import entry_timeframe

    symbol = str(entry.get("symbol") or "")
    if not symbol:
        return None
    timeframe = str(entry.get("timeframe") or entry_timeframe(cfg) or "")
    if not timeframe:
        return None
    return {"symbol": symbol, "timeframe": timeframe, "active": True}


def _enqueue_shared_spike(
    symbol: str,
    coin: dict,
    metrics: dict,
    *,
    shared_mode: str,
) -> None:
    """Hand a spike to the eval queue. Never buys on this thread.

    Only ``on`` enqueues. Shadow logs through ``_observe_shared_shadow``.
    """
    from bus.eval_queue import eval_queue_enabled
    from services.eval_queue_runtime import enqueue_entry_15m_eval

    if shared_mode != "on":
        return
    if not eval_queue_enabled():
        log(
            f"15m shared spike {symbol}: eval queue disabled, no loop buy",
            "WARNING",
        )
        return
    timeframe = str(coin.get("timeframe") or "")
    accepted = enqueue_entry_15m_eval(
        symbol, timeframe, metrics=metrics, bind_books=False,
    )
    log(
        f"15m shared spike {symbol}: fan-out accepted={accepted}",
        "INFO",
    )


def _shadow_rank(cfg: dict, *, force: bool = False) -> list[dict]:
    """Rank the shared pool in memory. Does not write ``watch_15m_state``."""
    global _last_shadow_seed_at, _shadow_ranked
    from services.shared_sensor_watchlist import (
        load_rank_rows,
        rank_shared_candidates,
        resolve_min_quote_volume,
        shared_watchlist_section,
    )

    now = time.monotonic()
    if not force and _shadow_ranked and now - _last_shadow_seed_at < _WATCH_SEED_INTERVAL_SEC:
        return list(_shadow_ranked)
    raw = get_bot_config().raw
    rows = load_rank_rows(cfg, raw if isinstance(raw, dict) else None)
    if not rows and _shadow_ranked:
        return list(_shadow_ranked)
    section = shared_watchlist_section(cfg)
    try:
        max_coins = int(cfg.get("max_watched_coins") or 0)
    except (TypeError, ValueError):
        max_coins = 0
    ranked = rank_shared_candidates(
        rows,
        rank_by=str(section.get("rank_by") or ""),
        seed_sources=list(section.get("seed_sources") or []),
        max_coins=max_coins,
        min_quote_volume=resolve_min_quote_volume(cfg, raw if isinstance(raw, dict) else None),
    )
    _shadow_ranked = list(ranked)
    _last_shadow_seed_at = now
    symbols = [str(row.get("symbol") or "") for row in ranked if row.get("symbol")]
    log(f"15m shared shadow would_watch symbols={symbols}", "INFO")
    return list(_shadow_ranked)


def _shadow_gap_due(symbol: str, cfg: dict, now: float) -> bool:
    """True when the shadow gap has elapsed. Does not stamp the symbol."""
    gap = _min_poll_gap_sec(cfg)
    last = _last_shadow_poll_at.get(symbol, 0.0)
    if gap > 0 and now - last < gap:
        return False
    return True


def _note_shared_shadow(symbol: str, tenants: list[str], metrics: dict) -> None:
    """One INFO line and one obs row. Never enqueues and never raises."""
    line = (
        f"15m shared shadow {symbol}: would_watch / would_fan_out tenants={tenants}"
    )
    try:
        log(line, "INFO")
    except Exception:
        pass
    try:
        from services.observe_streams import mirror_record

        spike = metrics.get("volume_spike_ratio")
        mirror_record(
            _OBS_SHARED_WATCH_SHADOW,
            {
                "kind": "shared_watch_shadow",
                "symbol": symbol,
                "would_watch": True,
                "would_fan_out": True,
                "tenants": list(tenants),
                "spike": None if spike is None else float(spike),
            },
        )
    except Exception:
        pass


def _observe_shared_shadow(orchestrator, cfg: dict) -> None:
    """Spike-detect the shared list beside the legacy poll.

    Separate from ``watch_15m_state``. No enqueue. No book read.
    Candle fetches stay inside ``shared_watchlist.ohlcv_max_per_cycle`` and
    ``ohlcv_budget_sec``. A symbol the legacy poll already fetched this cycle
    is not fetched again. The cursor walks the rest of the list next cycle.
    """
    from core.tenant_context import current_tenant_context
    from data.cmc_market_cap import (
        FAIL_NAMESPACE_SHADOW,
        passes_market_cap_filter,
        resolve_market_cap_usd,
    )
    from services.shared_sensor_watchlist import shared_shadow_ohlcv_budget

    if current_tenant_context() is not None:
        log("15m shared shadow refused: tenant context is set", "ERROR")
        return
    if not cfg.get("enabled", True):
        return
    ranked = _shadow_rank(cfg)
    if not ranked:
        return
    budget = shared_shadow_ohlcv_budget(cfg)
    if budget is None:
        log(
            "15m shared shadow ohlcv skipped: "
            "shared_watchlist.ohlcv_max_per_cycle or ohlcv_budget_sec missing or invalid",
            "WARNING",
        )
        return
    symbols = [str(row.get("symbol") or "") for row in ranked if row.get("symbol")]
    gate_only = cfg.get("gate_only", cfg.get("exchange_only", True))
    prices: dict = {}
    if symbols:
        prices = get_gate_prices_batch(symbols) if gate_only else get_prices_batch(symbols)
    try:
        tenants = _cycle_tenant_ids()
    except Exception as exc:
        log(f"15m shared shadow tenant list failed: {exc}", "WARNING")
        tenants = []
    market_svc = orchestrator.market
    vol_avg_period = int(cfg.get("vol_avg_period", 20))
    ema_period = int(cfg.get("ema_period", 9))
    ohlcv_limit = vol_avg_period + 30
    poll_now = time.monotonic()
    max_n = int(budget["ohlcv_max_per_cycle"])
    due = [
        symbol
        for symbol in symbols
        if symbol not in _legacy_ohlcv_symbols
        and _shadow_gap_due(symbol, cfg, poll_now)
        and float(prices.get(symbol) or 0) > 0
    ]
    if not due:
        return
    global _shadow_fetch_cursor
    start = _shadow_fetch_cursor % len(due)
    ordered = due[start:] + due[:start]
    deadline = time.monotonic() + float(budget["ohlcv_budget_sec"])
    fetched = 0
    for symbol in ordered:
        now_fetch = time.monotonic()
        if fetched >= max_n or now_fetch >= deadline:
            break
        _last_shadow_poll_at[symbol] = now_fetch
        fetched += 1
        df = market_svc.fetch_ohlcv(symbol, "15m", ohlcv_limit)
        metrics = market_svc.compute_15m_sensor_metrics(
            df,
            ema_period=ema_period,
            vol_avg_period=vol_avg_period,
        )
        if not passes_vol_spike_prefilter(metrics, cfg):
            # Shared-shadow observe never trades. A variant row here would flood.
            continue
        # Rank rows have no market cap. Resolve, and reject a still-unknown cap.
        # Shadow writes only its own CMC caches: a failure must not fill the
        # shared failure cache that a later paper BUY treats as "unknown".
        # The candle count above is unchanged. This lookup starts only while
        # ohlcv_budget_sec remains, and its timeout is the time left (the
        # committed budget is 5s). A 12s CMC timeout must not hold this thread.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log(f"15m shared shadow skip {symbol}: ohlcv budget spent", "INFO")
            break
        mcap = resolve_market_cap_usd(
            symbol,
            None,
            fail_namespace=FAIL_NAMESPACE_SHADOW,
            timeout=remaining,
        )
        mcap_ok, mcap_reason = passes_market_cap_filter(mcap, cfg, require_known=True)
        if not mcap_ok:
            log(f"15m shared shadow skip {symbol}: {mcap_reason}", "INFO")
            continue
        _note_shared_shadow(symbol, tenants, metrics)
    _shadow_fetch_cursor = (start + fetched) % len(due)


def _poll_shared(orchestrator, cfg: dict) -> None:
    """Detect each spike once. No tenant context and no position book.

    Live path for mode ``on`` only. Shadow uses ``_observe_shared_shadow``.
    """
    from core.tenant_context import current_tenant_context
    from data.cmc_market_cap import passes_market_cap_filter, resolve_market_cap_usd

    if _shared_watchlist_mode(cfg) != "on":
        return
    if current_tenant_context() is not None:
        log("15m shared watchlist refused: tenant context is set", "ERROR")
        return
    if not cfg.get("enabled", True):
        return

    shared_mode = _shared_watchlist_mode(cfg)
    watch_15m_state.prune_ttl()
    watched = watch_15m_state.list_watched()
    if not watched:
        _maybe_seed_shared(cfg, force=True)
        watched = watch_15m_state.list_watched()
    else:
        _maybe_seed_shared(cfg)
    if not watched:
        return

    watched = _sort_watched_for_poll(watched)
    symbols = [w["symbol"] for w in watched if w.get("symbol")]
    gate_only = cfg.get("gate_only", cfg.get("exchange_only", True))
    ex = get_bot_config().exchange
    prices: dict = {}
    if symbols:
        prices = get_gate_prices_batch(symbols) if gate_only else get_prices_batch(symbols)
    try:
        market_svc = orchestrator.market
        vol_avg_period = int(cfg.get("vol_avg_period", 20))
        ema_period = int(cfg.get("ema_period", 9))
        ohlcv_limit = vol_avg_period + 30
        poll_now = time.monotonic()
        sensor_mode = str(cfg.get("mode", "shadow")).strip().lower()

        for entry in watched:
            symbol = entry.get("symbol")
            if not symbol or not _should_poll_symbol(symbol, cfg, poll_now):
                continue
            coin = _coin_from_watch_entry(entry, cfg)
            if not coin:
                continue
            price = float(prices.get(symbol) or 0)
            if price <= 0:
                if gate_only:
                    log(f"15m sensor skip {symbol}: not on {ex}", "INFO")
                continue
            df = market_svc.fetch_ohlcv(symbol, "15m", ohlcv_limit)
            metrics = market_svc.compute_15m_sensor_metrics(
                df,
                ema_period=ema_period,
                vol_avg_period=vol_avg_period,
            )
            if not passes_vol_spike_prefilter(metrics, cfg):
                _note_prefilter_shadow(symbol, metrics, cfg)
                continue
            # Same resolver as the legacy poll. A still-unknown cap is a skip (#852 N3).
            mcap = resolve_market_cap_usd(symbol, coin)
            mcap_ok, mcap_reason = passes_market_cap_filter(mcap, cfg, require_known=True)
            if not mcap_ok:
                log(f"15m sensor skip {symbol}: {mcap_reason}", "INFO")
                continue

            effective_mode = sensor_mode
            try:
                from services.market_policy_fusion import get_global_market_bias

                bias = get_global_market_bias()
                if bias.get("apply_sensor_policy") and bias.get("active"):
                    pol = str(bias.get("sensor_policy") or "active").lower()
                    if pol == "block":
                        log(
                            f"15m sensor skip {symbol}: market {bias.get('regime')} "
                            f"[{bias.get('source')}] sensor_policy=block",
                            "INFO",
                        )
                        continue
                    if pol == "shadow":
                        effective_mode = "shadow"
            except Exception:
                pass

            if effective_mode != "active":
                log(f"15m shared observe {symbol}: sensor mode={effective_mode}", "INFO")
                continue
            _enqueue_shared_spike(symbol, coin, metrics, shared_mode=shared_mode)
    finally:
        _shadow_exit_prices(prices, watched, cfg, "gate_spot_last" if gate_only else "fallback")


def _run_legacy_poll(orchestrator) -> None:
    """Today's default-tenant poll. Off and shadow both use this."""
    from core.tenant_routing import tenant_cycle_context

    for tenant_id in _entry_sensor_tenants():
        try:
            with tenant_cycle_context(tenant_id):
                _poll_once(orchestrator)
        except KeyError as e:
            # Position-key KeyErrors must not spam ERROR after get_position harden
            log(f"Entry sensor loop key skip tenant={tenant_id}: {e}", "WARNING")
        except Exception as e:
            log(f"Entry sensor loop error tenant={tenant_id}: {e}", "ERROR")


def _run_sensor_cycle(orchestrator) -> None:
    """One poll. Shadow matches off, then logs the shared list without enqueue."""
    _legacy_ohlcv_symbols.clear()
    cfg = get_bot_config().entry_sensor_15m_config
    mode = _shared_watchlist_mode(cfg)
    if mode != "on":
        _run_legacy_poll(orchestrator)
    if mode == "shadow":
        try:
            _observe_shared_shadow(orchestrator, cfg)
        except Exception as e:
            log(f"Entry sensor shared shadow error: {e}", "ERROR")
    elif mode == "on":
        try:
            _poll_shared(orchestrator, cfg)
        except Exception as e:
            log(f"Entry sensor shared loop error: {e}", "ERROR")


def _loop_main(orchestrator) -> None:
    """Off and shadow keep the default poll. On polls the shared list once."""
    while not _stop_event.is_set():
        try:
            get_bot_config().refresh()
            _run_sensor_cycle(orchestrator)
        except Exception as e:
            log(f"Entry sensor loop error: {e}", "ERROR")
        interval = float(get_bot_config().entry_sensor_15m_config.get("poll_interval_sec", 20))
        _stop_event.wait(max(5.0, interval))


def start_entry_sensor_loop(orchestrator) -> threading.Thread | None:
    """Start daemon thread; idempotent."""
    global _loop_thread
    cfg = get_bot_config().entry_sensor_15m_config
    if not cfg.get("enabled", True):
        return None
    if _loop_thread is not None and _loop_thread.is_alive():
        return _loop_thread

    try:
        from services.shadow_signal_log import resolve_restart

        resolve_restart()
    except Exception as exc:
        log(f"shadow_log_error restart: {exc}", "WARNING")

    _stop_event.clear()
    _loop_thread = threading.Thread(
        target=_loop_main,
        args=(orchestrator,),
        daemon=True,
        name="entry-sensor-15m",
    )
    _loop_thread.start()
    seeded = _maybe_seed_watches(cfg, force=True)
    log(
        f"15m entry sensor loop started (mode={cfg.get('mode', 'shadow')}, "
        f"interval={cfg.get('poll_interval_sec', 20)}s"
        f"{f', seeded {seeded} watches' if seeded else ''})",
        "INFO",
    )
    return _loop_thread


def stop_entry_sensor_loop() -> None:
    _stop_event.set()