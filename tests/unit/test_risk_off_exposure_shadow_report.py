"""Parser for RISK_OFF exposure shadow logs. No orders and no network."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from tools.risk_off_exposure_shadow_report import (
    compare_per_unit,
    load_measurement_config,
    main,
    parse_shadow_log,
    stamp_to_utc,
)


def test_display_stamp_converts_with_the_config_zone():
    zone = "Europe/Berlin"
    stamp = "2026-12-23 17:00:00"
    expected = (
        datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        .replace(tzinfo=ZoneInfo(zone))
        .astimezone(timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    assert stamp_to_utc(stamp, zone) == expected
    assert stamp_to_utc(stamp, None) is None


def test_summary_attaches_the_preceding_would_trim_and_the_config_cap(tmp_path):
    cfg = {
        "risk": {"risk_off_exposure_limit": {"max_exposure_pct": 0.42}},
        "observability": {"display_timezone": "UTC"},
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    measured = load_measurement_config(str(path))
    text = "\n".join([
        "[2026-12-23 16:00:00] [INFO] risk_off_exposure would_trim "
        "tenant=default symbol=AAA/USDT timeframe=15m fraction=1.0000 "
        "price=10.00000000 unreal_pct=-50.0000",
        "[2026-12-23 16:00:00] [INFO] risk_off_exposure summary "
        "tenant=default reason=shadow invested_ratio=0.8000 cash=1000.00 "
        "would_trim=1 unpriced=0",
        "[2026-12-23 16:00:01] [INFO] risk_off_exposure summary "
        "tenant=henry reason=tenant invested_ratio=na cash=na "
        "would_trim=0 unpriced=na",
    ])
    rows = parse_shadow_log(text, display_tz=measured["display_timezone"], cap=measured["cap"])
    assert rows[0]["tenant"] == "default"
    assert rows[0]["timestamp_utc"] == "2026-12-23T16:00:00Z"
    assert rows[0]["exposure"] == 0.8
    assert rows[0]["cap"] == 0.42
    assert rows[0]["positions"][0]["symbol"] == "AAA/USDT"
    assert rows[0]["positions"][0]["price"] == 10.0
    assert rows[1]["tenant"] == "henry"
    assert rows[1]["positions"] == []
    assert rows[1]["exposure"] is None


def test_compare_uses_the_callers_round_trip_and_writes_no_order(tmp_path, capsys):
    decision = 10.0
    later = 12.0
    cost = 0.007
    out = compare_per_unit(decision, later, cost)
    side = cost / 2.0
    assert out["trim_proceeds_per_unit"] == decision * (1.0 - side)
    assert out["hold_proceeds_per_unit"] == later * (1.0 - side)
    assert out["trim_minus_hold_per_unit"] == out["trim_proceeds_per_unit"] - out["hold_proceeds_per_unit"]

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({
        "risk": {"risk_off_exposure_limit": {"max_exposure_pct": 0.42}},
        "observability": {"display_timezone": "UTC"},
    }), encoding="utf-8")
    log = tmp_path / "aria_log.txt"
    log.write_text(
        "[2026-12-23 16:00:00] [INFO] risk_off_exposure would_trim "
        "tenant=default symbol=AAA/USDT timeframe=15m fraction=1.0000 "
        "price=10.00000000 unreal_pct=-50.0000\n"
        "[2026-12-23 16:00:00] [INFO] risk_off_exposure summary "
        "tenant=default reason=shadow invested_ratio=0.8000 cash=1000.00 "
        "would_trim=1 unpriced=0\n"
        "[2026-12-23 16:00:01] [INFO] risk_off_exposure summary "
        "tenant=henry reason=tenant invested_ratio=na cash=na "
        "would_trim=0 unpriced=na\n",
        encoding="utf-8",
    )
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"AAA/USDT": later}), encoding="utf-8")
    code = main([
        "--log", str(log),
        "--config", str(cfg),
        "--prices", str(prices),
        "--round-trip-cost", str(cost),
        "--as-of", "2027-01-06T00:00:00Z",
    ])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["as_of"] == "2027-01-06T00:00:00Z"
    assert report["cap"] == 0.42
    assert len(report["rows"]) == 1
    assert report["rows"][0]["tenant"] == "default"
    assert report["rows"][0]["positions"][0]["comparison"]["side_cost"] == side
