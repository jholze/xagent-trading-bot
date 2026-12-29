import copy
import json
import os
import threading
import time
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from decimal import Decimal

from core.tenant_context import (
    DEFAULT_TENANT,
    current_tenant_context,
    resolve_tenant_id,
    resolve_tenant_scope,
)
from logger import log
from storage.ledger_router import (
    ORDERS_SCOPE_FILES,
    POSITIONS_SCOPE_FILES,
)
from data_manager import (
    atomic_write_json,
    load_positions_document,
    resolve_ledger_scope,
    save_positions_document,
)

# Basic lock to reduce risk of concurrent modifications (price loop + Flask).
_positions_lock = threading.RLock()
# Serializes ledger reloads without holding ``_positions_lock`` across Mongo.
# The WS exit reader copies RAM under ``_positions_lock`` and must not wait
# for a refresh replay.
_positions_load_lock = threading.Lock()
# Per (tenant, scope) generation. Every in-memory lot write bumps this under
# ``_positions_lock``. A reload applies its Mongo snapshot only when the
# generation is unchanged, so a newer RAM marker, lock, DCA, or sell wins.
#
# Lock order:
# 1. ``_positions_load_lock``
# 2. ``_positions_lock``
# Never take ``_positions_load_lock`` while holding ``_positions_lock``.
# Never start a reload or any Mongo call while holding ``_positions_lock``.
_positions_generation: dict[tuple[str, str], int] = {}

_FLUSH_DEBOUNCE_SEC = 5.0
# One debounce per (tenant, scope). A single process-wide timer cancelled
# the other tenant's pending save (#698). `_flush_timer` / `_pending_flush_key`
# mirror one still-armed timer so existing single-timer assertions keep
# observing the timer they armed.
_flush_timers: dict[tuple[str, str], threading.Timer] = {}
_flush_timer: threading.Timer | None = None
_pending_flush_key: tuple[str, str] | None = None
_flush_timer_lock = threading.RLock()
# Default tenant: one RAM dict for every scope. This is the scope it holds.
_default_ram_scope: str | None = None
_position_stores: dict[tuple[str, str], dict] = {}
_open_counts: dict[tuple[str, str], int] = {}
# Per-thread store key. A process-wide global let the multi-tenant cycle
# redirect an HTTP/MCP write onto another tenant's book (#700).
# default=None: a thread that never activated must not silently use paper.
# Readers resolve tenant_context + the configured scope. A write with no
# thread key and no tenant_context raises.
_active_key_var: ContextVar[tuple[str, str] | None] = ContextVar(
    "positions_active_key",
    default=None,
)
_open_positions_count = 0
positions: dict = {}
# "known" | "unknown" — failed load must not look like an empty book (#318).
_positions_state: dict[tuple[str, str], str] = {}
_positions_unknown_logged: set[tuple[str, str]] = set()
_flush_unknown_logged: set[tuple[str, str]] = set()


def _current_active_key() -> tuple[str, str]:
    """Store key for readers. An unset thread resolves tenant_context + config scope."""
    key = _active_key_var.get()
    if key is None:
        return _resolve_store_key()
    return key


def capture_positions_key_token() -> Token:
    """Remember this thread's key, including unset, so a later reset can restore it."""
    return _active_key_var.set(_active_key_var.get())


def restore_positions_key_token(token: Token) -> None:
    """Put back the key from ``capture_positions_key_token``, including unset."""
    _active_key_var.reset(token)


def __getattr__(name: str):
    """``_active_key`` stays a tuple for readers; the value is context-local."""
    if name == "_active_key":
        return _current_active_key()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve_store_key(
    scope: str | None = None, tenant_id: str | None = None
) -> tuple[str, str]:
    tid = resolve_tenant_id(tenant_id)
    sc = scope if scope is not None else resolve_tenant_scope()
    return (tid, sc)


def _ensure_store(key: tuple[str, str]) -> dict:
    if key not in _position_stores:
        _position_stores[key] = {}
        _open_counts[key] = 0
    return _position_stores[key]


def _active_store() -> dict:
    return _store_for_key(_current_active_key())


def _store_for_key(key: tuple[str, str]) -> dict:
    if key[0] == DEFAULT_TENANT:
        return positions
    return _ensure_store(key)


def _activate(key: tuple[str, str]) -> None:
    """Select the store for this thread only. Does not touch other threads."""
    global _open_positions_count
    key = (str(key[0]), str(key[1]))
    _active_key_var.set(key)
    _open_counts.setdefault(key, 0)
    _open_positions_count = _open_counts[key]


def is_positions_state_unknown(
    tenant_id: str | None = None, scope: str | None = None
) -> bool:
    """True when the last positions load for this tenant/scope failed."""
    return _positions_state.get(_resolve_store_key(scope, tenant_id)) == "unknown"


def _mark_positions_known(key: tuple[str, str]) -> None:
    """The book for ``key`` loaded. Default has one RAM dict, so a new scope
    drops the other default scopes' known flags (they no longer match RAM).
    """
    global _default_ram_scope
    key = (str(key[0]), str(key[1]))
    if key[0] == DEFAULT_TENANT and _default_ram_scope != key[1]:
        for existing in list(_positions_state):
            if existing[0] == DEFAULT_TENANT and existing != key:
                _positions_state.pop(existing, None)
                _positions_unknown_logged.discard(existing)
                _flush_unknown_logged.discard(existing)
        _default_ram_scope = key[1]
    elif key[0] == DEFAULT_TENANT:
        _default_ram_scope = key[1]
    _positions_state[key] = "known"
    _positions_unknown_logged.discard(key)
    _flush_unknown_logged.discard(key)


def _bump_generation_locked(key: tuple[str, str] | None = None) -> None:
    """Record an in-memory lot write. Caller holds ``_positions_lock``."""
    store_key = key or _current_active_key()
    _positions_generation[store_key] = int(_positions_generation.get(store_key, 0)) + 1


def positions_generation(tenant_id: str | None = None, scope: str | None = None) -> int:
    key = _resolve_store_key(scope, tenant_id)
    with _positions_lock:
        return int(_positions_generation.get(key, 0))


def _mark_positions_unknown(key: tuple[str, str], err: BaseException) -> None:
    _positions_state[key] = "unknown"
    if key not in _positions_unknown_logged:
        log(
            f"Positions state unknown ({key[0]}/{key[1]}): {err}",
            "ERROR",
        )
        _positions_unknown_logged.add(key)

DUST_AMOUNT_EPSILON = 1e-12
MIN_OPEN_POSITION_USDT = 1.0
BELOW_VENUE_MINIMUM = "below_venue_minimum"
VENUE_MIN_MERGE_LOSS_EXCEEDED = "venue_min_merge_loss_exceeded"

_CACHE_FIELDS = (
    "strategy_tier",
    "strategy_tier_source",
    "exit_ladder_step",
    "dca_rounds",
    "dca_max_rounds",
    "last_dca_at",
    "last_scheduled_dca_at",
    "dca_total_usdt",
    "dca_recovery_rounds",
    "dca_recovery_max_rounds",
    "last_dca_recovery_at",
    "last_recovery_ref_price",
    "last_sell_signal",
    "rsi_sell_tiers_done",
    "last_cmc_sell_at",
    "recent_high",
    "last_ampel",
    "last_rsi",
    "first_buy_at",
    "entry_source",
    "entry_at",
    "entry_15m_vol_ratio",
    "time_profit_exit_done",
    "hard_partial_stop_done",
    "profit_armed_at",
    "trail_tp_steps",
    "last_trail_tp_at",
    "profit_max_lifetime_done",
    "lock",  # position_lock: no_auto_sell / no_evict (no_dca optional)
    "side",
    "leverage",
    "recent_low",
    "entry_snapshot",
    "entry_lineage",
    "short_recipe",
    "exit_source",
    # #651 F0: survive rebuild/restart (serialize + deserialize + cache overlay).
    "peak_epoch_high",
    "peak_epoch_at",
    "peak_at",
    "v3",
    "venue_min_state",
    "venue_min_brake",
    "venue_min_open_pnl",
    "venue_min_merge_logged",
    # #679: opening fee on a short lot. load_positions overlays only these
    # fields, so a restart would otherwise drop the fee deserialize restored.
    # open_fee_tracked marks a lot opened after #685. It is written in the
    # same flush as the lot, so a crash before the fee field lands still
    # identifies the lot (C5).
    "open_fee_usdt",
    "open_fee_estimated",
    "open_fee_tracked",
)

# #651 K3.4 / F7: one list for the new-entry reset and the cache merge.
# Not cycle-bound (stay as today): last_sell_signal, last_cmc_sell_at,
# last_ampel, last_rsi, lock. Both F7 resets call apply_cycle_field_reset;
# there is no second copy of this list.
CYCLE_FIELDS = (
    "dca_rounds",
    "dca_max_rounds",
    "last_dca_at",
    "last_scheduled_dca_at",
    "dca_total_usdt",
    "dca_recovery_rounds",
    "dca_recovery_max_rounds",
    "last_dca_recovery_at",
    "last_recovery_ref_price",
    "peak_amount",
    "sold_percent",
    "exit_ladder_step",
    "trail_tp_steps",
    "last_trail_tp_at",
    "profit_max_lifetime_done",
    "time_profit_exit_done",
    "profit_armed_at",
    "rsi_sell_tiers_done",
    "exit_source",
    "strategy_tier",
    "strategy_tier_source",
    "entry_snapshot",
    "entry_lineage",
    "entry_source",
    "entry_at",
    "side",
    "short_recipe",
    "entry_15m_vol_ratio",
    "recent_high",
    "first_buy_at",
    "peak_epoch_high",
    "peak_epoch_at",
    "peak_at",
    "v3",
    "leverage",
    "recent_low",
)

_PEAK_STAMP_FIELDS = (
    "recent_high",
    "peak_epoch_high",
    "peak_epoch_at",
    "peak_at",
    "v3",
)

_DCA_FILL_SOURCES = frozenset(
    {"dca", "dca_recovery", "dca_scheduled", "dca_sniper"}
)


def resolve_positions_file(scope):
    if scope not in POSITIONS_SCOPE_FILES:
        raise ValueError(f"Invalid ledger scope: {scope}")
    from data_manager import get_data_file, resolve_data_path

    if scope == "demo":
        return get_data_file("positions.json")
    return resolve_data_path(POSITIONS_SCOPE_FILES[scope])


def position_notional_usdt(pos: dict) -> float:
    amount = float(pos.get("amount", 0) or 0)
    if amount <= 0:
        return 0.0
    for key in ("average_entry", "entry_price", "last_buy_price"):
        entry = float(pos.get(key, 0) or 0)
        if entry > 0:
            return amount * entry
    return 0.0


def has_position_amount(pos: dict) -> bool:
    return float(pos.get("amount", 0) or 0) > DUST_AMOUNT_EPSILON


def is_below_venue_minimum(pos: dict | None) -> bool:
    return str((pos or {}).get("venue_min_state") or "") == BELOW_VENUE_MINIMUM


def is_open_position(pos: dict) -> bool:
    """True when the lot is material (BTC-sized fractions, not token-dust)."""
    if not has_position_amount(pos):
        return False
    if is_below_venue_minimum(pos):
        return False
    notional = position_notional_usdt(pos)
    if notional > 0:
        return notional >= MIN_OPEN_POSITION_USDT
    return True


def _venue_hysteresis() -> float:
    try:
        from core.config import get_bot_config
        from core.simulated_trading import is_dry_run_enhanced

        cfg = get_bot_config()
        raw = cfg.raw if hasattr(cfg, "raw") else {}
        if is_dry_run_enhanced(raw):
            defaults = raw.get("dry_run_defaults") or {}
            if defaults.get("venue_min_hysteresis") is not None:
                return float(defaults["venue_min_hysteresis"])
        risk = raw.get("risk") or {}
        if risk.get("venue_min_hysteresis") is not None:
            return float(risk["venue_min_hysteresis"])
    except Exception:
        pass
    return 0.25


def _log_venue_code(symbol: str, code: str, extra: str = "") -> None:
    from core.tenant_context import resolve_tenant_id
    from logger import log

    tail = f" {extra}" if extra else ""
    log(f"{code} tenant={resolve_tenant_id()} symbol={symbol}{tail}", "WARNING")


