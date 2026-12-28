"""Replay memo and k3 warning de-duplication must not change exit decisions."""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import patch

import pytest

from core.sim_ledger_replay import replay_simulated_ledger
from services.exit_radar.eval import evaluate_position
from services.ledger_sync import (
    _build_positions_snapshot_from_orders,
    _reconcile_ladder_steps_in_snapshot,
    reset_replay_snapshot_cache_for_tests,
)
from strategies.positions import (
    derive_positions_from_orders_and_cache,
    k3_cycle_status,
    reset_k3_warning_state_for_tests,
)


TENANT = "cache-tenant"
SCOPE = "demo"
SYMBOL = "AAA/USDT"
LOT = "AAA_USDT_1h"


def _buy(oid, price, amount, ts, *, created=None, source="manual", signal="BUY"):
    usdt = float(price) * float(amount)
    return {
        "order_id": oid,
        "status": "filled",
        "side": "buy",
        "symbol": SYMBOL,
        "timeframe": "1h",
        "source": source,
        "signal": signal,
        "execution": {"price": price, "amount": amount, "usdt": usdt},
        "request": {"price": price, "amount": amount, "usdt": usdt},
        "timestamps": {
            "created": created or ts,
            "filled": ts,
            "updated": ts,
        },
    }


def _sell(oid, price, amount, ts, *, pnl):
    usdt = float(price) * float(amount)
    return {
        "order_id": oid,
        "status": "filled",
        "side": "sell",
        "symbol": SYMBOL,
        "timeframe": "1h",
        "source": "trailing_stop",
        "signal": "SELL_FULL",
        "pnl": pnl,
        "execution": {"price": price, "amount": amount, "usdt": usdt},
        "request": {"price": price, "amount": amount},
        "timestamps": {"created": ts, "filled": ts, "updated": ts},
    }


def _sequence():
    return [
        _buy("b1", 1.00, 10.0, "2026-12-01T10:00:00"),
        _buy("b2", 0.90, 5.0, "2026-12-02T10:00:00", source="dca", signal="BUY_DCA"),
        _sell("s1", 1.10, 4.0, "2026-12-03T10:00:00", pnl=1.0),
        _buy(
            "b3",
            0.95,
            8.0,
            "2026-12-11T12:40:05",
            created="2026-12-11T12:39:40",
        ),
    ]


def _eval_row(lot: dict, price: float) -> dict:
    pos = {
        "symbol": SYMBOL,
        "timeframe": "1h",
        "entry": float(lot.get("average_entry") or 0),
        "amount": float(lot.get("amount") or 0),
        "recent_high": float(lot.get("recent_high") or 0),
        "peak_epoch_high": lot.get("peak_epoch_high"),
        "first_buy_at": lot.get("first_buy_at") or lot.get("entry_at"),
        "profit_armed_at": lot.get("profit_armed_at"),
        "stop_loss_pct": 50.0,
        "partial_stop_pct": 25.0,
        "safety_tp_pct": None,
        "safety_tp_min_gain_pct": None,
        "take_profit_tiers": [],
        "rsi_sell_min_gain_pct": None,
        "bb_sell_min_gain_pct": None,
        "ttp": {
            "enabled": True,
            "arm_gain_pct": 12.0,
            "trail_pct": 6.0,
            "trail_pct_min": 3.0,
            "trail_pct_max": 12.0,
            "trail_pct_scale_start_pct": 18.0,
            "trail_pct_scale_peak_pct": 45.0,
            "dynamic_trail": True,
            "min_gain_pct": 8.0,
        },
        "trailing_stop": {
            "enabled": True,
            "activation_gain_pct": 5.0,
            "min_trail_pct": 8.0,
            "max_trail_pct": 25.0,
            "atr_multiplier": 2.0,
        },
        "life": {
            "enabled": True,
            "arm_gain_pct": 3.0,
            "max_hours": 96.0,
            "min_gain_pct": 1.0,
            "skip_if_peak_above_pct": 40.0,
        },
    }
    return evaluate_position(pos, price)


def _uncached_snapshot(orders, *, initial=100000.0, config=None):
    snap = dict(
        replay_simulated_ledger(
            orders, initial, config=config if config is not None else {}, tenant_id=TENANT
        )["positions"]
    )
    _reconcile_ladder_steps_in_snapshot(snap)
    return snap


