"""WS tick hot path must not touch Mongo (exit-radar stall).

Stale ticks and fresh non-firing ticks evaluate from the cached open book.
A firing tick still re-checks lock/position in tenant context and must not
exit a lot that the ledger has locked.
"""

from __future__ import annotations

import time
from unittest.mock import patch

from services.exit_realtime.hub import ExitRealtimeHub

SYM = "AAA/USDT"
PAIR = "AAA_USDT"
SATELLITE = "sat_a"
FIXED = 1_700_000_000.0


def _trail_params():
    return {
        "trailing_stop": {
            "enabled": True,
            "mode": "live",
            "activation_gain_pct": 5,
            "min_trail_pct": 8,
            "max_trail_pct": 25,
            "atr_multiplier": 2.0,
        },
        "stop_loss_pct": 50.0,
        "partial_stop_pct": 40.0,
    }


def _open_lot(*, entry=1.0, high=1.02, amount=100.0):
    return {
        "amount": amount,
        "average_entry": entry,
        "recent_high": high,
        "side": "long",
        "peak_amount": amount,
        "sold_percent": 0.0,
    }


def _row(tenant_id: str, position: dict | None = None) -> dict:
    pos = dict(position or _open_lot())
    return {
        "symbol": SYM,
        "timeframe": "1h",
        "tenant_id": tenant_id,
        "position": pos,
        "average_entry": float(pos["average_entry"]),
        "recent_high": float(pos["recent_high"]),
        "strategy_params": _trail_params(),
        "atr_pct": 3.0,
    }


def _hub() -> ExitRealtimeHub:
    hub = ExitRealtimeHub(
        {
            "exit_realtime": {
                "enabled": True,
                "mode": "live",
                "sources": ["trailing_stop", "stop_loss"],
                "live_cooldown_sec": 0.01,
                "default_atr_pct": 3.0,
                "max_tick_age_sec": 30,
            }
        }
    )
    hub.update_book([_row("default"), _row(SATELLITE)])
    return hub


def _mongo_boom(*_a, **_k):
    raise AssertionError("Mongo I/O on WS tick hot path")


def _patch_mongo():
    return (
        patch("storage.tenant_registry.get_tenant", side_effect=_mongo_boom),
        patch("strategies.positions.bootstrap_positions", side_effect=_mongo_boom),
        patch("strategies.positions.load_positions", side_effect=_mongo_boom),
        patch("data_manager.load_positions_document", side_effect=_mongo_boom),
    )


def _time_ms(age_sec: float) -> int:
    return int((FIXED - float(age_sec)) * 1000)


class TestHotPathNoMongo:
    def test_stale_and_fresh_non_firing_ticks_do_no_mongo(self):
        hub = _hub()
        patches = _patch_mongo()
        with patches[0], patches[1], patches[2], patches[3], patch(
            "services.exit_realtime.hub.time.time", return_value=FIXED
        ), patch(
            "services.exit_realtime.hub.try_execute_trail_exit"
        ) as mock_ex:
            # Baseline lag, then a 60s-stale tick, then a fresh non-firing tick.
            hub.on_ticker(PAIR, 1.01, highest_bid="1.01", time_ms=_time_ms(0.2))
            hub.on_ticker(PAIR, 1.01, highest_bid="1.01", time_ms=_time_ms(60.2))
            hub.on_ticker(PAIR, 1.01, highest_bid="1.01", time_ms=_time_ms(0.2))
        mock_ex.assert_not_called()
        assert hub.stats()["ws_stale_tick_skip"] >= 1
        assert hub.stats()["executed"] == 0

    def test_firing_tick_rechecks_ledger_lock_and_does_not_exit(self):
        hub = ExitRealtimeHub(
            {
                "exit_realtime": {
                    "enabled": True,
                    "mode": "live",
                    "sources": ["trailing_stop"],
                    "live_cooldown_sec": 0.01,
                    "default_atr_pct": 3.0,
                    "max_tick_age_sec": 30,
                }
            }
        )
        # Snapshot is unlocked and would fire: gain 10%, drop from 1.25 = 12%.
        fire_pos = _open_lot(entry=1.0, high=1.25)
        hub.update_book([_row("default", fire_pos), _row(SATELLITE, fire_pos)])
        locked_doc = {
            "positions": {
                "AAA_USDT_1h": {
                    **fire_pos,
                    "lock": {
                        "enabled": True,
                        "modes": ["no_auto_sell"],
                        "reason": "ledger",
                    },
                }
            }
        }
        with patch(
            "strategies.positions.get_position", return_value=dict(fire_pos)
        ), patch(
            "data_manager.load_positions_document", return_value=locked_doc
        ), patch(
            "services.exit_realtime.hub.try_execute_trail_exit"
        ) as mock_ex, patch(
            "services.exit_realtime.hub._log_event"
        ):
            hub.on_ticker(PAIR, 1.10, highest_bid="1.10")
        mock_ex.assert_not_called()
        assert hub.stats()["executed"] == 0

    def test_thousand_synthetic_ticks_stay_under_time_bound(self):
        hub = _hub()
        patches = _patch_mongo()
        n = 1000
        with patches[0], patches[1], patches[2], patches[3], patch(
            "services.exit_realtime.hub.try_execute_trail_exit"
        ):
            started = time.perf_counter()
            for i in range(n):
                hub.on_ticker(PAIR, 1.01, highest_bid="1.01")
            elapsed = time.perf_counter() - started
        ticks_per_sec = n / elapsed if elapsed > 0 else float("inf")
        # Pre-fix WS thread: ~0.5-1.2 frames/s. In-memory eval must clear 20/s.
        assert ticks_per_sec >= 20.0, f"1000 ticks took {elapsed:.3f}s ({ticks_per_sec:.0f}/s)"
        assert elapsed < 20.0, f"1000 ticks took {elapsed:.3f}s ({ticks_per_sec:.0f}/s)"
        assert hub.stats()["ticks"] == n
