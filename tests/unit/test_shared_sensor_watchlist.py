"""KLTB-18: one tenant-free 15m watch list. See docs/concepts/shared-sensor-watchlist.md."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from unittest.mock import MagicMock

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from core.tenant_context import DEFAULT_TENANT, current_tenant_context
# Captured at import, before the autouse offline stub replaces the name.
from data.cmc_market_cap import resolve_market_cap_usd as _REAL_RESOLVE_MARKET_CAP
from services.eval_queue_runtime import enqueue_eval_for_watchers
from services.shared_sensor_watchlist import (
    rank_shared_candidates,
    seed_ranked_rows,
    shared_shadow_ohlcv_budget,
    shared_watchlist_mode,
)
from strategies import watch_15m_state

_SPIKE = {"volume_spike_ratio": 5.0, "body_atr_ratio": 0.8, "price_momentum": True}


def _sensor_cfg(mode: str, *, max_coins: int = 3) -> dict:
    return {
        "enabled": True,
        "mode": "active",
        "max_watched_coins": max_coins,
        "watch_ttl_hours": 24,
        "vol_spike_mult": 3.0,
        "fakeout_min_body_atr_ratio": 0.3,
        "min_poll_gap_sec_per_coin": 0,
        "gate_only": True,
        "poll_interval_sec": 20,
        "shared_watchlist": {
            "mode": mode,
            "seed_sources": ["relative_strength", "quote_volume_24h"],
            "rank_by": "relative_strength",
            "entry_timeframe": "4h",
            "ohlcv_max_per_cycle": 8,
            "ohlcv_budget_sec": 30,
        },
    }


def _isolate_watch(monkeypatch, tmp_path):
    monkeypatch.setattr(watch_15m_state, "_state_path", lambda: str(tmp_path / "watch.json"))
    watch_15m_state.reset_cache_for_tests()
    watch_15m_state.clear_all_watches_for_tests()


def _rows() -> list[dict]:
    return [
        {"symbol": "AAA/USDT", "quote_volume_24h": 1_000_000, "relative_strength": 1},
        {"symbol": "BBB/USDT", "quote_volume_24h": 2_000_000, "relative_strength": 40},
        {"symbol": "CCC/USDT", "quote_volume_24h": 9_000_000, "relative_strength": 12},
    ]


def test_unknown_mode_is_off():
    assert shared_watchlist_mode({"shared_watchlist": {"mode": "sometimes"}}) == "off"
    assert shared_watchlist_mode({}) == "off"


def test_committed_config_ships_shadow():
    """Rev 0 rollout is shadow. on is a later config flip after the fee walk-forward."""
    import json
    from pathlib import Path

    raw = json.loads((Path(__file__).resolve().parents[2] / "config.json").read_text())
    sensor = raw["entry_sensor_15m"]
    section = sensor["shared_watchlist"]
    assert section["mode"] == "shadow"
    # Same rate-limit budget as the off-watch price fetch. Not a looser cap.
    assert section["ohlcv_max_per_cycle"] == sensor["shadow_price_fetch_max_per_poll"]
    assert section["ohlcv_budget_sec"] == sensor["shadow_price_fetch_budget_s"]


def test_shadow_ohlcv_budget_rejects_missing_or_invalid():
    assert shared_shadow_ohlcv_budget({}) is None
    assert shared_shadow_ohlcv_budget({"shared_watchlist": {"mode": "shadow"}}) is None
    assert shared_shadow_ohlcv_budget(
        {"shared_watchlist": {"ohlcv_max_per_cycle": 0, "ohlcv_budget_sec": 5}}
    ) is None
    assert shared_shadow_ohlcv_budget(
        {"shared_watchlist": {"ohlcv_max_per_cycle": True, "ohlcv_budget_sec": 5}}
    ) is None
    parsed = shared_shadow_ohlcv_budget(
        {"shared_watchlist": {"ohlcv_max_per_cycle": 5, "ohlcv_budget_sec": 5}}
    )
    assert parsed == {"ohlcv_max_per_cycle": 5, "ohlcv_budget_sec": 5.0}


def test_builder_does_not_touch_books_or_tenant_context(monkeypatch, tmp_path):
    _isolate_watch(monkeypatch, tmp_path)
    calls: list[str] = []

    def _boom(name):
        def _inner(*_a, **_k):
            calls.append(name)
            raise AssertionError(name)

        return _inner

    monkeypatch.setattr("strategies.positions.list_active_positions", _boom("positions"))
    monkeypatch.setattr("strategies.positions.get_position", _boom("get_position"))
    monkeypatch.setattr("core.tenant_routing.tenant_cycle_context", _boom("tenant"))
    added = seed_ranked_rows(_sensor_cfg("on", max_coins=2), _rows(), raw_config={})
    assert added == 2
    assert calls == []
    assert current_tenant_context() is None
    assert {row["symbol"] for row in watch_15m_state.list_watched()} == {"BBB/USDT", "CCC/USDT"}


def test_volume_floor_and_empty_sources_add_nothing():
    ranked = rank_shared_candidates(
        _rows(),
        rank_by="relative_strength",
        seed_sources=["relative_strength"],
        max_coins=5,
        min_quote_volume=5_000_000,
    )
    assert [row["symbol"] for row in ranked] == ["CCC/USDT"]
    assert rank_shared_candidates(
        _rows(),
        rank_by="relative_strength",
        seed_sources=[],
        max_coins=5,
        min_quote_volume=None,
    ) == []


def test_one_tenant_position_does_not_clear_shared_watch(monkeypatch, tmp_path):
    from services.eval_queue_runtime import _process_entry_15m_job

    _isolate_watch(monkeypatch, tmp_path)
    watch_15m_state.set_watch("BBB/USDT", "4h", reason="shared_watchlist", ttl_hours=24)
    monkeypatch.setattr(
        "data_manager.get_config",
        lambda tenant_id=None: {"entry_sensor_15m": _sensor_cfg("on")},
    )
    monkeypatch.setattr(
        "services.eval_queue_runtime._has_open_position",
        lambda *_a, **_k: True,
    )
    monkeypatch.setattr(
        "services.eval_queue_runtime.get_bot_config",
        lambda: MagicMock(entry_sensor_15m_config=_sensor_cfg("off")),
    )
    job = MagicMock(symbol="BBB/USDT", timeframe="4h", tenant_id="henry")
    out = _process_entry_15m_job(MagicMock(), job, 1.0, {"symbol": "BBB/USDT", "timeframe": "4h"})
    assert out["action"] == "HOLD"
    assert watch_15m_state.is_watched("BBB/USDT")


def test_mode_off_open_position_still_clears_watch(monkeypatch, tmp_path):
    from services.eval_queue_runtime import _process_entry_15m_job

    _isolate_watch(monkeypatch, tmp_path)
    watch_15m_state.set_watch("BBB/USDT", "4h", reason="watchlist", ttl_hours=24)
    monkeypatch.setattr(
        "data_manager.get_config",
        lambda tenant_id=None: {"entry_sensor_15m": _sensor_cfg("off")},
    )
    monkeypatch.setattr(
        "services.eval_queue_runtime._has_open_position",
        lambda *_a, **_k: True,
    )
    job = MagicMock(symbol="BBB/USDT", timeframe="4h", tenant_id=DEFAULT_TENANT)
    _process_entry_15m_job(MagicMock(), job, 1.0, {"symbol": "BBB/USDT", "timeframe": "4h"})
    assert not watch_15m_state.is_watched("BBB/USDT")


def test_fanout_reaches_every_tenant_without_binding_books(monkeypatch):
    bound: list[str] = []
    queued: list[str] = []

    @contextmanager
    def _ctx(tid, **_k):
        bound.append(str(tid))
        yield

    monkeypatch.setattr("core.tenant_routing.tenant_cycle_context", _ctx)
    monkeypatch.setattr(
        "core.tenant_routing.iter_price_cycle_tenants",
        lambda **_k: [DEFAULT_TENANT, "henry"],
    )
    monkeypatch.setattr("core.tenant_context.multi_tenant_enabled", lambda: True)

    def _enqueue(*_a, tenant_id, **_k):
        queued.append(tenant_id)
        return True

    monkeypatch.setattr("services.eval_queue_runtime.enqueue_eval", _enqueue)
    monkeypatch.setattr(
        "strategies.entry_sensor_15m.set_pending_sensor_metrics",
        lambda *_a, **_k: None,
    )
    accepted = enqueue_eval_for_watchers(
        "BBB/USDT",
        "4h",
        reason="entry_15m_vol_spike",
        priority=1,
        metrics=_SPIKE,
        bind_books=False,
    )
    assert accepted == 2
    assert queued == [DEFAULT_TENANT, "henry"]
    assert bound == []

    queued.clear()
    enqueue_eval_for_watchers(
        "CCC/USDT",
        "4h",
        reason="entry_15m_vol_spike",
        priority=1,
        bind_books=True,
        tenants=[DEFAULT_TENANT, "henry"],
    )
    assert bound == [DEFAULT_TENANT, "henry"]
    assert queued == [DEFAULT_TENANT, "henry"]


def _bot(cfg):
    bot = MagicMock()
    bot.exchange = "gate"
    bot.raw = {"entry_sensor_15m": cfg, "gainer_universe": {}}
    bot.entry_sensor_15m_config = cfg
    bot.refresh.return_value = None
    return bot


def _arm_shared_poll(monkeypatch, cfg, *, buys: list, enqueued: list):
    from services import entry_sensor_loop

    entry_sensor_loop.reset_poll_state_for_tests()
    monkeypatch.setattr(entry_sensor_loop, "get_bot_config", lambda: _bot(cfg))
    monkeypatch.setattr(entry_sensor_loop, "get_gate_prices_batch", lambda symbols: {s: 1.0 for s in symbols})
    monkeypatch.setattr(entry_sensor_loop, "_shadow_exit_prices", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "services.market_policy_fusion.get_global_market_bias",
        lambda: {"active": False},
    )
    monkeypatch.setattr(
        "services.shared_sensor_watchlist.seed_shared_from_config",
        lambda *_a, **_k: 0,
    )

    def _position(*_a, **_k):
        raise AssertionError("book read")

    monkeypatch.setattr(entry_sensor_loop, "get_position", _position)
    monkeypatch.setattr("bus.eval_queue.eval_queue_enabled", lambda *_a, **_k: True)

    def _enqueue(*_a, **kwargs):
        enqueued.append(kwargs)
        return 1

    monkeypatch.setattr("services.eval_queue_runtime.enqueue_entry_15m_eval", _enqueue)
    monkeypatch.setattr(
        "data.cmc_market_cap.resolve_market_cap_usd",
        lambda symbol, coin=None, **_k: 50_000_000,
    )

    class _Market:
        def fetch_ohlcv(self, *_a, **_k):
            return object()

        def compute_15m_sensor_metrics(self, *_a, **_k):
            return dict(_SPIKE)

    orch = MagicMock()
    orch.market = _Market()
    orch.process_entry_sensor.side_effect = lambda *_a, **_k: buys.append("buy")
    return entry_sensor_loop, orch


def test_shared_poll_does_not_buy(monkeypatch, tmp_path):
    _isolate_watch(monkeypatch, tmp_path)
    watch_15m_state.set_watch("BBB/USDT", "4h", reason="shared_watchlist", ttl_hours=24)
    buys: list[str] = []
    enqueued: list[dict] = []
    cfg = _sensor_cfg("on")
    loop, orch = _arm_shared_poll(monkeypatch, cfg, buys=buys, enqueued=enqueued)
    loop._poll_shared(orch, cfg)
    assert buys == []
    assert len(enqueued) == 1
    assert enqueued[0]["bind_books"] is False
    assert enqueued[0].get("tenants") is None
    assert watch_15m_state.is_watched("BBB/USDT")


def test_shadow_matches_off_enqueue_and_watch(monkeypatch, tmp_path):
    """Rev 1: shadow keeps the legacy poll. Same enqueue calls and watch state as off."""
    from services import entry_sensor_loop

    _isolate_watch(monkeypatch, tmp_path)
    calls: list = []
    logs: list[str] = []
    obs: list = []
    seen: list[str] = []

    def _enqueue(*args, **kwargs):
        calls.append((args, kwargs))
        return 1

    @contextmanager
    def _ctx(tid, **_k):
        seen.append(str(tid))
        yield

    monkeypatch.setattr("core.tenant_routing.tenant_cycle_context", _ctx)
    monkeypatch.setattr("services.eval_queue_runtime.enqueue_entry_15m_eval", _enqueue)
    monkeypatch.setattr("bus.eval_queue.eval_queue_enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(
        entry_sensor_loop,
        "get_gate_prices_batch",
        lambda symbols: {symbol: 1.0 for symbol in symbols},
    )
    monkeypatch.setattr(entry_sensor_loop, "_shadow_exit_prices", lambda *_a, **_k: None)
    monkeypatch.setattr(
        entry_sensor_loop,
        "_coin_by_symbol",
        lambda symbol, entry=None: {"symbol": symbol, "timeframe": "4h", "active": True},
    )
    monkeypatch.setattr(entry_sensor_loop, "_has_open_position", lambda *_a, **_k: False)
    monkeypatch.setattr(
        "data.cmc_market_cap.resolve_market_cap_usd",
        lambda symbol, coin=None, **_k: 50_000_000,
    )
    monkeypatch.setattr(
        "services.market_policy_fusion.get_global_market_bias",
        lambda: {"active": False},
    )
    monkeypatch.setattr(
        entry_sensor_loop,
        "log",
        lambda message, level="INFO": logs.append(str(message)),
    )
    monkeypatch.setattr(
        "services.observe_streams.mirror_record",
        lambda collection, record: obs.append((collection, record)),
    )
    monkeypatch.setattr(
        "services.shared_sensor_watchlist.load_rank_rows",
        lambda *_a, **_k: [
            {"symbol": "CCC/USDT", "quote_volume_24h": 9_000_000, "relative_strength": 40},
        ],
    )
    monkeypatch.setattr(entry_sensor_loop, "_cycle_tenant_ids", lambda: [DEFAULT_TENANT, "henry"])

    class _Market:
        def fetch_ohlcv(self, *_a, **_k):
            return object()

        def compute_15m_sensor_metrics(self, *_a, **_k):
            return dict(_SPIKE)

    orch = MagicMock()
    orch.market = _Market()
    orch.process_entry_sensor.side_effect = AssertionError("buy")
    mode_box = {"mode": "off"}

    def _bot():
        bot = MagicMock()
        cfg = _sensor_cfg(mode_box["mode"])
        bot.exchange = "gate"
        bot.raw = {"entry_sensor_15m": cfg, "gainer_universe": {}}
        bot.entry_sensor_15m_config = cfg
        bot.refresh.return_value = None
        return bot

    monkeypatch.setattr(entry_sensor_loop, "get_bot_config", _bot)

    def _once(mode: str):
        mode_box["mode"] = mode
        calls.clear()
        seen.clear()
        entry_sensor_loop.reset_poll_state_for_tests()
        watch_15m_state.clear_all_watches_for_tests()
        watch_15m_state.set_watch("BBB/USDT", "4h", reason="watchlist", ttl_hours=24)

        def _wait(_sec=0):
            entry_sensor_loop._stop_event.set()

        monkeypatch.setattr(entry_sensor_loop._stop_event, "wait", _wait)
        entry_sensor_loop._loop_main(orch)
        symbols = sorted(item["symbol"] for item in watch_15m_state.list_watched())
        return list(calls), symbols, list(seen)

    off = _once("off")
    shadow = _once("shadow")
    assert off[0] and off[0][0][0][0] == "BBB/USDT"
    assert shadow[0] == off[0]
    assert shadow[1] == off[1] == ["BBB/USDT"]
    assert shadow[2] == off[2] == [DEFAULT_TENANT]
    assert all(call[0][0] != "CCC/USDT" for call in shadow[0])
    assert any(
        "15m shared shadow CCC/USDT: would_watch / would_fan_out tenants=" in line
        for line in logs
    )
    assert any(
        collection == "obs_shared_watch_shadow" and record.get("symbol") == "CCC/USDT"
        for collection, record in obs
    )


def _shadow_market(fetches: list[str], *, clock: dict | None = None):
    class _Market:
        def fetch_ohlcv(self, symbol, timeframe, limit):
            fetches.append(symbol)
            if clock is not None:
                clock["t"] += clock["step"]
            return object()

        def compute_15m_sensor_metrics(self, *_a, **_k):
            return {}

    return _Market()


def test_shadow_ohlcv_respects_symbol_budget_and_skips_legacy(monkeypatch, tmp_path):
    """One cycle fetches at most ohlcv_max_per_cycle, and not a legacy symbol."""
    from services import entry_sensor_loop

    _isolate_watch(monkeypatch, tmp_path)
    entry_sensor_loop.reset_poll_state_for_tests()
    symbols = [f"S{index}/USDT" for index in range(4)]
    cfg = _sensor_cfg("shadow", max_coins=4)
    cfg["shared_watchlist"]["ohlcv_max_per_cycle"] = 2
    fetches: list[str] = []
    entry_sensor_loop._legacy_ohlcv_symbols.add(symbols[0])
    monkeypatch.setattr(
        "services.shared_sensor_watchlist.load_rank_rows",
        lambda *_a, **_k: [
            {"symbol": symbol, "quote_volume_24h": 1_000_000, "relative_strength": 10 - index}
            for index, symbol in enumerate(symbols)
        ],
    )
    monkeypatch.setattr(
        entry_sensor_loop,
        "get_gate_prices_batch",
        lambda rows: {symbol: 1.0 for symbol in rows},
    )
    monkeypatch.setattr(entry_sensor_loop, "get_bot_config", lambda: MagicMock(raw={}))
    orch = MagicMock()
    orch.market = _shadow_market(fetches)
    entry_sensor_loop._observe_shared_shadow(orch, cfg)
    assert fetches == symbols[1:3]
    fetches.clear()
    entry_sensor_loop._observe_shared_shadow(orch, cfg)
    assert fetches == [symbols[3], symbols[1]]


def test_shadow_ohlcv_stops_at_time_budget(monkeypatch, tmp_path):
    """A slow candle stops the rest of the cycle once ohlcv_budget_sec is spent."""
    from services import entry_sensor_loop

    _isolate_watch(monkeypatch, tmp_path)
    entry_sensor_loop.reset_poll_state_for_tests()
    symbols = [f"T{index}/USDT" for index in range(3)]
    cfg = _sensor_cfg("shadow", max_coins=3)
    cfg["shared_watchlist"]["ohlcv_max_per_cycle"] = 3
    cfg["shared_watchlist"]["ohlcv_budget_sec"] = 5
    clock = {"t": 1_000.0, "step": 10.0}
    fetches: list[str] = []
    monkeypatch.setattr(entry_sensor_loop.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(
        "services.shared_sensor_watchlist.load_rank_rows",
        lambda *_a, **_k: [
            {"symbol": symbol, "quote_volume_24h": 1_000_000, "relative_strength": 3 - index}
            for index, symbol in enumerate(symbols)
        ],
    )
    monkeypatch.setattr(
        entry_sensor_loop,
        "get_gate_prices_batch",
        lambda rows: {symbol: 1.0 for symbol in rows},
    )
    monkeypatch.setattr(entry_sensor_loop, "get_bot_config", lambda: MagicMock(raw={}))
    orch = MagicMock()
    orch.market = _shadow_market(fetches, clock=clock)
    entry_sensor_loop._observe_shared_shadow(orch, cfg)
    assert fetches == [symbols[0]]


def test_shadow_ohlcv_skipped_when_budget_missing(monkeypatch, tmp_path):
    from services import entry_sensor_loop

    _isolate_watch(monkeypatch, tmp_path)
    entry_sensor_loop.reset_poll_state_for_tests()
    cfg = _sensor_cfg("shadow")
    cfg["shared_watchlist"].pop("ohlcv_max_per_cycle")
    cfg["shared_watchlist"].pop("ohlcv_budget_sec")
    fetches: list[str] = []
    logs: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "services.shared_sensor_watchlist.load_rank_rows",
        lambda *_a, **_k: [
            {"symbol": "CCC/USDT", "quote_volume_24h": 1_000_000, "relative_strength": 1},
        ],
    )
    monkeypatch.setattr(
        entry_sensor_loop,
        "log",
        lambda message, level="INFO": logs.append((level, str(message))),
    )
    monkeypatch.setattr(entry_sensor_loop, "get_bot_config", lambda: MagicMock(raw={}))
    orch = MagicMock()
    orch.market = _shadow_market(fetches)
    entry_sensor_loop._observe_shared_shadow(orch, cfg)
    assert fetches == []
    assert any(level == "WARNING" and "ohlcv skipped" in message for level, message in logs)


def test_mode_off_polls_only_default(monkeypatch):
    from services import entry_sensor_loop

    seen: list[str] = []
    entry_sensor_loop.reset_poll_state_for_tests()
    monkeypatch.setattr(entry_sensor_loop, "_shared_watchlist_mode", lambda cfg=None: "off")

    @contextmanager
    def _ctx(tid, **_k):
        seen.append(str(tid))
        yield

    monkeypatch.setattr("core.tenant_routing.tenant_cycle_context", _ctx)
    monkeypatch.setattr(entry_sensor_loop, "_poll_once", lambda _orch: None)
    monkeypatch.setattr(entry_sensor_loop, "_entry_sensor_tenants", lambda: [DEFAULT_TENANT])

    def _wait(_sec=0):
        entry_sensor_loop._stop_event.set()

    monkeypatch.setattr(entry_sensor_loop._stop_event, "wait", _wait)
    entry_sensor_loop._loop_main(None)
    assert seen == [DEFAULT_TENANT]


def test_shared_loop_does_not_reload_books(monkeypatch):
    from services import entry_sensor_loop

    marker = {"time_profit_exit_done": True}
    entry_sensor_loop.reset_poll_state_for_tests()
    monkeypatch.setattr(entry_sensor_loop, "_shared_watchlist_mode", lambda cfg=None: "on")

    def _ctx(*_a, **_k):
        marker["time_profit_exit_done"] = False
        raise AssertionError("tenant context on the shared loop")

    monkeypatch.setattr("core.tenant_routing.tenant_cycle_context", _ctx)

    def _poll(_orch, _cfg):
        assert current_tenant_context() is None

    monkeypatch.setattr(entry_sensor_loop, "_poll_shared", _poll)

    def _wait(_sec=0):
        entry_sensor_loop._stop_event.set()

    monkeypatch.setattr(entry_sensor_loop._stop_event, "wait", _wait)
    entry_sensor_loop._loop_main(None)
    assert marker["time_profit_exit_done"] is True


def test_shared_loop_on_a_fresh_thread_does_not_bind(monkeypatch):
    """Same hazard as M-i, for shared mode: the daemon thread must not reload."""
    from services import entry_sensor_loop

    entry_sensor_loop.reset_poll_state_for_tests()
    monkeypatch.setattr(entry_sensor_loop, "_shared_watchlist_mode", lambda cfg=None: "on")
    entered: list[str] = []

    def _ctx(*_a, **_k):
        entered.append("ctx")
        raise AssertionError("bind")

    monkeypatch.setattr("core.tenant_routing.tenant_cycle_context", _ctx)
    monkeypatch.setattr(entry_sensor_loop, "_poll_shared", lambda *_a, **_k: None)

    def _wait(_sec=0):
        entry_sensor_loop._stop_event.set()

    monkeypatch.setattr(entry_sensor_loop._stop_event, "wait", _wait)
    box: dict = {}

    def _run():
        try:
            entry_sensor_loop._loop_main(None)
            box["ok"] = True
        except BaseException as exc:  # noqa: BLE001
            box["exc"] = exc

    thread = threading.Thread(target=_run)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert box.get("ok") is True, box
    assert entered == []


def test_shared_watch_resolves_market_cap_and_rejects_bad_caps(monkeypatch, tmp_path):
    """Shadow and on call resolve_market_cap_usd, not the cache peek.

    Unknown (None) and a cap under the 5M floor are skipped. A resolved cap
    above the floor still notes (shadow) or enqueues (on).
    """
    from services import entry_sensor_loop

    cases = (
        (None, "market cap unknown", True),
        (1_000_000, "market cap $1.0M < $5.0M min", True),
        (50_000_000, "", False),
    )
    for mode in ("shadow", "on"):
        for mcap, reason, rejected in cases:
            _isolate_watch(monkeypatch, tmp_path)
            peek_calls: list[str] = []
            resolve_calls: list[tuple] = []
            logs: list[str] = []
            enqueued: list[dict] = []

            def _peek(symbol, _calls=peek_calls):
                _calls.append(symbol)
                return 100_000_000.0

            def _resolve(
                symbol,
                coin=None,
                *,
                fail_namespace="shared",
                timeout=None,
                _calls=resolve_calls,
                _mcap=mcap,
            ):
                _calls.append((symbol, coin, fail_namespace, timeout))
                return _mcap

            monkeypatch.setattr("data.cmc_market_cap.peek_cached_market_cap_usd", _peek)
            monkeypatch.setattr("data.cmc_market_cap.resolve_market_cap_usd", _resolve)
            monkeypatch.setattr(
                "services.shared_sensor_watchlist.load_rank_rows",
                lambda *_a, **_k: [
                    {
                        "symbol": "BBB/USDT",
                        "quote_volume_24h": 2_000_000,
                        "relative_strength": 40,
                    },
                ],
            )
            monkeypatch.setattr(
                entry_sensor_loop,
                "log",
                lambda message, level="INFO", _logs=logs: _logs.append(str(message)),
            )
            monkeypatch.setattr(
                "services.observe_streams.mirror_record",
                lambda *_a, **_k: None,
            )
            monkeypatch.setattr(entry_sensor_loop, "_cycle_tenant_ids", lambda: ["default"])
            loop, orch = _arm_shared_poll(
                monkeypatch, _sensor_cfg(mode), buys=[], enqueued=enqueued,
            )
            # _arm installs a passing cap. Put the case double back on top of it.
            monkeypatch.setattr("data.cmc_market_cap.peek_cached_market_cap_usd", _peek)
            monkeypatch.setattr("data.cmc_market_cap.resolve_market_cap_usd", _resolve)
            if mode == "shadow":
                loop._observe_shared_shadow(orch, _sensor_cfg(mode))
            else:
                watch_15m_state.set_watch(
                    "BBB/USDT", "4h", reason="shared_watchlist", ttl_hours=24,
                )
                loop._poll_shared(orch, _sensor_cfg(mode))

            assert peek_calls == [], (mode, mcap, peek_calls)
            assert len(resolve_calls) == 1, (mode, mcap, resolve_calls)
            symbol, coin, fail_namespace, timeout = resolve_calls[0]
            assert symbol == "BBB/USDT"
            if mode == "shadow":
                assert coin is None
                assert fail_namespace == "shadow"
                assert timeout is not None and 0 < timeout <= 30
            else:
                assert coin == {"symbol": "BBB/USDT", "timeframe": "4h", "active": True}
                assert fail_namespace == "shared"
                assert timeout is None
            if rejected:
                assert enqueued == [], (mode, mcap)
                assert any(reason in line for line in logs), (mode, mcap, logs)
                assert not any("would_fan_out" in line for line in logs)
            elif mode == "shadow":
                assert any("would_fan_out" in line for line in logs), logs
                assert enqueued == []
            else:
                assert len(enqueued) == 1, (mode, mcap, logs)


def test_shadow_mcap_does_not_start_after_ohlcv_budget(monkeypatch, tmp_path):
    """A candle that spends the 5s budget must not start a CMC lookup."""
    from services import entry_sensor_loop

    _isolate_watch(monkeypatch, tmp_path)
    entry_sensor_loop.reset_poll_state_for_tests()
    symbols = [f"T{index}/USDT" for index in range(3)]
    cfg = _sensor_cfg("shadow", max_coins=3)
    cfg["shared_watchlist"]["ohlcv_max_per_cycle"] = 3
    cfg["shared_watchlist"]["ohlcv_budget_sec"] = 5
    clock = {"t": 1_000.0, "step": 10.0}
    fetches: list[str] = []
    resolve_calls: list[str] = []
    monkeypatch.setattr(entry_sensor_loop.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(
        "services.shared_sensor_watchlist.load_rank_rows",
        lambda *_a, **_k: [
            {"symbol": symbol, "quote_volume_24h": 1_000_000, "relative_strength": 3 - index}
            for index, symbol in enumerate(symbols)
        ],
    )
    monkeypatch.setattr(
        entry_sensor_loop,
        "get_gate_prices_batch",
        lambda rows: {symbol: 1.0 for symbol in rows},
    )
    monkeypatch.setattr(entry_sensor_loop, "get_bot_config", lambda: MagicMock(raw={}))
    monkeypatch.setattr(
        "data.cmc_market_cap.resolve_market_cap_usd",
        lambda symbol, coin=None, **_k: resolve_calls.append(symbol),
    )

    class _Market:
        def fetch_ohlcv(self, symbol, timeframe, limit):
            fetches.append(symbol)
            clock["t"] += clock["step"]
            return object()

        def compute_15m_sensor_metrics(self, *_a, **_k):
            return dict(_SPIKE)

    orch = MagicMock()
    orch.market = _Market()
    entry_sensor_loop._observe_shared_shadow(orch, cfg)
    assert fetches == [symbols[0]]
    assert resolve_calls == []


def test_shadow_cmc_failure_does_not_block_paper_buy(monkeypatch, tmp_path):
    """A shadow CMC miss must not deny the next paper BUY's market-cap check.

    The lookup uses the shadow cache only, and its HTTP timeout stays inside
    the committed 5s ohlcv budget. The risk manager then resolves the same
    symbol on the shared cache and can approve.
    """
    from unittest.mock import MagicMock as _MagicMock

    from data.cmc_market_cap import _FAIL_CACHE, _SHADOW_FAIL_CACHE
    from risk.risk_manager import RiskManager
    from services import entry_sensor_loop
    from tests.unit.test_long_mcap_venue_563 import _buy, _cfg, _eval_env

    assert not isinstance(_REAL_RESOLVE_MARKET_CAP, _MagicMock)
    _isolate_watch(monkeypatch, tmp_path)
    entry_sensor_loop.reset_poll_state_for_tests()
    symbol = "L3/USDT"
    cfg = _sensor_cfg("shadow", max_coins=1)
    cfg["shared_watchlist"]["ohlcv_budget_sec"] = 5
    calls: list[dict] = []

    def _get(*_a, **kwargs):
        calls.append(dict(kwargs))
        resp = _MagicMock()
        if len(calls) == 1:
            resp.status_code = 503
            return resp
        resp.status_code = 200
        resp.json.return_value = {
            "data": {
                "L3": {
                    "symbol": "L3",
                    "quote": {"USD": {"market_cap": 80_000_000}},
                }
            }
        }
        return resp

    monkeypatch.setenv("CMC_API_KEY", "test-key")
    monkeypatch.setattr("data.cmc_market_cap.requests.get", _get)
    monkeypatch.setattr(
        "data.cmc_market_cap.resolve_market_cap_usd",
        _REAL_RESOLVE_MARKET_CAP,
    )
    monkeypatch.setattr(
        "services.shared_sensor_watchlist.load_rank_rows",
        lambda *_a, **_k: [
            {"symbol": symbol, "quote_volume_24h": 2_000_000, "relative_strength": 40},
        ],
    )
    monkeypatch.setattr(
        entry_sensor_loop,
        "get_gate_prices_batch",
        lambda rows: {row: 1.0 for row in rows},
    )
    monkeypatch.setattr(entry_sensor_loop, "get_bot_config", lambda: MagicMock(raw={}))
    monkeypatch.setattr(entry_sensor_loop, "_cycle_tenant_ids", lambda: ["default"])

    class _Market:
        def fetch_ohlcv(self, *_a, **_k):
            return object()

        def compute_15m_sensor_metrics(self, *_a, **_k):
            return dict(_SPIKE)

    orch = MagicMock()
    orch.market = _Market()
    logs: list[str] = []
    monkeypatch.setattr(
        entry_sensor_loop,
        "log",
        lambda message, level="INFO": logs.append(str(message)),
    )
    entry_sensor_loop._observe_shared_shadow(orch, cfg)

    assert len(calls) == 1
    assert calls[0]["timeout"] <= 5
    assert calls[0]["timeout"] > 0
    assert "L3" in _SHADOW_FAIL_CACHE
    assert "L3" not in _FAIL_CACHE
    assert any("market cap unknown" in line for line in logs)
    assert not any("would_fan_out" in line for line in logs)

    rm = RiskManager(_cfg())
    with _eval_env(rm, patch_mcap=False):
        dec = rm.evaluate(_buy(symbol=symbol, source="auto"), "4h", source="auto")
    assert len(calls) == 2, calls
    assert calls[1]["timeout"] == 12
    assert dec.approved is True, f"{dec.code}: {dec.message}"
    assert dec.code != "long_mcap"


_SET = settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])


@_SET
@given(
    max_coins=st.integers(min_value=0, max_value=8),
    n=st.integers(min_value=0, max_value=25),
    rank_by=st.sampled_from(["relative_strength", "quote_volume_24h", "blended"]),
    data=st.data(),
)
def test_rank_never_exceeds_config_max(max_coins, n, rank_by, data):
    rows = [
        {
            "symbol": f"C{index}/USDT",
            "quote_volume_24h": data.draw(
                st.floats(min_value=0, max_value=1e9, allow_nan=False, allow_infinity=False)
            ),
            "relative_strength": data.draw(
                st.floats(min_value=-90, max_value=400, allow_nan=False, allow_infinity=False)
            ),
        }
        for index in range(n)
    ]
    ranked = rank_shared_candidates(
        rows,
        rank_by=rank_by,
        seed_sources=["relative_strength", "quote_volume_24h"],
        max_coins=max_coins,
        min_quote_volume=None,
    )
    if max_coins <= 0:
        assert ranked == []
    else:
        assert len(ranked) <= max_coins
    assert len({row["symbol"] for row in ranked}) == len(ranked)


@_SET
@given(mode=st.sampled_from(["shadow", "on"]))
def test_shared_poll_leaks_no_tenant_context(mode, monkeypatch, tmp_path):
    _isolate_watch(monkeypatch, tmp_path)
    watch_15m_state.set_watch("BBB/USDT", "4h", reason="shared_watchlist", ttl_hours=24)
    cfg = _sensor_cfg(mode)
    enqueued: list = []
    loop, orch = _arm_shared_poll(monkeypatch, cfg, buys=[], enqueued=enqueued)
    contexts: list[str] = []

    def _ctx(*_a, **_k):
        contexts.append("ctx")
        raise AssertionError("tenant context")

    monkeypatch.setattr("core.tenant_routing.tenant_cycle_context", _ctx)
    monkeypatch.setattr(
        "services.shared_sensor_watchlist.load_rank_rows",
        lambda *_a, **_k: [
            {"symbol": "CCC/USDT", "quote_volume_24h": 1_000_000, "relative_strength": 1},
        ],
    )
    assert current_tenant_context() is None
    if mode == "shadow":
        loop._observe_shared_shadow(orch, cfg)
        assert enqueued == []
    else:
        loop._poll_shared(orch, cfg)
    assert current_tenant_context() is None
    assert contexts == []
