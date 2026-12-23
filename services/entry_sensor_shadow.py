"""Observe-only shadow rows for entry_sensor_15m filter variants.

The live decision is computed first. This module writes a record and never
places an order. Records go to logs/entry_sensor_shadow_variants.jsonl
(the same append_jsonl path as the other observe logs) and, when an order
is stamped, onto entry_lineage.sensor_shadow.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from core.tenant_context import resolve_tenant_id
from logger import log

_UNDER_TEST_ENV = "ENTRY_SENSOR_SHADOW_UNDER_TEST"
LOG_FILENAME = "entry_sensor_shadow_variants.jsonl"
OBS_COLLECTION = "obs_entry_sensor_shadow_variants"

_skip_logged_at: dict[tuple[str, str], float] = {}


def reset_for_tests() -> None:
    _skip_logged_at.clear()


def shadow_log_path() -> str:
    from logger import LOG_DIR

    return os.path.join(LOG_DIR, LOG_FILENAME)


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
    }


def _rotate_limits(cfg: dict | None) -> tuple[int, int] | None:
    block = (cfg or {}).get("shadow_variants") if isinstance(cfg, dict) else None
    if not isinstance(block, dict):
        return None
    try:
        max_bytes = int(block.get("max_bytes"))
        keep = int(block.get("keep_lines"))
    except (TypeError, ValueError):
        return None
    if max_bytes <= 0 or keep <= 0:
        return None
    return max_bytes, keep


def write_shadow_record(record: dict, cfg: dict | None) -> None:
    """Append one JSONL row and mirror it. Never raises into the caller."""
    if not isinstance(record, dict) or not _write_allowed():
        return
    path = shadow_log_path()
    try:
        from services.observability_store import append_jsonl, maybe_rotate_jsonl

        limits = _rotate_limits(cfg)
        if limits is not None:
            maybe_rotate_jsonl(path, max_bytes=limits[0], keep_lines=limits[1])
        append_jsonl(path, record)
    except Exception as exc:
        log(f"entry_sensor_15m shadow write failed: {exc}", "WARNING")
        return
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
) -> dict | None:
    """One record, or None when the kill switch is off or the gates were not run."""
    from strategies.entry_sensor_15m import configured_shadow_variants, shadow_variant_rows

    if not configured_shadow_variants(cfg):
        return None
    rows = list(variants) if variants is not None else list(
        shadow_variant_rows(metrics, cfg, rsi_4h, include_rsi=include_rsi)
    )
    if not rows:
        return None
    return {
        "kind": "entry_sensor_15m_shadow",
        "record_id": uuid.uuid4().hex,
        "timestamp": _utc_now(),
        "tenant_id": resolve_tenant_id(tenant_id),
        "symbol": str(symbol or ""),
        "real_decision": "BUY" if triggered else "HOLD",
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


def publish_from_result(
    *,
    symbol: str,
    metrics: dict | None,
    cfg: dict,
    rsi_4h: float | None,
    sensor: Any,
    tenant_id: str | None = None,
) -> dict | None:
    """Record a full evaluate() that reached the gates. None when it did not."""
    if sensor is None or not getattr(sensor, "reached_gates", False):
        return None
    try:
        record = build_shadow_record(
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
        )
    except Exception as exc:
        log(f"entry_sensor_15m shadow record failed {symbol}: {exc}", "WARNING")
        return None
    return publish_shadow_record(record, cfg)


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


def outcome_for_record(record: dict, orders: list[dict], lots: list[dict]) -> dict:
    """Realised exit pnl plus open MTM for the fill this record was stamped on."""
    wanted = str(record.get("record_id") or "")
    buy = None
    for order in orders:
        side = str(order.get("side") or order.get("type") or "").lower()
        if side not in {"buy", ""}:
            continue
        if _record_id(order) == wanted and wanted:
            buy = order
            break
    if buy is None:
        return {
            "matched": False,
            "order_id": None,
            "realised_pnl": None,
            "open_mtm": None,
            "outcome": None,
        }
    order_id = str(buy.get("id") or "")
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
    for lot in lots:
        if _record_id(lot) == wanted:
            open_mtm = _open_mtm(lot)
            break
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
        "outcome": sum(parts) if parts else None,
    }


def build_report(records: list[dict], orders: list[dict], lots: list[dict] | None = None) -> dict:
    """Per variant: buys the variant would have blocked, and their actual outcome."""
    lots = lots or []
    names: list[str] = []
    for record in records:
        for variant in record.get("variants") or []:
            if isinstance(variant, dict) and variant.get("name") and variant["name"] not in names:
                names.append(str(variant["name"]))
    variants: dict[str, dict] = {}
    for name in names:
        blocked = []
        real_buys = 0
        for record in records:
            if str(record.get("real_decision") or "") != "BUY":
                continue
            row = next(
                (
                    item for item in (record.get("variants") or [])
                    if isinstance(item, dict) and item.get("name") == name
                ),
                None,
            )
            if row is None:
                continue
            real_buys += 1
            if not row.get("would_block"):
                continue
            outcome = outcome_for_record(record, orders, lots)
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
            "would_block": len(blocked),
            "blocked_realised_pnl": sum(realised_vals) if realised_vals else None,
            "blocked_open_mtm": sum(mtm_vals) if mtm_vals else None,
            "blocked_outcome": sum(outcome_vals) if outcome_vals else None,
            "blocked": blocked,
        }
    return {
        "records": len(records),
        "variants": variants,
    }
