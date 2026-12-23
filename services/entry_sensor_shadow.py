"""Observe-only shadow rows for entry_sensor_15m filter variants.

The live decision is computed first. This module writes a record and never
places an order. Hold rows and sensor-triggered rows use separate JSONL
files so hold volume cannot rotate the triggered rows away. A placed order
keeps the same snapshot on entry_lineage.sensor_shadow, which is the
durable join for the report. The Mongo mirror is obs_entry_sensor_shadow_variants.
"""

from __future__ import annotations

import contextvars
import json
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from core.tenant_context import resolve_tenant_id
from logger import log

_UNDER_TEST_ENV = "ENTRY_SENSOR_SHADOW_UNDER_TEST"
LOG_FILENAME = "entry_sensor_shadow_variants.jsonl"
BUY_LOG_FILENAME = "entry_sensor_shadow_variants_buy.jsonl"
OBS_COLLECTION = "obs_entry_sensor_shadow_variants"

_skip_logged_at: dict[tuple[str, str], float] = {}
# One slot per tenant and symbol: (candle_open, gate signature).
_hold_signatures: dict[tuple[str, str], tuple[str, str]] = {}
_rotate_warned = False
_publish_enabled: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "entry_sensor_shadow_publish",
    default=True,
)

# Ledger states that are not a filled buy. Missing status counts as filled
# because the paper export used by the report is the filled-order file.
_UNFILLED_BUY_STATES = frozenset({
    "canceled",
    "cancelled",
    "rejected",
    "expired",
    "open",
    "pending",
    "new",
    "queued",
})


def reset_for_tests() -> None:
    global _rotate_warned
    _skip_logged_at.clear()
    _hold_signatures.clear()
    _rotate_warned = False


def shadow_log_path(filename: str | None = None) -> str:
    from logger import LOG_DIR

    name = os.path.basename(str(filename or LOG_FILENAME))
    if not name or name in {".", ".."}:
        name = LOG_FILENAME
    return os.path.join(LOG_DIR, name)


@contextmanager
def pause_shadow_publish():
    """Suppress JSONL and Mongo writes. In-memory records are unchanged.

    Backtests call this around ``evaluate_with_market``. A file name on the
    stack is not a switch: a rename or a checkout path would change it.
    """
    token = _publish_enabled.set(False)
    try:
        yield
    finally:
        _publish_enabled.reset(token)


def _shadow_block(cfg: dict | None) -> dict | None:
    if not isinstance(cfg, dict):
        return None
    block = cfg.get("shadow_variants")
    if not isinstance(block, dict):
        return None
    return block


def _log_filename(cfg: dict | None, *, triggered: bool) -> str:
    block = _shadow_block(cfg) or {}
    key = "buy_log" if triggered else "hold_log"
    fallback = BUY_LOG_FILENAME if triggered else LOG_FILENAME
    name = os.path.basename(str(block.get(key) or fallback))
    if not name or name in {".", ".."}:
        return fallback
    return name


def _write_allowed() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get(_UNDER_TEST_ENV) != "1":
        return False
    return True


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def metrics_snapshot(metrics: dict | None, rsi_4h: float | None) -> dict:
    """The fields a later join needs. Missing measurements stay null."""
    src = metrics if isinstance(metrics, dict) else {}
    momentum = src.get("price_momentum")
    still = src.get("candle_still_open")
    candle_open = src.get("candle_open")
    return {
        "volume_spike_ratio": _finite(src.get("volume_spike_ratio")),
        "body_atr_ratio": _finite(src.get("body_atr_ratio")),
        "price_momentum": None if momentum is None else bool(momentum),
        "rsi_4h": _finite(rsi_4h),
        "ema": _finite(src.get("ema9")),
        "atr": _finite(src.get("atr_15m")),
        "close": _finite(src.get("close")),
        "candle_open": str(candle_open) if candle_open else None,
        "candle_still_open": None if still is None else bool(still),
        "metrics_at": str(src.get("metrics_at")) if src.get("metrics_at") else None,
    }


