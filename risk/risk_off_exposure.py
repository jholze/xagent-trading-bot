"""RISK_OFF invested-ratio trim. Pure planner. No I/O and no coin names.

The numbers live in ``risk.risk_off_exposure_limit``. A missing or disabled
block trims nothing. Kill switch: ``enabled`` false. Open shorts are left
out of the long invested ratio and are never trim candidates.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ExposureTrim:
    symbol: str
    timeframe: str
    fraction: float
    price: float
    unrealized_pct: float


def exposure_limit_section(config_raw: dict | None) -> dict | None:
    """Return the block plus the sell-notional floor, or None when it cannot run.

    ``min_sell_notional_usdt`` is copied from ``risk`` when the block omits it.
    Missing required numbers fail closed (None), they are not filled in here.
    """
    risk = (config_raw or {}).get("risk") if isinstance(config_raw, dict) else None
    if not isinstance(risk, dict):
        return None
    block = risk.get("risk_off_exposure_limit")
    if not isinstance(block, dict) or not block.get("enabled"):
        return None
    section = dict(block)
    if section.get("min_sell_notional_usdt") is None:
        floor = risk.get("min_sell_notional_usdt")
        if floor is None:
            return None
        section["min_sell_notional_usdt"] = floor
    return section


def regime_from_daily(
    bars: list[tuple[int, float]],
    sma_days: int,
    now_ts: int,
    bar_sec: int,
) -> tuple[bool | None, int | None]:
    """Closed bars only. RISK_OFF when the last close is strictly under its SMA.

    ``bars`` are ``(open_ts_seconds, close)``. A bar is closed when
    ``open_ts + bar_sec <= now_ts``. ``bar_sec`` comes from config. The second
    value is the close time of the first bar in the current consecutive
    RISK_OFF streak, or None when the latest bar is not RISK_OFF or there are
    fewer than ``sma_days`` closes.
    """
    if sma_days < 1 or bar_sec < 1:
        return None, None
    closed = [
        (int(ts), float(close))
        for ts, close in bars
        if int(ts) + int(bar_sec) <= int(now_ts) and float(close) > 0
    ]
    closed.sort()
    if len(closed) < sma_days:
        return None, None

    def _off_at(index: int) -> bool:
        window = [close for _, close in closed[index - sma_days + 1 : index + 1]]
        sma = sum(window) / float(sma_days)
        return closed[index][1] < sma

    if not _off_at(len(closed) - 1):
        return False, None
    since: int | None = None
    for index in range(sma_days - 1, len(closed)):
        if _off_at(index):
            if since is None:
                since = closed[index][0] + int(bar_sec)
        else:
            since = None
    return True, since


def _num(section: dict, key: str) -> float | None:
    raw = section.get(key)
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def plan_risk_off_trims(
    lots: list[dict],
    cash: float,
    section: dict | None,
    *,
    risk_off: bool | None,
    now_ts: int,
    risk_off_since: int | None,
) -> list[ExposureTrim]:
    """One pass: trim weakest unlocked lots until invested ratio is at the cap.

    Invested ratio is long mark (qty * price, side other than short) /
    (cash + that mark). Open shorts stay out of the ratio and are not sold.
    A partial whose slice is under ``min_sell_notional_usdt`` is skipped, not
    upgraded to a full close. A full trim skips a lot under that floor. Locked
    lots and lots younger than ``min_hold_hours`` are skipped. Missing entry
    time is skipped. ``max_trims_per_pass`` is required and caps the loop.
    """
    if not section or not section.get("enabled"):
        return []
    if risk_off is not True:
        return []
    cap = _num(section, "max_exposure_pct")
    frac_spec = _num(section, "trim_fraction")
    hold_h = _num(section, "min_hold_hours")
    hyst_h = _num(section, "hysteresis_hours")
    min_sell = _num(section, "min_sell_notional_usdt")
    if None in (cap, frac_spec, hold_h, hyst_h, min_sell):
        return []
    if not (0.0 < cap < 1.0) or not (0.0 < frac_spec <= 1.0):
        return []
    if hold_h < 0 or hyst_h < 0 or min_sell < 0:
        return []
    max_trims_raw = section.get("max_trims_per_pass")
    if isinstance(max_trims_raw, bool) or max_trims_raw is None:
        return []
    try:
        max_trims = int(max_trims_raw)
    except (TypeError, ValueError):
        return []
    if max_trims < 1:
        return []
    if hyst_h > 0:
        if risk_off_since is None:
            return []
        if int(now_ts) - int(risk_off_since) < hyst_h * 3600.0:
            return []

    book = []
    for lot in lots:
        try:
            qty = float(lot.get("qty") or 0)
            price = float(lot.get("price") or 0)
            avg = float(lot.get("avg") or 0)
        except (TypeError, ValueError):
            continue
        book.append({
            "symbol": str(lot.get("symbol") or ""),
            "timeframe": str(lot.get("timeframe") or ""),
            "qty": qty,
            "price": price,
            "avg": avg,
            "entry_ts": lot.get("entry_ts"),
            "locked": bool(lot.get("locked")),
            "side": str(lot.get("side") or "long").lower(),
        })

    hold_s = hold_h * 3600.0
    out: list[ExposureTrim] = []
    free_cash = float(cash)
    for _ in range(max_trims):
        gross = 0.0
        for lot in book:
            if lot["side"] == "short":
                continue
            if lot["qty"] > 0 and lot["price"] > 0:
                gross += lot["qty"] * lot["price"]
        nav = free_cash + gross
        if nav <= 0 or gross / nav <= cap + 1e-12:
            break
        ranked = []
        for lot in book:
            if lot["locked"] or lot["side"] == "short":
                continue
            if lot["qty"] <= 0 or lot["price"] <= 0 or lot["avg"] <= 0:
                continue
            if not lot["symbol"]:
                continue
            entry_ts = lot["entry_ts"]
            if entry_ts is None:
                continue
            try:
                age = int(now_ts) - int(entry_ts)
            except (TypeError, ValueError):
                continue
            if age < hold_s:
                continue
            notion = lot["qty"] * lot["price"]
            if notion < min_sell:
                continue
            if frac_spec < 0.999 and notion * frac_spec < min_sell:
                continue
            unreal = (lot["price"] / lot["avg"] - 1.0) * 100.0
            ranked.append((unreal, lot, notion))
        if not ranked:
            break
        ranked.sort(key=lambda row: (row[0], row[1]["symbol"]))
        unreal, lot, _notion = ranked[0]
        frac = 1.0 if frac_spec >= 0.999 else frac_spec
        sold = lot["qty"] * frac
        free_cash += sold * lot["price"]
        lot["qty"] -= sold
        out.append(ExposureTrim(
            symbol=lot["symbol"],
            timeframe=lot["timeframe"],
            fraction=frac,
            price=lot["price"],
            unrealized_pct=unreal,
        ))
    return out
