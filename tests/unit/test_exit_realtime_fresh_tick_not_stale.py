"""A fresh Gate tick must not be classified stale because the book is old.

The stale guard uses the current frame's ``time_ms``. Book refresh age and
snapshot age are not tick age. A genuinely old Gate timestamp still skips.

Position reloads stay under ``_positions_lock``, matching staging. The
WebSocket reader never takes that lock: it reads a published lot snapshot.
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


def _seed_default_lot(amount: float = 100.0) -> str:
    from strategies import positions as pm

    key = pm.get_key(SYM, "1h")
    pm.positions[key] = {
        "amount": amount,
        "average_entry": 50000.0,
        "recent_high": 50000.0,
        "side": "long",
        "peak_amount": amount,
        "sold_percent": 0.0,
        "hard_partial_stop_done": False,
    }
    return key


def _slow_reload(snapshot: dict, started: threading.Event, release: threading.Event):
    def slow_orders(*_a, **_k):
        started.set()
        release.wait(5)
        return snapshot

    def loader():
        from strategies import positions as pm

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

    return loader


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


def test_recovery_amount_write_during_reload_matches_staging():
    """Staging held _positions_lock across reload, so a later amount write stayed."""
    from execution.recovery import _set_lot_amount
    from strategies import positions as pm

    key = _seed_default_lot(100.0)
    started = threading.Event()
    release = threading.Event()
    loader = _slow_reload(
        {
            key: {
                "amount": 100.0,
                "average_entry": 50000.0,
                "side": "long",
                "peak_amount": 100.0,
            }
        },
        started,
        release,
    )
    thread = threading.Thread(target=loader)
    thread.start()
    assert started.wait(2)

    wrote = threading.Event()
    err: list[BaseException] = []

    def writer():
        try:
            from core.tenant_context import tenant_context

            with tenant_context("default"):
                _set_lot_amount(SYM, "1h", 40.0)
        except BaseException as exc:
            err.append(exc)
        finally:
            wrote.set()

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    # Reload still holds the lock. The write must wait, as on staging.
    assert not wrote.wait(0.2)
    release.set()
    thread.join(3)
    writer_thread.join(3)
    assert err == []
    assert wrote.is_set()
    lot = pm.positions[key]
    assert float(lot.get("amount") or 0) == 40.0


def test_entry_source_tag_during_reload_matches_staging():
    """A gainer tag written on the live lot after reload must stay, as on staging."""
    from strategies import positions as pm

    key = _seed_default_lot(100.0)
    started = threading.Event()
    release = threading.Event()
    loader = _slow_reload(
        {
            key: {
                "amount": 100.0,
                "average_entry": 50000.0,
                "side": "long",
                "peak_amount": 100.0,
                "entry_source": "ledger",
            }
        },
        started,
        release,
    )
    thread = threading.Thread(target=loader)
    thread.start()
    assert started.wait(2)

    tagged = threading.Event()
    err: list[BaseException] = []

    def writer():
        try:
            from core.tenant_context import tenant_context

            with tenant_context("default"):
                pos = pm.get_position(SYM, "1h")
                pos["amount"] = 40.0
                pos["entry_source"] = "gainer_live_heat"
        except BaseException as exc:
            err.append(exc)
        finally:
            tagged.set()

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    assert not tagged.wait(0.2)
    release.set()
    thread.join(3)
    writer_thread.join(3)
    assert err == []
    lot = pm.positions[key]
    assert float(lot.get("amount") or 0) == 40.0
    assert lot.get("entry_source") == "gainer_live_heat"


def test_lock_write_during_reload_finishes_after_reload():
    from strategies import positions as pm

    key = _seed_default_lot(1.0)
    store_key = pm._resolve_store_key(None, "default")
    started = threading.Event()
    release = threading.Event()
    loader = _slow_reload({key: dict(pm.positions[key])}, started, release)
    threading.Thread(target=loader, daemon=True).start()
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
    assert not done.wait(0.2)
    release.set()
    finished = done.wait(2.0)
    thread.join(2.0)
    assert finished, "lock write did not finish after the reload released the lock"
    assert err == []


def test_ws_reader_never_acquires_positions_lock():
    """Ticks keep flowing while another thread holds _positions_lock."""
    from strategies import positions as pm

    hub = _hub()
    hub._start_decision_worker()
    held = threading.Event()
    release = threading.Event()

    def holder():
        with pm._positions_lock:
            held.set()
            release.wait(5)

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    assert held.wait(2)
    now_ms = int(time.time() * 1000)
    started = time.perf_counter()
    try:
        for _ in range(20):
            hub.handle_ws_message(_frame(now_ms - 200))
        elapsed = time.perf_counter() - started
    finally:
        release.set()
        holder_thread.join(2)
        hub.stop()
    assert elapsed < 1.0, f"WS reader blocked on _positions_lock ({elapsed:.2f}s)"
    assert hub.stats()["ticks"] == 20
    assert hub.stats()["ws_stale_tick_skip"] == 0


def test_get_position_during_reload_sees_installed_lot():
    """A read during reload waits for the staging lock, then sees the held lot."""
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
    loader = _slow_reload({key: dict(held)}, started, release)
    thread = threading.Thread(target=loader)
    thread.start()
    assert started.wait(2)

    seen: list[float] = []
    done = threading.Event()

    def reader():
        from core.tenant_context import tenant_context

        with tenant_context("default"):
            lot = pm.get_position(SYM, "1h")
            seen.append(float(lot.get("amount") or 0))
        done.set()

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    assert not done.wait(0.2)
    release.set()
    thread.join(3)
    reader_thread.join(3)
    assert seen == [100.0]
    assert float(pm.positions[key]["amount"]) == 100.0


def test_concurrent_tick_and_backstop_sell_once():
    from strategies import positions as pm

    key = pm.get_key(SYM, "1h")
    lot = {
        "amount": 100.0,
        "average_entry": 1.0,
        "recent_high": 1.0,
        "side": "long",
        "peak_amount": 100.0,
        "sold_percent": 0.0,
    }
    pm.positions[key] = dict(lot)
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
                "position": dict(lot),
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
    hub._start_decision_worker()
    calls: list[int] = []

    def _sell(*_a, **_k):
        calls.append(1)
        return {"ok": True, "executed": True, "message": "ok"}

    try:
        with patch(
            "services.exit_realtime.hub.try_execute_trail_exit",
            side_effect=_sell,
        ), patch(
            "services.exit_realtime.hub._log_event"
        ), patch(
            "strategies.position_lock.attach_lock_from_ledger",
            side_effect=lambda pos, *a, **k: pos,
        ):
            # A non-firing tick records the last price the backstop needs.
            hub.on_ticker(PAIR, 1.01, highest_bid="1.01")
            tick = threading.Thread(
                target=lambda: hub.on_ticker(PAIR, 0.93, highest_bid="0.93")
            )
            tick.start()
            hub.run_refresh_backstop()
            tick.join(2)
            deadline = time.time() + 2
            while time.time() < deadline and not calls:
                time.sleep(0.02)
            time.sleep(0.15)
    finally:
        hub.stop()
    assert len(calls) == 1


def test_refresh_backstop_uses_authoritative_path_off_the_tick():
    hub = _hub()
    hub.handle_ws_message(_frame(int(time.time() * 1000)))
    with patch.object(hub, "_eval_row_in_context") as mock_eval:
        hub.run_refresh_backstop()
    mock_eval.assert_called()
