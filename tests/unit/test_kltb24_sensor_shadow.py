"""KLTB-24: shadow variants do not change the live entry_sensor_15m decision."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from core.models import TradeOrder
from services.entry_lineage import (
    copy_decision_lineage,
    decision_lineage_from_order,
    lineage_from_mapping,
    public_lineage,
    stamp_decision_on_order,
)
from services.entry_sensor_shadow import (
    build_report,
    build_shadow_record,
    load_jsonl,
    note_inactive_mode_skip,
    note_prefilter_hold,
    reset_for_tests,
)
from services.market_service import MarketService
from strategies.entry_sensor_15m import (
    configured_shadow_variants,
    evaluate_entry_sensor_15m,
    passes_vol_spike_prefilter,
)
from tests.unit.test_market_service_15m import _sample_15m_df

ROOT = Path(__file__).resolve().parents[2]

LIVE = {
    "enabled": True,
    "mode": "active",
    "vol_spike_mult": 3.0,
    "fakeout_min_body_atr_ratio": 0.3,
    "require_ema_breakout": False,
    "block_buy_if_rsi_4h_above": 65,
    "cooldown_after_reject_hours": 2,
}

VARIANTS = [
    {"name": "A1", "require_ema_breakout": True},
    {
        "name": "A2",
        "vol_spike_mult": 4.0,
        "fakeout_min_body_atr_ratio": 0.45,
        "require_ema_breakout": True,
    },
]


def _cfg(*, enabled=True):
    out = dict(LIVE)
    out["shadow_variants"] = {
        "enabled": enabled,
        "max_bytes": 2000000,
        "keep_lines": 2000,
        "dedupe_holds": True,
        "hold_log": "entry_sensor_shadow_variants.jsonl",
        "buy_log": "entry_sensor_shadow_variants_buy.jsonl",
        "variants": copy.deepcopy(VARIANTS),
    }
    out["inactive_skip_log_interval_sec"] = 300
    return out


def _metrics(*, spike=3.5, body=0.5, momentum=False):
    return {
        "volume_spike_ratio": spike,
        "body_atr_ratio": body,
        "price_momentum": momentum,
        "ema9": 1.0,
        "atr_15m": 0.2,
        "close": 1.1,
    }


def _trading(result) -> str:
    payload = {
        "triggered": result.triggered,
        "action": result.action,
        "confidence_boost": result.confidence_boost,
        "rationale": result.rationale,
        "shadow_only": result.shadow_only,
        "volume_spike_ratio": result.volume_spike_ratio,
        "size_mult": result.size_mult,
    }
    return json.dumps(payload, sort_keys=True)


def _allow_writes(monkeypatch, tmp_path):
    monkeypatch.setenv("ENTRY_SENSOR_SHADOW_UNDER_TEST", "1")
    hold = tmp_path / "entry_sensor_shadow_variants.jsonl"
    buy = tmp_path / "entry_sensor_shadow_variants_buy.jsonl"

    def _path(filename=None):
        text = str(filename or "")
        if "buy" in text:
            return str(buy)
        return str(hold)

    monkeypatch.setattr("services.entry_sensor_shadow.shadow_log_path", _path)
    return hold, buy


def test_trading_fields_byte_identical_with_shadow_on_or_off(tmp_path, monkeypatch):
    hold, buy = _allow_writes(monkeypatch, tmp_path)
    cases = (
        _metrics(spike=3.5, body=0.5, momentum=False),
        _metrics(spike=1.2, body=0.1, momentum=False),
        _metrics(spike=5.0, body=0.8, momentum=True),
    )
    for metrics in cases:
        off_cfg = _cfg(enabled=False)
        on_cfg = _cfg(enabled=True)
        off_metrics = copy.deepcopy(metrics)
        on_metrics = copy.deepcopy(metrics)
        off = evaluate_entry_sensor_15m(
            watched=True, metrics=off_metrics, cfg=off_cfg, rsi_4h=50.0,
        )
        on = evaluate_entry_sensor_15m(
            watched=True, metrics=on_metrics, cfg=on_cfg, rsi_4h=50.0,
        )
        assert _trading(off) == _trading(on)
        assert off_cfg == _cfg(enabled=False)
        assert on_cfg == _cfg(enabled=True)
        assert off_metrics == metrics
        assert on_metrics == metrics
        assert passes_vol_spike_prefilter(metrics, off_cfg) == passes_vol_spike_prefilter(
            metrics, on_cfg,
        )
        assert off.shadow_variants == ()
        if on.reached_gates:
            assert {row["name"] for row in on.shadow_variants} == {"A1", "A2"}
    assert not hold.exists()
    assert not buy.exists()


def test_a1_blocks_missing_ema_and_a2_blocks_lower_spike():
    metrics = _metrics(spike=3.5, body=0.5, momentum=False)
    result = evaluate_entry_sensor_15m(
        watched=True, metrics=metrics, cfg=_cfg(), rsi_4h=50.0,
    )
    assert result.triggered is True
    rows = {row["name"]: row for row in result.shadow_variants}
    assert rows["A1"]["would_block"] is True
    assert rows["A1"]["gate"] == "ema_breakout"
    assert rows["A2"]["would_block"] is True
    assert rows["A2"]["gate"] == "vol_spike"
    passed = _metrics(spike=3.5, body=0.5, momentum=True)
    again = evaluate_entry_sensor_15m(
        watched=True, metrics=passed, cfg=_cfg(), rsi_4h=50.0,
    )
    rows = {row["name"]: row for row in again.shadow_variants}
    assert rows["A1"]["would_pass"] is True
    assert rows["A1"]["gate"] == ""
    assert rows["A2"]["would_block"] is True
    assert rows["A2"]["gate"] == "vol_spike"


def test_kill_switch_off_records_nothing(tmp_path, monkeypatch):
    hold, buy = _allow_writes(monkeypatch, tmp_path)
    for enabled in (False, "false", "true", 1, 0, None):
        cfg = _cfg()
        cfg["shadow_variants"]["enabled"] = enabled
        assert configured_shadow_variants(cfg) == []
        result = evaluate_entry_sensor_15m(
            watched=True, metrics=_metrics(momentum=True), cfg=cfg, rsi_4h=50.0,
        )
        assert result.shadow_variants == ()
        assert build_shadow_record(
            symbol="BBB/USDT",
            metrics=_metrics(),
            cfg=cfg,
            rsi_4h=50.0,
            include_rsi=True,
            real_action="BUY",
            real_reason="15m vol spike",
            triggered=True,
        ) is None
    assert note_prefilter_hold(symbol="BBB/USDT", metrics=_metrics(), cfg=_cfg(enabled=False)) is None
    assert not hold.exists()
    assert not buy.exists()


def test_prefilter_record_skips_rsi(tmp_path, monkeypatch):
    reset_for_tests()
    hold, _buy = _allow_writes(monkeypatch, tmp_path)
    record = note_prefilter_hold(
        symbol="BBB/USDT",
        metrics=_metrics(spike=1.0),
        cfg=_cfg(),
        tenant_id="henry",
    )
    assert record is not None
    assert record["rsi_checked"] is False
    assert record["real_decision"] == "HOLD"
    assert record["metrics"]["rsi_4h"] is None
    assert all(row["gate"] != "rsi_4h" for row in record["variants"])
    rows = load_jsonl(str(hold))
    assert rows[0]["record_id"] == record["record_id"]
    full = build_shadow_record(
        symbol="BBB/USDT",
        metrics=_metrics(spike=5.0, momentum=True),
        cfg=_cfg(),
        rsi_4h=80.0,
        include_rsi=True,
        real_action="HOLD",
        real_reason="4h RSI 80.0 > 65.0",
        triggered=False,
        tenant_id="henry",
    )
    assert full["rsi_checked"] is True
    assert full["metrics"]["rsi_4h"] == 80.0


def test_lineage_keeps_sensor_shadow_and_rsi():
    shadow = {
        "record_id": "abc",
        "timestamp": "2026-12-23T00:00:00Z",
        "tenant_id": "default",
        "symbol": "BBB/USDT",
        "real_decision": "BUY",
        "real_action": "BUY",
        "real_reason": "15m vol spike 3.50x",
        "rsi_checked": True,
        "api_key": "do-not-keep",
        "variants": [
            {"name": "A2", "would_pass": False, "would_block": True, "gate": "vol_spike"},
        ],
        "metrics": {
            "volume_spike_ratio": 3.5,
            "body_atr_ratio": 0.5,
            "price_momentum": False,
            "rsi_4h": 50.0,
            "ema": 1.0,
            "atr": 0.2,
            "close": 1.1,
            "candle_open": "2026-12-23T00:00:00Z",
            "candle_still_open": True,
        },
    }

    class Analysis:
        rsi = 55.0
        rationale = "15m vol spike 3.50x"
        sources = ["entry_sensor_15m"]
        timeframe = "4h"
        sensor_shadow = shadow

    order = TradeOrder(type="BUY", symbol="BBB/USDT", price=1.0, source="entry_sensor_15m")
    stamp_decision_on_order(order, Analysis(), timeframe="4h", source="entry_sensor_15m")
    assert order.decision_rsi == 55.0
    assert order.decision_sensor_shadow["record_id"] == "abc"
    assert "api_key" not in order.decision_sensor_shadow
    block = decision_lineage_from_order(order, timeframe="4h")
    assert block["rsi"] == 55.0
    assert block["sensor_shadow"]["record_id"] == "abc"
    again = lineage_from_mapping(block, timeframe="4h", source="entry_sensor_15m")
    assert again["sensor_shadow"]["variants"][0]["gate"] == "vol_spike"
    assert again["rsi"] == 55.0
    projected = public_lineage(again)
    assert projected["sensor_shadow"]["metrics"]["volume_spike_ratio"] == 3.5
    assert "api_key" not in json.dumps(projected)
    rebuilt = TradeOrder(type="BUY", symbol="BBB/USDT", price=1.0)
    copy_decision_lineage(order, rebuilt)
    assert rebuilt.decision_sensor_shadow["record_id"] == "abc"

    class Other:
        rsi = 40.0
        rationale = "tech"
        sources = ["x"]
        sensor_shadow = shadow

    other = TradeOrder(type="BUY", symbol="BBB/USDT", price=1.0, source="x")
    stamp_decision_on_order(other, Other(), timeframe="4h", source="x")
    assert other.decision_rsi == 40.0
    assert other.decision_sensor_shadow is None


def test_inactive_skip_is_rate_limited(monkeypatch):
    reset_for_tests()
    logged = []
    monkeypatch.setattr(
        "services.entry_sensor_shadow.log",
        lambda message, level="INFO": logged.append((level, message)),
    )
    cfg = _cfg()
    assert note_inactive_mode_skip(
        tenant="henry", symbol="BBB/USDT", mode="shadow", cfg=cfg, now=0,
    ) is True
    assert note_inactive_mode_skip(
        tenant="henry", symbol="BBB/USDT", mode="shadow", cfg=cfg, now=10,
    ) is False
    assert note_inactive_mode_skip(
        tenant="henry", symbol="BBB/USDT", mode="shadow", cfg=cfg, now=300,
    ) is True
    bare = dict(LIVE)
    assert note_inactive_mode_skip(
        tenant="henry", symbol="BBB/USDT", mode="shadow", cfg=bare, now=0,
    ) is False
    assert logged == [
        ("INFO", "entry_sensor_15m skip tenant=henry symbol=BBB/USDT: mode=shadow"),
        ("INFO", "entry_sensor_15m skip tenant=henry symbol=BBB/USDT: mode=shadow"),
    ]
    reset_for_tests()


def test_worker_skip_hold_unchanged(monkeypatch):
    from services.eval_queue_runtime import _process_entry_15m_job

    reset_for_tests()
    logged = []
    monkeypatch.setattr(
        "services.entry_sensor_shadow.log",
        lambda message, level="INFO": logged.append((level, message)),
    )
    cfg = _cfg()
    cfg["mode"] = "shadow"
    monkeypatch.setattr(
        "services.eval_queue_runtime.get_bot_config",
        lambda: SimpleNamespace(entry_sensor_15m_config=cfg),
    )
    monkeypatch.setattr(
        "services.eval_queue_runtime._has_open_position",
        lambda *_a, **_k: False,
    )
    monkeypatch.setattr(
        "strategies.entry_sensor_15m.consume_pending_sensor_metrics",
        lambda *_a, **_k: _metrics(spike=5.0, momentum=True),
    )
    monkeypatch.setattr(
        "strategies.watch_15m_state.hours_since_sensor_reject",
        lambda *_a, **_k: None,
    )
    job = SimpleNamespace(symbol="BBB/USDT", timeframe="4h", tenant_id="henry")
    orchestrator = SimpleNamespace(market=SimpleNamespace())
    expected = {"action": "HOLD", "symbol": "BBB/USDT", "normalized_action": "HOLD"}
    assert _process_entry_15m_job(orchestrator, job, 1.0, {"symbol": "BBB/USDT"}) == expected
    assert _process_entry_15m_job(orchestrator, job, 1.0, {"symbol": "BBB/USDT"}) == expected
    assert len(logged) == 1
    assert logged[0][0] == "INFO"
    assert logged[0][1] == "entry_sensor_15m skip tenant=henry symbol=BBB/USDT: mode=shadow"
    reset_for_tests()


def test_report_blocked_buy_outcome(tmp_path):
    records = [
        {
            "record_id": "r1",
            "symbol": "BBB/USDT",
            "tenant_id": "default",
            "timestamp": "2026-12-23T00:00:00Z",
            "real_decision": "BUY",
            "variants": [
                {"name": "A2", "would_pass": False, "would_block": True, "gate": "vol_spike"},
            ],
        },
        {
            "record_id": "r2",
            "symbol": "BBB/USDT",
            "tenant_id": "default",
            "timestamp": "2026-12-23T01:00:00Z",
            "real_decision": "HOLD",
            "variants": [
                {"name": "A2", "would_pass": False, "would_block": True, "gate": "ema_breakout"},
            ],
        },
    ]
    orders = {
        "orders": [
            {
                "id": "b1",
                "side": "buy",
                "entry_lineage": {"sensor_shadow": {"record_id": "r1"}},
            },
            {
                "id": "s1",
                "side": "sell",
                "pnl": 10,
                "exit_lineage": {"allocations": [{"entry_order_id": "b1", "qty": 2}]},
            },
        ],
    }
    lots = {
        "lots": [
            {
                "amount": 2,
                "current_price": 6,
                "average_entry": 5,
                "realized_pnl": 99,
                "entry_lineage": {"sensor_shadow": {"record_id": "r1"}},
            },
        ],
    }
    from tools.sensor_shadow_report import main

    records_path = tmp_path / "rows.jsonl"
    orders_path = tmp_path / "orders.json"
    lots_path = tmp_path / "lots.json"
    records_path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    orders_path.write_text(json.dumps(orders), encoding="utf-8")
    lots_path.write_text(json.dumps(lots), encoding="utf-8")
    captured = {}

    def _dump(payload, stream, indent=None):
        captured["report"] = payload

    import tools.sensor_shadow_report as report_mod

    original = report_mod.json.dump
    report_mod.json.dump = _dump
    try:
        assert main([
            "--records", str(records_path),
            "--orders", str(orders_path),
            "--lots", str(lots_path),
        ]) == 0
    finally:
        report_mod.json.dump = original
    report = captured["report"]
    direct = build_report(records, orders["orders"], lots["lots"])
    assert report == direct
    variant = report["variants"]["A2"]
    assert variant["real_buys"] == 1
    assert variant["would_block"] == 1
    assert variant["blocked_realised_pnl"] == 10
    assert variant["blocked_open_mtm"] == 2
    assert variant["blocked_outcome"] == 12


def test_candle_still_open_from_bar_width():
    df = _sample_15m_df(30, spike_last=True)
    plain = MarketService.compute_15m_sensor_metrics(df)
    assert plain is not None
    assert "candle_open" not in plain
    assert "candle_still_open" not in plain
    start = 1_700_000_000
    df["ts"] = [start + i * 900 for i in range(30)]
    last_open = start + 29 * 900
    still = MarketService.compute_15m_sensor_metrics(
        df,
        now=datetime.fromtimestamp(last_open + 100, tz=timezone.utc),
    )
    closed = MarketService.compute_15m_sensor_metrics(
        df,
        now=datetime.fromtimestamp(last_open + 900, tz=timezone.utc),
    )
    assert still["candle_still_open"] is True
    assert closed["candle_still_open"] is False
    assert still["candle_open"].endswith("Z")
    ms = df.copy()
    ms["ts"] = df["ts"] * 1000
    scaled = MarketService.compute_15m_sensor_metrics(
        ms,
        now=datetime.fromtimestamp(last_open + 100, tz=timezone.utc),
    )
    assert scaled["candle_open"] == still["candle_open"]
    assert scaled["candle_still_open"] is True
    assert still["metrics_at"] is not None


def test_candle_flag_uses_fetch_time_and_null_when_unknown():
    df = _sample_15m_df(30, spike_last=True)
    start = 1_700_000_000
    df["ts"] = [start + i * 900 for i in range(30)]
    last_open = start + 29 * 900
    unknown = MarketService.compute_15m_sensor_metrics(df)
    assert unknown["candle_open"].endswith("Z")
    assert unknown["candle_still_open"] is None
    assert unknown["metrics_at"] is None
    fetched = last_open + 100
    df.attrs["ohlcv_fetched_at"] = fetched
    scored_late = datetime.fromtimestamp(last_open + 900, tz=timezone.utc)
    still = MarketService.compute_15m_sensor_metrics(df, now=scored_late)
    assert still["candle_still_open"] is True
    assert still["metrics_at"] == datetime.fromtimestamp(fetched, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def test_bad_candle_ts_does_not_raise():
    df = _sample_15m_df(30, spike_last=True)
    df["ts"] = [1.7e18] * 30
    out = MarketService.compute_15m_sensor_metrics(df)
    assert out is not None
    assert out.get("candle_still_open") is None
    df["ts"] = [float("inf")] * 30
    again = MarketService.compute_15m_sensor_metrics(df)
    assert again is not None
    assert again.get("candle_still_open") is None


def test_committed_config_pins_a1_a2():
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    sensor = cfg["entry_sensor_15m"]
    assert sensor["vol_spike_mult"] == 3.0
    assert sensor["fakeout_min_body_atr_ratio"] == 0.3
    assert sensor["require_ema_breakout"] is False
    assert sensor["block_buy_if_rsi_4h_above"] == 65
    block = sensor["shadow_variants"]
    assert block["enabled"] is True
    assert block["max_bytes"] == 2000000
    assert block["keep_lines"] == 2000
    assert block["dedupe_holds"] is True
    assert block["hold_log"] == "entry_sensor_shadow_variants.jsonl"
    assert block["buy_log"] == "entry_sensor_shadow_variants_buy.jsonl"
    assert sensor["inactive_skip_log_interval_sec"] == 300
    named = {item["name"]: item for item in block["variants"]}
    assert named["A1"] == {"name": "A1", "require_ema_breakout": True}
    assert named["A2"] == {
        "name": "A2",
        "vol_spike_mult": 4.0,
        "fakeout_min_body_atr_ratio": 0.45,
        "require_ema_breakout": True,
    }


def test_gate_boundaries_pin_live_rationale():
    """Each live gate's pass and fail text is pinned, including the boundary."""
    passing = _metrics(spike=3.5, body=0.5, momentum=True)
    cases = (
        (_metrics(spike=2.99, body=0.5, momentum=True), 50.0, False, "vol spike 2.99x < 3.0x"),
        (_metrics(spike=3.0, body=0.5, momentum=True), 50.0, True, "15m vol spike 3.00x, EMA9 breakout"),
        (passing, 65.0, True, "15m vol spike 3.50x, EMA9 breakout"),
        (passing, 65.1, False, "4h RSI 65.1 > 65.0"),
        (_metrics(spike=3.5, body=0.29, momentum=True), 50.0, False, "body/atr 0.29 < 0.3"),
        (_metrics(spike=3.5, body=0.30, momentum=True), 50.0, True, "15m vol spike 3.50x, EMA9 breakout"),
        (_metrics(spike=3.5, body=0.5, momentum=False), 50.0, True, "15m vol spike 3.50x"),
    )
    ema_cfg = _cfg()
    ema_cfg["require_ema_breakout"] = True
    for metrics, rsi, triggered, rationale in cases:
        for enabled in (False, True):
            result = evaluate_entry_sensor_15m(
                watched=True,
                metrics=copy.deepcopy(metrics),
                cfg=_cfg(enabled=enabled),
                rsi_4h=rsi,
            )
            assert result.triggered is triggered
            assert result.rationale == rationale
            assert result.action == ("BUY" if triggered else "HOLD")
    blocked = evaluate_entry_sensor_15m(
        watched=True,
        metrics=_metrics(spike=3.5, body=0.5, momentum=False),
        cfg=ema_cfg,
        rsi_4h=50.0,
    )
    assert blocked.triggered is False
    assert blocked.rationale == "EMA breakout required but not met"
    assert blocked.action == "HOLD"


