"""Pure 15m volume/movement entry sensor — no positions, no sells."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from core.actions import BUY, BUY_STRONG

ENTRY_SENSOR_SOURCE = "entry_sensor_15m"

_pending_results: dict[str, "EntrySensor15mResult"] = {}
_pending_metrics: dict[str, dict] = {}


@dataclass
class EntrySensor15mResult:
    triggered: bool
    action: str = "HOLD"
    confidence_boost: float = 0.0
    rationale: str = ""
    shadow_only: bool = True
    volume_spike_ratio: float = 0.0
    # Memory size-down (1.0 = full planned sensor USDT)
    size_mult: float = 1.0
    # Observe-only. Empty unless this call reached the vol/RSI/body/EMA gates
    # and shadow_variants.enabled is true. Trading reads none of these.
    shadow_variants: tuple = ()
    reached_gates: bool = False


# Gate keys a shadow variant may override. Values live in config only.
SHADOW_GATE_KEYS = (
    "vol_spike_mult",
    "fakeout_min_body_atr_ratio",
    "require_ema_breakout",
    "block_buy_if_rsi_4h_above",
)


def _metrics_key(symbol: str, tenant_id: str | None = None) -> str:
    from core.tenant_context import multi_tenant_enabled, resolve_tenant_id

    tid = resolve_tenant_id(tenant_id)
    if multi_tenant_enabled() and tid:
        return f"{tid}|{symbol}"
    return symbol


def set_pending_sensor_metrics(
    symbol: str,
    metrics: dict,
    *,
    tenant_id: str | None = None,
) -> None:
    """Loop hands off fresh 15m metrics; DecisionEngine re-evaluates with live 4h RSI."""
    _pending_metrics[_metrics_key(symbol, tenant_id)] = dict(metrics)


def consume_pending_sensor_metrics(
    symbol: str,
    *,
    tenant_id: str | None = None,
) -> dict | None:
    key = _metrics_key(symbol, tenant_id)
    if key in _pending_metrics:
        return _pending_metrics.pop(key)
    # Fallback: pre-multi-tenant callers still stash under bare symbol.
    return _pending_metrics.pop(symbol, None)


def set_pending_sensor_result(symbol: str, result: EntrySensor15mResult) -> None:
    """Test helper — prefer set_pending_sensor_metrics in production paths."""
    _pending_results[symbol] = result


def consume_pending_sensor_result(symbol: str) -> EntrySensor15mResult | None:
    return _pending_results.pop(symbol, None)


def clear_pending_for_tests() -> None:
    _pending_results.clear()
    _pending_metrics.clear()


def first_failing_gate(
    metrics: dict | None,
    cfg: dict,
    rsi_4h: float | None,
    *,
    include_rsi: bool,
) -> tuple[str | None, str]:
    """First blocking gate and the rationale the live sensor already uses.

    Order with RSI is the live order: volume, 4h RSI, body/ATR, EMA.
    The prefilter omits RSI. Defaults match the historical literals in this
    function (2.0 / 75 / 0.3), not a second config.
    """
    if not metrics:
        return "metrics", ""
    vol_mult = float(cfg.get("vol_spike_mult", 2.0))
    spike = float(metrics.get("volume_spike_ratio", 0))
    if spike < vol_mult:
        return "vol_spike", f"vol spike {spike:.2f}x < {vol_mult}x"
    if include_rsi:
        rsi_cap = float(cfg.get("block_buy_if_rsi_4h_above", 75))
        rsi_value = float(rsi_4h)
        if rsi_value > rsi_cap:
            return "rsi_4h", f"4h RSI {rsi_value:.1f} > {rsi_cap}"
    min_body = float(cfg.get("fakeout_min_body_atr_ratio", 0.3))
    body_ratio = float(metrics.get("body_atr_ratio", 0))
    if body_ratio < min_body:
        return "body_atr", f"body/atr {body_ratio:.2f} < {min_body}"
    if cfg.get("require_ema_breakout", False) and not metrics.get("price_momentum"):
        return "ema_breakout", "EMA breakout required but not met"
    return None, ""


def configured_shadow_variants(cfg: dict | None) -> list[dict]:
    """Named overrides. Only the literal ``enabled: true`` turns them on."""
    if not isinstance(cfg, dict):
        return []
    block = cfg.get("shadow_variants")
    if not isinstance(block, dict) or block.get("enabled") is not True:
        return []
    raw = block.get("variants")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        overrides = {key: item[key] for key in SHADOW_GATE_KEYS if key in item}
        out.append({"name": name, "overrides": overrides})
    return out


def shadow_variant_rows(
    metrics: dict | None,
    cfg: dict,
    rsi_4h: float | None,
    *,
    include_rsi: bool,
) -> tuple[dict, ...]:
    """Would-pass / would-block for each variant. Does not read or write cfg."""
    try:
        variants = configured_shadow_variants(cfg)
    except Exception as exc:
        from logger import log

        log(f"entry_sensor_15m shadow variants failed: {exc}", "WARNING")
        return ()
    if not variants or not metrics:
        return ()
    rows: list[dict] = []
    for variant in variants:
        merged = dict(cfg)
        merged.update(variant["overrides"])
        try:
            gate, _reason = first_failing_gate(
                metrics, merged, rsi_4h, include_rsi=include_rsi,
            )
        except Exception as exc:
            from logger import log

            log(
                f"entry_sensor_15m shadow variant {variant['name']} failed: {exc}",
                "WARNING",
            )
            continue
        rows.append({
            "name": variant["name"],
            "would_pass": gate is None,
            "would_block": gate is not None,
            "gate": gate or "",
        })
    return tuple(rows)


def passes_vol_spike_prefilter(metrics: dict | None, cfg: dict) -> bool:
    """Cheap 15m-only gate for the poll loop; RSI/tech_buy decided in DecisionEngine."""
    if not metrics:
        return False
    gate, _reason = first_failing_gate(metrics, cfg, None, include_rsi=False)
    return gate is None


def evaluate_entry_sensor_15m(
    *,
    watched: bool,
    metrics: dict | None,
    cfg: dict,
    rsi_4h: float,
    hours_since_reject: float | None = None,
    tech_already_buy: bool = False,
    market_cap_usd: float | None = None,
    gate_tradeable: bool | None = None,
    venue_ok: bool | None = None,
    venue_reason: str | None = None,
    now: datetime | None = None,
    # Optional memory inputs (pure; caller loads). When omitted, no memory gate.
    memory_flags: object | None = None,
    memory_entry_bias: str = "neutral",
    memory_size_mult: float | None = None,
) -> EntrySensor15mResult:
    """Evaluate 15m sensor; pure function — no I/O or position side effects."""
    _ = now
    mode = str(cfg.get("mode", "shadow")).strip().lower()
    shadow_only = mode != "active"

    if not cfg.get("enabled", True):
        return EntrySensor15mResult(triggered=False, shadow_only=shadow_only)
    if not watched or not metrics:
        return EntrySensor15mResult(triggered=False, shadow_only=shadow_only)

    from data.cmc_market_cap import passes_market_cap_filter

    mcap_ok, mcap_reason = passes_market_cap_filter(market_cap_usd, cfg)
    if not mcap_ok:
        return EntrySensor15mResult(
            triggered=False,
            shadow_only=shadow_only,
            rationale=mcap_reason,
        )

    if venue_ok is False:
        return EntrySensor15mResult(
            triggered=False,
            shadow_only=shadow_only,
            rationale=venue_reason or "venue_quality_block",
        )

    gate_only = cfg.get("gate_only", cfg.get("exchange_only", True))
    if gate_only and gate_tradeable is False:
        from core.config import get_bot_config
        from price_fetcher import _exchange_label
        ex = get_bot_config().exchange
        return EntrySensor15mResult(
            triggered=False,
            shadow_only=shadow_only,
            rationale=f"not listed on {_exchange_label(ex)}",
        )

    cooldown_h = float(cfg.get("cooldown_after_reject_hours", 2))
    if hours_since_reject is not None and hours_since_reject < cooldown_h:
        return EntrySensor15mResult(
            triggered=False,
            shadow_only=shadow_only,
            rationale=f"cooldown {hours_since_reject:.1f}h < {cooldown_h}h",
        )

    vol_mult = float(cfg.get("vol_spike_mult", 2.0))
    spike = float(metrics.get("volume_spike_ratio", 0))
    # Same metrics the live gates just used. A variant failure stays off the result.
    shadow_rows = shadow_variant_rows(metrics, cfg, rsi_4h, include_rsi=True)
    gate, gate_reason = first_failing_gate(metrics, cfg, rsi_4h, include_rsi=True)
    if gate is not None:
        return EntrySensor15mResult(
            triggered=False,
            shadow_only=shadow_only,
            volume_spike_ratio=spike,
            rationale=gate_reason,
            shadow_variants=shadow_rows,
            reached_gates=True,
        )

    # Memory gates (caller may inject flags; pure)
    from strategies.sensor_entry_memory import apply_sensor_memory_entry_policy

    mem = apply_sensor_memory_entry_policy(
        flags=memory_flags,
        entry_bias=memory_entry_bias,
        cfg=cfg,
    )
    if not mem.allow:
        return EntrySensor15mResult(
            triggered=False,
            shadow_only=shadow_only,
            volume_spike_ratio=spike,
            rationale=mem.reason or "memory_block",
            shadow_variants=shadow_rows,
            reached_gates=True,
        )

    action = BUY_STRONG if tech_already_buy else BUY
    boost = min(15.0, (spike - vol_mult) * 5.0)
    rationale = f"15m vol spike {spike:.2f}x"
    if metrics.get("price_momentum"):
        rationale += ", EMA9 breakout"
    size_m = float(memory_size_mult if memory_size_mult is not None else mem.size_mult)
    if size_m < 0.999:
        rationale += f" | {mem.reason or 'memory_size'}×{size_m:.2f}"

    return EntrySensor15mResult(
        triggered=True,
        action=action,
        confidence_boost=boost,
        rationale=rationale,
        shadow_only=shadow_only,
        volume_spike_ratio=spike,
        size_mult=size_m,
        shadow_variants=shadow_rows,
        reached_gates=True,
    )