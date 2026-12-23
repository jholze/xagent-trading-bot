import logging
import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Optional


@dataclass
class MarketContext:
    symbol: str
    timeframe: str
    current_price: float
    rsi: float = 45.0
    lower_bb: float = 0.0
    middle_bb: float = 0.0
    upper_bb: float = 0.0
    atr_pct: float = 3.0
    vol_multiplier: float = 1.0
    funding_rate_pct: float | None = None
    btc_underperf_ratio: float | None = None
    has_position: bool = False
    average_entry: float = 0.0
    open_positions: int = 0
    strategy_params: dict = field(default_factory=dict)
    sim_state: dict | None = None  # isolated in-memory state for Hermes backtests
    regime: Optional["RegimeResult"] = None
    allocation: Optional["AllocationDecision"] = None
    # PR-P2c: OHLCV frame reused by regime (avoid second fetch with different limit)
    ohlcv_df: Any = None


@dataclass
class SignalAnalysis:
    action: str
    symbol: str
    timeframe: str
    rsi: float
    lower_bb: float
    vol_multiplier: float
    ampel_emoji: str
    ampel_text: str
    should_notify: bool = False
    notify_reason: str = ""
    x_confidence: float = 0.0
    sources: list[str] = field(default_factory=list)
    normalized_action: str = "HOLD"
    rationale: str = ""
    confidence: float = 0.0
    recommended: bool = False
    upper_bb: float = 0.0
    middle_bb: float = 0.0
    atr_pct: float = 0.0
    volatility_tier: str = ""
    strategy_profile: str = ""
    shadow_action: str = ""
    dca_usdt: float = 0.0
    sell_policy_audit: dict = field(default_factory=dict)
    # Strategy/module that won the sell merge (trailing_stop, grid, stop_loss, …)
    sell_source: str = ""
    regime: str = ""
    regime_confidence: float = 0.0
    sentiment_score: float = 0.0
    allocation: Optional[dict] = None
    # Diagnostic context axes (ledger only — never a risk/decision input).
    # Coin regime is `regime` above; do not duplicate it here.
    ctx_oracle_state: str | None = None
    ctx_volume_rel: float | None = None
    ctx_volume_window_days: float | None = None
    # True only when evaluate_long_hard_stop fired in this same analysis.
    long_hard_stop: bool = False
    # True when shadow_action records an action this decision held.
    # False when the action executed (including executed sells).
    shadow_suppressed: bool = False
    # Observe-only entry_sensor_15m variant snapshot. Trading does not read it.
    sensor_shadow: dict | None = None


class OrderStatus(str, Enum):
    """Ledger order lifecycle. Values reuse legacy strings where they exist
    so the live Mongo ledger needs no data migration:

    * ``ACTIVE = "executing"``
    * ``EXECUTED = "filled"``
    * ``REJECTED = "rejected"``

    New values: ``queued``, ``partially_filled``, ``canceled``.

    ``pending_confirmation`` is a pre-submission Telegram confirm state
    **outside this enum** — do not pass it to ``from_legacy``. Ledger
    ``expired`` (pending TTL) is likewise housekeeping, not an exchange
    state. Legacy ``failed`` maps to ``REJECTED`` on read; ``cancelled``
    (British) maps to ``CANCELED``.
    """

    QUEUED = "queued"
    ACTIVE = "executing"
    PARTIALLY_FILLED = "partially_filled"
    EXECUTED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"

    @classmethod
    def from_legacy(cls, value: object) -> "OrderStatus":
        """Map a stored ledger string (or Enum) to ``OrderStatus``.

        This is the only allowed place that mentions the legacy tokens
        ``filled`` / ``executing`` / ``failed`` as input.
        """
        if isinstance(value, cls):
            return value
        if value is None:
            raise ValueError("OrderStatus.from_legacy(None)")
        token = str(getattr(value, "value", value)).strip().lower()
        mapped = _LEGACY_STATUS.get(token)
        if mapped is not None:
            return mapped
        raise ValueError(f"unknown order status {value!r}")

    @classmethod
    def try_legacy(cls, value: object) -> Optional["OrderStatus"]:
        """``from_legacy`` that returns ``None`` for blank / outside-enum / unknown."""
        if value is None:
            return None
        if isinstance(value, cls):
            return value
        token = str(getattr(value, "value", value)).strip().lower()
        if not token or token in _OUTSIDE_ENUM:
            return None
        try:
            return cls.from_legacy(value)
        except ValueError:
            return None


