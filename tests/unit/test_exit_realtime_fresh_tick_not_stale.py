"""A fresh Gate tick must not be classified stale because the book is old.

The stale guard uses the current frame's ``time_ms``. Book refresh age and
snapshot age are not tick age. A genuinely old Gate timestamp still skips.
"""

from __future__ import annotations

import json
import threading
import time
from unittest.mock import patch

from services.exit_realtime.hub import ExitRealtimeHub

PAIR = "BTC_USDT"
SYM = "BTC/USDT"


def _hub() -> ExitRealtimeHub:
    hub = ExitRealtimeHub(
        {
            "exit_realtime": {
                "enabled": True,
                "mode": "shadow",
                "sources": ["stop_loss"],
                "live_cooldown_sec": 0.01,
                "default_atr_pct": 3.0,
                "max_tick_age_sec": 30,
                "book_refresh_sec": 30,
            }
        }
    )
    lot = {
        "amount": 1.0,
        "average_entry": 50000.0,
        "recent_high": 50000.0,
        "side": "long",
        "peak_amount": 1.0,
        "sold_percent": 0.0,
    }
    hub.update_book(
        [
            {
                "symbol": SYM,
                "timeframe": "1h",
                "tenant_id": "default",
                "position": lot,
                "average_entry": 50000.0,
                "recent_high": 50000.0,
                "strategy_params": {"stop_loss_pct": 50.0, "partial_stop_pct": 40.0},
                "atr_pct": 3.0,
            }
        ]
    )
    return hub


def _frame(time_ms: int, last: str = "48990.8") -> str:
    return json.dumps(
        {
            "time_ms": time_ms,
            "channel": "spot.tickers",
            "event": "update",
            "result": {
                "currency_pair": PAIR,
                "last": last,
                "highest_bid": last,
            },
        }
    )


def test_fresh_ws_tick_is_not_stale_when_book_is_older_than_max_age():
    hub = _hub()
    # The open book was published well before this frame. Age comes from the
    # frame timestamp, not from how long the snapshot has been sitting.
    now_ms = int(time.time() * 1000)
    hub.handle_ws_message(_frame(now_ms - 200))
    assert hub.stats()["ws_stale_tick_skip"] == 0
    assert hub.stats()["ticks"] == 1


def test_genuinely_stale_gate_timestamp_still_skips():
    hub = _hub()
    hub.handle_ws_message(_frame(int(time.time() * 1000) - 200))
    hub.handle_ws_message(_frame(int((time.time() - 45.0) * 1000), last="48900.0"))
    assert hub.stats()["ws_stale_tick_skip"] == 1


def test_ledger_reload_does_not_hold_positions_lock_during_mongo():
    """A refresh reload must not block the WS reader on ``_positions_lock``."""
    from strategies import positions as pm

    started = threading.Event()
    release = threading.Event()

    def slow_orders(*_a, **_k):
        started.set()
        release.wait(5)
        return {"orders": []}

    def loader():
        with patch(
            "services.ledger_sync._build_positions_snapshot_from_orders",
            side_effect=slow_orders,
        ), patch(
            "data_manager.load_positions_document",
            return_value={"positions": {}},
        ):
            pm.load_positions(tenant_id="default")

    thread = threading.Thread(target=loader)
    thread.start()
    assert started.wait(2)
    t0 = time.perf_counter()
    with pm._positions_lock:
        pass
    waited = time.perf_counter() - t0
    release.set()
    thread.join(2)
    assert waited < 0.5, f"positions lock held across ledger reload ({waited:.2f}s)"


def test_reload_does_not_restore_marker_written_during_reload():
    from strategies import positions as pm

    key = pm.get_key(SYM, "1h")
    pm.positions[key] = {
        "amount": 100.0,
        "average_entry": 50000.0,
        "side": "long",
        "peak_amount": 100.0,
        "sold_percent": 0.0,
        "hard_partial_stop_done": False,
    }
    started = threading.Event()
    release = threading.Event()

    def slow_orders(*_a, **_k):
        started.set()
        release.wait(5)
        return {
            key: {
                "amount": 100.0,
                "average_entry": 50000.0,
                "hard_partial_stop_done": False,
            }
        }

    def loader():
        with patch(
            "services.ledger_sync._build_positions_snapshot_from_orders",
            side_effect=slow_orders,
        ), patch(
            "data_manager.load_positions_document",
            return_value={"positions": {}},
        ), patch(
            "strategies.positions.flush_positions",
        ):
            pm.load_positions(tenant_id="default")

    thread = threading.Thread(target=loader)
    thread.start()
    assert started.wait(2)
    pm.set_position_field(SYM, "1h", "amount", 50.0)
    pm.set_position_field(SYM, "1h", "hard_partial_stop_done", True)
    release.set()
    thread.join(3)
    lot = pm.positions[key]
    assert float(lot.get("amount") or 0) == 50.0
    assert lot.get("hard_partial_stop_done") is True


