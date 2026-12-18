"""#844 — enforce the monthly Santiment call budget in code (effective poll / ttl).

AC1 effective poll = max(POLL_INTERVAL_SEC, budget-derived, SANTIMENT_MIN_POLL_INTERVAL_SEC floor).
AC2 effective ttl = max(SNAPSHOT_TTL_SEC, 2 x effective poll); heartbeat <= ttl.
AC3 projected calls/month (effective poll) < budget for every profile.
AC4 start-up line shows configured vs effective + projection; one WARNING per override.
AC5 /health exposes configured and effective timing.
AC6 hold window stays inside the bot freshness window; fail_closed unchanged (see #841 tests).
"""

from __future__ import annotations

import io
import json
import logging

import pytest

from services.santiment.sidecar import __main__ as sidecar_main
from services.santiment.sidecar.config import (
    budget_poll_interval_sec,
    calls_per_poll,
    effective_timing,
    load_config,
    projected_monthly_calls,
)

_ENV_KEYS = (
    "POLL_INTERVAL_SEC",
    "SNAPSHOT_TTL_SEC",
    "HEARTBEAT_SEC",
    "SANTIMENT_MIN_POLL_INTERVAL_SEC",
    "SANTIMENT_MONTHLY_CALL_BUDGET",
    "SANTIMENT_HOLD_MAX_AGE_SEC",
    "SANTIMENT_METRIC_PROFILE",
    "SANTIMENT_FETCH_SOCIAL",
    "SANTIMENT_FETCH_LEVERAGE",
    "SANTIMENT_FETCH_DEV",
    "SANTIMENT_LEVERAGE_RESEARCH_FALLBACK",
)


@pytest.fixture
def env(monkeypatch):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def _check_invariants(cfg):
    assert cfg["poll_interval_sec"] >= cfg["configured_poll_interval_sec"]
    assert cfg["poll_interval_sec"] >= cfg["budget_poll_interval_sec"]
    assert cfg["poll_interval_sec"] >= cfg["min_poll_interval_sec"]
    assert cfg["ttl_sec"] >= 2 * cfg["poll_interval_sec"]
    assert cfg["ttl_sec"] >= cfg["configured_ttl_sec"]
    assert cfg["heartbeat_sec"] <= cfg["ttl_sec"]
    assert projected_monthly_calls(cfg) < cfg["monthly_call_budget"]


def test_staging_env_1800_3600_is_raised(env):
    """Staging start log after #841: poll=1800s ttl=3600s projected_calls_month=5952."""
    env.setenv("POLL_INTERVAL_SEC", "1800")
    env.setenv("SNAPSHOT_TTL_SEC", "3600")
    cfg = load_config()
    assert cfg["configured_poll_interval_sec"] == 1800
    assert cfg["configured_ttl_sec"] == 3600
    assert cfg["poll_interval_sec"] >= 3600
    assert cfg["ttl_sec"] >= 7200
    assert projected_monthly_calls(cfg) == 2976 < 4500
    assert [o[0] for o in cfg["timing_overrides"]] == ["POLL_INTERVAL_SEC", "SNAPSHOT_TTL_SEC"]
    assert cfg["timing_overrides"][0][3] == "floor"
    _check_invariants(cfg)


def test_hold_max_age_default_follows_effective_ttl(env):
    env.setenv("POLL_INTERVAL_SEC", "1800")
    env.setenv("SNAPSHOT_TTL_SEC", "3600")
    cfg = load_config()
    assert cfg["hold_max_age_sec"] == 2 * cfg["ttl_sec"] == 14400
    window = sidecar_main.hold_window_sec(cfg, {"ttl_sec": cfg["ttl_sec"]})
    assert window == 2 * cfg["ttl_sec"] - sidecar_main.HOLD_SAFETY_SEC == 13500


def test_small_budget_dominates_floor(env):
    env.setenv("SANTIMENT_MONTHLY_CALL_BUDGET", "1000")
    cfg = load_config()
    assert cfg["budget_poll_interval_sec"] > 3600
    assert cfg["poll_interval_sec"] == cfg["budget_poll_interval_sec"]
    assert cfg["timing_overrides"][0] == ("POLL_INTERVAL_SEC", 3600, cfg["poll_interval_sec"], "budget")
    assert projected_monthly_calls(cfg) < 1000
    _check_invariants(cfg)


@pytest.mark.parametrize("fallback,calls", [("1", 12), ("0", 10)])
def test_full_profile_budget_enforced(env, fallback, calls):
    env.setenv("SANTIMENT_METRIC_PROFILE", "full")
    env.setenv("SANTIMENT_LEVERAGE_RESEARCH_FALLBACK", fallback)
    env.setenv("POLL_INTERVAL_SEC", "1800")
    cfg = load_config()
    assert calls_per_poll(cfg) == calls
    assert cfg["poll_interval_sec"] > 3600  # budget dominates the floor
    assert projected_monthly_calls(cfg) < 4500
    _check_invariants(cfg)


def test_configured_larger_than_derived_unchanged(env):
    env.setenv("POLL_INTERVAL_SEC", "20000")
    env.setenv("SNAPSHOT_TTL_SEC", "50000")
    cfg = load_config()
    assert cfg["poll_interval_sec"] == 20000
    assert cfg["ttl_sec"] == 50000
    assert cfg["timing_overrides"] == []
    _check_invariants(cfg)