def _without_rebuild_clock(snapshot: dict) -> dict:
    """Replay stamps trail_peak_reanchored_at with datetime.now(); ignore it."""
    out = deepcopy(snapshot)
    for lot in out.values():
        if isinstance(lot, dict):
            lot.pop("trail_peak_reanchored_at", None)
    return out


@pytest.fixture
def orders_box():
    reset_replay_snapshot_cache_for_tests()
    reset_k3_warning_state_for_tests()
    box = {"orders": _sequence()}
    with patch(
        "data_manager.load_orders",
        side_effect=lambda scope, tenant_id=None: {"orders": list(box["orders"])},
    ), patch(
        "data_manager.get_config",
        return_value={"costs": {}},
    ), patch(
        "core.portfolio_baseline.initial_capital",
        return_value=100000.0,
    ):
        yield box
    reset_replay_snapshot_cache_for_tests()
    reset_k3_warning_state_for_tests()


def test_cached_replay_matches_uncached_snapshot(orders_box):
    old = _uncached_snapshot(orders_box["orders"])
    first = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    second = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    assert first == second
    assert _without_rebuild_clock(first) == _without_rebuild_clock(old)
    assert first[LOT]["amount"] == old[LOT]["amount"]
    assert first[LOT]["average_entry"] == old[LOT]["average_entry"]


def test_order_change_invalidates_replay_cache(orders_box):
    before = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    extra = _buy("b4", 1.05, 2.0, "2026-12-12T10:00:00", source="dca", signal="BUY_DCA")
    orders_box["orders"] = list(orders_box["orders"]) + [extra]
    after = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    fresh = _uncached_snapshot(orders_box["orders"])
    assert _without_rebuild_clock(after) == _without_rebuild_clock(fresh)
    assert after[LOT]["amount"] != before[LOT]["amount"]

    mutated = deepcopy(orders_box["orders"])
    mutated[-1]["execution"]["amount"] = 3.0
    mutated[-1]["execution"]["usdt"] = 3.15
    mutated[-1]["timestamps"]["updated"] = "2026-12-12T10:00:01"
    orders_box["orders"] = mutated
    changed = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    assert _without_rebuild_clock(changed) == _without_rebuild_clock(
        _uncached_snapshot(mutated)
    )
    assert changed[LOT]["amount"] != after[LOT]["amount"]


def test_cache_peak_change_is_visible_without_new_orders(orders_box):
    order_snap = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    cache_a = {
        "positions": {
            LOT: {
                "amount": order_snap[LOT]["amount"],
                "average_entry": order_snap[LOT]["average_entry"],
                "first_buy_at": order_snap[LOT].get("first_buy_at"),
                "recent_high": 1.20,
            }
        }
    }
    merged_a = derive_positions_from_orders_and_cache(
        order_snap, cache_a, tenant_id=TENANT
    )
    cached_again = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    cache_b = deepcopy(cache_a)
    cache_b["positions"][LOT]["recent_high"] = 1.55
    merged_b = derive_positions_from_orders_and_cache(
        cached_again, cache_b, tenant_id=TENANT
    )
    assert merged_a[LOT]["recent_high"] == 1.20
    assert merged_b[LOT]["recent_high"] == 1.55
    assert merged_a[LOT]["amount"] == merged_b[LOT]["amount"]


def test_exit_signals_identical_cached_and_uncached(orders_box):
    old_snap = _uncached_snapshot(orders_box["orders"])
    _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    new_snap = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    cache_doc = {
        "positions": {
            LOT: {
                "amount": old_snap[LOT]["amount"],
                "average_entry": old_snap[LOT]["average_entry"],
                "first_buy_at": "2026-12-28T00:11:33",
                "recent_high": 1.40,
                "peak_epoch_high": 1.40,
            }
        }
    }
    old_merged = derive_positions_from_orders_and_cache(
        old_snap, cache_doc, tenant_id=TENANT
    )
    new_merged = derive_positions_from_orders_and_cache(
        new_snap, cache_doc, tenant_id=TENANT
    )
    assert old_merged[LOT]["amount"] == new_merged[LOT]["amount"]
    assert old_merged[LOT]["average_entry"] == new_merged[LOT]["average_entry"]
    for price in (0.40, 0.95, 1.10, 1.40, 1.60):
        assert _eval_row(old_merged[LOT], price) == _eval_row(new_merged[LOT], price)