def _rotate_limits(cfg: dict | None) -> tuple[int, int] | None:
    global _rotate_warned
    block = _shadow_block(cfg)
    if block is None:
        return None
    try:
        max_bytes = int(block["max_bytes"])
        keep = int(block["keep_lines"])
    except (KeyError, TypeError, ValueError):
        if not _rotate_warned:
            _rotate_warned = True
            log(
                "entry_sensor_15m shadow rotation limits missing or invalid; rotation skipped",
                "WARNING",
            )
        return None
    if max_bytes <= 0 or keep <= 0:
        if not _rotate_warned:
            _rotate_warned = True
            log(
                "entry_sensor_15m shadow rotation limits missing or invalid; rotation skipped",
                "WARNING",
            )
        return None
    return max_bytes, keep


def _hold_signature(record: dict) -> str:
    """Variant failing-gate names. The numeric rationale is not part of the key."""
    parts = []
    for row in record.get("variants") or []:
        if not isinstance(row, dict):
            continue
        parts.append(f"{row.get('name')}|{row.get('gate') or ''}")
    return ",".join(parts)


def _dedupe_key(record: dict, cfg: dict | None) -> tuple[tuple[str, str], str, str] | None:
    """Tenant/symbol key plus candle and gate signature, or None when dedupe is off."""
    if record.get("sensor_triggered"):
        return None
    block = _shadow_block(cfg)
    if block is None or block.get("dedupe_holds") is not True:
        return None
    metrics = record.get("metrics") if isinstance(record.get("metrics"), dict) else {}
    candle = str(metrics.get("candle_open") or "")
    key = (str(record.get("tenant_id") or ""), str(record.get("symbol") or ""))
    return key, candle, _hold_signature(record)


def _hold_is_new(record: dict, cfg: dict | None) -> bool:
    """True when this hold is not the same candle and the same failing gates.

    ``dedupe_holds`` must be the JSON boolean true. A new candle replaces the
    one stored slot. Sensor-triggered rows are not deduped here.
    """
    ident = _dedupe_key(record, cfg)
    if ident is None:
        return True
    key, candle, signature = ident
    return _hold_signatures.get(key) != (candle, signature)


def _remember_hold(record: dict, cfg: dict | None) -> None:
    """Remember a hold only after its JSONL append succeeded."""
    ident = _dedupe_key(record, cfg)
    if ident is None:
        return
    key, candle, signature = ident
    _hold_signatures[key] = (candle, signature)


def write_shadow_record(record: dict, cfg: dict | None) -> None:
    """Append one JSONL row and mirror it. Never raises into the caller."""
    if not isinstance(record, dict) or not _write_allowed():
        return
    if not _publish_enabled.get():
        return
    triggered = bool(record.get("sensor_triggered"))
    if not _hold_is_new(record, cfg):
        return
    path = shadow_log_path(_log_filename(cfg, triggered=triggered))
    try:
        from services.observability_store import append_jsonl, maybe_rotate_jsonl

        limits = _rotate_limits(cfg)
        if limits is not None:
            maybe_rotate_jsonl(path, max_bytes=limits[0], keep_lines=limits[1])
        append_jsonl(path, record)
    except Exception as exc:
        log(f"entry_sensor_15m shadow write failed: {exc}", "WARNING")
        return
    _remember_hold(record, cfg)
    try:
        from services.observe_streams import mirror_record

        mirror_record(OBS_COLLECTION, record)
    except Exception as exc:
        log(f"entry_sensor_15m shadow mirror failed: {exc}", "WARNING")


