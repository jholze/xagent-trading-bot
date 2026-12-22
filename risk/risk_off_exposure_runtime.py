"""Apply ``risk.risk_off_exposure_limit`` once per closed eval bar.

Shadow only: a would-trim decision is logged and no sell is placed. The pass
runs only when ``enabled`` is true, ``mode`` is ``shadow``, and the active
tenant id is in ``tenants``. A missing or empty list is off for every tenant.
``places_real_orders`` true skips the pass, including when
``refuse_real_orders`` is false. Missing candles, cash, prices, or config
fail closed. The planner is ``risk.risk_off_exposure``.

``_execute_trim`` builds the sell the planner would send. The cycle does not
call it. Unit tests call it against the paper ledger.

The hysteresis clock is the close time of the first closed regime bar in the
current consecutive RISK_OFF streak, recomputed from candles on each pass.
It is not a process-local timer. The "already evaluated this boundary" mark
is process-local: a restart inside the slack window can run the pass again.
Under pytest, a call with no injected deps returns immediately and does not
touch the ledger or the network.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Callable

from risk.risk_off_exposure import (
    exposure_limit_section,
    plan_risk_off_trims,
    regime_from_daily,
)

_LAST_BOUNDARY: dict[str, int] = {}


def reset_exposure_runtime_state() -> None:
    _LAST_BOUNDARY.clear()


def _boundary(now_ts: int, interval: int, slack: int) -> int | None:
    if interval <= 0 or slack < 0:
        return None
    boundary = (int(now_ts) // int(interval)) * int(interval)
    if int(now_ts) - boundary > int(slack):
        return None
    return boundary


def _parse_entry_ts(value: Any) -> int | None:
    """Ledger ISO stamps use ``ledger_datetime_utc`` (naive = process-local)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        ts = int(value)
        if ts > 10_000_000_000:
            ts //= 1000
        return ts
    from core.time_utils import ledger_datetime_utc

    stamp = value if isinstance(value, (str, datetime)) else str(value)
    parsed = ledger_datetime_utc(stamp)
    if parsed is None:
        return None
    return int(parsed.timestamp())


def _tenant_id(deps: dict) -> str:
    getter = deps.get("tenant_id")
    if getter is not None:
        try:
            return str(getter() or "").strip()
        except Exception:
            return ""
    try:
        from core.tenant_context import resolve_tenant_id

        return str(resolve_tenant_id() or "").strip()
    except Exception:
        return ""


def _tenant_allowed(section: dict, tenant_id: str) -> bool:
    """True when ``tenants`` lists this id. Missing or empty is off."""
    raw = section.get("tenants")
    if not isinstance(raw, list) or not raw:
        return False
    name = str(tenant_id or "").strip().lower()
    if not name:
        return False
    allowed: set[str] = set()
    for item in raw:
        if isinstance(item, bool) or item is None:
            continue
        text = str(item).strip().lower()
        if text:
            allowed.add(text)
    return name in allowed


def _is_shadow(section: dict) -> bool:
    return str(section.get("mode") or "").strip().lower() == "shadow"


def _log_would_trim(tenant: str, trim) -> None:
    try:
        from logger import log

        log(
            "risk_off_exposure would_trim "
            f"tenant={tenant} symbol={trim.symbol} timeframe={trim.timeframe} "
            f"fraction={trim.fraction:.4f} price={trim.price:.8f} "
            f"unreal_pct={trim.unrealized_pct:.4f}",
            "INFO",
        )
    except Exception:
        return


def _bars_from_frame(frame: Any) -> list[tuple[int, float]]:
    if frame is None:
        return []
    try:
        ts_col = frame["ts"]
        close_col = frame["close"]
    except Exception:
        return []
    out: list[tuple[int, float]] = []
    for ts, close in zip(ts_col, close_col):
        try:
            stamp = int(ts)
            px = float(close)
        except (TypeError, ValueError):
            continue
        if stamp > 10_000_000_000:
            stamp //= 1000
        out.append((stamp, px))
    return out