def test_open_lot_mtm_comes_from_lot_lineage_record():
    from services.entry_lineage import lot_lineage_record
    from services.entry_sensor_shadow import outcome_for_record

    shadow = {
        "record_id": "r1",
        "timestamp": "2026-12-23T00:00:00Z",
        "tenant_id": "default",
        "symbol": "BBB/USDT",
        "sensor_triggered": True,
        "shadow_only": False,
        "final_action": "BUY",
        "real_decision": "BUY",
        "real_action": "BUY",
        "real_reason": "15m vol spike 3.50x",
        "rsi_checked": True,
        "variants": [
            {"name": "A2", "would_pass": False, "would_block": True, "gate": "vol_spike"},
        ],
        "metrics": {"volume_spike_ratio": 3.5, "close": 1.1},
    }

    class Analysis:
        rsi = 50.0
        rationale = "15m vol spike 3.50x"
        sources = ["entry_sensor_15m"]
        timeframe = "4h"
        sensor_shadow = shadow

    order = TradeOrder(type="BUY", symbol="BBB/USDT", price=5.0, source="entry_sensor_15m")
    order.order_id = "b1"
    stamp_decision_on_order(order, Analysis(), timeframe="4h", source="entry_sensor_15m")
    lineage = decision_lineage_from_order(order, timeframe="4h")
    lot_block = lot_lineage_record(lineage, order_id="b1")
    assert lot_block["sensor_shadow"]["record_id"] == "r1"
    assert lot_block["entry_order_id"] == "b1"
    priced = {
        "amount": 2,
        "current_price": 6,
        "average_entry": 5,
        "entry_lineage": copy.deepcopy(lot_block),
    }
    priced["entry_lineage"].pop("sensor_shadow")
    orders = [{
        "id": "b1",
        "side": "buy",
        "status": "filled",
        "entry_lineage": {"sensor_shadow": shadow, "entry_order_id": "b1"},
    }]
    outcome = outcome_for_record(shadow, orders, [priced])
    assert outcome["matched"] is True
    assert outcome["open_mtm"] == 2
    assert outcome["open_unpriced"] == 0

    unpriced = {
        "amount": 2,
        "average_entry": 5,
        "entry_lineage": {"entry_order_id": "b1"},
    }
    report = build_report([], orders, [unpriced])
    assert report["open_lots_without_price"] == 1
    variant = report["variants"]["A2"]
    assert variant["real_buys"] == 1
    assert variant["would_block"] == 1
    assert variant["blocked_open_mtm"] is None
    assert variant["unmatched"] == 0

    noise = dict(shadow)
    noise["record_id"] = "r-unmatched"
    noise["real_decision"] = "BUY"
    noise["final_action"] = "HOLD"
    noise["sensor_triggered"] = True
    missed = build_report([noise], [], [])
    assert missed["variants"]["A2"]["real_buys"] == 0
    assert missed["variants"]["A2"]["unmatched"] == 1
    assert missed["variants"]["A2"]["would_block"] == 0