def build_shadow_record(
    *,
    symbol: str,
    metrics: dict | None,
    cfg: dict,
    rsi_4h: float | None,
    include_rsi: bool,
    real_action: str,
    real_reason: str,
    triggered: bool,
    tenant_id: str | None = None,
    variants: tuple | list | None = None,
    shadow_only: bool = False,
    final_action: str | None = None,
) -> dict | None:
    """One record, or None when the kill switch is off or the gates were not run.

    ``sensor_triggered`` is the sensor gate result. ``final_action`` is the
    engine action when it is already known. A missing final action is not
    stored as BUY.
    """
    from strategies.entry_sensor_15m import configured_shadow_variants, shadow_variant_rows

    if not configured_shadow_variants(cfg):
        return None
    rows = list(variants) if variants is not None else list(
        shadow_variant_rows(metrics, cfg, rsi_4h, include_rsi=include_rsi)
    )
    if not rows:
        return None
    final = str(final_action) if final_action else None
    if final is None and not triggered:
        final = "HOLD"
    return {
        "kind": "entry_sensor_15m_shadow",
        "record_id": uuid.uuid4().hex,
        "timestamp": _utc_now(),
        "tenant_id": resolve_tenant_id(tenant_id),
        "symbol": str(symbol or ""),
        "sensor_triggered": bool(triggered),
        "shadow_only": bool(shadow_only),
        "final_action": final,
        "real_decision": final,
        "real_action": str(real_action or "HOLD"),
        "real_reason": str(real_reason or ""),
        "rsi_checked": bool(include_rsi),
        "variants": rows,
        "metrics": metrics_snapshot(metrics, rsi_4h if include_rsi else None),
    }


def publish_shadow_record(record: dict | None, cfg: dict | None) -> dict | None:
    if not isinstance(record, dict):
        return None
    write_shadow_record(record, cfg)
    return record


def record_from_sensor(
    *,
    symbol: str,
    metrics: dict | None,
    cfg: dict,
    rsi_4h: float | None,
    sensor: Any,
    tenant_id: str | None = None,
    final_action: str | None = None,
) -> dict | None:
    """Build a record for a full evaluate() that reached the gates. Does not write."""
    if sensor is None or not getattr(sensor, "reached_gates", False):
        return None
    try:
        return build_shadow_record(
            symbol=symbol,
            metrics=metrics,
            cfg=cfg,
            rsi_4h=rsi_4h,
            include_rsi=True,
            real_action=str(getattr(sensor, "action", "") or "HOLD"),
            real_reason=str(getattr(sensor, "rationale", "") or ""),
            triggered=bool(getattr(sensor, "triggered", False)),
            tenant_id=tenant_id,
            variants=tuple(getattr(sensor, "shadow_variants", ()) or ()),
            shadow_only=bool(getattr(sensor, "shadow_only", False)),
            final_action=final_action,
        )
    except Exception as exc:
        log(f"entry_sensor_15m shadow record failed {symbol}: {exc}", "WARNING")
        return None


def publish_from_result(
    *,
    symbol: str,
    metrics: dict | None,
    cfg: dict,
    rsi_4h: float | None,
    sensor: Any,
    tenant_id: str | None = None,
    final_action: str | None = None,
) -> dict | None:
    """Record a full evaluate() that reached the gates. None when it did not.

    Callers that do not place an order pass ``final_action="HOLD"``. The
    engine stamps the real final action later and publishes once.
    """
    record = record_from_sensor(
        symbol=symbol,
        metrics=metrics,
        cfg=cfg,
        rsi_4h=rsi_4h,
        sensor=sensor,
        tenant_id=tenant_id,
        final_action=final_action,
    )
    return publish_shadow_record(record, cfg)


def attach_final_shadow(
    record: dict | None,
    *,
    symbol: str,
    tenant_id: str | None,
    final_action: str,
    cfg: dict | None,
    publish: bool,
) -> dict | None:
    """Stamp the engine action and, when asked, write the row.

    A record for another symbol or tenant is dropped. A write failure still
    returns the stamped record so the order can keep it. Never raises.
    """
    if not isinstance(record, dict):
        return None
    try:
        if str(record.get("symbol") or "") != str(symbol or ""):
            return None
        want = resolve_tenant_id(tenant_id)
        have = str(record.get("tenant_id") or "")
        if not have or have != str(want or ""):
            return None
        stamped = dict(record)
        action = str(final_action or "HOLD")
        stamped["final_action"] = action
        stamped["real_decision"] = action
        if publish:
            publish_shadow_record(stamped, cfg)
        return stamped
    except Exception as exc:
        log(f"entry_sensor_15m shadow attach failed {symbol}: {exc}", "WARNING")
        try:
            fallback = dict(record)
            action = str(final_action or "HOLD")
            fallback["final_action"] = action
            fallback["real_decision"] = action
            return fallback
        except Exception as inner:
            log(f"entry_sensor_15m shadow attach fallback failed {symbol}: {inner}", "WARNING")
            return None


