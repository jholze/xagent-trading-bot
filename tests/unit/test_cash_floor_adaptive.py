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
from data_manager import get_config
from risk.cash_policy import evaluate_cash_policy
from risk.risk_manager import RiskManager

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


def test_each_call_reads_current_cash_and_one_fill_stays_above_floor():
    """Sequential evaluates. The second call sees cash after the capped fill.

    One new buy capped at spendable_new leaves cash at floor + DCA budget.
    The next new buy is rejected. A shared stale cash figure is not what
    _cash_floor_blocked reads.
    """
    rm = _rm()
    pol_cfg = _policy()
    nav = 100000.0
    size_mult = float(pol_cfg["size_mult_deploy"])
    state = {"cash": 40000.0}

    def _avail(*_a, **_k):
        return float(state["cash"])

    rm._equity_for_sizing = lambda *a, **k: float(nav)
    rm._available_usdt = _avail
    rm._market_bias_for_cash = lambda *a, **k: {
        "size_mult": size_mult,
        "block_buys": False,
    }
    rm._equity_drawdown_pct = lambda *a, **k: 0.0
    min_trade = float(rm.config.risk_config["min_trade_usdt"])
    assert rm._cash_floor_blocked(is_dca=False) is None
    first = rm._evaluate_cash_policy()
    assert first.spendable_new >= min_trade
    state["cash"] = float(state["cash"]) - float(first.spendable_new)
    assert state["cash"] == pytest.approx(first.floor_abs + first.dca_buffer_target)
    assert state["cash"] + 1e-6 >= first.floor_abs
    second_block = rm._cash_floor_blocked(is_dca=False)
    second = rm._evaluate_cash_policy()
    assert second.spendable_new < min_trade
    assert second_block is not None
    assert second_block.code == "cash_floor"
    assert second_block.message == _message(second, state["cash"], is_dca=False)