def test_report_cli_reads_order_snapshot_without_jsonl(tmp_path):
    from tools.sensor_shadow_report import main

    shadow = {
        "record_id": "r1",
        "symbol": "BBB/USDT",
        "tenant_id": "default",
        "sensor_triggered": True,
        "final_action": "BUY",
        "variants": [
            {"name": "A1", "would_pass": False, "would_block": True, "gate": "ema_breakout"},
        ],
    }
    orders = tmp_path / "orders.json"
    lots = tmp_path / "lots.json"
    obs = tmp_path / "obs.json"
    orders.write_text(json.dumps({
        "orders": [{
            "id": "b1",
            "side": "buy",
            "status": "filled",
            "entry_lineage": {"sensor_shadow": shadow, "entry_order_id": "b1"},
        }],
    }), encoding="utf-8")
    lots.write_text(json.dumps({
        "lots": [{
            "amount": 2,
            "current_price": 6,
            "average_entry": 5,
            "entry_lineage": {"entry_order_id": "b1"},
        }],
    }), encoding="utf-8")
    obs.write_text(json.dumps([shadow]), encoding="utf-8")
    captured = {}

    def _dump(payload, stream, indent=None):
        captured["report"] = payload

    import tools.sensor_shadow_report as report_mod

    original = report_mod.json.dump
    report_mod.json.dump = _dump
    try:
        assert main(["--orders", str(orders), "--lots", str(lots), "--obs", str(obs)]) == 0
    finally:
        report_mod.json.dump = original
    variant = captured["report"]["variants"]["A1"]
    assert variant["real_buys"] == 1
    assert variant["would_block"] == 1
    assert variant["blocked_open_mtm"] == 2
    assert captured["report"]["open_lots_without_price"] == 0