def note_prefilter_hold(
    *,
    symbol: str,
    metrics: dict | None,
    cfg: dict,
    tenant_id: str | None = None,
) -> dict | None:
    """A prefilter fail never reaches evaluate(). Record the gates it did run."""
    try:
        from strategies.entry_sensor_15m import first_failing_gate

        _gate, reason = first_failing_gate(metrics, cfg, None, include_rsi=False)
        record = build_shadow_record(
            symbol=symbol,
            metrics=metrics,
            cfg=cfg,
            rsi_4h=None,
            include_rsi=False,
            real_action="HOLD",
            real_reason=reason,
            triggered=False,
            tenant_id=tenant_id,
            shadow_only=str((cfg or {}).get("mode", "shadow")).strip().lower() != "active",
            final_action="HOLD",
        )
    except Exception as exc:
        log(f"entry_sensor_15m shadow prefilter failed {symbol}: {exc}", "WARNING")
        return None
    return publish_shadow_record(record, cfg)


def note_inactive_mode_skip(
    *,
    tenant: str,
    symbol: str,
    mode: str,
    cfg: dict | None,
    now: float | None = None,
) -> bool:
    """INFO once per tenant/symbol per configured interval. Returns True when logged."""
    try:
        gap = float((cfg or {}).get("inactive_skip_log_interval_sec"))
    except (TypeError, ValueError):
        return False
    if gap < 0:
        return False
    clock = time.monotonic() if now is None else float(now)
    key = (str(tenant), str(symbol))
    last = _skip_logged_at.get(key)
    if last is not None and clock - last < gap:
        return False
    _skip_logged_at[key] = clock
    log(
        f"entry_sensor_15m skip tenant={tenant} symbol={symbol}: mode={mode}",
        "INFO",
    )
    return True


def load_jsonl(path: str) -> list[dict]:
    rows: list[dict] = []
    if not path or not os.path.isfile(path):
        return rows
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                rows.append(item)
    return rows


def _as_list(payload: Any, key: str) -> list[dict]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        raw = payload.get(key)
        if isinstance(raw, list):
            return [row for row in raw if isinstance(row, dict)]
    return []


def load_orders(payload: Any) -> list[dict]:
    return _as_list(payload, "orders")


def load_lots(payload: Any) -> list[dict]:
    return _as_list(payload, "lots")


def _record_id(row: dict) -> str:
    shadow = row.get("sensor_shadow") if isinstance(row.get("sensor_shadow"), dict) else {}
    if not shadow:
        lineage = row.get("entry_lineage") if isinstance(row.get("entry_lineage"), dict) else {}
        shadow = lineage.get("sensor_shadow") if isinstance(lineage.get("sensor_shadow"), dict) else {}
    return str(shadow.get("record_id") or row.get("record_id") or "")


def _sell_pnl_for_entry(sell: dict, entry_id: str) -> float | None:
    pnl = _finite(sell.get("pnl"))
    if pnl is None or not entry_id:
        return None
    block = sell.get("exit_lineage") if isinstance(sell.get("exit_lineage"), dict) else {}
    legs = [leg for leg in (block.get("allocations") or []) if isinstance(leg, dict)]
    if not legs:
        return None
    matched = []
    for leg in legs:
        entry = str(leg.get("entry_order_id") or "")
        alloc = str(leg.get("entry_allocation_id") or "")
        if entry == entry_id or alloc == entry_id or alloc == f"ord:{entry_id}":
            matched.append(leg)
    if not matched:
        return None
    matched_qty = sum(_finite(leg.get("qty")) or 0.0 for leg in matched)
    all_qty = sum(_finite(leg.get("qty")) or 0.0 for leg in legs)
    if all_qty > 0 and matched_qty > 0:
        return pnl * (matched_qty / all_qty)
    return pnl