def mark_exchange_min_reject(symbol: str, timeframe: str) -> bool:
    """Venue refused a stop or full sell. Enter the below-min state once. No retry."""
    _activate_for_write()
    key = get_key(symbol, timeframe)
    with _positions_lock:
        pos = _ensure_key(_active_store(), key)
        if is_below_venue_minimum(pos):
            return False
        amount = float(pos.get("amount") or 0)
        entry = float(pos.get("average_entry") or 0)
        pos["venue_min_state"] = BELOW_VENUE_MINIMUM
        pos["venue_min_brake"] = True
        pos["venue_min_open_pnl"] = -(amount * entry)
        pos.pop("venue_min_merge_logged", None)
        _recompute_open_count()
        _bump_generation_locked()
    return True


def refresh_venue_min_mark(
    symbol: str,
    timeframe: str,
    *,
    mark: float | None,
    mark_fresh: bool,
) -> str:
    """Set or lift the below-min state from a fresh mark.

    A missing or stale mark leaves the state as it is.
    """
    from execution.gate_adapter import venue_limits_for

    _activate_for_write()
    key = get_key(symbol, timeframe)
    limits = venue_limits_for(symbol)
    min_cost = limits.get("min_cost") if limits.get("known") else None
    transition = "unchanged"
    with _positions_lock:
        pos = _ensure_key(_active_store(), key)
        amount = float(pos.get("amount") or 0)
        if amount <= DUST_AMOUNT_EPSILON:
            return "unchanged"
        if not mark_fresh or mark is None or float(mark) <= 0 or not min_cost:
            return "unchanged"
        entry = float(pos.get("average_entry") or 0)
        value = amount * float(mark)
        open_pnl = (float(mark) - entry) * amount
        floor = float(min_cost)
        if is_below_venue_minimum(pos):
            lift_at = floor * (1.0 + _venue_hysteresis())
            pos["venue_min_open_pnl"] = open_pnl
            if value >= lift_at:
                pos.pop("venue_min_state", None)
                pos.pop("venue_min_merge_logged", None)
                transition = "lifted"
        elif value < floor:
            pos["venue_min_state"] = BELOW_VENUE_MINIMUM
            pos["venue_min_brake"] = True
            pos["venue_min_open_pnl"] = open_pnl
            pos.pop("venue_min_merge_logged", None)
            transition = "set"
        elif pos.get("venue_min_brake"):
            # After a lift or a merge the loss stays in the day figure, once,
            # through this lot's open pnl. A stale mark never reaches here.
            pos["venue_min_open_pnl"] = open_pnl
        _recompute_open_count()
        if transition != "unchanged" or pos.get("venue_min_brake"):
            _bump_generation_locked()
    if transition in ("set", "lifted"):
        _log_venue_code(symbol, BELOW_VENUE_MINIMUM if transition == "set" else "venue_min_lifted")
    return transition


def brake_open_pnl() -> float:
    """Open pnl kept in the daily-loss figure until the lot is flat.

    Measurement only. It does not arm a halt or a daily-loss cap.
    """
    _activate(_resolve_store_key())
    total = 0.0
    with _positions_lock:
        for pos in _active_store().values():
            if not pos.get("venue_min_brake"):
                continue
            if float(pos.get("amount") or 0) <= DUST_AMOUNT_EPSILON:
                continue
            try:
                total += float(pos.get("venue_min_open_pnl") or 0)
            except (TypeError, ValueError):
                continue
    return total


def apply_hard_clear_if_closed(pos: dict) -> bool:
    """Mark a dust remainder sold. Amount and average_entry stay.

    Caller must hold ``_positions_lock``. Returns True when ``sold_percent``
    was set to 1. Already-sold lots return immediately so a later sell does
    not flush the book again.
    """
    if not pos or is_open_position(pos):
        return False
    sold = float(pos.get("sold_percent") or 0)
    if sold >= 1.0:
        return False
    pos["sold_percent"] = 1.0
    return True


def hard_clear_closed_lot(symbol: str, timeframe: str) -> bool:
    """Set sold_percent=1 on a dust remainder. Amount and basis stay.

    Material longs (``is_open_position``) are left untouched.
    """
    _activate_for_write()
    key = get_key(symbol, timeframe)
    store = _active_store()
    cleared = False
    with _positions_lock:
        pos = _ensure_key(store, key)
        cleared = apply_hard_clear_if_closed(pos)
        if cleared:
            _bump_generation_locked()
    if cleared:
        flush_positions(force=True)
    return cleared


def get_active_scope() -> str:
    return _current_active_key()[1]


def _realized_field(value, *, where: str):
    """Position realized total. Explicit None stays None and is logged."""
    if value is None:
        log(f"position realized pnl missing where={where}", "ERROR")
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        log(f"position realized pnl missing where={where}", "ERROR")
        return None


def _deserialize_position(raw: dict) -> dict:
    amount = Decimal(str(raw.get("amount", 0)))
    peak = float(raw.get("peak_amount", 0) or 0)
    if peak <= 0 and float(amount) > 0:
        sold = float(raw.get("sold_percent", 0) or 0)
        if 0 < sold < 1:
            peak = float(amount) / (1.0 - sold)
        else:
            peak = float(amount)
    out = {
        "amount": amount,
        "peak_amount": peak,
        "sold_percent": float(raw.get("sold_percent", 0)),
        "average_entry": float(raw.get("average_entry", raw.get("entry_price", 0))),
        "realized_pnl": (
            0.0
            if "realized_pnl" not in raw
            else _realized_field(raw.get("realized_pnl"), where="positions_deserialize")
        ),
        "last_buy_price": float(raw.get("last_buy_price", 0)),
        "last_ampel": raw.get("last_ampel", "🟡"),
        "last_rsi": float(raw.get("last_rsi", 45.0)),
        "last_action": raw.get("last_action"),
        "last_trade_at": raw.get("last_trade_at"),
        "last_trade_type": raw.get("last_trade_type"),
        "rsi_sell_tiers_done": dict(raw.get("rsi_sell_tiers_done") or {}),
        "last_cmc_sell_at": raw.get("last_cmc_sell_at"),
        "recent_high": float(raw.get("recent_high", 0)),
        "strategy_tier": raw.get("strategy_tier"),
        "strategy_tier_source": raw.get("strategy_tier_source"),
        "exit_ladder_step": int(raw.get("exit_ladder_step", 0) or 0),
        "dca_rounds": int(raw.get("dca_rounds", 0) or 0),
        "dca_max_rounds": int(raw.get("dca_max_rounds", 0) or 0),
        "last_dca_at": raw.get("last_dca_at"),
        "last_scheduled_dca_at": raw.get("last_scheduled_dca_at"),
        "dca_total_usdt": float(raw.get("dca_total_usdt", 0) or 0),
        "dca_recovery_rounds": int(raw.get("dca_recovery_rounds", 0) or 0),
        "dca_recovery_max_rounds": int(raw.get("dca_recovery_max_rounds", 0) or 0),
        "last_dca_recovery_at": raw.get("last_dca_recovery_at"),
        "last_recovery_ref_price": float(raw.get("last_recovery_ref_price", 0) or 0),
        "last_sell_signal": raw.get("last_sell_signal"),
        "first_buy_at": raw.get("first_buy_at"),
        "entry_source": raw.get("entry_source"),
        "entry_at": raw.get("entry_at"),
        "entry_15m_vol_ratio": float(raw.get("entry_15m_vol_ratio", 0) or 0),
        "time_profit_exit_done": bool(raw.get("time_profit_exit_done", False)),
        "hard_partial_stop_done": bool(raw.get("hard_partial_stop_done", False)),
        "profit_armed_at": raw.get("profit_armed_at"),
        "trail_tp_steps": int(raw.get("trail_tp_steps", 0) or 0),
        "last_trail_tp_at": raw.get("last_trail_tp_at"),
        "profit_max_lifetime_done": bool(raw.get("profit_max_lifetime_done", False)),
        "lock": dict(raw["lock"]) if isinstance(raw.get("lock"), dict) else None,
        "side": str(raw.get("side") or "long").strip().lower() or "long",
        "leverage": float(raw.get("leverage") or 0) or None,
        "recent_low": float(raw["recent_low"]) if raw.get("recent_low") not in (None, "") else None,
        "peak_epoch_high": (
            float(raw["peak_epoch_high"])
            if raw.get("peak_epoch_high") not in (None, "")
            else None
        ),
        "peak_epoch_at": raw.get("peak_epoch_at"),
        "peak_at": raw.get("peak_at"),
        "v3": bool(raw.get("v3")),
    }
    if raw.get("short_recipe"):
        out["short_recipe"] = raw.get("short_recipe")
    if raw.get("exit_source"):
        out["exit_source"] = raw.get("exit_source")
    if "entry_snapshot" in raw:
        snap = raw["entry_snapshot"]
        out["entry_snapshot"] = dict(snap) if isinstance(snap, dict) else snap
    if "entry_lineage" in raw and isinstance(raw.get("entry_lineage"), dict):
        out["entry_lineage"] = dict(raw["entry_lineage"])
    if raw.get("basis_fee_estimated"):
        out["basis_fee_estimated"] = True
    if raw.get("open_fee_usdt") not in (None, ""):
        try:
            out["open_fee_usdt"] = float(raw.get("open_fee_usdt") or 0)
        except (TypeError, ValueError):
            out["open_fee_usdt"] = 0.0
    if raw.get("open_fee_estimated"):
        out["open_fee_estimated"] = True
    if raw.get("open_fee_tracked"):
        out["open_fee_tracked"] = True
    if raw.get("venue_min_state"):
        out["venue_min_state"] = raw.get("venue_min_state")
    if raw.get("venue_min_brake"):
        out["venue_min_brake"] = True
    if raw.get("venue_min_open_pnl") is not None:
        try:
            out["venue_min_open_pnl"] = float(raw.get("venue_min_open_pnl") or 0)
        except (TypeError, ValueError):
            pass
    if raw.get("venue_min_merge_logged"):
        out["venue_min_merge_logged"] = True
    return out


def _position_persistable(p: dict) -> bool:
    """Skip empty init_position shells; keep lots with size or trade history."""
    if has_position_amount(p):
        return True
    if p.get("first_buy_at") or p.get("last_action"):
        return True
    if "realized_pnl" in p and p.get("realized_pnl") is None:
        log("position realized pnl missing where=positions_persistable", "ERROR")
        return True
    if float(p.get("realized_pnl", 0) or 0) != 0:
        return True
    return False