# from_legacy input table — keep in this helper, not at comparison sites.
_LEGACY_STATUS: dict[str, OrderStatus] = {
    "queued": OrderStatus.QUEUED,
    "executing": OrderStatus.ACTIVE,
    "active": OrderStatus.ACTIVE,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "filled": OrderStatus.EXECUTED,
    "executed": OrderStatus.EXECUTED,
    "canceled": OrderStatus.CANCELED,
    "cancelled": OrderStatus.CANCELED,
    "rejected": OrderStatus.REJECTED,
    "failed": OrderStatus.REJECTED,
}
_OUTSIDE_ENUM = frozenset({"pending_confirmation", "expired"})


def stored_status(value: object) -> str:
    """Canonical ledger string for an enum or already-stored token."""
    if isinstance(value, OrderStatus):
        return value.value
    if value is None:
        return ""
    token = str(getattr(value, "value", value)).strip()
    return token


def is_executed_status(value: object) -> bool:
    """True when a stored ledger status is EXECUTED (legacy ``filled``)."""
    return OrderStatus.try_legacy(value) is OrderStatus.EXECUTED


@dataclass
class TradeResult:
    """Outcome of one execution attempt.

    ``amount`` is NET base qty the operator owns (``Fill.qty_net``) — the same
    number the position book uses. ``filled_qty`` is GROSS exchange filled qty
    (ccxt ``filled``). They differ when the buy fee is taken in the base asset.
    """

    executed: bool
    order_type: str
    symbol: str
    amount: float = 0.0
    price: float = 0.0
    usdt_amount: float = 0.0
    pnl: float = 0.0
    message: str = ""
    order_id: str = ""
    exchange_order_id: str = ""
    fee: float = 0.0
    precision_unverified: bool = False
    pending: bool = False
    needs_reconcile: bool = False
    fee_unknown: bool = False
    order_status: OrderStatus | None = None
    order_exist_in_exchange: bool = False
    filled_qty: float = 0.0
    code: str = ""
    funding_usdt: float | None = None
    funding_unknown: bool = False
    pnl_basis: str = ""
    pnl_fee_source: str = ""


def execution_filled_qty_gross(execution: dict | None, request: dict | None = None) -> float:
    """Exchange filled qty (gross) from an order row.

    New rows (#333) store this as ``execution.filled_qty_gross``. Rows written
    before that change have no such key and a gross ``amount`` — fall back to
    ``amount`` without inferring a fee.
    """
    exe = execution if isinstance(execution, dict) else {}
    req = request if isinstance(request, dict) else {}
    raw = exe.get("filled_qty_gross")
    if raw is not None:
        try:
            val = float(raw)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    try:
        return float(exe.get("amount") or req.get("amount") or 0)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class SocialSignal:
    account: str
    coin: str
    action: str
    confidence: int
    price_target: Optional[float] = None
    stop_loss: Optional[float] = None
    rationale: str = ""
    score: float = 0.0
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass
class Signal:
    action: str
    symbol: str
    timeframe: str = "4h"
    confidence: float = 0.0
    rsi: Optional[float] = None
    rationale: str = ""
    sources: list[str] = field(default_factory=list)


@dataclass
class Decision:
    action: str
    symbol: str
    recommended: bool = False
    rationale: str = ""
    confidence: float = 0.0
    sources: list[str] = field(default_factory=list)