def _open_mtm(lot: dict) -> float | None:
    amount = _finite(lot.get("amount"))
    price = _finite(lot.get("current_price"))
    entry = _finite(lot.get("average_entry"))
    if amount is None or amount <= 0 or price is None or entry is None:
        return None
    return (price - entry) * amount


def _lot_entry_order_id(lot: dict) -> str:
    lineage = lot.get("entry_lineage") if isinstance(lot.get("entry_lineage"), dict) else {}
    return str(lineage.get("entry_order_id") or lot.get("entry_order_id") or "")


def _lot_matches(lot: dict, order_id: str, record_id: str) -> bool:
    if order_id and _lot_entry_order_id(lot) == order_id:
        return True
    return bool(record_id) and _record_id(lot) == record_id


def _is_filled_buy(order: dict) -> bool:
    side = str(order.get("side") or order.get("type") or "").lower()
    if side not in {"buy", ""}:
        return False
    status = str(order.get("status") or order.get("state") or "").strip().lower()
    if status in _UNFILLED_BUY_STATES:
        return False
    return True


def _filled_buy_for_record(record: dict, orders: list[dict]) -> dict | None:
    wanted = str(record.get("record_id") or "")
    if not wanted:
        return None
    for order in orders:
        if not _is_filled_buy(order):
            continue
        if _record_id(order) == wanted:
            return order
    return None


def outcome_for_record(record: dict, orders: list[dict], lots: list[dict]) -> dict:
    """Realised exit pnl plus open MTM for the filled buy this record was stamped on.

    The lot is joined by ``entry_lineage.entry_order_id`` and, when that is
    absent, by ``sensor_shadow.record_id``. An open lot with no price is
    counted and does not invent a mark.
    """
    empty = {
        "matched": False,
        "order_id": None,
        "realised_pnl": None,
        "open_mtm": None,
        "open_unpriced": 0,
        "outcome": None,
    }
    buy = _filled_buy_for_record(record, orders)
    if buy is None:
        return empty
    order_id = str(buy.get("id") or buy.get("order_id") or "")
    wanted = str(record.get("record_id") or "")
    realised = 0.0
    saw_exit = False
    for order in orders:
        side = str(order.get("side") or order.get("type") or "").lower()
        if side not in {"sell", "cover"}:
            continue
        part = _sell_pnl_for_entry(order, order_id)
        if part is None:
            continue
        realised += part
        saw_exit = True
    open_mtm = None
    open_unpriced = 0
    for lot in lots:
        if not _lot_matches(lot, order_id, wanted):
            continue
        amount = _finite(lot.get("amount"))
        if amount is None or amount <= 0:
            continue
        marked = _open_mtm(lot)
        if marked is None:
            open_unpriced += 1
            continue
        open_mtm = marked if open_mtm is None else open_mtm + marked
    parts = []
    if saw_exit:
        parts.append(realised)
    if open_mtm is not None:
        parts.append(open_mtm)
    return {
        "matched": True,
        "order_id": order_id or None,
        "realised_pnl": realised if saw_exit else None,
        "open_mtm": open_mtm,
        "open_unpriced": open_unpriced,
        "outcome": sum(parts) if parts else None,
    }


def shadow_from_order(order: dict) -> dict | None:
    """The durable snapshot stored on a filled order, if it has one."""
    if not isinstance(order, dict):
        return None
    shadow = order.get("sensor_shadow") if isinstance(order.get("sensor_shadow"), dict) else None
    if not shadow:
        lineage = order.get("entry_lineage") if isinstance(order.get("entry_lineage"), dict) else {}
        raw = lineage.get("sensor_shadow")
        shadow = raw if isinstance(raw, dict) else None
    if not shadow or not str(shadow.get("record_id") or ""):
        return None
    row = dict(shadow)
    row.setdefault("record_id", shadow.get("record_id"))
    return row


def records_from_orders(orders: list[dict]) -> list[dict]:
    rows = []
    seen: set[str] = set()
    for order in orders:
        if not _is_filled_buy(order):
            continue
        row = shadow_from_order(order)
        if row is None:
            continue
        record_id = str(row.get("record_id") or "")
        if record_id in seen:
            continue
        seen.add(record_id)
        rows.append(row)
    return rows


