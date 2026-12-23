"""AC-1: adaptive cash-floor reject matches evaluate_cash_policy.

Staging ships cash_policy.enabled. The legacy tests in test_cash_floor.py
force that flag off. This module reads the committed risk.cash_policy block
from config.json so the numbers stay the file's, not literals here.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from core.config import BotConfig
from core.models import TradeOrder
from core.simulated_trading import uses_order_ledger_cash
from core.test_symbols import _PHANTOM_PREFIXES
from data_manager import get_config, live_sim_initial_capital, resolve_sim_cash_balance
from execution.gate_adapter import GateExecutionAdapter
from risk.cash_policy import evaluate_cash_policy
from risk.risk_manager import RiskManager
from services.trading_service import TradingService

_ROOT = Path(__file__).resolve().parents[2]


def _disk_raw() -> dict:
    raw = json.loads((_ROOT / "config.json").read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError("config.json is not an object")
    return raw


def _disk_risk() -> dict:
    risk = _disk_raw().get("risk")
    if not isinstance(risk, dict):
        raise AssertionError("config.json risk block missing")
    return copy.deepcopy(risk)


def _policy() -> dict:
    pol = _disk_risk().get("cash_policy")
    if not isinstance(pol, dict) or not pol.get("enabled"):
        raise AssertionError("committed cash_policy.enabled is not true")
    return pol


def _rm() -> RiskManager:
    raw = copy.deepcopy(get_config())
    disk = _disk_risk()
    risk = raw.setdefault("risk", {})
    risk["cash_policy"] = copy.deepcopy(disk["cash_policy"])
    risk["cash_floor_pct"] = disk.get("cash_floor_pct")
    risk["cash_floor_basis"] = disk.get("cash_floor_basis")
    risk["drawdown_throttle_pct"] = disk.get("drawdown_throttle_pct")
    risk["min_trade_usdt"] = disk.get("min_trade_usdt")
    return RiskManager(BotConfig(raw))


def _message(pol, cash: float, *, is_dca: bool) -> str:
    free = float(pol.spendable_dca if is_dca else pol.spendable_new)
    bucket = "dca" if is_dca else "new"
    return (
        f"Cash floor ({pol.mode}): free ${max(0.0, free):.2f} "
        f"({bucket}) "
        f"(floor ${pol.floor_abs:.0f} / {pol.floor_pct_eff:.1f}%, "
        f"cash ${cash:.2f})"
    )


def _bind(rm: RiskManager, *, nav: float, cash: float, size_mult: float,
          block_buys: bool, drawdown_pct: float):
    rm._equity_for_sizing = lambda *a, **k: float(nav)
    rm._available_usdt = lambda *a, **k: float(cash)
    rm._market_bias_for_cash = lambda *a, **k: {
        "size_mult": float(size_mult),
        "block_buys": bool(block_buys),
    }
    rm._equity_drawdown_pct = lambda *a, **k: float(drawdown_pct)
    # Distinct from the NAV passed in, so a legacy initial-capital basis fails.
    rm._initial_capital = lambda *a, **k: float(
        _disk_raw().get("initial_capital_usdt") or 0
    )


def _expected(rm: RiskManager, *, nav: float, cash: float, size_mult: float,
              block_buys: bool, drawdown_active: bool):
    return evaluate_cash_policy(
        cash_total=cash,
        basis_for_floor=nav,
        equity=nav,
        size_mult=size_mult,
        block_buys=block_buys,
        drawdown_active=drawdown_active,
        risk_config=rm.config.risk_config,
    )


def test_harvest_reject_matches_policy_for_fixed_nav():
    """19.11-shaped NAV. 18% is HARVEST (base + harvest delta), NAV basis."""
    rm = _rm()
    pol_cfg = _policy()
    nav = 82225.64
    size_mult = float(pol_cfg["size_mult_harvest"]) - 0.01
    probe = _expected(
        rm, nav=nav, cash=0.0, size_mult=size_mult,
        block_buys=False, drawdown_active=False,
    )
    cash = float(probe.floor_abs) + 50.0
    _bind(
        rm, nav=nav, cash=cash, size_mult=size_mult,
        block_buys=False, drawdown_pct=0.0,
    )
    got = rm._evaluate_cash_policy()
    want = _expected(
        rm, nav=nav, cash=cash, size_mult=size_mult,
        block_buys=False, drawdown_active=False,
    )
    assert got is not None
    assert got.mode == want.mode == "HARVEST"
    assert got.floor_pct_eff == pytest.approx(want.floor_pct_eff)
    assert got.floor_abs == pytest.approx(want.floor_abs)
    assert got.spendable_new == pytest.approx(want.spendable_new)
    assert got.floor_pct_eff == pytest.approx(
        float(pol_cfg["floor_pct_base"]) + float(pol_cfg["regime_harvest_delta"])
    )
    assert "regime_harvest" in want.reason_codes
    assert "drawdown" not in want.reason_codes
    # NAV basis, not the legacy initial-capital static floor.
    assert got.floor_abs == pytest.approx(nav * got.floor_pct_eff / 100.0)
    decision = rm._cash_floor_blocked(is_dca=False)
    assert decision is not None
    assert decision.code == "cash_floor"
    assert decision.message == _message(want, cash, is_dca=False)
    assert rm._cash_floor_blocked(is_dca=True) is None


def test_deploy_reject_uses_deploy_delta_on_nav():
    rm = _rm()
    pol_cfg = _policy()
    nav = 82225.64
    cash = 1000.0
    size_mult = float(pol_cfg["size_mult_deploy"])
    _bind(
        rm, nav=nav, cash=cash, size_mult=size_mult,
        block_buys=False, drawdown_pct=0.0,
    )
    want = _expected(
        rm, nav=nav, cash=cash, size_mult=size_mult,
        block_buys=False, drawdown_active=False,
    )
    got = rm._evaluate_cash_policy()
    assert got.mode == want.mode == "DEPLOY"
    assert got.floor_pct_eff == pytest.approx(
        float(pol_cfg["floor_pct_base"]) + float(pol_cfg["regime_deploy_delta"])
    )
    decision = rm._cash_floor_blocked(is_dca=False)
    assert decision is not None
    assert decision.message == _message(want, cash, is_dca=False)


def test_block_buys_is_harvest_even_when_size_mult_is_deploy():
    rm = _rm()
    pol_cfg = _policy()
    nav = 50000.0
    cash = 100.0
    size_mult = float(pol_cfg["size_mult_deploy"])
    _bind(
        rm, nav=nav, cash=cash, size_mult=size_mult,
        block_buys=True, drawdown_pct=0.0,
    )
    want = _expected(
        rm, nav=nav, cash=cash, size_mult=size_mult,
        block_buys=True, drawdown_active=False,
    )
    decision = rm._cash_floor_blocked(is_dca=False)
    assert want.mode == "HARVEST"
    assert decision is not None
    assert decision.message == _message(want, cash, is_dca=False)


def test_drawdown_adds_delta_on_top_of_harvest():
    rm = _rm()
    pol_cfg = _policy()
    throttle = float(rm.config.risk_config["drawdown_throttle_pct"])
    nav = 82225.64
    cash = 1000.0
    size_mult = float(pol_cfg["size_mult_harvest"]) - 0.01
    _bind(
        rm, nav=nav, cash=cash, size_mult=size_mult,
        block_buys=False, drawdown_pct=throttle,
    )
    want = _expected(
        rm, nav=nav, cash=cash, size_mult=size_mult,
        block_buys=False, drawdown_active=True,
    )
    assert "drawdown" in want.reason_codes
    assert want.floor_pct_eff == pytest.approx(
        float(pol_cfg["floor_pct_base"])
        + float(pol_cfg["regime_harvest_delta"])
        + float(pol_cfg["drawdown_delta"])
    )
    decision = rm._cash_floor_blocked(is_dca=False)
    assert decision is not None
    assert decision.message == _message(want, cash, is_dca=False)


def test_execute_order_rereads_ledger_cash_and_caps_last_new_buy(monkeypatch):
    """Successive new buys through TradingService.execute_order.

    Cash is the order-ledger replay (``resolve_sim_cash_balance``). The
    cap is ``RiskManager._spendable_usdt`` inside ``evaluate``. NAV,
    fusion ``size_mult``, and drawdown are fixed inputs. ``_available_usdt``
    and ``_spendable_usdt`` are not replaced.
    """
    raw = copy.deepcopy(get_config())
    disk = _disk_raw()
    disk_risk = _disk_risk()
    risk = raw.setdefault("risk", {})
    risk["cash_policy"] = copy.deepcopy(disk_risk["cash_policy"])
    risk["drawdown_throttle_pct"] = disk_risk.get("drawdown_throttle_pct")
    risk["min_trade_usdt"] = disk_risk.get("min_trade_usdt")
    # The unit suite shrinks the ticket. This path uses the committed one
    # so the last fill is a remainder under that ticket, not another full one.
    raw["max_usdt_per_trade"] = disk["max_usdt_per_trade"]
    raw.setdefault("live", {})["max_usdt_per_trade"] = disk["live"]["max_usdt_per_trade"]
    # Phantom symbols are not on the trade list. The cash path is the claim.
    raw.setdefault("universe", {})["split_enabled"] = False
    assert uses_order_ledger_cash(raw) is True

    capital = float(live_sim_initial_capital(raw))
    ticket = float(raw["max_usdt_per_trade"])
    min_trade = float(risk["min_trade_usdt"])
    size_mult = float(risk["cash_policy"]["size_mult_deploy"])
    opening = evaluate_cash_policy(
        cash_total=capital,
        basis_for_floor=capital,
        equity=capital,
        size_mult=size_mult,
        block_buys=False,
        drawdown_active=False,
        risk_config=risk,
    )
    assert opening.mode == "DEPLOY"
    assert opening.spendable_new > ticket
    n_full = int(opening.spendable_new // ticket)
    remainder = opening.spendable_new - (n_full * ticket)
    assert remainder + 1e-9 >= min_trade
    assert n_full + 1 < int(raw["max_open_positions"])
    assert n_full + 1 < int(raw["dry_run_defaults"]["max_daily_buys"])

    cfg = BotConfig(raw)
    svc = TradingService(cfg)
    monkeypatch.setattr(svc, "refresh", lambda: svc)
    monkeypatch.setattr(
        "services.market_policy_fusion.get_global_market_bias",
        lambda *_a, **_k: {
            "size_mult": size_mult,
            "block_buys": False,
            "degraded": False,
        },
    )
    monkeypatch.setattr(svc.risk, "_equity_for_sizing", lambda *_a, **_k: capital)
    monkeypatch.setattr(svc.risk, "_equity_drawdown_pct", lambda *_a, **_k: 0.0)

    failed_before = GateExecutionAdapter._shadow_markets_failed
    seq = {"n": 0}

    def _place(usdt: float):
        seq["n"] += 1
        symbol = f"{_PHANTOM_PREFIXES[0]}{seq['n']}/USDT"
        order = TradeOrder(
            type="BUY",
            symbol=symbol,
            price=1.0,
            amount=float(usdt),
            usdt_amount=float(usdt),
            signal="BUY",
            source="manual",
        )
        return svc.execute_order(order, "4h", source="manual")

    try:
        for _ in range(n_full):
            filled = _place(ticket)
            assert filled.executed, getattr(filled, "message", filled)
            assert filled.usdt_amount == pytest.approx(ticket, abs=0.02)

        cash_now = float(resolve_sim_cash_balance(config=svc.config.raw))
        now = evaluate_cash_policy(
            cash_total=cash_now,
            basis_for_floor=capital,
            equity=capital,
            size_mult=size_mult,
            block_buys=False,
            drawdown_active=False,
            risk_config=svc.config.risk_config,
        )
        assert now.spendable_new < ticket
        assert now.spendable_new + 1e-9 >= min_trade
        assert now.spendable_new < opening.spendable_new - ticket

        capped = _place(ticket)
        assert capped.executed, getattr(capped, "message", capped)
        assert capped.usdt_amount == pytest.approx(now.spendable_new, abs=0.02)
        assert capped.usdt_amount < ticket - 0.01
        cash_after = float(resolve_sim_cash_balance(config=svc.config.raw))
        assert cash_after == pytest.approx(cash_now - float(capped.usdt_amount), abs=0.02)
        assert cash_after + 1e-6 >= now.floor_abs

        rejected = _place(ticket)
        assert rejected.executed is False
        assert rejected.code == "cash_floor"
        cash_reject = float(resolve_sim_cash_balance(config=svc.config.raw))
        assert cash_reject == pytest.approx(cash_after, abs=0.02)
        fresh = evaluate_cash_policy(
            cash_total=cash_reject,
            basis_for_floor=capital,
            equity=capital,
            size_mult=size_mult,
            block_buys=False,
            drawdown_active=False,
            risk_config=svc.config.risk_config,
        )
        assert fresh.spendable_new < min_trade
        assert rejected.message == _message(fresh, cash_reject, is_dca=False)
    finally:
        GateExecutionAdapter._shadow_markets_failed = failed_before