def test_hold_dedupe_and_buy_file(tmp_path, monkeypatch):
    from services.entry_sensor_shadow import publish_shadow_record

    reset_for_tests()
    hold, buy = _allow_writes(monkeypatch, tmp_path)
    metrics = _metrics(spike=1.0)
    metrics["candle_open"] = "2026-12-23T12:00:00Z"
    cfg = _cfg()
    first = note_prefilter_hold(symbol="BBB/USDT", metrics=metrics, cfg=cfg, tenant_id="henry")
    note_prefilter_hold(symbol="BBB/USDT", metrics=metrics, cfg=cfg, tenant_id="henry")
    assert first is not None
    assert len(load_jsonl(str(hold))) == 1
    changed = _metrics(spike=1.5)
    changed["candle_open"] = metrics["candle_open"]
    note_prefilter_hold(symbol="BBB/USDT", metrics=changed, cfg=cfg, tenant_id="henry")
    assert len(load_jsonl(str(hold))) == 1
    other_gate = _metrics(spike=5.0, body=0.1)
    other_gate["candle_open"] = metrics["candle_open"]
    note_prefilter_hold(symbol="BBB/USDT", metrics=other_gate, cfg=cfg, tenant_id="henry")
    rows = load_jsonl(str(hold))
    assert len(rows) == 2
    assert rows[0]["variants"][0]["gate"] == "vol_spike"
    assert rows[1]["variants"][0]["gate"] == "body_atr"
    triggered = build_shadow_record(
        symbol="BBB/USDT",
        metrics=metrics,
        cfg=cfg,
        rsi_4h=50.0,
        include_rsi=True,
        real_action="BUY",
        real_reason="15m vol spike 3.50x",
        triggered=True,
        shadow_only=False,
        final_action="BUY",
        tenant_id="henry",
    )
    publish_shadow_record(triggered, cfg)
    buy_rows = load_jsonl(str(buy))
    assert [row["record_id"] for row in buy_rows] == [triggered["record_id"]]
    assert triggered["record_id"] not in {row["record_id"] for row in load_jsonl(str(hold))}
    reset_for_tests()