def test_k3_warning_logs_once_until_state_changes(orders_box):
    snap = {
        "cycle_open_created": "2026-12-11T12:39:40",
        "cycle_open_filled": "2026-12-11T12:40:05",
        "first_buy_at": "2026-12-11T12:40:05",
        "amount": 31872.45,
    }
    cached = {
        "first_buy_at": "2026-12-28T00:11:33",
        "amount": 31872.45,
    }
    changed, warn = k3_cycle_status(snap, cached, lot_key=LOT, tenant_id=TENANT)
    assert changed is False
    assert warn and "k3 cache newer than replay" in warn

    cache_doc = {"positions": {LOT: cached}}
    order_snap = {LOT: snap}
    with patch("strategies.positions.log") as log_mock:
        derive_positions_from_orders_and_cache(order_snap, cache_doc, tenant_id=TENANT)
        derive_positions_from_orders_and_cache(order_snap, cache_doc, tenant_id=TENANT)
        derive_positions_from_orders_and_cache(order_snap, cache_doc, tenant_id=TENANT)
        warnings = [
            call.args[0]
            for call in log_mock.call_args_list
            if call.args and "k3 cache newer than replay" in str(call.args[0])
        ]
        assert len(warnings) == 1

        cached_changed = dict(cached)
        cached_changed["first_buy_at"] = "2026-12-28T01:00:00"
        derive_positions_from_orders_and_cache(
            order_snap, {"positions": {LOT: cached_changed}}, tenant_id=TENANT
        )
        warnings = [
            call.args[0]
            for call in log_mock.call_args_list
            if call.args and "k3 cache newer than replay" in str(call.args[0])
        ]
        assert len(warnings) == 2


def _f7_buy():
    row = _buy("f7", 1.0, 10.0, "2026-12-11T12:40:05", created="2026-12-11T12:39:40")
    row["order_type"] = "market"
    row["execution"]["filled_qty_gross"] = 10.0
    row["execution"]["fee_unknown"] = False
    return row


def _assert_cached_matches_fresh(orders, *, initial=100000.0, config=None):
    cached = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
    fresh = _uncached_snapshot(orders, initial=initial, config=config)
    assert _without_rebuild_clock(cached) == _without_rebuild_clock(fresh)
    return cached


def test_fee_unknown_flip_invalidates_replay_cache():
    reset_replay_snapshot_cache_for_tests()
    orders = [_f7_buy()]
    cfg = {"costs": {}}
    with patch(
        "data_manager.load_orders",
        side_effect=lambda scope, tenant_id=None: {"orders": list(orders)},
    ), patch("data_manager.get_config", return_value=cfg), patch(
        "core.portfolio_baseline.initial_capital", return_value=100000.0
    ):
        before = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
        orders[0]["execution"]["fee_unknown"] = True
        after = _assert_cached_matches_fresh(orders, config=cfg)
        assert after[LOT]["average_entry"] != before[LOT]["average_entry"]
    reset_replay_snapshot_cache_for_tests()


def test_order_type_change_invalidates_replay_cache():
    reset_replay_snapshot_cache_for_tests()
    orders = [_f7_buy()]
    orders[0]["execution"]["fee_unknown"] = True
    # Fixture fees: maker and taker differ so order_type changes F7 basis.
    cfg = {
        "costs": {
            "fee_source": "config",
            "gate": {
                "spot": {
                    "fee_maker_pct": 0.10,
                    "fee_taker_pct": 0.20,
                    "slippage_pct": 0.15,
                    "fee_side_buy": "base",
                    "fee_side_sell": "quote",
                }
            },
        }
    }
    with patch(
        "data_manager.load_orders",
        side_effect=lambda scope, tenant_id=None: {"orders": list(orders)},
    ), patch("data_manager.get_config", return_value=cfg), patch(
        "core.portfolio_baseline.initial_capital", return_value=100000.0
    ):
        before = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
        orders[0]["order_type"] = "limit"
        after = _assert_cached_matches_fresh(orders, config=cfg)
        assert after[LOT]["average_entry"] != before[LOT]["average_entry"]
    reset_replay_snapshot_cache_for_tests()


