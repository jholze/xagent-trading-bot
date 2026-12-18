"""KLTB-17: per-tenant MOMENTUM hold_override, block log, shadow places no order."""

from __future__ import annotations

from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

from strategies.sensor_entry_policy import (
    apply_sensor_hold_policy,
    hold_override_mode,
    note_sensor_hold_drop,
    resolve_momentum_hold_mode,
    resolve_sensor_usdt,
)
from strategies.trading_modes import MODE_MOMENTUM

_ALLOWED = ("block", "shadow", "allow_with_conditions")
_SIZE = {
    "max_usdt_absolute": 1000,
    "size_hint_by_mode": {"MOMENTUM": {"default": 0.30, "max": 0.35}},
}


def _cfg(**momentum):
    block = {
        "default_mode": "block",
        "tenant_modes": {"henry": "shadow"},
    }
    block.update(momentum)
    return {
        "hold_override_by_mode": {"MOMENTUM": "allow_with_conditions"},
        "momentum_hold_override": block,
        **_SIZE,
    }


def test_override_beats_tenant_and_default():
    cfg = _cfg(tenant_mode_override="allow_with_conditions")
    assert resolve_momentum_hold_mode(cfg, "henry") == "allow_with_conditions"
    assert hold_override_mode(MODE_MOMENTUM, cfg, tenant_id="henry") == "allow_with_conditions"


def test_tenant_mode_beats_default_case_insensitive():
    cfg = _cfg()
    assert resolve_momentum_hold_mode(cfg, "Henry") == "shadow"
    assert resolve_momentum_hold_mode(cfg, "default") == "block"


def test_blank_override_falls_through_to_tenant():
    cfg = _cfg(tenant_mode_override="  ")
    assert resolve_momentum_hold_mode(cfg, "henry") == "shadow"


def test_missing_block_keeps_by_mode_value():
    cfg = {"hold_override_by_mode": {"MOMENTUM": "allow_with_conditions"}}
    assert resolve_momentum_hold_mode(cfg, "henry") is None
    assert hold_override_mode(MODE_MOMENTUM, cfg, tenant_id="henry") == "allow_with_conditions"


def test_invalid_literal_and_bad_tenant_map_block():
    assert resolve_momentum_hold_mode(_cfg(default_mode="trade"), "default") == "block"
    assert resolve_momentum_hold_mode(_cfg(default_mode=True), "default") == "block"
    cfg = _cfg(tenant_modes=["shadow"])
    assert resolve_momentum_hold_mode(cfg, "henry") == "block"


def test_block_emits_one_info_line_and_obs_row():
    logs = []
    rows = []

    def capture_log(message, level="INFO"):
        logs.append((level, message))

    def capture_row(collection, row):
        rows.append((collection, row))

    with patch("logger.log", side_effect=capture_log), patch(
        "services.observe_streams.mirror_record", side_effect=capture_row
    ):
        line = note_sensor_hold_drop(
            symbol="ABC/USDT",
            tenant="default",
            trading_mode=MODE_MOMENTUM,
            hold_override="block",
            tech="HOLD",
            spike=3.5,
        )
    assert line.startswith("sensor_hold_block ")
    assert "symbol=ABC/USDT" in line
    assert "tenant=default" in line
    assert "trading_mode=MOMENTUM" in line
    assert "hold_override=block" in line
    assert "tech=HOLD" in line
    assert "spike=" in line
    assert logs == [("INFO", line)]
    assert rows[0][0] == "obs_sensor_hold"
    assert rows[0][1]["kind"] == "sensor_hold_block"
    assert rows[0][1]["would_usdt"] is None


def test_allow_sizes_from_momentum_hint_and_returns_buy():
    usdt = resolve_sensor_usdt(
        MODE_MOMENTUM,
        volatility_tier="volatile",
        max_usdt_per_trade=4500,
        cfg=_SIZE,
    )
    assert usdt == 1000.0  # 0.30 * 4500 capped by max_usdt_absolute
    action, reason = apply_sensor_hold_policy(
        tech_normalized="HOLD",
        trading_mode=MODE_MOMENTUM,
        cfg=_cfg(tenant_mode_override="allow_with_conditions"),
        sensor_action="BUY",
        tech_already_buy=False,
        tenant_id="henry",
    )
    assert action == "BUY"
    assert reason == ""


def test_shadow_places_no_order_and_logs_would_buy():
    logs = []
    with patch("logger.log", side_effect=lambda message, level="INFO": logs.append(message)):
        action, reason = apply_sensor_hold_policy(
            tech_normalized="HOLD",
            trading_mode=MODE_MOMENTUM,
            cfg=_cfg(),
            sensor_action="BUY",
            tech_already_buy=False,
            tenant_id="henry",
        )
        line = note_sensor_hold_drop(
            symbol="ABC/USDT",
            tenant="henry",
            trading_mode=MODE_MOMENTUM,
            hold_override="shadow",
            tech="HOLD",
            spike=4.2,
            would_usdt=1000.0,
        )
    assert action is None
    assert "shadow" in reason
    assert line.startswith("sensor_hold_would_buy ")
    assert "would_usdt=1000.00" in line
    assert "hold_override=shadow" in line
    assert logs == [line]


def test_note_never_raises_when_log_and_obs_fail():
    with patch("logger.log", side_effect=RuntimeError("disk")), patch(
        "services.observe_streams.mirror_record", side_effect=RuntimeError("mongo")
    ):
        line = note_sensor_hold_drop(
            symbol="ABC/USDT",
            tenant="default",
            trading_mode=MODE_MOMENTUM,
            hold_override="block",
            tech="HOLD",
            spike=1.0,
        )
    assert line.startswith("sensor_hold_block ")


@settings(max_examples=80, deadline=None)
@given(
    raw=st.one_of(
        st.text(max_size=24),
        st.integers(),
        st.booleans(),
        st.floats(allow_nan=False),
        st.lists(st.text(max_size=8), max_size=2),
    )
)
def test_invalid_or_unknown_mode_never_yields_a_buy(raw):
    if isinstance(raw, str) and raw.strip().lower() in (*_ALLOWED, "", "none", "null"):
        return
    cfg = {
        "hold_override_by_mode": {"MOMENTUM": "allow_with_conditions"},
        "momentum_hold_override": {"default_mode": raw},
    }
    action, _reason = apply_sensor_hold_policy(
        tech_normalized="HOLD",
        trading_mode=MODE_MOMENTUM,
        cfg=cfg,
        sensor_action="BUY",
        tech_already_buy=False,
        tenant_id="default",
    )
    assert action is None
    assert hold_override_mode(MODE_MOMENTUM, cfg, tenant_id="default") == "block"