def test_ttl_never_below_two_polls(env):
    env.setenv("POLL_INTERVAL_SEC", "9000")
    env.setenv("SNAPSHOT_TTL_SEC", "10000")
    cfg = load_config()
    assert cfg["ttl_sec"] == 18000
    assert ("SNAPSHOT_TTL_SEC", 10000, 18000, "ttl") in cfg["timing_overrides"]


def test_heartbeat_capped_at_ttl():
    eff = effective_timing(
        configured_poll_sec=3600,
        configured_ttl_sec=7200,
        configured_heartbeat_sec=20000,
        calls=4,
        budget=4500,
        min_poll_sec=3600,
    )
    assert eff["heartbeat_sec"] == 7200
    assert ("HEARTBEAT_SEC", 20000, 7200, "ttl") in eff["overrides"]


def test_floor_zero_still_enforces_budget(env):
    env.setenv("SANTIMENT_MIN_POLL_INTERVAL_SEC", "0")
    env.setenv("POLL_INTERVAL_SEC", "600")
    cfg = load_config()
    assert cfg["min_poll_interval_sec"] == 0
    assert cfg["poll_interval_sec"] == cfg["budget_poll_interval_sec"] > 600
    assert cfg["timing_overrides"][0][3] == "budget"
    _check_invariants(cfg)


@pytest.mark.parametrize("raw", ["0", "-5", "abc"])
def test_budget_cannot_be_disabled(env, raw):
    env.setenv("SANTIMENT_MONTHLY_CALL_BUDGET", raw)
    env.setenv("SANTIMENT_MIN_POLL_INTERVAL_SEC", "0")
    env.setenv("POLL_INTERVAL_SEC", "60")
    cfg = load_config()
    assert cfg["monthly_call_budget"] == 4500
    _check_invariants(cfg)


@pytest.mark.parametrize("calls", [1, 4, 10, 12, 50])
@pytest.mark.parametrize("budget", [5, 100, 1000, 4500, 5000])
def test_budget_interval_projection_strictly_below_budget(calls, budget):
    interval = budget_poll_interval_sec(calls, budget)
    cfg = {"poll_interval_sec": interval, "fetch_dev": False}
    polls = -(-(31 * 86400) // interval)
    if budget > calls:
        assert calls * polls < budget
    else:  # budget smaller than one poll: at most one poll per 31 days
        assert polls == 1
    assert projected_monthly_calls(dict(cfg)) == 4 * polls


def test_startup_log_and_override_warnings(env, caplog):
    env.setenv("POLL_INTERVAL_SEC", "1800")
    env.setenv("SNAPSHOT_TTL_SEC", "3600")
    cfg = load_config()
    with caplog.at_level(logging.INFO, logger="santiment_sidecar"):
        timing = sidecar_main.log_startup(cfg)
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    start = [m for m in infos if m.startswith("starting santiment sidecar")]
    assert len(start) == 1
    line = start[0]
    assert "poll=3600s (configured 1800s" in line
    assert "ttl=7200s (configured 3600s)" in line
    assert "projected_calls_month=2976 budget=4500" in line
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 2
    assert warns[0].startswith("POLL_INTERVAL_SEC=1800 overridden -> 3600s (reason=floor")
    assert warns[1].startswith("SNAPSHOT_TTL_SEC=3600 overridden -> 7200s (reason=ttl")
    assert timing["projected_monthly_calls"] == 2976


def test_startup_no_warning_without_override(env, caplog):
    cfg = load_config()
    with caplog.at_level(logging.INFO, logger="santiment_sidecar"):
        sidecar_main.log_startup(cfg)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_health_exposes_timing(env):
    env.setenv("POLL_INTERVAL_SEC", "1800")
    env.setenv("SNAPSHOT_TTL_SEC", "3600")
    saved = dict(sidecar_main._STATE)
    try:
        sidecar_main.log_startup(load_config())
        handler = sidecar_main._HealthHandler.__new__(sidecar_main._HealthHandler)
        handler.path = "/health"
        handler.wfile = io.BytesIO()
        handler.send_response = lambda *a, **k: None
        handler.send_header = lambda *a, **k: None
        handler.end_headers = lambda: None
        handler.do_GET()
        body = json.loads(handler.wfile.getvalue())
    finally:
        sidecar_main._STATE.clear()
        sidecar_main._STATE.update(saved)
    t = body["timing"]
    assert t["configured_poll_interval_sec"] == 1800
    assert t["poll_interval_sec"] == 3600
    assert t["configured_ttl_sec"] == 3600
    assert t["ttl_sec"] == 7200
    assert t["projected_monthly_calls"] == 2976
    assert t["hold_window_sec"] == 13500
    assert t["bot_fresh_window_sec"] == 14400


def test_hold_safety_fits_retries():
    """#843 LOW F: cold-start and degraded-push retries fit inside the hold margin."""
    assert sidecar_main.HOLD_SAFETY_SEC >= 900
    assert sidecar_main.COLD_START_RETRY_SEC < sidecar_main.HOLD_SAFETY_SEC
    assert sidecar_main.DEGRADED_PUSH_RETRY_SEC < sidecar_main.HOLD_SAFETY_SEC