@dataclass
class TradeOrder:
    type: str
    symbol: str
    price: float
    qty: float = 0.0
    usdt_amount: float = 0.0
    signal: str = ""
    source: str = "auto"
    # Why we sold (strategy/module). Distinct from channel `source` (auto/grid/dca/manual).
    exit_source: str = ""
    exit_rationale: str = ""
    # H2 #735 (M-FIELD): explicit hard-stop origin marker, set only by the WS stop path ("exit_ws",
    # services/exit_realtime/execute.py) and the cycle long_hard_stop ("long_hard_stop", signal_orchestrator).
    # Not derived from exit_source. Empty = no explicit hard-stop origin (fail-closed for H2 escalation).
    hard_stop_origin: str = ""
    order_id: str = ""
    idempotency_key: str = ""
    entry_15m_vol_ratio: float | None = None
    leverage: float | None = None
    # Allocator de-risking factor (0–1). Applied in RiskManager._dynamic_size.
    exposure_multiplier: float | None = None
    # Diagnostic context axes at order time (ledger only — never a risk input).
    ctx_oracle_state: str | None = None
    ctx_coin_regime: str | None = None
    ctx_volume_rel: float | None = None
    ctx_volume_window_days: float | None = None
    # #711: tier the buy path resolved for a NEW lot ("stable"/"volatile"/None).
    # Stamped onto pos["strategy_tier"] at the first fill; read by the long mcap floor.
    strategy_tier: str | None = None
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    filled_qty: float = 0.0
    status: OrderStatus = OrderStatus.QUEUED
    reduce_only: bool = False
    client_order_id: str = ""
    exchange_order_id: str = ""
    order_exist_in_exchange: bool = False
    # D-LIN: decision observations copied onto the order. None means the
    # decision did not supply a value. Not a #600 schema change. Risk rebuilds
    # a new TradeOrder; copy_decision_lineage puts these back.
    decision_rsi: float | None = None
    decision_atr: float | None = None
    decision_atr_pct: float | None = None
    decision_volume_factor: float | None = None
    decision_volume_field: str = ""
    decision_rationale: str = ""
    decision_rationale_codes: list | None = None
    decision_volatility_tier: str | None = None
    decision_strategy_profile: str | None = None
    decision_timeframe: str | None = None
    decision_source: str = ""
    decision_size_before_mult: float | None = None
    decision_size_after_mult: float | None = None
    decision_cap_applied: bool | None = None
    decision_context: dict | None = None
    decision_sensor_shadow: dict | None = None
    prior_attempt_id: str = ""

    def __post_init__(self) -> None:
        if self.client_order_id and not self.idempotency_key:
            self.idempotency_key = self.client_order_id
        elif self.idempotency_key and not self.client_order_id:
            self.client_order_id = self.idempotency_key

    @property
    def amount(self) -> float:
        """Alias of ``qty`` for one release; new code uses ``qty`` / ``filled_qty``."""
        return self.qty

    @amount.setter
    def amount(self, value: float) -> None:
        self.qty = float(value)

    @property
    def remaining_qty(self) -> float:
        return max(0.0, float(self.qty or 0) - float(self.filled_qty or 0))


_TRADE_ORDER_INIT = TradeOrder.__init__


def _trade_order_init(self, *args, amount=None, **kwargs):
    """Accept legacy ``amount=`` as an alias of ``qty`` at construction."""
    if amount is not None and "qty" not in kwargs and len(args) < 4:
        kwargs["qty"] = amount
    _TRADE_ORDER_INIT(self, *args, **kwargs)


TradeOrder.__init__ = _trade_order_init  # type: ignore[method-assign]