def _serialize_positions(store: dict | None = None, scope: str | None = None) -> dict:
    if store is None:
        store = _active_store()
    ledger_scope = scope if scope is not None else _current_active_key()[1]
    data = {"positions": {}, "ledger_scope": ledger_scope}
    for tf, p in store.items():
        if not _position_persistable(p):
            continue
        data["positions"][tf] = {
            "amount": float(p["amount"]),
            "peak_amount": float(p.get("peak_amount", 0) or 0),
            "sold_percent": p["sold_percent"],
            "average_entry": float(p.get("average_entry", p.get("entry_price", 0))),
            "realized_pnl": (
                0.0
                if "realized_pnl" not in p
                else _realized_field(p.get("realized_pnl"), where="positions_serialize")
            ),
            "last_buy_price": p["last_buy_price"],
            "last_ampel": p.get("last_ampel", "🟡"),
            "last_rsi": p.get("last_rsi", 45.0),
            "last_action": p.get("last_action"),
            "last_trade_at": p.get("last_trade_at"),
            "last_trade_type": p.get("last_trade_type"),
            "rsi_sell_tiers_done": dict(p.get("rsi_sell_tiers_done") or {}),
            "last_cmc_sell_at": p.get("last_cmc_sell_at"),
            "recent_high": float(p.get("recent_high", 0)),
            "strategy_tier": p.get("strategy_tier"),
            "strategy_tier_source": p.get("strategy_tier_source"),
            "exit_ladder_step": int(p.get("exit_ladder_step", 0) or 0),
            "dca_rounds": int(p.get("dca_rounds", 0) or 0),
            "dca_max_rounds": int(p.get("dca_max_rounds", 0) or 0),
            "last_dca_at": p.get("last_dca_at"),
            "last_scheduled_dca_at": p.get("last_scheduled_dca_at"),
            "dca_total_usdt": float(p.get("dca_total_usdt", 0) or 0),
            "dca_recovery_rounds": int(p.get("dca_recovery_rounds", 0) or 0),
            "dca_recovery_max_rounds": int(p.get("dca_recovery_max_rounds", 0) or 0),
            "last_dca_recovery_at": p.get("last_dca_recovery_at"),
            "last_recovery_ref_price": float(p.get("last_recovery_ref_price", 0) or 0),
            "last_sell_signal": p.get("last_sell_signal"),
            "first_buy_at": p.get("first_buy_at"),
            "entry_source": p.get("entry_source"),
            "entry_at": p.get("entry_at"),
            "entry_15m_vol_ratio": p.get("entry_15m_vol_ratio"),
            "time_profit_exit_done": bool(p.get("time_profit_exit_done", False)),
            "hard_partial_stop_done": bool(p.get("hard_partial_stop_done", False)),
            "profit_armed_at": p.get("profit_armed_at"),
            "trail_tp_steps": int(p.get("trail_tp_steps", 0) or 0),
            "last_trail_tp_at": p.get("last_trail_tp_at"),
            "profit_max_lifetime_done": bool(p.get("profit_max_lifetime_done", False)),
            "peak_epoch_high": p.get("peak_epoch_high"),
            "peak_epoch_at": p.get("peak_epoch_at"),
            "peak_at": p.get("peak_at"),
            "v3": bool(p.get("v3")),
        }
        lock = p.get("lock")
        if isinstance(lock, dict) and lock:
            data["positions"][tf]["lock"] = dict(lock)
        side = str(p.get("side") or "long").strip().lower()
        if side == "short":
            data["positions"][tf]["side"] = "short"
        lev = p.get("leverage")
        if lev:
            data["positions"][tf]["leverage"] = float(lev)
        if p.get("recent_low"):
            data["positions"][tf]["recent_low"] = float(p["recent_low"])
        if p.get("short_recipe"):
            data["positions"][tf]["short_recipe"] = p.get("short_recipe")
        if p.get("exit_source"):
            data["positions"][tf]["exit_source"] = p.get("exit_source")
        if "entry_snapshot" in p:
            snap = p["entry_snapshot"]
            data["positions"][tf]["entry_snapshot"] = (
                dict(snap) if isinstance(snap, dict) else snap
            )
        if isinstance(p.get("entry_lineage"), dict):
            data["positions"][tf]["entry_lineage"] = dict(p["entry_lineage"])
        if p.get("basis_fee_estimated"):
            # Rebuilt by the replay. Not a _CACHE_FIELDS overlay.
            data["positions"][tf]["basis_fee_estimated"] = True
        try:
            open_fee = float(p.get("open_fee_usdt") or 0)
        except (TypeError, ValueError):
            open_fee = 0.0
        if open_fee:
            data["positions"][tf]["open_fee_usdt"] = open_fee
        if p.get("open_fee_estimated"):
            data["positions"][tf]["open_fee_estimated"] = True
        if p.get("open_fee_tracked"):
            data["positions"][tf]["open_fee_tracked"] = True
        if p.get("venue_min_state"):
            data["positions"][tf]["venue_min_state"] = p.get("venue_min_state")
        if p.get("venue_min_brake"):
            data["positions"][tf]["venue_min_brake"] = True
        if p.get("venue_min_open_pnl") is not None:
            data["positions"][tf]["venue_min_open_pnl"] = float(p.get("venue_min_open_pnl") or 0)
        if p.get("venue_min_merge_logged"):
            data["positions"][tf]["venue_min_merge_logged"] = True
    return data


def _recompute_open_count() -> None:
    """Recompute open-position counter; caller must hold _positions_lock."""
    global _open_positions_count
    key = _current_active_key()
    store = _store_for_key(key)
    count = sum(1 for p in store.values() if is_open_position(p))
    _open_counts[key] = count
    _open_positions_count = count


_DCA_ORDER_PRIORITY_FIELDS = (
    "dca_rounds",
    "dca_recovery_rounds",
    "last_dca_at",
    "last_dca_recovery_at",
    "dca_total_usdt",
)


def _ledger_utc(value):
    """Aware UTC via ledger_datetime_utc. Never a fixed offset."""
    from core.time_utils import ledger_datetime_utc

    return ledger_datetime_utc(value)


def _opening_window(snap: dict) -> tuple[object, object]:
    """created, filled of the buy that opened the replay cycle.

    filled missing → created (same fallback as replay trade_ts).
    """
    created = snap.get("cycle_open_created")
    filled = snap.get("cycle_open_filled") or created
    return created, filled


_K3_WARN_LAST: dict[tuple[str, str], str] = {}
_K3_WARN_LOCK = threading.Lock()


def reset_k3_warning_state_for_tests() -> None:
    """Drop de-duplicated k3 warning memory (pytest isolation)."""
    with _K3_WARN_LOCK:
        _K3_WARN_LAST.clear()


def _log_k3_warning_once(tenant_id: str, lot_key: str, warn: str | None) -> None:
    """Log a k3 WARNING once per tenant/lot until the warning text changes."""
    key = (str(tenant_id or ""), str(lot_key or ""))
    with _K3_WARN_LOCK:
        previous = _K3_WARN_LAST.get(key)
        if not warn:
            _K3_WARN_LAST.pop(key, None)
            should_log = False
        elif previous == warn:
            should_log = False
        else:
            _K3_WARN_LAST[key] = warn
            should_log = True
    if should_log:
        log(warn, "WARNING")


def k3_cycle_status(
    snap: dict,
    cached: dict,
    *,
    lot_key: str = "",
    tenant_id: str | None = None,
) -> tuple[bool, str | None]:
    """One-sided cycle change (#651 K3.1).

    True only when the cache ``first_buy_at`` is before the opening order's
    ``created``. Cache newer than the replay window is not a change (WARNING,
    #656). No opening order or an unparseable time: no change, WARNING.
    Both sides go through ``ledger_datetime_utc`` (aware UTC).
    """
    cached = cached or {}
    if not cached:
        return False, None
    created_raw, filled_raw = _opening_window(snap or {})
    cache_raw = cached.get("first_buy_at")
    tid = tenant_id or ""
    amounts = (
        f"tenant={tid} symbol={lot_key} "
        f"cache_first_buy_at={cache_raw} window=[{created_raw},{filled_raw}] "
        f"replay_amount={ (snap or {}).get('amount') } cache_amount={cached.get('amount')}"
    )
    if not created_raw:
        if cache_raw:
            return False, f"k3 no opening order ({amounts})"
        return False, None
    created = _ledger_utc(created_raw)
    filled = _ledger_utc(filled_raw) if filled_raw else created
    cache_dt = _ledger_utc(cache_raw) if cache_raw else None
    if created is None or (cache_raw and cache_dt is None):
        return False, f"k3 unparseable time ({amounts})"
    if cache_dt is None:
        return False, None
    if cache_dt < created:
        return True, None
    if filled is not None and cache_dt > filled:
        return False, (
            f"k3 cache newer than replay (#656) ({amounts})"
        )
    return False, None


def _cached_dca_time_before_open(cached_value, snap: dict) -> bool:
    """K3.3b: cached DCA timestamp is from before this cycle's opening order."""
    if cached_value in (None, ""):
        return False
    created_raw, _filled = _opening_window(snap or {})
    if not created_raw:
        return False
    created = _ledger_utc(created_raw)
    cached_dt = _ledger_utc(cached_value)
    if created is None or cached_dt is None:
        return False
    return cached_dt < created


def _replay_stamp_newer(snap: dict, cached: dict) -> bool:
    """True when a new fill moved the replay epoch past the cached stamp.

    A legacy cache with no ``peak_epoch_at`` is not newer: F6 owns that lot,
    and replaying known fills must not replace ``recent_high``.
    """
    snap_at = _ledger_utc((snap or {}).get("peak_epoch_at"))
    cache_at = _ledger_utc((cached or {}).get("peak_epoch_at"))
    if snap_at is None or cache_at is None:
        return False
    return snap_at > cache_at


def _merged_dca_round(order_val, cached_val, snap: dict, cached: dict, field: str = "dca_rounds") -> int:
    """DCA counter after an orders+cache merge (#651 K3.3c).

    Parsed times, K3.1 rule — never a string compare. On a cycle change, or
    when the matching cached DCA time is from before the opening order
    (K3.3b), the order count wins, including 0. Otherwise max(order, cache)
    so an unreplayed fill in the same cycle is kept (#640).
    """
    order_n = int(order_val or 0)
    cache_n = int(cached_val or 0)
    changed, _warn = k3_cycle_status(snap, cached)
    if changed:
        return order_n
    time_field = "last_dca_recovery_at" if field == "dca_recovery_rounds" else "last_dca_at"
    if _cached_dca_time_before_open((cached or {}).get(time_field), snap):
        return order_n
    cache_open = _ledger_utc((cached or {}).get("first_buy_at"))
    if (snap or {}).get("first_buy_at") and cache_open is None and not (cached or {}).get("first_buy_at"):
        return order_n
    return max(order_n, cache_n)


def _cached_lot_stays_flat(cached: dict) -> bool:
    """True when the stored cache already closed this key (#584).

    Field-only overlays that omit ``amount`` still take size from the order
    replay. A stored amount that is not an open position stays flat.
    """
    if not cached or "amount" not in cached:
        return False
    return not is_open_position(cached)


def derive_positions_from_orders_and_cache(
    order_snap: dict,
    cache_doc: dict,
    *,
    tenant_id: str | None = None,
) -> dict:
    """Derive amounts from orders; merge cache fields; keep material cache-only lots."""
    from core.tenant_context import DEFAULT_TENANT, resolve_tenant_id

    tid = resolve_tenant_id(tenant_id)
    merged = {}
    cache_positions = cache_doc.get("positions", {}) or {}
    for key, snap in order_snap.items():
        cached = cache_positions.get(key) or {}
        cycle_change, warn = k3_cycle_status(
            snap, cached, lot_key=str(key), tenant_id=tid
        )
        _log_k3_warning_once(tid, str(key), warn)
        # K3.2: a flat/dust cache lot stays only when this is still its cycle.
        if key in cache_positions and _cached_lot_stays_flat(cached) and not cycle_change:
            kept = dict(cached)
            # N11: cache amount 0 + replay dust takes replay amount and basis.
            # The rest of the cached lot stays. A cached dust amount > 0 still
            # wins whole. A material replay lot against a zero cache stays flat.
            cache_amt = float(cached.get("amount") or 0)
            if (
                cache_amt <= DUST_AMOUNT_EPSILON
                and has_position_amount(snap)
                and not is_open_position(snap)
            ):
                kept["amount"] = snap.get("amount")
                kept["average_entry"] = snap.get("average_entry")
            merged[key] = kept
            continue
        pos = dict(snap)
        replay_newer = _replay_stamp_newer(snap, cached)
        legacy_no_epoch = bool(cached) and not cached.get("peak_epoch_at") and not cycle_change and not replay_newer
        for field in _CACHE_FIELDS:
            if field in _DCA_ORDER_PRIORITY_FIELDS:
                continue
            if cycle_change and field in CYCLE_FIELDS:
                continue
            if replay_newer and field in _PEAK_STAMP_FIELDS:
                continue
            if field in cached and cached[field] is not None:
                pos[field] = cached[field]
        if legacy_no_epoch:
            # Replay of known fills must not invent an epoch on a legacy lot
            # (F6 re-anchors those). Keep the cached peak.
            for field in ("peak_epoch_high", "peak_epoch_at", "peak_at", "v3"):
                if cached.get(field) is None:
                    pos.pop(field, None)
            if cached.get("recent_high") is not None:
                pos["recent_high"] = cached["recent_high"]
        for field in _DCA_ORDER_PRIORITY_FIELDS:
            order_val = snap.get(field)
            cached_val = cached.get(field)
            if cycle_change:
                # K3.3: order value wins, including None.
                pos[field] = order_val
                continue
            if field in ("dca_rounds", "dca_recovery_rounds"):
                # Current open cycle wins. A previous cycle's cached count
                # must not stick to a lot that was fully closed and reopened
                # (#640). Same cycle still keeps the higher of order vs cache
                # so an unreplayed fill is not dropped, unless K3.3b/K3.3c.
                best = _merged_dca_round(order_val, cached_val, snap, cached, field)
                if best > 0 or cached_val is not None or order_val is not None:
                    pos[field] = best
            elif field in ("last_dca_at", "last_dca_recovery_at") and _cached_dca_time_before_open(
                cached_val, snap
            ):
                # K3.3b: older-cycle DCA time, None from orders included.
                pos[field] = order_val
            elif order_val is not None:
                pos[field] = order_val
            elif cached_val is not None:
                pos[field] = cached_val
        from strategies.exit_ladder import reconcile_exit_ladder_step

        reconcile_exit_ladder_step(pos)
        merged[key] = pos

    from data_manager import get_config
    from core.simulated_trading import uses_order_ledger_cash

    # Demo/mongo: orders replay cash — cache-only lots inflate NAV without reducing cash.
    if not uses_order_ledger_cash(get_config()):
        for key, cached in cache_positions.items():
            if key in merged:
                continue
            raw = dict(cached)
            if not is_open_position(raw):
                continue
            merged[key] = raw
    return merged