def test_missing_rotation_limits_warn_once(monkeypatch):
    from services.entry_sensor_shadow import _rotate_limits

    reset_for_tests()
    logged = []
    monkeypatch.setattr(
        "services.entry_sensor_shadow.log",
        lambda message, level="INFO": logged.append((level, message)),
    )
    cfg = _cfg()
    del cfg["shadow_variants"]["max_bytes"]
    del cfg["shadow_variants"]["keep_lines"]
    assert _rotate_limits(cfg) is None
    assert _rotate_limits(cfg) is None
    warnings = [message for level, message in logged if level == "WARNING"]
    assert warnings == [
        "entry_sensor_15m shadow rotation limits missing or invalid; rotation skipped",
    ]
    reset_for_tests()


def test_attach_requires_symbol_and_tenant_and_skips_backtest(tmp_path, monkeypatch):
    from services.entry_sensor_shadow import attach_final_shadow, pause_shadow_publish

    hold, buy = _allow_writes(monkeypatch, tmp_path)
    record = build_shadow_record(
        symbol="BBB/USDT",
        metrics=_metrics(momentum=True),
        cfg=_cfg(),
        rsi_4h=50.0,
        include_rsi=True,
        real_action="BUY",
        real_reason="15m vol spike 3.50x, EMA9 breakout",
        triggered=True,
        final_action=None,
        tenant_id="default",
    )
    assert record["real_decision"] is None
    other = attach_final_shadow(
        record,
        symbol="CCC/USDT",
        tenant_id="default",
        final_action="BUY",
        cfg=_cfg(),
        publish=True,
    )
    assert other is None
    stamped = attach_final_shadow(
        record,
        symbol="BBB/USDT",
        tenant_id="default",
        final_action="HOLD",
        cfg=_cfg(),
        publish=True,
    )
    assert stamped["final_action"] == "HOLD"
    assert stamped["real_decision"] == "HOLD"
    assert stamped["sensor_triggered"] is True
    assert len(load_jsonl(str(buy))) == 1
    with pause_shadow_publish():
        again = build_shadow_record(
            symbol="BBB/USDT",
            metrics=_metrics(momentum=True),
            cfg=_cfg(),
            rsi_4h=50.0,
            include_rsi=True,
            real_action="BUY",
            real_reason="15m vol spike 3.50x, EMA9 breakout",
            triggered=True,
            tenant_id="default",
        )
        attach_final_shadow(
            again,
            symbol="BBB/USDT",
            tenant_id="default",
            final_action="BUY",
            cfg=_cfg(),
            publish=True,
        )
    assert len(load_jsonl(str(buy))) == 1
    assert not hold.exists()


