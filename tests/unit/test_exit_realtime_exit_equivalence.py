"""Fresh-tick exit decisions stay the same as the staging WS path.

Production book rows always carry tenant_id, including default. These
cases use that shape. Staging read the live RAM lot (and the ledger lock)
inside tenant context; the hot path must reach the same fire / hold.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from services.exit_realtime.hub import ExitRealtimeHub

SYM = "AAA/USDT"
PAIR = "AAA_USDT"
SATELLITE = "sat_a"


def _stop_params():
    return {
        "stop_loss_pct": 10.0,
        "partial_stop_pct": 5.0,
        "dca": {"pause_partial_stop_during_dca": True, "grace_hours_after_dca": 12},
        "trailing_stop": {
            "enabled": True,
            "mode": "live",
            "activation_gain_pct": 5,
            "min_trail_pct": 8,
            "max_trail_pct": 25,
            "atr_multiplier": 2.0,
        },
    }


def _long(*, amount=100.0, entry=1.0, high=1.0, **extra):
    lot = {
        "amount": amount,
        "average_entry": entry,
        "recent_high": high,
        "side": "long",
        "peak_amount": extra.pop("peak_amount", amount),
        "sold_percent": extra.pop("sold_percent", 0.0),
    }
    lot.update(extra)
    return lot


def _short(*, amount=1.0, entry=100.0, recent_low=100.0):
    return {
        "amount": amount,
        "average_entry": entry,
        "recent_low": recent_low,
        "recent_high": entry,
        "side": "short",
        "leverage": 2.0,
        "strategy_tier": "volatile",
        "peak_amount": amount,
        "sold_percent": 0.0,
    }


def _row(tenant_id: str, position: dict, params: dict | None = None) -> dict:
    pos = dict(position)
    return {
        "symbol": SYM,
        "timeframe": "1h",
        "tenant_id": tenant_id,
        "position": pos,
        "average_entry": float(pos.get("average_entry") or 0),
        "recent_high": float(pos.get("recent_high") or 0),
        "recent_low": float(pos.get("recent_low") or 0),
        "strategy_params": params if params is not None else _stop_params(),
        "atr_pct": 3.0,
    }


def _hub(*, sources=("stop_loss", "trailing_stop")) -> ExitRealtimeHub:
    return ExitRealtimeHub(
        {
            "exit_realtime": {
                "enabled": True,
                "mode": "live",
                "sources": list(sources),
                "live_cooldown_sec": 0.01,
                "default_atr_pct": 3.0,
                "max_tick_age_sec": 30,
            },
            "shorts": {"enabled": True, "allow_live": False},
        }
    )


def _seed_ram(tenant_id: str, lot: dict) -> None:
    from strategies import positions as pm

    key = pm.get_key(SYM, "1h")
    stored = dict(lot)
    if tenant_id == "default":
        pm.positions[key] = stored
        return
    from core.tenant_context import resolve_tenant_scope

    stored_keys = {(tenant_id, resolve_tenant_scope()), (tenant_id, "paper")}
    for store_key in stored_keys:
        pm._position_stores.setdefault(store_key, {})[key] = dict(stored)


@contextmanager
def _satellite_fire_seams():
    """Satellite fire enters tenant context; keep the RAM seed, skip Mongo reload."""

    @contextmanager
    def _cycle(tid, **_kw):
        from core.tenant_context import tenant_context
        from strategies import positions as pm

        from core.tenant_context import resolve_tenant_scope

        scope = resolve_tenant_scope()
        with tenant_context(tid, scope=scope):
            pm._activate((tid, scope))
            yield

    with patch("bus.locks.ledger_lock", lambda *_a, **_k: __import__("contextlib").nullcontext()), patch(
        "strategies.positions.bootstrap_positions", lambda *_a, **_k: None
    ), patch(
        "core.tenant_routing.tenant_cycle_context", _cycle
    ), patch(
        "strategies.position_lock.attach_lock_from_ledger", side_effect=lambda pos, *a, **k: pos
    ):
        yield


@pytest.fixture(autouse=True)
def _reset_books():
    from strategies.positions import reset_all_position_stores_for_tests

    reset_all_position_stores_for_tests()
    yield
    reset_all_position_stores_for_tests()


@pytest.mark.parametrize("tenant_id", ["default", SATELLITE])
def test_second_partial_blocked_when_ram_marker_set(tenant_id):
    """Staging held 50 after hard_partial_stop_done. Snapshot still shows 100."""
    live = _long(amount=50.0, peak_amount=100.0, sold_percent=0.5, hard_partial_stop_done=True)
    stale = _long(amount=100.0, peak_amount=100.0, sold_percent=0.0, hard_partial_stop_done=False)
    _seed_ram(tenant_id, live)
    hub = _hub(sources=("stop_loss",))
    hub.update_book([_row(tenant_id, stale)])
    seams = _satellite_fire_seams() if tenant_id != "default" else patch(
        "strategies.position_lock.attach_lock_from_ledger", side_effect=lambda pos, *a, **k: pos
    )
    with seams, patch(
        "services.exit_realtime.hub.try_execute_trail_exit"
    ) as mock_ex:
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_not_called()
    assert hub.stats()["executed"] == 0


@pytest.mark.parametrize("tenant_id", ["default", SATELLITE])
def test_partial_blocked_during_dca_grace(tenant_id):
    """Staging held the lot while last_dca_at was inside grace_hours_after_dca."""
    recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    live = _long(amount=100.0, last_dca_at=recent)
    stale = _long(amount=100.0)
    _seed_ram(tenant_id, live)
    hub = _hub(sources=("stop_loss",))
    hub.update_book([_row(tenant_id, stale)])
    seams = _satellite_fire_seams() if tenant_id != "default" else patch(
        "strategies.position_lock.attach_lock_from_ledger", side_effect=lambda pos, *a, **k: pos
    )
    with seams, patch(
        "services.exit_realtime.hub.try_execute_trail_exit"
    ) as mock_ex:
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_not_called()


@pytest.mark.parametrize("tenant_id", ["default", SATELLITE])
def test_unlock_on_ram_lot_allows_trail_sell(tenant_id):
    """Staging sold after unlock even when the book snapshot still carried the lock."""
    locked = {
        "enabled": True,
        "modes": ["no_auto_sell"],
        "reason": "hold",
    }
    live = _long(amount=100.0, high=1.25)
    stale = _long(amount=100.0, high=1.25, lock=locked)
    _seed_ram(tenant_id, live)
    hub = _hub(sources=("trailing_stop",))
    hub.update_book([_row(tenant_id, stale)])
    seams = _satellite_fire_seams() if tenant_id != "default" else patch(
        "strategies.position_lock.attach_lock_from_ledger", side_effect=lambda pos, *a, **k: pos
    )
    with seams, patch(
        "services.exit_realtime.hub.try_execute_trail_exit",
        return_value={"ok": True, "executed": True, "message": "ok"},
    ) as mock_ex, patch(
        "services.exit_realtime.hub._log_event"
    ):
        # gain 10%, drop from 1.25 = 12% > 8% trail
        hub.on_ticker(PAIR, 1.10, highest_bid="1.10")
    mock_ex.assert_called()
    assert hub.stats()["executed"] >= 1


@pytest.mark.parametrize("tenant_id", ["default", SATELLITE])
def test_short_trail_cover_survives_book_refresh(tenant_id):
    """A new recent_low must still arm the trail cover after update_book."""
    live = _short(recent_low=100.0)
    _seed_ram(tenant_id, live)
    hub = _hub(sources=())
    hub.update_book([_row(tenant_id, live, params={})])
    seams = _satellite_fire_seams() if tenant_id != "default" else patch(
        "strategies.position_lock.attach_lock_from_ledger", side_effect=lambda pos, *a, **k: pos
    )
    with seams, patch(
        "services.exit_realtime.hub.try_execute_trail_exit",
        return_value={"ok": True, "executed": True, "message": "ok"},
    ) as mock_ex, patch(
        "services.exit_realtime.hub._log_event"
    ):
        hub.on_ticker(PAIR, 90.0, highest_bid="90.0")
        # Ledger refresh still has the old low. The WS low must survive.
        hub.update_book([_row(tenant_id, _short(recent_low=100.0), params={})])
        hub.on_ticker(PAIR, 92.0, highest_bid="92.0")
    assert mock_ex.called
    kwargs = mock_ex.call_args.kwargs
    assert (kwargs.get("action") or "") == "COVER"


def _seed_scope(tenant_id: str, scope: str, lot: dict) -> None:
    from strategies import positions as pm

    key = pm.get_key(SYM, "1h")
    pm._position_stores.setdefault((tenant_id, scope), {})[key] = dict(lot)


def _active_scope() -> str:
    from core.tenant_context import resolve_tenant_scope

    return resolve_tenant_scope()


def test_leftover_scope_does_not_block_active_partial():
    """Leftover paper marker must not hide an unmarked active-scope lot."""
    active = _active_scope()
    leftover = "paper" if active != "paper" else "live"
    _seed_scope(
        SATELLITE,
        leftover,
        _long(amount=50.0, peak_amount=100.0, sold_percent=0.5, hard_partial_stop_done=True),
    )
    _seed_scope(SATELLITE, active, _long(amount=100.0))
    hub = _hub(sources=("stop_loss",))
    hub.update_book([_row(SATELLITE, _long(amount=100.0))])
    with _satellite_fire_seams(), patch(
        "services.exit_realtime.hub.try_execute_trail_exit",
        return_value={"ok": True, "executed": True, "message": "ok"},
    ) as mock_ex, patch("services.exit_realtime.hub._log_event"):
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_called()
    assert (mock_ex.call_args.kwargs.get("action") or "") == "SELL_STOP_PARTIAL"


def test_leftover_scope_does_not_sell_second_partial():
    """Active-scope hard_partial_stop_done must win over an unmarked leftover lot."""
    active = _active_scope()
    leftover = "paper" if active != "paper" else "live"
    _seed_scope(SATELLITE, leftover, _long(amount=100.0))
    _seed_scope(
        SATELLITE,
        active,
        _long(amount=50.0, peak_amount=100.0, sold_percent=0.5, hard_partial_stop_done=True),
    )
    hub = _hub(sources=("stop_loss",))
    hub.update_book([_row(SATELLITE, _long(amount=100.0))])
    with _satellite_fire_seams(), patch(
        "services.exit_realtime.hub.try_execute_trail_exit"
    ) as mock_ex:
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_not_called()


def test_leftover_scope_grace_does_not_hold_active_lot():
    """Leftover DCA grace must not suppress a partial on the active-scope lot."""
    recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    active = _active_scope()
    leftover = "paper" if active != "paper" else "live"
    _seed_scope(SATELLITE, leftover, _long(amount=100.0, last_dca_at=recent))
    _seed_scope(SATELLITE, active, _long(amount=100.0))
    hub = _hub(sources=("stop_loss",))
    hub.update_book([_row(SATELLITE, _long(amount=100.0))])
    with _satellite_fire_seams(), patch(
        "services.exit_realtime.hub.try_execute_trail_exit",
        return_value={"ok": True, "executed": True, "message": "ok"},
    ) as mock_ex, patch("services.exit_realtime.hub._log_event"):
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_called()


def test_leftover_scope_lock_does_not_block_active_unlock():
    """A leftover locked store must not hide an unlocked active-scope lot."""
    locked = {"enabled": True, "modes": ["no_auto_sell"], "reason": "hold"}
    active = _active_scope()
    leftover = "paper" if active != "paper" else "live"
    _seed_scope(SATELLITE, leftover, _long(amount=100.0, high=1.25, lock=locked))
    _seed_scope(SATELLITE, active, _long(amount=100.0, high=1.25))
    hub = _hub(sources=("trailing_stop",))
    hub.update_book([_row(SATELLITE, _long(amount=100.0, high=1.25, lock=locked))])
    with _satellite_fire_seams(), patch(
        "services.exit_realtime.hub.try_execute_trail_exit",
        return_value={"ok": True, "executed": True, "message": "ok"},
    ) as mock_ex, patch("services.exit_realtime.hub._log_event"):
        hub.on_ticker(PAIR, 1.10, highest_bid="1.10")
    mock_ex.assert_called()


def test_demo_flag_flip_uses_marked_demo_lot(monkeypatch):
    """A remembered paper scope must not sell a demo lot already marked at 50."""
    marked = _long(amount=50.0, peak_amount=100.0, sold_percent=0.5, hard_partial_stop_done=True)
    unmarked = _long(amount=100.0)
    _seed_scope(SATELLITE, "paper", unmarked)
    _seed_scope(SATELLITE, "demo", marked)
    hub = _hub(sources=("stop_loss",))
    hub.remember_tenant_scope(SATELLITE, "paper")
    hub.update_book([_row(SATELLITE, unmarked)])
    monkeypatch.setenv("DEMO_MODE", "1")
    with _satellite_fire_seams(), patch(
        "services.exit_realtime.hub.try_execute_trail_exit"
    ) as mock_ex:
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_not_called()


def test_ledger_scope_change_uses_marked_live_lot(monkeypatch):
    """After the tenant scope moves to live, a marked live lot at 50 stays held."""
    monkeypatch.setenv("DEMO_MODE", "0")
    marked = _long(amount=50.0, peak_amount=100.0, sold_percent=0.5, hard_partial_stop_done=True)
    unmarked = _long(amount=100.0)
    _seed_scope(SATELLITE, "paper", unmarked)
    _seed_scope(SATELLITE, "live", marked)
    hub = _hub(sources=("stop_loss",))
    hub.remember_tenant_scope(SATELLITE, "paper")
    hub.update_book([_row(SATELLITE, unmarked)])
    # Ledger scope is now live. The remembered paper scope is stale until refresh.
    with _satellite_fire_seams(), patch(
        "core.tenant_context.resolve_tenant_scope", return_value="live"
    ), patch(
        "services.exit_realtime.hub.try_execute_trail_exit"
    ) as mock_ex:
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_not_called()


def test_ram_would_fire_routes_through_authoritative_decision():
    """RAM may say partial, but the fire decision reads the authoritative lot."""
    unmarked = _long(amount=100.0)
    marked = _long(amount=50.0, peak_amount=100.0, sold_percent=0.5, hard_partial_stop_done=True)
    _seed_ram("default", unmarked)
    hub = _hub(sources=("stop_loss",))
    hub.update_book([_row("default", unmarked)])
    with patch(
        "strategies.positions.get_position", return_value=dict(marked)
    ), patch(
        "strategies.position_lock.attach_lock_from_ledger", side_effect=lambda pos, *a, **k: pos
    ), patch(
        "services.exit_realtime.hub.try_execute_trail_exit"
    ) as mock_ex:
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_not_called()