def prune_orphan_position_cache(
    order_snap: dict,
    cache_doc: dict,
) -> tuple[dict, list[str]]:
    """Remove position-cache keys with no matching order lot (order-ledger cash mode)."""
    from data_manager import get_config
    from core.simulated_trading import uses_order_ledger_cash

    if not uses_order_ledger_cash(get_config()):
        return cache_doc, []
    positions = dict(cache_doc.get("positions") or {})
    orphans = sorted(k for k in positions if k not in order_snap)
    if not orphans:
        return cache_doc, []
    for key in orphans:
        positions.pop(key, None)
    pruned = dict(cache_doc)
    pruned["positions"] = positions
    return pruned, orphans


def _merge_cache_fields(order_snap: dict, cache_doc: dict) -> dict:
    return derive_positions_from_orders_and_cache(order_snap, cache_doc)


def apply_positions_snapshot(snapshot: dict, scope: str = None) -> None:
    key = _resolve_store_key(scope)
    _activate(key)
    store = _active_store()
    with _positions_lock:
        store.clear()
        for pos_key, raw in snapshot.items():
            store[pos_key] = _deserialize_position(raw)
        _recompute_open_count()
        # Rebuild is the production load for the default book. Without this
        # flag, shutdown never flushes that book.
        _mark_positions_known(key)
        _bump_generation_locked(key)


def load_positions(scope: str = None, tenant_id: str | None = None):
    """Load positions: amounts from orders (source of truth), cache fields from ledger doc."""
    from services.ledger_sync import _build_positions_snapshot_from_orders
    from storage.errors import LedgerUnavailable

    key = _resolve_store_key(scope, tenant_id)
    target = key[1]
    _activate(key)
    store = _active_store()
    # Mongo and order replay stay outside ``_positions_lock``. The exit WS
    # thread copies lots under that lock; holding it across the reload made
    # fresh Gate frames wait until the refresh finished, then fail the
    # stale-tick guard on a timestamp that was current when the frame arrived.
    with _positions_load_lock:
        # A write that lands during the Mongo read bumps generation and the
        # stale snapshot is discarded. Retry a bounded number of times so RAM
        # converges after that write. Reads do not bump, so a concurrent
        # get_position cannot cancel the reload.
        snapshot: dict = {}
        with _positions_lock:
            initial_generation = int(_positions_generation.get(key, 0))
        for _attempt in range(3):
            loaded: dict | None = None
            load_error: Exception | None = None
            unavailable: LedgerUnavailable | None = None
            try:
                order_snap = _build_positions_snapshot_from_orders(target, tenant_id=key[0])
                cache_doc = load_positions_document(target, tenant_id=key[0])
                merged = derive_positions_from_orders_and_cache(
                    order_snap, cache_doc, tenant_id=key[0]
                )
                loaded = {
                    pos_key: _deserialize_position(raw) for pos_key, raw in merged.items()
                }
            except LedgerUnavailable as e:
                unavailable = e
            except Exception as e:
                load_error = e
                log(f"Failed to load positions ({target}): {e}", "ERROR")
            with _positions_lock:
                current_generation = int(_positions_generation.get(key, 0))
                if current_generation != initial_generation:
                    log(
                        f"positions reload discarded tenant={key[0]} scope={key[1]} "
                        f"generation {initial_generation}->{current_generation}",
                        "WARNING",
                    )
                    snapshot = {k: dict(v) for k, v in store.items()}
                    # A real write won. Retrying the same stale snapshot must
                    # not overwrite it. Retry only re-reads; apply stays blocked
                    # while RAM is newer than the reload start.
                    continue
                if unavailable is not None:
                    _mark_positions_unknown(key, unavailable)
                elif load_error is not None:
                    _mark_positions_unknown(key, load_error)
                elif loaded is not None:
                    store.clear()
                    store.update(loaded)
                    _recompute_open_count()
                    _mark_positions_known(key)
                snapshot = {k: dict(v) for k, v in store.items()}
                return snapshot
        return snapshot


def bootstrap_positions(scope: str = None, tenant_id: str | None = None) -> None:
    """Explicit startup load (not at import time)."""
    load_positions(scope=scope, tenant_id=tenant_id)


def activate_tenant_positions(
    *,
    scope: str | None = None,
    tenant_id: str | None = None,
) -> None:
    """Switch in-memory store to the active tenant before cycle / command reads.

    Satellite tenants always reload from the order ledger so RAM cannot drift from
    Mongo (out-of-process fills, missed first bootstrap, empty shell store).
    """
    key = _resolve_store_key(scope, tenant_id)
    _activate(key)
    if key[0] == DEFAULT_TENANT:
        return
    bootstrap_positions(scope=key[1], tenant_id=key[0])


def clear_positions_memory(tenant_id: str | None = None, scope: str | None = None) -> None:
    """Reset in-memory positions and the open-position counter (tests / scope prep)."""
    key = _resolve_store_key(scope, tenant_id)
    _activate(key)
    store = _active_store()
    with _positions_lock:
        store.clear()
        _recompute_open_count()
        _bump_generation_locked(key)
        _positions_state.pop(key, None)
        _positions_unknown_logged.discard(key)
        _flush_unknown_logged.discard(key)


def reset_all_position_stores_for_tests() -> None:
    """Drop every tenant/scope in-memory book (pytest workers)."""
    global _open_positions_count, _default_ram_scope
    _default_ram_scope = None
    _cancel_flush_timer()
    with _positions_lock:
        positions.clear()
        _position_stores.clear()
        _open_counts.clear()
        _positions_state.clear()
        _positions_unknown_logged.clear()
        _flush_unknown_logged.clear()
        _active_key_var.set((DEFAULT_TENANT, "paper"))
        _open_positions_count = 0
    reset_k3_warning_state_for_tests()
    try:
        from services.ledger_sync import reset_replay_snapshot_cache_for_tests

        reset_replay_snapshot_cache_for_tests()
    except Exception as exc:
        log(f"replay snapshot cache reset failed: {exc}", "WARNING")


def _retarget_flush_mirror() -> None:
    """Point the single-timer mirror at a timer that is still armed.

    Caller holds ``_flush_timer_lock``.
    """
    global _flush_timer, _pending_flush_key
    if (
        _pending_flush_key in _flush_timers
        and _flush_timer is _flush_timers.get(_pending_flush_key)
    ):
        return
    if _pending_flush_key in _flush_timers:
        _flush_timer = _flush_timers[_pending_flush_key]
        return
    if not _flush_timers:
        _flush_timer = None
        _pending_flush_key = None
        return
    key, timer = next(iter(_flush_timers.items()))
    _pending_flush_key = key
    _flush_timer = timer


def _cancel_flush_timer() -> None:
    """Drop every debounce timer. Used by test reset, not by a tenant save."""
    global _flush_timer, _pending_flush_key
    with _flush_timer_lock:
        timers = list(_flush_timers.values())
        if _flush_timer is not None and _flush_timer not in timers:
            timers.append(_flush_timer)
        for timer in timers:
            timer.cancel()
        _flush_timers.clear()
        _flush_timer = None
        _pending_flush_key = None


def _cancel_flush_timer_if_key(key: tuple[str, str]) -> None:
    """Cancel the debounce only when this save persists that same key.

    A timer for a book this call does not write keeps running. Cancelling it
    dropped the last ≤5s of peak and marker updates on shutdown.
    """
    global _flush_timer, _pending_flush_key
    with _flush_timer_lock:
        timer = _flush_timers.pop(key, None)
        if timer is None and _pending_flush_key == key:
            timer = _flush_timer
        if timer is not None:
            timer.cancel()
        if _pending_flush_key == key:
            _flush_timer = None
            _pending_flush_key = None
        _retarget_flush_mirror()


def _drop_flush_timer_if_current(key: tuple[str, str], fn) -> None:
    """Forget ``key``'s timer when the firing callback is still the armed one."""
    global _flush_timer, _pending_flush_key
    with _flush_timer_lock:
        current = _flush_timers.get(key)
        if current is None or getattr(current, "function", None) is not fn:
            return
        _flush_timers.pop(key, None)
        if _pending_flush_key == key:
            _flush_timer = None
            _pending_flush_key = None
        _retarget_flush_mirror()


def _preserve_locks_from_existing_doc(payload: dict, existing: dict | None) -> dict:
    """Keep active locks from Mongo when in-memory serialize omitted them.

    Ops can set lock out-of-process; a stale bot flush must not wipe it.
    An explicit unlock (lock key present, including enabled=false) is SoT and
    must not be restored from the previous Mongo doc.
    """
    if not isinstance(payload, dict) or not isinstance(existing, dict):
        return payload
    pos_out = payload.get("positions")
    pos_old = existing.get("positions")
    if not isinstance(pos_out, dict) or not isinstance(pos_old, dict):
        return payload
    for key, row in pos_out.items():
        if not isinstance(row, dict):
            continue
        if "lock" in row:
            continue
        old_lock = (pos_old.get(key) or {}).get("lock") if isinstance(pos_old.get(key), dict) else None
        if isinstance(old_lock, dict) and old_lock.get("enabled", True):
            row["lock"] = dict(old_lock)
    return payload


def _flush_refused_unknown(key: tuple[str, str]) -> bool:
    if _positions_state.get(key) != "unknown":
        return False
    if key not in _flush_unknown_logged:
        log(
            f"flush_positions refused: positions state unknown ({key[0]}/{key[1]})",
            "ERROR",
        )
        _flush_unknown_logged.add(key)
    return True


def _require_write_key(
    scope: str | None = None, tenant_id: str | None = None
) -> tuple[str, str]:
    """Resolve a write. Raise when this thread has no key and no tenant_context.

    An explicit ``tenant_id`` (shutdown of one known book) is enough on its
    own. A set thread key is enough. ``tenant_context`` is enough. A bare
    scope is not: that used to call ``resolve_tenant_id()`` and land on the
    default book.
    """
    explicit = _active_key_var.get()
    if tenant_id is not None:
        if scope:
            target = scope
        elif explicit is not None:
            target = explicit[1]
        else:
            target = resolve_tenant_scope()
        return (resolve_tenant_id(tenant_id), target)
    if explicit is not None:
        return (explicit[0], scope or explicit[1])
    if current_tenant_context() is not None:
        return _resolve_store_key(scope)
    raise RuntimeError("positions_key_missing")


def _activate_for_write() -> tuple[str, str]:
    """Activate the store for an in-memory write, or raise.

    Context still wins, matching ``_resolve_store_key``. The raise replaces
    the old fallback to the default tenant when both the thread key and
    ``tenant_context`` are missing.
    """
    if current_tenant_context() is None and _active_key_var.get() is None:
        raise RuntimeError("positions_key_missing")
    key = _resolve_store_key()
    _activate(key)
    return key


def _write_target(scope: str | None, tenant_id: str | None) -> tuple[str, str]:
    """Explicit tenant, this thread's key, or tenant_context. Otherwise raise."""
    return _require_write_key(scope, tenant_id)


def _do_save_positions(scope: str, *, tenant_id: str | None = None) -> None:
    """Persist one tenant's book. The store is the explicit key, not a global."""
    from bus.locks import ledger_lock
    from storage.errors import LedgerUnavailable

    tid, target = _write_target(scope, tenant_id)
    store_key = (tid, target)
    if _flush_refused_unknown(store_key):
        return
    try:
        with ledger_lock(target, tenant_id=tid):
            with _positions_lock:
                payload = _serialize_positions(_store_for_key(store_key), target)
                payload["ledger_scope"] = target
            _write_store_document(store_key, target, tid, payload)
    except LedgerUnavailable as e:
        log(f"flush aborted, ledger unavailable ({target}): {e}", "ERROR")