def test_hold_dedupe_remembers_after_a_successful_write(tmp_path, monkeypatch):
    from services import observability_store
    from services.entry_sensor_shadow import _hold_signatures

    reset_for_tests()
    hold, _buy = _allow_writes(monkeypatch, tmp_path)
    metrics = _metrics(spike=1.0)
    metrics["candle_open"] = "2026-12-23T12:00:00Z"
    cfg = _cfg()
    calls = {"n": 0}
    real_append = observability_store.append_jsonl

    def _flaky(path, record):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk")
        real_append(path, record)

    monkeypatch.setattr(observability_store, "append_jsonl", _flaky)
    note_prefilter_hold(symbol="BBB/USDT", metrics=metrics, cfg=cfg, tenant_id="henry")
    assert _hold_signatures == {}
    note_prefilter_hold(symbol="BBB/USDT", metrics=metrics, cfg=cfg, tenant_id="henry")
    assert len(load_jsonl(str(hold))) == 1
    assert len(_hold_signatures) == 1
    note_prefilter_hold(symbol="BBB/USDT", metrics=metrics, cfg=cfg, tenant_id="henry")
    assert len(load_jsonl(str(hold))) == 1
    later = dict(metrics)
    later["candle_open"] = "2026-12-23T12:15:00Z"
    note_prefilter_hold(symbol="BBB/USDT", metrics=later, cfg=cfg, tenant_id="henry")
    assert len(load_jsonl(str(hold))) == 2
    assert len(_hold_signatures) == 1
    reset_for_tests()