def ctx_float_or_none(value) -> float | None:
    # v4: context fields must never block execution; producer is float|None, this makes it structural.
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: float(10**400) — an int too large for a float (#375).
        logging.getLogger(__name__).debug("ctx_float_or_none: dropped %r", value)
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return out


def _oracle_state_at_record() -> str | None:
    """Current Market Oracle state for a ledger row. Never raises (diagnostic only)."""
    try:
        from strategies.ctx_axes import read_oracle_state

        return read_oracle_state()
    except Exception:
        return None


ORACLE_STATE_SRC_DECISION = "decision"
ORACLE_STATE_SRC_RECORD = "record"


def trade_ctx_fields(order) -> dict:
    """Flat diagnostic ctx axes for ledger records. ``order`` may be None.

    ``ctx_oracle_state`` keeps the decision-time value set on the order. Orders
    that never went through the analysis path (DCA, exits, stops, gainer,
    sensor, manual) take the oracle state read when the row is written.
    ``ctx_oracle_state_src`` says which one it is: ``"decision"`` (set on the
    order at decision time), ``"record"`` (read when the row was written); the key is
    absent when there is no state. Analysis that needs the decision-time state must filter
    on ``ctx_oracle_state_src == "decision"``. Ledger only, never a risk or
    decision input.
    """
    oracle = getattr(order, "ctx_oracle_state", None)
    src = ORACLE_STATE_SRC_DECISION if oracle else None
    if not oracle:
        oracle = _oracle_state_at_record()
        src = ORACLE_STATE_SRC_RECORD if oracle else None
    out = {
        "ctx_oracle_state": oracle,
        "ctx_coin_regime": getattr(order, "ctx_coin_regime", None),
        "ctx_volume_rel": ctx_float_or_none(getattr(order, "ctx_volume_rel", None)),
        "ctx_volume_window_days": ctx_float_or_none(
            getattr(order, "ctx_volume_window_days", None)
        ),
    }
    if src:
        # Only present together with a state; readers use .get().
        out["ctx_oracle_state_src"] = src
    return out


@dataclass
class ApprovedOrder:
    order: TradeOrder
    usdt_amount: float
    size_multiplier: float = 1.0
    atr_factor: float = 1.0
    trust_factor: float = 1.0
    drawdown_pct: float = 0.0


@dataclass
class RiskDecision:
    approved: bool
    order: Optional[TradeOrder] = None
    message: str = ""
    code: str = ""
    size_multiplier: float = 1.0
    drawdown_pct: float = 0.0
    atr_factor: float = 1.0
    trust_factor: float = 1.0
    # #640 / #641: every reject code plus the price and book fields the tape
    # needs. Primary ``code`` is ``details["codes"][0]`` when set.
    details: Optional[dict] = None


@dataclass
class StrategyHypothesis:
    id: str
    name: str
    source_account: str
    status: str = "testing"
    timeframe: str = "4h"
    symbol: str = ""
    params: dict = field(default_factory=dict)
    rationale: str = ""
    source_tweet: str = ""
    source_post_id: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    metrics: dict = field(default_factory=dict)


@dataclass
class SandboxMetrics:
    win_rate: float = 0.0
    sharpe: float = 0.0
    max_drawdown_pct: float = 0.0
    trades: int = 0
    realized_pnl: float = 0.0
    equity: float = 0.0
    trade_quality: float = 0.0
    opportunity_score: float = 0.0
    buy_signals: int = 0


@dataclass
class RegimeResult:
    """Result of the RegimeDetector (technical + sentiment fusion)."""
    primary_regime: str
    confidence: float
    weighted_score: float
    volatility_tier: str
    sentiment_score: float
    components: dict = field(default_factory=dict)
    details: dict = field(default_factory=dict)


@dataclass
class AllocationDecision:
    """StrategyAllocator output: weights, exposure, and parameter overrides."""
    strategy_weights: dict = field(default_factory=dict)
    exposure_multiplier: float = 1.0
    grid_params: dict = field(default_factory=dict)
    momentum_params_override: dict = field(default_factory=dict)
    defensive_mode: bool = False
    rationale: str = ""