def _write_store_document(
    store_key: tuple[str, str], target: str, tid: str, payload: dict
) -> None:
    """Save a payload copied under ``_positions_lock``. Mongo runs unlocked."""
    from storage.errors import LedgerUnavailable

    try:
        try:
            existing = load_positions_document(target, tenant_id=tid)
            payload = _preserve_locks_from_existing_doc(payload, existing)
        except LedgerUnavailable as e:
            log(f"flush aborted, positions unread ({target}): {e}", "ERROR")
            with _positions_lock:
                _mark_positions_unknown(store_key, e)
            return
        except Exception as e:
            log(f"lock preserve on save skip ({target}): {e}", "DEBUG")
        if not save_positions_document(payload, target, tenant_id=tid):
            log(f"Failed to save positions ({target})", "ERROR")
    except Exception as e:
        log(f"Failed to save positions ({target}): {e}", "ERROR")


def _shutdown_flush_keys() -> list[tuple[str, str]]:
    """Books a shutdown flush may write.

    Satellite tenants have a store per scope, so every known key is written.
    The default tenant has one RAM dict. Only the scope that dict currently
    holds is written; the other default scopes are not.
    """
    keys: list[tuple[str, str]] = []
    ram_key = (DEFAULT_TENANT, _default_ram_scope) if _default_ram_scope else None
    for key, state in list(_positions_state.items()):
        if state != "known":
            continue
        if key[0] == DEFAULT_TENANT:
            if ram_key is not None and key == ram_key:
                keys.append(key)
            continue
        keys.append(key)
    return keys


def flush_known_position_stores() -> None:
    """Persist each loaded book. Does not use this thread's key.

    A debounced save whose key is not in that set is left armed. Cancelling
    it discarded the write. A debounced save we are about to persist is
    cancelled so the timer cannot write it again.
    """
    keys = _shutdown_flush_keys()
    for key in keys:
        _cancel_flush_timer_if_key(key)
        _do_save_positions(key[1], tenant_id=key[0])


def flush_positions(scope: str = None, *, force: bool = False) -> None:
    """Persist positions; debounced unless force=True (trade/shutdown).

    Each (tenant, scope) has its own debounce. Scheduling or force-flushing
    one book does not cancel another book's timer. Shutdown still walks every
    known book (``flush_known_position_stores``), not this thread's key.
    """
    global _flush_timer, _pending_flush_key
    pinned_tenant, target = _write_target(scope, None)
    pinned = (pinned_tenant, target)
    if _flush_refused_unknown(pinned):
        return
    if force:
        _cancel_flush_timer_if_key(pinned)
        _do_save_positions(target, tenant_id=pinned_tenant)
        return

    def _delayed():
        _drop_flush_timer_if_current(pinned, _delayed)
        # The default book is one dict. After a scope switch the closure
        # would write the new scope's rows into the old scope's document.
        if pinned_tenant == DEFAULT_TENANT and _default_ram_scope not in (None, target):
            return
        _do_save_positions(target, tenant_id=pinned_tenant)

    with _flush_timer_lock:
        old = _flush_timers.pop(pinned, None)
        if old is not None:
            old.cancel()
        if _pending_flush_key == pinned:
            _flush_timer = None
            _pending_flush_key = None
        timer = threading.Timer(_FLUSH_DEBOUNCE_SEC, _delayed)
        timer.daemon = True
        _flush_timers[pinned] = timer
        _flush_timer = timer
        _pending_flush_key = pinned
        timer.start()


def save_positions(scope: str = None):
    flush_positions(scope, force=True)


def _iso_high_time(value) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return datetime.now().isoformat()


def update_market_snapshot(
    symbol: str,
    timeframe: str,
    current_price: float,
    atr_pct: float = 0.0,
    *,
    peak_hint: float | None = None,
    high_at: datetime | str | None = None,
) -> bool:
    """Bump recent_high when price makes a new peak. Returns True if peak changed.

    ``high_at`` is optional and keyword-only (default now). The F2 hint passes
    a candle open time only when that hint is the high that wins.
    A V3 floor (``v3``) clears only when the new high is strictly above
    ``peak_epoch_high``.
    """
    _activate_for_write()
    key = get_key(symbol, timeframe)
    store = _active_store()
    changed = False
    cleared_v3 = False
    floor = 0.0
    new_high = 0.0
    cleared_at = ""
    candidate = max(float(current_price), float(peak_hint or 0))
    with _positions_lock:
        pos = _ensure_key(store, key)
        old_high = float(pos.get("recent_high") or 0)
        new_high = max(old_high, candidate)
        if new_high > old_high:
            pos["recent_high"] = new_high
            # Stagnant-rotation idle clock: time since last genuine progress,
            # not time since last fill (which partial-sells/DCA reset).
            hint_wins = float(peak_hint or 0) > float(current_price) and high_at is not None
            pos["peak_at"] = _iso_high_time(high_at) if hint_wins else datetime.now().isoformat()
            if pos.get("v3"):
                try:
                    floor = float(pos.get("peak_epoch_high") or 0)
                except (TypeError, ValueError):
                    floor = 0.0
                if floor > 0 and new_high > floor:
                    pos["v3"] = False
                    cleared_v3 = True
                    cleared_at = str(pos.get("peak_at") or "")
            changed = True
            _bump_generation_locked()
    if cleared_v3:
        from core.tenant_context import resolve_tenant_id

        log(
            f"v3 cleared tenant={resolve_tenant_id()} symbol={symbol} "
            f"floor={floor} new_high={new_high} time={cleared_at}",
            "INFO",
        )
    if changed:
        flush_positions()
    return changed


def lock_strategy_tier(symbol: str, timeframe: str, tier: str) -> None:
    if tier not in ("stable", "volatile"):
        return
    _activate_for_write()
    key = get_key(symbol, timeframe)
    store = _active_store()
    changed = False
    with _positions_lock:
        pos = _ensure_key(store, key)
        if not pos.get("strategy_tier"):
            pos["strategy_tier"] = tier
            # #711: the buy path stamps "entry". Reaching here means a legacy
            # lot (or a buy path without a tier) frozen by a later cycle.
            pos["strategy_tier_source"] = "first_cycle"
            changed = True
            _bump_generation_locked()
    if changed and _position_persistable(store[key]):
        flush_positions()



def _empty_position() -> dict:
    """Default empty lot — never raise on missing store keys."""
    return {
        "amount": Decimal("0"),
        "peak_amount": 0.0,
        "sold_percent": 0.0,
        "average_entry": 0.0,
        "realized_pnl": 0.0,
        "last_buy_price": 0.0,
        "last_ampel": "🟡",
        "last_rsi": 45.0,
        "last_action": None,
        "last_trade_at": None,
        "last_trade_type": None,
        "rsi_sell_tiers_done": {},
        "last_cmc_sell_at": None,
        "recent_high": 0.0,
        "strategy_tier": None,
        "exit_ladder_step": 0,
        "dca_rounds": 0,
        "dca_max_rounds": 0,
        "last_dca_at": None,
        "last_scheduled_dca_at": None,
        "dca_total_usdt": 0.0,
        "dca_recovery_rounds": 0,
        "dca_recovery_max_rounds": 0,
        "last_dca_recovery_at": None,
        "last_recovery_ref_price": 0.0,
        "last_sell_signal": None,
        "first_buy_at": None,
        "entry_source": None,
        "entry_at": None,
        "entry_15m_vol_ratio": None,
        "time_profit_exit_done": False,
        "hard_partial_stop_done": False,
        "profit_armed_at": None,
        "trail_tp_steps": 0,
        "last_trail_tp_at": None,
        "profit_max_lifetime_done": False,
        "side": "long",
        "leverage": None,
        "recent_low": None,
    }


def _ensure_key(store: dict, key: str) -> dict:
    """Return position dict for key; create empty if missing. Caller holds lock."""
    pos = store.get(key)
    if pos is None:
        pos = _empty_position()
        store[key] = pos
        _bump_generation_locked()
    return pos


def get_key(symbol, timeframe):
    return f"{symbol.replace('/', '_')}_{timeframe}"


def parse_position_key(key: str) -> tuple[str, str]:
    """Split store key ``BASE_QUOTE_tf`` → (``BASE/QUOTE``, timeframe)."""
    base, _, tf = str(key or "").rpartition("_")
    if not base or not tf:
        return "", ""
    symbol = base.replace("_", "/") if "/" not in base else base
    return symbol, tf


def _symbol_key_base(symbol: str) -> str:
    return str(symbol or "").replace("/", "_").upper()


def find_open_positions_for_symbol(
    symbol: str,
    *,
    include_below_venue_minimum: bool = False,
) -> list[tuple[str, dict]]:
    """Every open lot for *symbol* in the active tenant store, all timeframes.

    Same scan and lock as ``find_open_position_for_symbol``. Does not filter
    by side: callers that need only longs or only shorts do that themselves.
    Dust below ``MIN_OPEN_POSITION_USDT`` is not open, so it is not included.

    ``include_below_venue_minimum`` adds lots the exchange minimum has parked.
    The one-way scan leaves that flag off. The liquidity cost sum turns it on
    so those lots still consume room.
    """
    _activate(_resolve_store_key())
    want = _symbol_key_base(symbol)
    if not want:
        return []

    matches: list[tuple[str, dict]] = []
    with _positions_lock:
        store = _active_store()
        for key, raw in store.items():
            sym, tf = parse_position_key(key)
            if _symbol_key_base(sym) != want:
                continue
            if not isinstance(raw, dict):
                continue
            counted = is_open_position(raw)
            if (
                not counted
                and include_below_venue_minimum
                and is_below_venue_minimum(raw)
                and has_position_amount(raw)
            ):
                counted = True
            if not counted:
                continue
            # Copy under lock so callers can read safely without holding it.
            matches.append((tf, dict(raw)))
    return matches


def find_open_position_for_symbol(
    symbol: str,
    preferred_timeframe: str | None = None,
) -> tuple[str, dict] | None:
    """
    Find an open lot for *symbol* on any timeframe in the active tenant store.

    Returns ``(timeframe, position)`` or ``None``.

    Preference order:
    1. *preferred_timeframe* if that lot is open
    2. largest amount
    3. most recent ``entry_at`` / ``last_trade_at`` (stable tie-break)
    """
    matches = find_open_positions_for_symbol(symbol)
    if not matches:
        return None

    if preferred_timeframe:
        pref = str(preferred_timeframe).strip()
        for tf, pos in matches:
            if tf == pref:
                return tf, pos

    def _sort_key(item: tuple[str, dict]):
        tf, pos = item
        amount = float(pos.get("amount", 0) or 0)
        ts = str(pos.get("entry_at") or pos.get("last_trade_at") or "")
        return (amount, ts)

    matches.sort(key=_sort_key, reverse=True)
    return matches[0]


def bind_buy_timeframe(symbol: str, timeframe: str) -> str:
    """If a long lot is already open on another TF, add there (no second lot).

    Sells already hop TFs (#117). Gainer heat defaults to 1h while watchlist
    lots sit on 4h — a BUY then opened a duplicate instead of DCA.
    Short lots are left on *timeframe* so one-way risk can refuse the buy.
    """
    pref = str(timeframe or "4h").strip() or "4h"
    found = find_open_position_for_symbol(symbol, preferred_timeframe=pref)
    if not found:
        return pref
    lot_tf, pos = found
    try:
        from strategies.short_math import is_short

        if is_short(pos) and float(pos.get("amount") or 0) > 1e-12:
            return pref
    except Exception:
        pass
    if float(pos.get("amount") or 0) <= 1e-12:
        return pref
    hop = str(lot_tf or pref).strip() or pref
    if hop != pref:
        from logger import log

        log(f"buy TF hop {symbol} {pref}→{hop} (existing long)", "INFO")
    return hop


def init_position(symbol, timeframe):
    """Ensure position key exists on the active tenant store (never KeyError)."""
    _activate_for_write()
    key = get_key(symbol, timeframe)
    with _positions_lock:
        _ensure_key(_active_store(), key)