def test_unmatched_counts_one_candle_once():
    base = {
        "record_id": "a",
        "tenant_id": "henry",
        "symbol": "BBB/USDT",
        "sensor_triggered": True,
        "final_action": "HOLD",
        "real_decision": "HOLD",
        "variants": [
            {"name": "A2", "would_pass": False, "would_block": True, "gate": "vol_spike"},
        ],
        "metrics": {"candle_open": "2026-12-23T12:00:00Z"},
    }
    second = dict(base)
    second["record_id"] = "b"
    second["metrics"] = {"candle_open": "2026-12-23T12:00:00Z"}
    third = dict(base)
    third["record_id"] = "c"
    third["metrics"] = {"candle_open": "2026-12-23T12:15:00Z"}
    report = build_report([base, second, third], [], [])
    variant = report["variants"]["A2"]
    assert variant["unmatched"] == 2
    assert variant["real_buys"] == 0
    assert variant["would_block"] == 0


def test_x_account_backtester_pauses_shadow_publish(tmp_path, monkeypatch):
    from intelligence.x_account_backtest import XAccountBacktester
    from services.entry_sensor_shadow import _publish_enabled, publish_shadow_record
    from x_analyzer import XSignal

    reset_for_tests()
    _hold, buy = _allow_writes(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "intelligence.x_account_backtest.get_indicators_at_time",
        lambda *args, **kwargs: {
            "rsi": 40.0,
            "lower_bb": 1.0,
            "vol_multiplier": 1.0,
            "close": 1.0,
        },
    )
    seen = {}

    def _eval(coin, market, x_signals=None):
        seen["enabled"] = _publish_enabled.get()
        record = build_shadow_record(
            symbol="BBB/USDT",
            metrics=_metrics(momentum=True),
            cfg=_cfg(),
            rsi_4h=50.0,
            include_rsi=True,
            real_action="BUY",
            real_reason="15m vol spike 3.50x",
            triggered=True,
            final_action="BUY",
            tenant_id="default",
        )
        publish_shadow_record(record, _cfg())
        return SimpleNamespace(recommended=False, normalized_action="HOLD")

    backtester = XAccountBacktester(config={
        "accuracy": {"buy_success_pct": 3.0, "sell_success_pct": -2.0},
        "max_usdt_per_trade": 150,
        "x_backtest": {
            "max_hold_days": 7,
            "target_tolerance_pct": 0.5,
            "min_signal_age_hours": 24,
        },
    })
    backtester.analyzer.get_trust_score = lambda account: 70.0
    backtester._decision_engine.evaluate_with_market = _eval
    parsed = XSignal(account="acct", coin="BBB", action="BUY", confidence=80, rationale="x")
    would, action, rsi = backtester._evaluate_bot_strategy(
        parsed, 1.0, datetime(2026, 12, 23, tzinfo=timezone.utc),
    )
    assert seen["enabled"] is False
    assert would is False
    assert action == "HOLD"
    assert rsi == 40.0
    assert not buy.exists()
    reset_for_tests()