def _short_then_buy(*, leverage_where):
    short = {
        "order_id": "sh1",
        "id": "id-sh1",
        "client_order_id": "cl-sh1",
        "status": "filled",
        "side": "short",
        "symbol": "SSS/USDT",
        "timeframe": "1h",
        "source": "manual",
        "signal": "SHORT",
        "execution": {"price": 1.0, "amount": 10.0, "usdt": 10.0},
        "request": {"price": 1.0, "amount": 10.0, "usdt": 10.0},
        "timestamps": {
            "created": "2026-12-11T12:00:00",
            "filled": "2026-12-11T12:00:00",
            "updated": "2026-12-11T12:00:00",
        },
    }
    if leverage_where == "order":
        short["leverage"] = 2
    elif leverage_where == "request":
        short["request"]["leverage"] = 2
    else:
        short["execution"]["leverage"] = 2
    buy = _buy("b-after", 1.0, 6.0, "2026-12-11T13:00:00")
    buy["symbol"] = "BBB/USDT"
    return [short, buy]


@pytest.mark.parametrize("leverage_where", ["order", "request", "execution"])
def test_short_leverage_change_invalidates_replay_cache(leverage_where):
    reset_replay_snapshot_cache_for_tests()
    orders = _short_then_buy(leverage_where=leverage_where)
    cfg = {"costs": {}}
    with patch(
        "data_manager.load_orders",
        side_effect=lambda scope, tenant_id=None: {"orders": list(orders)},
    ), patch("data_manager.get_config", return_value=cfg), patch(
        "core.portfolio_baseline.initial_capital", return_value=12.0
    ):
        before = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
        assert "BBB_USDT_1h" in before
        if leverage_where == "order":
            orders[0]["leverage"] = 1
        elif leverage_where == "request":
            orders[0]["request"]["leverage"] = 1
        else:
            orders[0]["execution"]["leverage"] = 1
        after = _assert_cached_matches_fresh(orders, initial=12.0, config=cfg)
        assert "BBB_USDT_1h" not in after
        assert before["BBB_USDT_1h"]["amount"] == 6.0
    reset_replay_snapshot_cache_for_tests()


def test_exchange_order_id_change_invalidates_partial_collapse():
    reset_replay_snapshot_cache_for_tests()
    partial = _buy("p1", 1.0, 10.0, "2026-12-11T12:40:05")
    partial["status"] = "partially_filled"
    partial["exchange_order_id"] = "ex-1"
    filled = _buy("p1-filled", 1.0, 10.0, "2026-12-11T12:41:00")
    filled["exchange_order_id"] = "ex-1"
    orders = [partial, filled]
    cfg = {"costs": {}}
    with patch(
        "data_manager.load_orders",
        side_effect=lambda scope, tenant_id=None: {"orders": list(orders)},
    ), patch("data_manager.get_config", return_value=cfg), patch(
        "core.portfolio_baseline.initial_capital", return_value=100000.0
    ):
        before = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
        assert before[LOT]["amount"] == 10.0
        orders[1]["exchange_order_id"] = "ex-2"
        after = _assert_cached_matches_fresh(orders, config=cfg)
        assert after[LOT]["amount"] == 20.0
    reset_replay_snapshot_cache_for_tests()


@pytest.mark.parametrize("field,new_value", [("id", "id-2"), ("client_order_id", "cl-2")])
def test_ledger_identity_change_invalidates_partial_collapse(field, new_value):
    reset_replay_snapshot_cache_for_tests()
    partial = _buy("same-oid", 1.0, 10.0, "2026-12-11T12:40:05")
    partial["status"] = "partially_filled"
    partial["id"] = "id-1"
    partial["client_order_id"] = "cl-1"
    filled = _buy("same-oid", 1.0, 10.0, "2026-12-11T12:41:00")
    filled["id"] = "id-1"
    filled["client_order_id"] = "cl-1"
    orders = [partial, filled]
    cfg = {"costs": {}}
    with patch(
        "data_manager.load_orders",
        side_effect=lambda scope, tenant_id=None: {"orders": list(orders)},
    ), patch("data_manager.get_config", return_value=cfg), patch(
        "core.portfolio_baseline.initial_capital", return_value=100000.0
    ):
        before = _build_positions_snapshot_from_orders(SCOPE, tenant_id=TENANT)
        # Same order_id stays set; only the secondary identity changes.
        orders[1][field] = new_value
        after = _assert_cached_matches_fresh(orders, config=cfg)
        # Identity preference is id, then order_id, then client_order_id.
        # Changing id splits the collapse. Changing client_order_id does not,
        # because id still matches. The snapshot must still match a fresh replay.
        if field == "id":
            assert before[LOT]["amount"] == 10.0
            assert after[LOT]["amount"] == 20.0
        else:
            assert after[LOT]["amount"] == before[LOT]["amount"]
    reset_replay_snapshot_cache_for_tests()
