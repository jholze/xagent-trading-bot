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


def test_refresh_backstop_uses_authoritative_path_off_the_tick():
    hub = _hub()
    hub.handle_ws_message(_frame(int(time.time() * 1000)))
    with patch.object(hub, "_eval_row_in_context") as mock_eval:
        hub.run_refresh_backstop()
    mock_eval.assert_called()