def _decision_blob(analysis) -> str:
    payload = {
        "action": analysis.action,
        "normalized_action": analysis.normalized_action,
        "rationale": analysis.rationale,
        "confidence": analysis.confidence,
        "dca_usdt": float(getattr(analysis, "dca_usdt", 0) or 0),
    }
    return json.dumps(payload, sort_keys=True)


def test_engine_decision_identical_with_shadow_off_on_and_raising(tmp_path, monkeypatch):
    from unittest.mock import patch

    from core.config import BotConfig
    from strategies.decision_engine import DecisionEngine
    from strategies.entry_sensor_15m import clear_pending_for_tests, set_pending_sensor_metrics
    from strategies.positions import clear_positions_memory
    from strategies import watch_15m_state
    import data_manager

    reset_for_tests()
    _allow_writes(monkeypatch, tmp_path)
    clear_pending_for_tests()
    clear_positions_memory()
    watch_15m_state.reset_cache_for_tests()
    monkeypatch.setattr(watch_15m_state, "_state_path", lambda: str(tmp_path / "watch.demo.json"))
    symbol = "XENTRY15/USDT"
    coin = {
        "symbol": symbol,
        "timeframe": "4h",
        "active": True,
        "strategy_params": {
            "rsi_buy_low": 25,
            "rsi_buy_high": 55,
            "volume_multiplier": 1.5,
            "stop_loss_pct": 50,
        },
    }
    indicators = {
        "rsi": 42.0,
        "lower_bb": 0.95,
        "middle_bb": 1.0,
        "upper_bb": 1.05,
        "vol_multiplier": 1.0,
        "atr": 0.03,
        "atr_pct": 3.0,
    }
    metrics = {"volume_spike_ratio": 3.5, "body_atr_ratio": 0.5, "price_momentum": True}

    def _bot(enabled):
        raw = copy.deepcopy(data_manager.get_config())
        sensor = dict(raw.get("entry_sensor_15m") or {})
        sensor.update(_cfg(enabled=enabled))
        sensor["mode"] = "active"
        sensor["hold_override_by_mode"] = {
            "GRID": "slice_only",
            "HYBRID": "allow_with_conditions",
            "MOMENTUM": "legacy",
            "DEFENSIVE": "off",
        }
        raw["entry_sensor_15m"] = sensor
        raw["regime_detector"] = {**(raw.get("regime_detector") or {}), "enabled": False}
        raw["strategy_allocator"] = {**(raw.get("strategy_allocator") or {}), "enabled": False}
        raw["max_usdt_per_trade"] = 2500
        risk = dict(raw.get("risk") or {})
        risk["min_trade_usdt"] = 50
        risk["venue_quality"] = {**(risk.get("venue_quality") or {}), "enabled": False}
        raw["risk"] = risk
        return BotConfig(raw=raw)

    def _run(enabled, raiser=False):
        clear_pending_for_tests()
        set_pending_sensor_metrics(symbol, dict(metrics))
        watch_15m_state.set_watch(symbol, "4h", rsi_4h=42.0)
        monkeypatch.setattr("strategies.decision_engine.get_bot_config", lambda *_a, **_k: _bot(enabled))
        engine = DecisionEngine()
        if raiser:
            def _boom(*_a, **_k):
                raise RuntimeError("shadow publisher failed")

            monkeypatch.setattr("services.entry_sensor_shadow.publish_shadow_record", _boom)
        with patch.object(engine.market, "fetch_indicators", return_value=indicators), patch.object(
            engine.market, "fetch_ohlcv_and_indicators", return_value=(None, indicators),
        ), patch.object(
            engine.market, "fetch_15m_sensor_metrics", return_value=None,
        ), patch.object(engine.market, "fetch_funding_rate", return_value=None), patch(
            "data.cmc_market_cap.resolve_market_cap_usd", return_value=25_000_000,
        ), patch(
            "price_fetcher.is_gate_tradeable", return_value=True,
        ), patch(
            "price_fetcher.is_listed_on_exchange", return_value=True,
        ), patch(
            "price_fetcher.get_ticker_price", return_value=1.0,
        ), patch(
            "price_fetcher.get_gate_prices_batch",
            side_effect=lambda symbols: {item: 1.0 for item in symbols},
        ), patch(
            "services.venue_quality.check_venue_for_buy",
            return_value=SimpleNamespace(ok=True, reasons=["fixture"]),
        ):
            return engine.evaluate(coin, 1.0)

    off = _run(False)
    on = _run(True)
    raised = _run(True, raiser=True)
    assert off.action == "BUY"
    assert "15m vol spike 3.50x, EMA9 breakout" in (off.rationale or "")
    assert _decision_blob(off) == _decision_blob(on) == _decision_blob(raised)
    assert on.sensor_shadow["sensor_triggered"] is True
    assert on.sensor_shadow["final_action"] == on.action
    assert off.sensor_shadow is None
    clear_pending_for_tests()
    clear_positions_memory()
    watch_15m_state.reset_cache_for_tests()
    reset_for_tests()