def get_position(symbol, timeframe):
    """Return the stored lot, or a detached empty lot when the key is missing.

    A read does not insert a shell and does not bump the generation. The
    detached empty lot is not stored, so a concurrent reload can still install
    the held position. Callers that need a writable lot use ``init_position``.
    """
    _activate_for_write()
    key = get_key(symbol, timeframe)
    with _positions_lock:
        pos = _active_store().get(key)
        if isinstance(pos, dict):
            return pos
    return _empty_position()


def set_position_field(symbol: str, timeframe: str, field: str, value) -> None:
    """Update one position field under the positions lock."""
    _activate_for_write()
    key = get_key(symbol, timeframe)
    with _positions_lock:
        _ensure_key(_active_store(), key)[field] = value
        _bump_generation_locked()


def _document_lock_matches(
    scope: str, tenant_id: str, pos_key: str, *, enabled: bool
) -> bool:
    """True when the tenant document's lock matches the write we just saved."""
    try:
        doc = load_positions_document(scope, tenant_id=tenant_id)
    except Exception:
        return False
    rows = (doc or {}).get("positions") if isinstance(doc, dict) else None
    if not isinstance(rows, dict):
        return False
    lot = rows.get(pos_key)
    if not isinstance(lot, dict):
        return False
    lock = lot.get("lock")
    if not isinstance(lock, dict):
        return False
    return bool(lock.get("enabled", True)) is bool(enabled)


def set_position_lock(symbol: str, timeframe: str, lock: dict | None, *, persist: bool = True) -> dict:
    """Set or clear a lock on the tenant from ``tenant_context``.

    The lot must already be open. A missing lot raises ``LookupError``
    (``no_open_lot``) instead of creating an empty shell. The write and the
    save run under the ledger lock and ``_positions_lock`` so a satellite
    reload cannot drop the lock between the two. Returns a copy of the lock.
    """
    store_key = _activate_for_write()
    pos_key = get_key(symbol, timeframe)
    expect_enabled = lock is not None

    def _apply(pos: dict) -> dict:
        if lock is None:
            pos["lock"] = {
                "enabled": False,
                "cleared_at": datetime.now(timezone.utc).isoformat(),
                "cleared_by": "unlock",
            }
            return {}
        pos["lock"] = dict(lock)
        return dict(pos.get("lock") or {})

    if not persist:
        with _positions_lock:
            pos = _store_for_key(store_key).get(pos_key)
            if not isinstance(pos, dict) or not is_open_position(pos):
                raise LookupError("no_open_lot")
            applied = _apply(pos)
            _bump_generation_locked(store_key)
            return applied

    from bus.locks import ledger_lock

    with ledger_lock(store_key[1], tenant_id=store_key[0]):
        # Reload before the positions lock. load_positions takes the load
        # lock and must never be entered from inside _positions_lock.
        if _positions_state.get(store_key) != "known":
            load_positions(scope=store_key[1], tenant_id=store_key[0])
        with _positions_lock:
            if _positions_state.get(store_key) != "known":
                raise RuntimeError("positions_unavailable")
            pos = _store_for_key(store_key).get(pos_key)
            if not isinstance(pos, dict) or not is_open_position(pos):
                raise LookupError("no_open_lot")
            prior_present = "lock" in pos
            prior_lock = copy.deepcopy(pos.get("lock")) if prior_present else None

            def _rollback_lock() -> None:
                if prior_present:
                    pos["lock"] = copy.deepcopy(prior_lock)
                else:
                    pos.pop("lock", None)

            out = _apply(pos)
            _bump_generation_locked(store_key)
        try:
            _do_save_positions(store_key[1], tenant_id=store_key[0])
            matched = _document_lock_matches(
                store_key[1], store_key[0], pos_key, enabled=expect_enabled
            )
        except Exception:
            with _positions_lock:
                _rollback_lock()
                _bump_generation_locked(store_key)
            raise
        if not matched:
            with _positions_lock:
                _rollback_lock()
                _bump_generation_locked(store_key)
            raise RuntimeError("lock_not_persisted")
    return out


def reset_rsi_sell_tiers_if_cooled(
    symbol: str,
    timeframe: str,
    current_rsi: float,
    rsi_sell_30: float,
    rsi_sell_20: float,
    buffer: float = 5.0,
):
    """Clear sell-tier flags after RSI drops below threshold minus buffer."""
    init_position(symbol, timeframe)
    key = get_key(symbol, timeframe)
    store = _active_store()
    changed = False
    with _positions_lock:
        pos = _ensure_key(store, key)
        tiers = dict(pos.get("rsi_sell_tiers_done") or {})
        if tiers.get("30") and current_rsi < rsi_sell_30 - buffer:
            tiers["30"] = False
            changed = True
        if tiers.get("20") and current_rsi < rsi_sell_20 - buffer:
            tiers["20"] = False
            changed = True
        if tiers.get("tp") and current_rsi < rsi_sell_30 - buffer:
            tiers["tp"] = False
            changed = True
        if changed:
            pos["rsi_sell_tiers_done"] = tiers
            _bump_generation_locked()
    if changed:
        flush_positions()


def is_rsi_sell_tier_done(symbol: str, timeframe: str, tier: str) -> bool:
    pos = get_position(symbol, timeframe)
    return bool((pos.get("rsi_sell_tiers_done") or {}).get(tier))


def mark_time_profit_exit_done(symbol: str, timeframe: str) -> None:
    init_position(symbol, timeframe)
    key = get_key(symbol, timeframe)
    store = _active_store()
    with _positions_lock:
        pos = _ensure_key(store, key)
        if pos.get("time_profit_exit_done"):
            return
        pos["time_profit_exit_done"] = True
        _bump_generation_locked()
    flush_positions()


def mark_trailing_take_profit_step(symbol: str, timeframe: str, current_price: float) -> None:
    """Cooldown + reset recent_high after trail TP; sizing stays on exit ladder."""
    _activate_for_write()
    key = get_key(symbol, timeframe)
    with _positions_lock:
        pos = _ensure_key(_active_store(), key)
        pos["last_trail_tp_at"] = datetime.now().isoformat()
        pos["recent_high"] = float(current_price)
        pos["peak_at"] = datetime.now().isoformat()
        _bump_generation_locked()
    flush_positions()


def mark_profit_max_lifetime_done(symbol: str, timeframe: str) -> None:
    _activate_for_write()
    key = get_key(symbol, timeframe)
    store = _active_store()
    with _positions_lock:
        pos = _ensure_key(store, key)
        if pos.get("profit_max_lifetime_done"):
            return
        pos["profit_max_lifetime_done"] = True
        _bump_generation_locked()
    flush_positions()


def _is_dca_buy_signal(signal: str) -> bool:
    return (signal or "").upper() == "BUY_DCA"


def _is_dca_fill(signal: str | None, source: str | None) -> bool:
    """BUY_DCA and every DCA source, including signal BUY with source dca*."""
    if _is_dca_buy_signal(signal or ""):
        return True
    return (source or "").strip().lower() in _DCA_FILL_SOURCES


def _is_addon_buy(old_amount, position: dict) -> bool:
    """True when adding to an existing open lot (must preserve DCA / ladder state)."""
    return float(old_amount) > 0


def _apply_dca_peak_reset(
    pos: dict,
    fill_price: float,
    fill_time: str | None,
    params,
    *,
    recovery_hold: bool = False,
) -> None:
    """Re-anchor + epoch stamp from the fill that changed the average. Clears v3."""
    try:
        from strategies.dca import (
            reanchor_recent_high_after_dca,
            should_reanchor_peak_on_dca,
        )

        if should_reanchor_peak_on_dca(params):
            reanchor_recent_high_after_dca(pos, float(fill_price))
    except Exception:
        pass
    try:
        from strategies.recovery_hold import (
            recovery_hold_config,
            set_recovery_hold,
            stamp_peak_epoch_on_dca,
        )

        rh_cfg = recovery_hold_config(params)
        if rh_cfg.get("stamp_peak_epoch_on_dca", True):
            stamp_peak_epoch_on_dca(pos, float(fill_price), at=fill_time)
        if recovery_hold and rh_cfg.get("set_on_dca"):
            set_recovery_hold(pos, sniper_focus=False, heavy=False)
    except Exception:
        pass
    if fill_time:
        pos["peak_at"] = fill_time
        if not pos.get("peak_epoch_at"):
            pos["peak_epoch_at"] = fill_time
    pos["v3"] = False


# Values for CYCLE_FIELDS that are not taken from the new fill.
# entry_snapshot is removed (not stored as None) so the first flush of a
# new entry still omits it until the snapshot attach runs.
_CYCLE_RESET_POP = object()
_CYCLE_RESET_DEFAULTS = {
    "dca_rounds": 0,
    "dca_max_rounds": 0,
    "last_dca_at": None,
    "last_scheduled_dca_at": None,
    "dca_total_usdt": 0.0,
    "dca_recovery_rounds": 0,
    "dca_recovery_max_rounds": 0,
    "last_dca_recovery_at": None,
    "last_recovery_ref_price": 0.0,
    "sold_percent": 0.0,
    "exit_ladder_step": 0,
    "trail_tp_steps": 0,
    "last_trail_tp_at": None,
    "profit_max_lifetime_done": False,
    "time_profit_exit_done": False,
    "profit_armed_at": None,
    "rsi_sell_tiers_done": None,
    "exit_source": None,
    "strategy_tier": None,
    "strategy_tier_source": None,
    "entry_snapshot": _CYCLE_RESET_POP,
    "entry_lineage": _CYCLE_RESET_POP,
    "entry_source": None,
    "entry_at": None,
    "side": "long",
    "short_recipe": None,
    "entry_15m_vol_ratio": None,
    "v3": False,
    "leverage": None,
    "recent_low": None,
}
_CYCLE_FILL_FIELDS = (
    "peak_amount",
    "recent_high",
    "first_buy_at",
    "peak_epoch_high",
    "peak_epoch_at",
    "peak_at",
)


def apply_cycle_field_reset(pos: dict, *, fill_price: float, fill_time: str | None, new_amount) -> None:
    """Write every CYCLE_FIELDS key for a new entry. One list, both F7 paths."""
    fill = {
        "peak_amount": float(new_amount),
        "recent_high": float(fill_price),
        "first_buy_at": fill_time,
        "peak_epoch_high": float(fill_price),
        "peak_epoch_at": fill_time,
        "peak_at": fill_time,
    }
    known = set(_CYCLE_FILL_FIELDS) | set(_CYCLE_RESET_DEFAULTS)
    missing = [name for name in CYCLE_FIELDS if name not in known]
    extra = [name for name in known if name not in CYCLE_FIELDS]
    if missing or extra:
        raise RuntimeError(f"CYCLE_FIELDS reset drift missing={missing} extra={extra}")
    for name in CYCLE_FIELDS:
        if name in fill:
            pos[name] = fill[name]
            continue
        value = _CYCLE_RESET_DEFAULTS[name]
        if value is _CYCLE_RESET_POP:
            pos.pop(name, None)
        elif name == "rsi_sell_tiers_done":
            pos[name] = {}
        else:
            pos[name] = value


def _apply_new_long_cycle(pos: dict, *, fill_price: float, fill_time: str, new_amount) -> None:
    """Reset every cycle field for a new long entry (flat or dust re-entry)."""
    apply_cycle_field_reset(
        pos, fill_price=fill_price, fill_time=fill_time, new_amount=new_amount
    )
    pos["last_action"] = "BUY"
    pos["last_trade_type"] = "BUY"


def sell_fraction_for_signal(
    signal: str,
    symbol: str | None = None,
    timeframe: str | None = None,
    price: float = 0.0,
    strategy_params: dict | None = None,
) -> float:
    """Map sell signal names to fraction of position to close."""
    if symbol and timeframe and strategy_params:
        from strategies.exit_ladder import resolve_sell_fraction

        ladder_frac = resolve_sell_fraction(signal, symbol, timeframe, price, strategy_params)
        if ladder_frac is not None:
            return ladder_frac

    if signal in ("SELL_STOP_FULL", "SELL_FULL"):
        return 1.0
    if signal == "SELL_STOP_PARTIAL":
        return 0.5
    if signal in ("SELL_30", "SELL_TP", "SELL_PARTIAL_30"):
        return 0.3
    if signal in ("SELL_10", "SELL_PARTIAL_10"):
        return 0.1
    if signal == "SELL_20":
        return 0.2
    if "FULL" in signal:
        return 1.0
    if "PARTIAL" in signal:
        return 0.5
    if "30" in signal:
        return 0.3
    return 0.2