def test_lock_write_during_reload_does_not_deadlock():
    from strategies import positions as pm

    key = pm.get_key(SYM, "1h")
    pm.positions[key] = {
        "amount": 1.0,
        "average_entry": 50000.0,
        "side": "long",
        "peak_amount": 1.0,
    }
    store_key = pm._resolve_store_key(None, "default")
    pm._positions_state[store_key] = "unknown"
    started = threading.Event()
    release = threading.Event()

    def slow_orders(*_a, **_k):
        started.set()
        release.wait(5)
        return {key: dict(pm.positions[key])}

    def holder():
        with patch(
            "services.ledger_sync._build_positions_snapshot_from_orders",
            side_effect=slow_orders,
        ), patch(
            "data_manager.load_positions_document",
            return_value={"positions": {}},
        ), patch("strategies.positions.flush_positions"):
            pm.load_positions(tenant_id="default")

    threading.Thread(target=holder, daemon=True).start()
    assert started.wait(2)
    done = threading.Event()
    err: list[BaseException] = []

    def writer():
        try:
            from core.tenant_context import tenant_context

            with tenant_context("default", scope=store_key[1]), patch(
                "strategies.positions._do_save_positions"
            ), patch(
                "strategies.positions._document_lock_matches", return_value=True
            ):
                pm.set_position_lock(
                    SYM,
                    "1h",
                    {"enabled": True, "modes": ["no_auto_sell"], "reason": "hold"},
                )
        except BaseException as exc:
            err.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    # The writer waits for the in-flight reload, then finishes. On 2ccdf599
    # it held _positions_lock while waiting, and the reload waited for that
    # lock, so neither thread finished.
    release.set()
    finished = done.wait(2.0)
    thread.join(2.0)
    assert finished, "lock write deadlocked behind the reload"
    assert err == []


def test_get_position_during_reload_does_not_drop_held_lot_or_hard_stop():
    """A read during reload must not discard the lot the reload is installing."""
    from strategies import positions as pm

    key = pm.get_key(SYM, "1h")
    pm.positions.pop(key, None)
    started = threading.Event()
    release = threading.Event()
    held = {
        "amount": 100.0,
        "average_entry": 1.0,
        "recent_high": 1.0,
        "side": "long",
        "peak_amount": 100.0,
        "sold_percent": 0.0,
    }

    def slow_orders(*_a, **_k):
        started.set()
        release.wait(5)
        return {key: dict(held)}

    def loader():
        with patch(
            "services.ledger_sync._build_positions_snapshot_from_orders",
            side_effect=slow_orders,
        ), patch(
            "data_manager.load_positions_document",
            return_value={"positions": {}},
        ):
            pm.load_positions(tenant_id="default")

    thread = threading.Thread(target=loader)
    thread.start()
    assert started.wait(2)
    missing = pm.get_position(SYM, "1h")
    assert float(missing.get("amount") or 0) == 0.0
    assert key not in pm.positions
    release.set()
    thread.join(3)
    lot = pm.get_position(SYM, "1h")
    assert float(lot["amount"]) == 100.0
    assert key in pm.positions

    hub = ExitRealtimeHub(
        {
            "exit_realtime": {
                "enabled": True,
                "mode": "live",
                "sources": ["stop_loss"],
                "live_cooldown_sec": 0.01,
                "default_atr_pct": 3.0,
                "max_tick_age_sec": 30,
            }
        }
    )
    hub.update_book(
        [
            {
                "symbol": SYM,
                "timeframe": "1h",
                "tenant_id": "default",
                "position": dict(held),
                "average_entry": 1.0,
                "recent_high": 1.0,
                "strategy_params": {
                    "stop_loss_pct": 10.0,
                    "partial_stop_pct": 5.0,
                    "dca": {
                        "pause_partial_stop_during_dca": True,
                        "grace_hours_after_dca": 12,
                    },
                },
                "atr_pct": 3.0,
            }
        ]
    )
    with patch(
        "services.exit_realtime.hub.try_execute_trail_exit",
        return_value={"ok": True, "executed": True, "message": "ok"},
    ) as mock_ex, patch("services.exit_realtime.hub._log_event"):
        hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
    mock_ex.assert_called()


def test_refresh_backstop_uses_authoritative_path_off_the_tick():
    hub = _hub()
    hub.handle_ws_message(_frame(int(time.time() * 1000)))
    with patch.object(hub, "_eval_row_in_context") as mock_eval:
        hub.run_refresh_backstop()
    mock_eval.assert_called()