def maybe_apply_risk_off_exposure_limit(
    config_raw: dict | None,
    *,
    now_ts: int | None = None,
    deps: dict[str, Callable] | None = None,
) -> dict:
    """Trim once on an eval boundary. Returns a small status dict. Never raises."""
    if deps is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return {"applied": False, "reason": "pytest"}
    deps = deps or {}
    section = exposure_limit_section(config_raw)
    if section is None:
        return {"applied": False, "reason": "disabled"}
    try:
        interval = int(section["eval_interval_sec"])
        slack = int(section["eval_slack_sec"])
        sma_days = int(section["sma_days"])
        lookback = int(section["regime_lookback_bars"])
        bar_sec = int(section["regime_bar_sec"])
    except (KeyError, TypeError, ValueError):
        return {"applied": False, "reason": "config"}
    symbol = str(section.get("regime_symbol") or "").strip()
    timeframe = str(section.get("regime_timeframe") or "").strip()
    if (
        not symbol
        or not timeframe
        or sma_days < 1
        or lookback < sma_days
        or bar_sec < 1
    ):
        return {"applied": False, "reason": "config"}

    tenant = _tenant_id(deps)
    if not _tenant_allowed(section, tenant):
        return {"applied": False, "reason": "tenant"}
    if not _is_shadow(section):
        return {"applied": False, "reason": "mode"}

    now = int(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    boundary = _boundary(now, interval, slack)
    if boundary is None:
        return {"applied": False, "reason": "cadence"}
    if _LAST_BOUNDARY.get(tenant) == boundary:
        return {"applied": False, "reason": "already"}

    places_real = deps.get("places_real_orders")
    if places_real is None:
        from core.execution_mode import places_real_orders as places_real
    try:
        real = bool(places_real(config_raw))
    except Exception:
        return {"applied": False, "reason": "execution_mode"}
    # ``refuse_real_orders`` documents the policy. A true ``places_real_orders``
    # always skips, even if that flag is turned off.
    if real:
        return {"applied": False, "reason": "real_orders"}

    fetch = deps.get("fetch_daily")
    if fetch is None:
        def fetch(sym: str, tf: str, limit: int):
            from services.market_service import MarketService

            return MarketService().fetch_ohlcv(sym, tf, limit)

    try:
        frame = fetch(symbol, timeframe, lookback)
        bars = _bars_from_frame(frame)
        risk_off, since = regime_from_daily(bars, sma_days, now, bar_sec)
    except Exception:
        return {"applied": False, "reason": "regime"}
    if risk_off is not True:
        _LAST_BOUNDARY[tenant] = boundary
        return {"applied": False, "reason": "risk_on", "risk_off": risk_off}

    load_lots = deps.get("load_lots")
    load_cash = deps.get("load_cash")
    load_prices = deps.get("load_prices")
    if load_lots is None or load_cash is None or load_prices is None:
        load_lots, load_cash, load_prices = _default_book_loaders()
    try:
        raw_lots = list(load_lots() or [])
        cash = float(load_cash())
        symbols = [str(lot.get("symbol") or "") for lot in raw_lots if lot.get("symbol")]
        prices = dict(load_prices(symbols) or {})
    except Exception:
        return {"applied": False, "reason": "book"}
    if cash < 0:
        return {"applied": False, "reason": "cash"}

    lots = [_lot_view(lot, prices, config_raw, now) for lot in raw_lots]
    trims = plan_risk_off_trims(
        lots, cash, section, risk_off=True, now_ts=now, risk_off_since=since,
    )
    if not trims:
        _LAST_BOUNDARY[tenant] = boundary
        return {"applied": False, "reason": "none", "trims": 0}
    for trim in trims:
        _log_would_trim(tenant, trim)
    _LAST_BOUNDARY[tenant] = boundary
    return {"applied": False, "reason": "shadow", "trims": len(trims)}


def _lot_view(lot: dict, prices: dict, config_raw: dict | None, now_ts: int) -> dict:
    symbol = str(lot.get("symbol") or "")
    try:
        price = float(prices.get(symbol) or lot.get("current_price") or 0)
    except (TypeError, ValueError):
        price = 0.0
    locked = False
    try:
        from strategies.position_lock import auto_sell_blocked

        locked, _msg = auto_sell_blocked(lot, "auto", config=config_raw, now=_as_dt(now_ts))
    except Exception:
        locked = True
    entry = lot.get("entry_ts", lot.get("first_buy_at"))
    try:
        qty = float(lot.get("qty", lot.get("amount")) or 0)
        avg = float(lot.get("avg", lot.get("average_entry")) or 0)
    except (TypeError, ValueError):
        qty, avg = 0.0, 0.0
    return {
        "symbol": symbol,
        "timeframe": str(lot.get("timeframe") or ""),
        "qty": qty,
        "avg": avg,
        "price": price,
        "entry_ts": _parse_entry_ts(entry),
        "locked": bool(locked or lot.get("locked")),
        "side": str(lot.get("side") or "long"),
    }


def _as_dt(now_ts: int) -> datetime:
    return datetime.fromtimestamp(int(now_ts), tz=timezone.utc)


def _default_book_loaders():
    def load_lots():
        from core.tenant_context import resolve_tenant_id
        from strategies.positions import list_active_positions_from_ledger

        return list_active_positions_from_ledger(tenant_id=resolve_tenant_id())

    def load_cash():
        from core.config import get_bot_config
        from core.tenant_context import resolve_tenant_id
        from data_manager import resolve_ledger_scope, resolve_sim_cash_balance

        cfg = get_bot_config()
        scope = resolve_ledger_scope(cfg.trading_mode)
        return float(
            resolve_sim_cash_balance(
                scope=scope, config=cfg.raw, tenant_id=resolve_tenant_id(),
            )
            or 0
        )

    def load_prices(symbols: list[str]):
        from price_fetcher import get_prices_batch

        if not symbols:
            return {}
        return get_prices_batch(symbols)

    return load_lots, load_cash, load_prices


def _execute_trim(trim, config_raw: dict | None) -> dict:
    """Sell path for tests. ``maybe_apply_risk_off_exposure_limit`` does not call this."""
    from core.config import BotConfig, get_bot_config
    from core.models import TradeOrder
    from services.trading_service import TradingService
    from strategies.positions import get_position

    if isinstance(config_raw, BotConfig):
        bot = config_raw
    elif isinstance(config_raw, dict):
        bot = BotConfig(raw=config_raw)
    else:
        bot = get_bot_config()
    pos = get_position(trim.symbol, trim.timeframe)
    amount = float((pos or {}).get("amount") or 0)
    if amount <= 0 or trim.price <= 0 or trim.fraction <= 0:
        return {"ok": False, "message": "no amount"}
    sell_amt = amount * float(trim.fraction)
    signal = "SELL_FULL" if trim.fraction >= 0.999 else "SELL_PARTIAL"
    order = TradeOrder(
        type="SELL",
        symbol=trim.symbol,
        price=float(trim.price),
        amount=sell_amt,
        usdt_amount=sell_amt * float(trim.price),
        signal=signal,
        source="auto",
        exit_source="risk_off_exposure",
        exit_rationale=(
            f"RISK_OFF exposure trim {trim.fraction:.2f} "
            f"unreal={trim.unrealized_pct:.2f}%"
        ),
    )
    result = TradingService(config=bot).execute_order(
        order, trim.timeframe or "1h", source="auto",
    )
    executed = bool(getattr(result, "executed", False) or getattr(result, "ok", False))
    return {"ok": executed, "message": str(getattr(result, "message", "") or result)}