def merge_records(primary: list[dict], durable: list[dict]) -> list[dict]:
    """One row per record id. The durable order snapshot overwrites the JSONL copy."""
    ordered: list[dict] = []
    index: dict[str, dict] = {}
    for row in primary:
        if not isinstance(row, dict):
            continue
        record_id = str(row.get("record_id") or "")
        if not record_id:
            ordered.append(dict(row))
            continue
        if record_id in index:
            continue
        copy = dict(row)
        index[record_id] = copy
        ordered.append(copy)
    for row in durable:
        if not isinstance(row, dict):
            continue
        record_id = str(row.get("record_id") or "")
        if not record_id:
            continue
        if record_id in index:
            index[record_id].update(row)
            continue
        copy = dict(row)
        index[record_id] = copy
        ordered.append(copy)
    return ordered


def build_report(records: list[dict], orders: list[dict], lots: list[dict] | None = None) -> dict:
    """Per variant: filled buys the variant would have blocked, and their outcome.

    A real buy is a row matched to a filled order. Sensor-triggered rows with
    no fill count once per tenant, symbol, and candle (``unmatched``). Open
    lots without a price are counted once per order and are not given a mark.
    """
    lots = lots or []
    durable = records_from_orders(orders)
    records = merge_records(list(records or []), durable)
    names: list[str] = []
    for record in records:
        for variant in record.get("variants") or []:
            if isinstance(variant, dict) and variant.get("name") and variant["name"] not in names:
                names.append(str(variant["name"]))
    seen_orders: set[str] = set()
    open_lots_without_price = 0
    for record in records:
        outcome = outcome_for_record(record, orders, lots)
        if not outcome["matched"]:
            continue
        order_id = str(outcome.get("order_id") or "")
        if order_id and order_id in seen_orders:
            continue
        if order_id:
            seen_orders.add(order_id)
        open_lots_without_price += int(outcome.get("open_unpriced") or 0)
    variants: dict[str, dict] = {}
    for name in names:
        blocked = []
        real_buys = 0
        unmatched = 0
        seen_unmatched: set[tuple[str, str, str]] = set()
        for record in records:
            row = next(
                (
                    item for item in (record.get("variants") or [])
                    if isinstance(item, dict) and item.get("name") == name
                ),
                None,
            )
            if row is None:
                continue
            outcome = outcome_for_record(record, orders, lots)
            if outcome["matched"]:
                real_buys += 1
            elif (
                record.get("sensor_triggered") is True
                or str(record.get("final_action") or "") == "BUY"
                or str(record.get("real_decision") or "") == "BUY"
            ):
                metrics = record.get("metrics") if isinstance(record.get("metrics"), dict) else {}
                mark = (
                    str(record.get("tenant_id") or ""),
                    str(record.get("symbol") or ""),
                    str(metrics.get("candle_open") or ""),
                )
                if mark not in seen_unmatched:
                    seen_unmatched.add(mark)
                    unmatched += 1
                continue
            else:
                continue
            if not row.get("would_block"):
                continue
            blocked.append({
                "record_id": record.get("record_id"),
                "symbol": record.get("symbol"),
                "tenant_id": record.get("tenant_id"),
                "timestamp": record.get("timestamp"),
                "gate": row.get("gate") or "",
                **outcome,
            })
        realised_vals = [row["realised_pnl"] for row in blocked if row.get("realised_pnl") is not None]
        mtm_vals = [row["open_mtm"] for row in blocked if row.get("open_mtm") is not None]
        outcome_vals = [row["outcome"] for row in blocked if row.get("outcome") is not None]
        variants[name] = {
            "real_buys": real_buys,
            "unmatched": unmatched,
            "would_block": len(blocked),
            "blocked_realised_pnl": sum(realised_vals) if realised_vals else None,
            "blocked_open_mtm": sum(mtm_vals) if mtm_vals else None,
            "blocked_outcome": sum(outcome_vals) if outcome_vals else None,
            "blocked": blocked,
        }
    return {
        "records": len(records),
        "open_lots_without_price": open_lots_without_price,
        "variants": variants,
    }