def _short_open_utc_iso() -> str:
    """UTC ISO-8601 with numeric offset for a new-short ``entry_at`` / ``first_buy_at``."""
    return datetime.now(timezone.utc).isoformat()


_ENTRY_SNAPSHOT_KEYS = (
    "captured_at",
    "fill_price",
    "fee",
    "source",
    "timeframe",
    "strategy_profile",
    "strategy_tier",
    "rationale_codes",
    "rsi",
    "volume_factor",
    "atr",
    "volatility_tier",
    "size_before_mult",
    "size_after_mult",
    "cap_applied",
    "cost_tier",
    "coin_class",
    "slippage_pct",
)


def _entry_snapshot_captured_at(fill_time: str | None = None) -> str:
    """UTC ISO-8601. Never later than the fill stamp (captured_at <= fill)."""
    from core.time_utils import ledger_datetime_utc

    now = datetime.now(timezone.utc)
    fill = ledger_datetime_utc(fill_time) if fill_time else None
    if fill is not None and now > fill:
        return fill.isoformat()
    return now.isoformat()


def _build_entry_snapshot(
    *,
    fill_price,
    fee=None,
    source=None,
    timeframe=None,
    strategy_profile=None,
    strategy_tier=None,
    rationale_codes=None,
    rsi=None,
    volume_factor=None,
    atr=None,
    volatility_tier=None,
    size_before_mult=None,
    size_after_mult=None,
    cap_applied=None,
    cost_tier=None,
    coin_class=None,
    slippage_pct=None,
    fill_time: str | None = None,
) -> dict:
    """Fixed-key opening snapshot. Unknown inputs are null; codes default to []."""
    return {
        "captured_at": _entry_snapshot_captured_at(fill_time),
        "fill_price": fill_price,
        "fee": fee,
        "source": source,
        "timeframe": timeframe,
        "strategy_profile": strategy_profile,
        "strategy_tier": strategy_tier,
        "rationale_codes": list(rationale_codes) if rationale_codes is not None else [],
        "rsi": rsi,
        "volume_factor": volume_factor,
        "atr": atr,
        "volatility_tier": volatility_tier,
        "size_before_mult": size_before_mult,
        "size_after_mult": size_after_mult,
        "cap_applied": cap_applied,
        "cost_tier": cost_tier,
        "coin_class": coin_class,
        "slippage_pct": slippage_pct,
    }


def _attach_and_persist_entry_snapshot(
    symbol,
    timeframe,
    *,
    fill_price,
    fee=None,
    source=None,
    strategy_profile=None,
    strategy_tier=None,
    rationale_codes=None,
    rsi=None,
    volume_factor=None,
    atr=None,
    volatility_tier=None,
    size_before_mult=None,
    size_after_mult=None,
    cap_applied=None,
    cost_tier=None,
    coin_class=None,
    slippage_pct=None,
    fill_time: str | None = None,
) -> None:
    """Attach ``entry_snapshot`` on first fill and persist. Caller is first fill only."""
    key = get_key(symbol, timeframe)
    store = _active_store()
    with _positions_lock:
        pos = _ensure_key(store, key)
        pos["entry_snapshot"] = _build_entry_snapshot(
            fill_price=fill_price,
            fee=fee,
            source=source,
            timeframe=timeframe,
            strategy_profile=strategy_profile,
            strategy_tier=strategy_tier,
            rationale_codes=rationale_codes,
            rsi=rsi,
            volume_factor=volume_factor,
            atr=atr,
            volatility_tier=volatility_tier,
            size_before_mult=size_before_mult,
            size_after_mult=size_after_mult,
            cap_applied=cap_applied,
            cost_tier=cost_tier,
            coin_class=coin_class,
            slippage_pct=slippage_pct,
            fill_time=fill_time,
        )
        _bump_generation_locked()
    flush_positions(force=True)


def _public_entry_lineage(block):
    if not isinstance(block, dict):
        return None
    try:
        from services.entry_lineage import public_lineage

        return public_lineage(block)
    except Exception:
        return None


def _attach_entry_lineage(symbol, timeframe, lineage: dict) -> None:
    """Store the versioned lineage beside the snapshot. First fill only."""
    from services.entry_lineage import lot_lineage_record

    key = get_key(symbol, timeframe)
    store = _active_store()
    record = lot_lineage_record(lineage)
    if not record:
        return
    with _positions_lock:
        pos = _ensure_key(store, key)
        if isinstance(pos.get("entry_lineage"), dict) and pos["entry_lineage"].get("entry_allocation_id"):
            return
        pos["entry_lineage"] = record
        _bump_generation_locked()
    flush_positions(force=True)


def update_position(
    symbol,
    timeframe,
    signal,
    current_price,
    amount_traded=0,
    *,
    entry_source: str | None = None,
    entry_15m_vol_ratio: float | None = None,
    leverage: float | None = None,
    fee=None,
    source: str | None = None,
    strategy_profile: str | None = None,
    strategy_tier: str | None = None,
    rationale_codes=None,
    rsi=None,
    volume_factor=None,
    atr=None,
    volatility_tier=None,
    size_before_mult=None,
    size_after_mult=None,
    cap_applied=None,
    short_recipe: str | None = None,
    exit_source: str | None = None,
    fee_estimated: bool = False,
    open_fee_tracked: bool = False,
    cost_tier: str | None = None,
    coin_class: str | None = None,
    slippage_pct: float | None = None,
    snapshot_source: str | None = None,
    lineage: dict | None = None,
):
    global _open_positions_count
    store_key = _activate_for_write()
    key = get_key(symbol, timeframe)
    store = _store_for_key(store_key)
    was_open = False
    attach_snapshot = False
    snapshot_fill_time = None
    with _positions_lock:
        pos = _ensure_key(store, key)
        was_open = is_open_position(pos)
        if signal in ("BUY", "BUY_DCA") and amount_traded > 0:
            if str(pos.get("side") or "long").lower() == "short" and float(pos.get("amount") or 0) > 1e-12:
                from logger import log as _log

                _log(
                    f"one-way: refuse {signal} on short {symbol} {timeframe}",
                    "ERROR",
                )
                return
            old_amount = pos["amount"]
            old_average = pos.get("average_entry", current_price)
            prior_marker = bool(pos.get("basis_fee_estimated"))
            new_amount = old_amount + Decimal(str(amount_traded))
            if old_amount > 0:
                pos["average_entry"] = float(
                    (old_average * float(old_amount) + current_price * float(amount_traded))
                    / float(new_amount)
                )
            else:
                pos["average_entry"] = current_price
            pos["amount"] = new_amount
            pos["last_buy_price"] = current_price
            fill_time = datetime.now().isoformat()
            pos["last_trade_at"] = fill_time
            try:
                old_avg_f = float(old_average or 0)
            except (TypeError, ValueError):
                old_avg_f = 0.0
            average_changed = abs(float(pos["average_entry"]) - old_avg_f) > 1e-12
            # Dust remainder is a new entry (F7), not an add-on. was_open was
            # taken before this fill, so the dust amount is already in the average.
            if was_open and _is_dca_fill(signal, source):
                pos["last_action"] = "BUY_DCA"
                pos["last_trade_type"] = "BUY_DCA"
                usdt_added = current_price * float(amount_traded)
                pos["dca_rounds"] = int(pos.get("dca_rounds", 0) or 0) + 1
                pos["last_dca_at"] = fill_time
                pos["last_recovery_ref_price"] = current_price
                pos["dca_total_usdt"] = float(pos.get("dca_total_usdt", 0) or 0) + usdt_added
                # A recovery fill counts once, in dca_rounds, as on staging.
                # _total_dca_rounds also reads dca_recovery_rounds, so a second
                # increment would widen the hard stop by two steps.
                params = None
                try:
                    from strategies.registry import resolve_strategy_params

                    params = resolve_strategy_params(
                        {"symbol": symbol, "timeframe": timeframe},
                        has_position=True,
                        frozen_tier=pos.get("strategy_tier"),
                    )
                except Exception:
                    params = None
                if not int(pos.get("dca_max_rounds", 0) or 0):
                    from strategies.dca import dca_config as _dca_cfg

                    cfg = _dca_cfg(params)
                    pos["dca_max_rounds"] = int(cfg.get("max_rounds", 3))
                if average_changed:
                    _apply_dca_peak_reset(
                        pos, float(current_price), fill_time, params, recovery_hold=True
                    )
            elif was_open:
                pos["last_action"] = "BUY"
                pos["last_trade_type"] = "BUY"
                if entry_source and not pos.get("entry_source"):
                    pos["entry_source"] = entry_source
                if entry_15m_vol_ratio is not None:
                    pos["entry_15m_vol_ratio"] = float(entry_15m_vol_ratio)
                if average_changed:
                    params = None
                    try:
                        from strategies.registry import resolve_strategy_params

                        params = resolve_strategy_params(
                            {"symbol": symbol, "timeframe": timeframe},
                            has_position=True,
                            frozen_tier=pos.get("strategy_tier"),
                        )
                    except Exception:
                        params = None
                    _apply_dca_peak_reset(
                        pos, float(current_price), fill_time, params, recovery_hold=False
                    )
            else:
                _apply_new_long_cycle(
                    pos,
                    fill_price=float(current_price),
                    fill_time=fill_time,
                    new_amount=new_amount,
                )
                pos["hard_partial_stop_done"] = False
                if entry_source:
                    pos["entry_source"] = entry_source
                    pos["entry_at"] = pos["first_buy_at"]
                if entry_15m_vol_ratio is not None:
                    pos["entry_15m_vol_ratio"] = float(entry_15m_vol_ratio)
                # #711: freeze the tier at the first fill. The cycle reset above
                # cleared it; the lazy lock in DecisionEngine stays as fallback.
                if strategy_tier in ("stable", "volatile") and not pos.get("strategy_tier"):
                    pos["strategy_tier"] = strategy_tier
                    pos["strategy_tier_source"] = "entry"
                attach_snapshot = True
                snapshot_fill_time = fill_time
            dust_reentry = (not was_open) and float(old_amount or 0) > DUST_AMOUNT_EPSILON
            if not was_open:
                pos.pop("basis_fee_estimated", None)
                if dust_reentry and prior_marker:
                    pos["basis_fee_estimated"] = True
            if fee_estimated:
                pos["basis_fee_estimated"] = True
        elif signal in ("SHORT", "SHORT_ADD") and amount_traded > 0:
            old_amount = pos["amount"]
            old_side = str(pos.get("side") or "long").lower()
            if old_side != "short" and is_open_position(pos):
                from logger import log as _log

                _log(
                    f"one-way: refuse {signal} on long {symbol} {timeframe}",
                    "ERROR",
                )
                return
            adding = old_side == "short" and float(old_amount or 0) > 0
            if adding:
                new_amount = old_amount + Decimal(str(amount_traded))
                old_average = float(pos.get("average_entry") or current_price)
                pos["average_entry"] = float(
                    (old_average * float(old_amount) + current_price * float(amount_traded))
                    / float(new_amount)
                )
                pos["amount"] = new_amount
            else:
                pos["amount"] = Decimal(str(amount_traded))
                pos["average_entry"] = current_price
                pos["peak_amount"] = float(amount_traded)
                pos["sold_percent"] = 0.0
                opened = _short_open_utc_iso()
                pos["first_buy_at"] = opened
                pos["entry_at"] = opened
                pos["dca_rounds"] = 0
                pos["dca_total_usdt"] = 0.0
                pos.pop("entry_snapshot", None)
                pos.pop("entry_lineage", None)
                attach_snapshot = True
                snapshot_fill_time = opened
                recipe = str(short_recipe or "").strip()
                src = str(exit_source or "").strip()
                if recipe == "climax_fade" or src == "climax_fade":
                    pos["short_recipe"] = "climax_fade"
                    pos["exit_source"] = "climax_fade"
                else:
                    pos.pop("short_recipe", None)
                    pos.pop("exit_source", None)
            pos["side"] = "short"
            # Marker shares this flush. A new open drops a stale fee so a
            # crash before set_position_field leaves the key absent.
            if open_fee_tracked and not adding:
                pos.pop("open_fee_usdt", None)
                pos.pop("open_fee_estimated", None)
            if open_fee_tracked:
                pos["open_fee_tracked"] = True
            if leverage:
                pos["leverage"] = float(leverage)
            elif not pos.get("leverage"):
                pos["leverage"] = 2.0
            pos["last_action"] = "SHORT"
            pos["last_trade_type"] = "SHORT"
            pos["last_trade_at"] = datetime.now().isoformat()
            pos["recent_high"] = max(float(pos.get("recent_high") or 0), float(current_price))
            pos["recent_low"] = float(current_price)
            if entry_source:
                pos["entry_source"] = entry_source
        elif signal in ("COVER", "COVER_FULL") and amount_traded > 0:
            sell_amount = min(Decimal(str(amount_traded)), pos["amount"])
            pos["amount"] = pos["amount"] - sell_amount
            pos["last_action"] = "COVER"
            pos["last_trade_type"] = "COVER"
            pos["last_trade_at"] = datetime.now().isoformat()
            if float(pos["amount"] or 0) <= 1e-12:
                pos["amount"] = Decimal("0")
                pos["sold_percent"] = 1.0
                pos["side"] = "long"
                pos["leverage"] = None
                pos.pop("short_recipe", None)
                pos.pop("exit_source", None)
            else:
                peak = float(pos.get("peak_amount") or 0) or float(sell_amount + pos["amount"])
                if peak > 0:
                    pos["sold_percent"] = 1.0 - float(pos["amount"]) / peak
        elif "SELL" in signal:
            if str(pos.get("side") or "long").lower() == "short" and float(pos.get("amount") or 0) > 1e-12:
                from logger import log as _log

                _log(
                    f"one-way: refuse {signal} on short {symbol} {timeframe}",
                    "ERROR",
                )
                return
            original_amount = float(pos["amount"])
            strategy_params = None
            try:
                from strategies.registry import resolve_strategy_params

                strategy_params = resolve_strategy_params(
                    {"symbol": symbol, "timeframe": timeframe},
                    has_position=True,
                    frozen_tier=pos.get("strategy_tier"),
                )
            except Exception:
                strategy_params = None
            if amount_traded > 0:
                sell_amount = min(Decimal(str(amount_traded)), pos["amount"])
            else:
                fraction = sell_fraction_for_signal(
                    signal, symbol, timeframe, current_price, strategy_params,
                )
                sell_amount = pos["amount"] * Decimal(str(fraction))
            peak = float(pos.get("peak_amount") or 0)
            if peak <= 0 and original_amount > 0:
                peak = original_amount
                pos["peak_amount"] = peak
            pos["amount"] -= sell_amount
            if peak > 0:
                pos["sold_percent"] = min(
                    1.0, max(0.0, 1.0 - float(pos["amount"]) / peak)
                )
            pos["last_action"] = "SELL"
            pos["last_trade_at"] = datetime.now().isoformat()
            pos["last_trade_type"] = "SELL"
            pos["last_sell_signal"] = signal
            if (
                signal == "SELL_STOP_PARTIAL"
                and str(exit_source or "") == "stop_loss"
                and float(pos["amount"] or 0) > DUST_AMOUNT_EPSILON
            ):
                pos["hard_partial_stop_done"] = True
            tiers = dict(pos.get("rsi_sell_tiers_done") or {})
            if "TP" in signal.upper():
                from strategies.take_profit import mark_triggered_tier

                entry = float(pos.get("average_entry") or 0)
                gain_pct = (
                    (current_price / entry - 1) * 100 if entry > 0 else 0.0
                )
                tp_tiers = (strategy_params or {}).get("take_profit_tiers") or []
                tiers = mark_triggered_tier(tiers, gain_pct, tp_tiers)
            elif "30" in signal:
                tiers["30"] = True
            elif "20" in signal:
                tiers["20"] = True
            pos["rsi_sell_tiers_done"] = tiers
            if strategy_params:
                from strategies.exit_ladder import advance_ladder_step

                advance_ladder_step(
                    pos,
                    signal,
                    strategy_params,
                    amount_sold=float(sell_amount),
                    amount_before=original_amount,
                )
            if "FULL" in signal:
                apply_hard_clear_if_closed(pos)
            # #640: the DCA counter resets only when the lot is fully flat.
            # A partial sell leaves amount > 0 and keeps dca_rounds. A lock
            # does not touch the counter.
            if float(pos.get("amount") or 0) <= DUST_AMOUNT_EPSILON:
                pos["dca_rounds"] = 0
                pos["dca_recovery_rounds"] = 0
                pos.pop("basis_fee_estimated", None)
        if pos["amount"] < 0:
            pos["amount"] = Decimal("0")
        is_open_now = is_open_position(pos)
        if was_open and not is_open_now:
            _open_counts[store_key] = max(0, _open_counts.get(store_key, 0) - 1)
            _open_positions_count = _open_counts[store_key]
        elif not was_open and is_open_now:
            _open_counts[store_key] = _open_counts.get(store_key, 0) + 1
            _open_positions_count = _open_counts[store_key]
        _bump_generation_locked(store_key)
    flush_positions(force=True)
    if attach_snapshot:
        try:
            _attach_and_persist_entry_snapshot(
                symbol,
                timeframe,
                fill_price=current_price,
                fee=fee,
                source=source or snapshot_source,
                strategy_profile=strategy_profile,
                strategy_tier=strategy_tier,
                rationale_codes=rationale_codes,
                rsi=rsi,
                volume_factor=volume_factor,
                atr=atr,
                volatility_tier=volatility_tier,
                size_before_mult=size_before_mult,
                size_after_mult=size_after_mult,
                cap_applied=cap_applied,
                cost_tier=cost_tier,
                coin_class=coin_class,
                slippage_pct=slippage_pct,
                fill_time=snapshot_fill_time,
            )
        except Exception as e:
            log(f"entry_snapshot attach failed for {symbol}: {e}", "WARNING")
        if lineage:
            try:
                _attach_entry_lineage(symbol, timeframe, lineage)
            except Exception as e:
                log(f"entry_lineage attach failed for {symbol}: {e}", "WARNING")


def count_open_positions():
    """Open lots for this thread's tenant and scope.

    An unset thread resolves the key from tenant_context and the configured
    scope. It does not read the process-wide counter, which another thread's
    activate can zero.
    """
    with _positions_lock:
        return int(_open_counts.get(_current_active_key(), 0))


def counts_toward_open_cap(pos: dict | None) -> bool:
    """Paper, other tenants, and shadow/observe rows are not in this store.

    A row that is still stored on the live book but marked shadow or observe
    does not count toward ``max_open_positions``.
    """
    if not isinstance(pos, dict):
        return False
    if pos.get("observe") or pos.get("shadow"):
        return False
    mode = str(pos.get("mode") or pos.get("book") or "").strip().lower()
    return mode not in {"shadow", "observe"}


def count_open_full_slots(config_raw: dict | None = None) -> int:
    """Open lots that are not tails. Every book uses this rule.

    A tail is ``sell_policy.rotation`` (``tail_exempt_sold_pct`` or
    ``tail_exempt_notional_usdt``). Live does not count those lots a second way.
    """
    from strategies.sell_rotation_policy import is_tail_position as _is_tail, rotation_config

    if config_raw is None:
        from core.config import get_bot_config

        config_raw = get_bot_config().raw
    cfg = rotation_config(config_raw)
    store = _active_store()
    with _positions_lock:
        return sum(
            1 for p in store.values()
            if is_open_position(p)
            and counts_toward_open_cap(p)
            and not _is_tail(p, cfg)
        )


def count_open_tail_slots(config_raw: dict | None = None) -> int:
    from strategies.sell_rotation_policy import is_tail_position as _is_tail, rotation_config

    if config_raw is None:
        from core.config import get_bot_config

        config_raw = get_bot_config().raw
    cfg = rotation_config(config_raw)
    store = _active_store()
    with _positions_lock:
        return sum(
            1 for p in store.values()
            if is_open_position(p) and _is_tail(p, cfg)
        )


def get_total_aria():
    store = _active_store()
    with _positions_lock:
        total = Decimal("0")
        for pos in store.values():
            total += pos["amount"]
        return total


def _active_lot_from_store_key(key: str, p: dict) -> dict:
    base, _, tf = key.rpartition("_")
    symbol = base.replace("_", "/") if "/" not in base else base
    highlight = "🔥 " if p.get("last_action") == "BUY" else ""
    amount = p.get("amount", 0)
    if hasattr(amount, "__float__"):
        amount = float(amount)
    lot = {
        "symbol": symbol,
        "timeframe": tf,
        "amount": float(amount or 0),
        "average_entry": p.get("average_entry", 0),
        "entry_price": p.get("average_entry", 0),
        "last_buy_price": p.get("last_buy_price", 0),
        "realized_pnl": (
            0.0
            if "realized_pnl" not in p
            else _realized_field(p.get("realized_pnl"), where="positions_active_lot")
        ),
        "peak_amount": float(p.get("peak_amount", 0) or 0),
        "sold_percent": float(p.get("sold_percent", 0)),
        "last_action": p.get("last_action"),
        "entry_source": p.get("entry_source"),
        "first_buy_at": p.get("first_buy_at"),
        "highlight": highlight,
        # overlays needed by sniper / lock / board (not order-derived)
        "strategy_tier": p.get("strategy_tier"),
        "strategy_tier_source": p.get("strategy_tier_source"),
        "dca_rounds": int(p.get("dca_rounds") or 0),
        "dca_heavy_used": bool(p.get("dca_heavy_used")),
        "recovery_hold": bool(p.get("recovery_hold")),
        "sniper_focus": bool(p.get("sniper_focus")),
        "peak_epoch_high": p.get("peak_epoch_high"),
        "last_dca_at": p.get("last_dca_at"),
        "recent_high": p.get("recent_high"),
        "recent_low": p.get("recent_low"),
        "side": str(p.get("side") or "long").lower() or "long",
        "leverage": p.get("leverage"),
        "lock": p.get("lock"),
        "current_price": p.get("current_price") or p.get("mark") or p.get("last_price"),
    }
    if isinstance(p.get("entry_snapshot"), dict):
        lot["entry_snapshot"] = dict(p["entry_snapshot"])
    public_lineage = _public_entry_lineage(p.get("entry_lineage"))
    if public_lineage is not None:
        lot["entry_lineage"] = public_lineage
    if p.get("short_recipe"):
        lot["short_recipe"] = p.get("short_recipe")
    if p.get("exit_source"):
        lot["exit_source"] = p.get("exit_source")
    # Surface position lock for /positions, /sell, Telegram 🔒 badge
    lock = p.get("lock")
    if isinstance(lock, dict) and lock:
        lot["lock"] = dict(lock)
    return lot


def list_active_positions_from_ledger(
    scope: str | None = None,
    tenant_id: str | None = None,
) -> list[dict]:
    """Open lots from orders+cache for *tenant* (safe for async portfolio reads)."""
    from services.ledger_sync import _build_positions_snapshot_from_orders

    key = _resolve_store_key(scope, tenant_id)
    target = key[1]
    tid = key[0]
    order_snap = _build_positions_snapshot_from_orders(target, tenant_id=tid)
    cache_doc = load_positions_document(target, tenant_id=tid)
    merged = derive_positions_from_orders_and_cache(
        order_snap, cache_doc, tenant_id=tid
    )
    active: list[dict] = []
    for pos_key, raw in merged.items():
        if not is_open_position(raw):
            continue
        base, _, _tf = pos_key.rpartition("_")
        symbol = base.replace("_", "/") if "/" not in base else base
        if symbol.upper().startswith("TEST"):
            continue
        active.append(_active_lot_from_store_key(pos_key, raw))
    return active


def list_active_positions(
    tenant_id: str | None = None,
    scope: str | None = None,
):
    key = _resolve_store_key(scope, tenant_id)
    store = _store_for_key(key)
    with _positions_lock:
        active = []
        for pos_key, p in store.items():
            if not is_open_position(p):
                continue
            lot = _active_lot_from_store_key(pos_key, p)
            if lot["symbol"].upper().startswith("TEST"):
                continue
            active.append(lot)
        return active