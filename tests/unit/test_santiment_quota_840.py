"""#840 — Santiment sidecar quota: reset parsing, backoff, hourly poll, last-good hold.

AC1 429 reset parsed from x-ratelimit-reset / Retry-After (seconds, epoch, HTTP-date) and body.
AC2 Known reset -> sleep until reset + margin, not capped at the 2 h base; ceiling applies.
AC3 Unknown reset -> exponential from rate_limit_backoff_sec; monthly exhaustion with no
    parseable reset -> next calendar-month start UTC + margin.
AC4 Default poll 3600 s; projected monthly calls logged, warning above budget.
AC5 Rate-limited / unmeasured cycle keeps the last good snapshot (original as_of, age field);
    cold start still publishes unmeasured.
AC6 Bot side unchanged: a held snapshot older than its TTL window is degraded -> fail_closed deny.
AC7 TTL default > poll interval.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from services.santiment.sidecar import __main__ as sidecar_main
from services.santiment.sidecar.client import (
    FeatureFetchResult,
    RateLimitError,
    SantimentClient,
    next_month_start_utc,
    parse_quota_headers,
    parse_rate_limit_response,
    parse_reset_value,
    parse_retry_text,
)
from services.santiment.sidecar.config import (
    calls_per_poll,
    load_config,
    projected_monthly_calls,
)

NOW = 1_764_000_000.0  # 2025-11-24T16:00:00Z

_ENV_KEYS = (
    "POLL_INTERVAL_SEC",
    "SNAPSHOT_TTL_SEC",
    "SANTIMENT_RATE_LIMIT_BACKOFF_SEC",
    "SANTIMENT_RATE_LIMIT_MAX_BACKOFF_SEC",
    "SANTIMENT_RATE_LIMIT_RESET_MARGIN_SEC",
    "SANTIMENT_MONTHLY_CALL_BUDGET",
    "SANTIMENT_METRIC_PROFILE",
    "SANTIMENT_FETCH_SOCIAL",
    "SANTIMENT_FETCH_LEVERAGE",
    "SANTIMENT_FETCH_DEV",
    "SANTIMENT_LEVERAGE_RESEARCH_FALLBACK",
)


@pytest.fixture
def clean_env(monkeypatch):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


@pytest.fixture
def state():
    saved = dict(sidecar_main._STATE)
    sidecar_main._STATE.update(
        {
            "last_snapshot": None,
            "last_push_at": 0.0,
            "last_error": "",
            "polls": 0,
            "pushes": 0,
            "next_backoff_sec": None,
            "last_good_snapshot": None,
            "holding_last_good": False,
            "hold_reason": None,
            "rate_limited": False,
            "consecutive_rate_limits": 0,
            "rate_limit_resume_at": None,
            "rate_limit_source": None,
            "quota": {},
        }
    )
    sidecar_main._STATE.pop("_prev_pushed", None)
    sidecar_main._STATE.pop("_hold_logged_for", None)
    yield sidecar_main._STATE
    sidecar_main._STATE.clear()
    sidecar_main._STATE.update(saved)


def _cfg(**extra):
    cfg = {
        "schema_version": 1,
        "ttl_sec": 7200,
        "heartbeat_sec": 3600,
        "size_delta_push": 0.1,
        "bot_ingest_url": "http://127.0.0.1:9/ingest",
        "bot_ingest_token": "",
        "dry_run": False,
        "poll_interval_sec": 3600,
        "rate_limit_backoff_sec": 7200,
        "rate_limit_max_backoff_sec": 35 * 86400,
        "rate_limit_reset_margin_sec": 120,
    }
    cfg.update(extra)
    return cfg


def _good_features():
    return {
        "btc_daa": 1.0,
        "btc_daa_delta_1d": 0.05,
        "eth_daa_delta_1d": 0.04,
        "btc_vol_1d": 0.02,
        "eth_vol_1d": 0.02,
    }


def _client(result: FeatureFetchResult):
    c = MagicMock()
    c.available.return_value = True
    c.fetch_features.return_value = result
    return c


def _rl_result(**meta):
    base = {"rate_limited": True, "rate_limit_retry_sec": None, "metrics_ok": [], "metrics_failed": ["btc_daa"]}
    base.update(meta)
    return FeatureFetchResult(features={}, meta=base)


# ---------------------------------------------------------------- AC1 parsing


def test_reset_value_seconds():
    assert parse_reset_value("3600", now_epoch=NOW) == 3600.0


def test_reset_value_epoch_seconds_and_ms():
    assert parse_reset_value(str(int(NOW + 900)), now_epoch=NOW) == pytest.approx(900.0)
    assert parse_reset_value(str(int((NOW + 900) * 1000)), now_epoch=NOW) == pytest.approx(900.0)


def test_reset_value_http_date():
    when = datetime.fromtimestamp(NOW + 600, tz=timezone.utc)
    raw = when.strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert parse_reset_value(raw, now_epoch=NOW) == pytest.approx(600.0)


@pytest.mark.parametrize("raw", [None, "", "abc", "-5", "nan"])
def test_reset_value_missing_or_bad(raw):
    assert parse_reset_value(raw, now_epoch=NOW) is None


def test_retry_text_seconds_and_compound():
    assert parse_retry_text("API Rate Limit Reached. Try again in 108 seconds (2 minutes)") == 108.0
    assert parse_retry_text('{"details":"Try again in 3 days, 4 hours"}') == 3 * 86400 + 4 * 3600
    assert parse_retry_text("API Rate Limit Reached") is None


def test_rate_limit_response_prefers_x_ratelimit_reset():
    info = parse_rate_limit_response(
        {"X-RateLimit-Reset": "86400", "x-ratelimit-remaining-month": "0"},
        "Try again in 5 seconds",
        now_epoch=NOW,
    )
    assert info["retry_after_sec"] == 86400.0
    assert info["reset_at_epoch"] == NOW + 86400
    assert info["reset_source"] == "x-ratelimit-reset"
    assert info["monthly_exhausted"] is True
    assert info["quota"] == {"remaining_month": 0}


def test_rate_limit_response_body_fallback_and_missing():
    info = parse_rate_limit_response({}, "Try again in 120 seconds", now_epoch=NOW)
    assert info["retry_after_sec"] == 120.0 and info["reset_source"] == "body"
    info = parse_rate_limit_response({}, "", now_epoch=NOW)
    assert info["retry_after_sec"] is None and info["reset_at_epoch"] is None
    assert info["monthly_exhausted"] is False


def test_quota_headers_parsed():
    q = parse_quota_headers(
        {
            "x-ratelimit-remaining-month": "1234",
            "x-ratelimit-limit-month": "5000",
            "x-ratelimit-remaining-minute": "x",
        }
    )
    assert q == {"remaining_month": 1234, "limit_month": 5000}


def test_client_post_429_raises_with_reset_and_records_quota():
    import requests

    client = SantimentClient("fake-key", inter_request_delay_sec=0)
    resp = MagicMock()
    resp.status_code = 429
    resp.headers = requests.structures.CaseInsensitiveDict(
        {"X-RateLimit-Reset": "3000", "X-RateLimit-Remaining-Month": "0"}
    )
    resp.text = "API Rate Limit Reached"
    with patch.object(client._session, "post", return_value=resp):
        with pytest.raises(RateLimitError) as ei:
            client._post("query{}")
    err = ei.value
    assert err.retry_after_sec == 3000.0
    assert err.reset_source == "x-ratelimit-reset"
    assert err.monthly_exhausted is True
    assert err.reset_at_epoch is not None
    assert client.quota == {"remaining_month": 0}


def test_client_post_200_records_remaining_quota():
    import requests

    client = SantimentClient("fake-key", inter_request_delay_sec=0)
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = requests.structures.CaseInsensitiveDict(
        {"x-ratelimit-remaining-month": "4100", "x-ratelimit-remaining-hour": "990"}
    )
    resp.json.return_value = {"data": {}}
    with patch.object(client._session, "post", return_value=resp):
        client._post("query{}")
    assert client.quota == {"remaining_month": 4100, "remaining_hour": 990}


def test_fetch_features_meta_carries_reset_info():
    client = SantimentClient("fake-key", inter_request_delay_sec=0)
    err = RateLimitError(
        retry_after_sec=500.0, reset_at_epoch=NOW + 500, reset_source="x-ratelimit-reset", monthly_exhausted=True
    )
    with patch.object(client, "get_metric_timeseries", side_effect=err):
        meta = client.fetch_features().meta
    assert meta["rate_limited"] is True
    assert meta["rate_limit_retry_sec"] == 500.0
    assert meta["rate_limit_reset_at_epoch"] == NOW + 500
    assert meta["rate_limit_reset_source"] == "x-ratelimit-reset"
    assert meta["rate_limit_monthly_exhausted"] is True


# ---------------------------------------------------------------- AC2/AC3 backoff


def test_backoff_until_reset_not_capped_at_two_hours():
    meta = {"rate_limit_reset_at_epoch": NOW + 4 * 86400, "rate_limit_reset_source": "x-ratelimit-reset"}
    wait, resume, source = sidecar_main.compute_rate_limit_backoff(meta, _cfg(), now=NOW)
    assert wait == 4 * 86400 + 120
    assert wait > 7200
    assert resume == NOW + wait
    assert source == "x-ratelimit-reset"


def test_backoff_retry_sec_without_epoch():
    wait, _, _ = sidecar_main.compute_rate_limit_backoff({"rate_limit_retry_sec": 30000}, _cfg(), now=NOW)
    assert wait == 30000 + 120


def test_backoff_ceiling_applies():
    meta = {"rate_limit_reset_at_epoch": NOW + 90 * 86400}
    wait, _, _ = sidecar_main.compute_rate_limit_backoff(
        meta, _cfg(rate_limit_max_backoff_sec=10 * 86400), now=NOW
    )
    assert wait == 10 * 86400


def test_backoff_unknown_reset_exponential():
    waits = [
        sidecar_main.compute_rate_limit_backoff({}, _cfg(), consecutive=n, now=NOW)[0] for n in (1, 2, 3)
    ]
    assert waits == [7200, 14400, 28800]
    big, _, src = sidecar_main.compute_rate_limit_backoff(
        {}, _cfg(rate_limit_max_backoff_sec=20000), consecutive=10, now=NOW
    )
    assert big == 20000 and src == "exponential"


def test_backoff_monthly_exhaustion_falls_back_to_next_month_start():
    """Staging 2026-11-27: retry=None was logged. Monthly exhaustion -> month start + margin."""
    now = datetime(2026, 11, 27, 13, 13, tzinfo=timezone.utc).timestamp()
    wait, resume, source = sidecar_main.compute_rate_limit_backoff(
        {"rate_limit_monthly_exhausted": True, "rate_limit_retry_sec": None}, _cfg(), now=now
    )
    assert source == "month_start_fallback"
    assert resume == datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp() + 120
    assert wait > 3 * 86400


def test_next_month_start_december_rollover():
    assert next_month_start_utc(datetime(2026, 12, 15, tzinfo=timezone.utc)) == datetime(
        2027, 1, 1, tzinfo=timezone.utc
    )


# ---------------------------------------------------------------- AC4/AC7 config


def test_default_poll_hourly_and_ttl_above_poll(clean_env):
    cfg = load_config()
    assert cfg["poll_interval_sec"] == 3600
    assert cfg["ttl_sec"] > cfg["poll_interval_sec"]
    assert cfg["ttl_sec"] == 7200
    assert cfg["rate_limit_max_backoff_sec"] == 35 * 86400
    assert cfg["monthly_call_budget"] == 4500


def test_env_overrides_poll_and_ttl_follows(clean_env):
    clean_env.setenv("POLL_INTERVAL_SEC", "1800")
    cfg = load_config()
    assert cfg["poll_interval_sec"] == 1800
    assert cfg["ttl_sec"] == 3600


def test_ttl_not_above_poll_is_raised(clean_env):
    clean_env.setenv("SNAPSHOT_TTL_SEC", "3600")
    cfg = load_config()
    assert cfg["ttl_sec"] == 7200
    assert cfg["ttl_raised_from"] == 3600


def test_projected_monthly_calls(clean_env):
    cfg = load_config()
    assert calls_per_poll(cfg) == 4
    assert projected_monthly_calls(cfg) == 2976  # 4 * 744 polls in a 31-day month
    cfg_30m = dict(cfg, poll_interval_sec=1800)
    assert projected_monthly_calls(cfg_30m) == 5952


def test_budget_warning_above_budget(clean_env, state, caplog):
    cfg = load_config()
    with caplog.at_level(logging.INFO, logger="santiment_sidecar"):
        assert sidecar_main.log_call_budget(cfg) == 2976
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="santiment_sidecar"):
        sidecar_main.log_call_budget(dict(cfg, poll_interval_sec=1800))
    warns = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warns and "SANTIMENT_MONTHLY_CALL_BUDGET" in warns[0]
    assert state["projected_monthly_calls"] == 5952


# ---------------------------------------------------------------- AC5 last good


def test_rate_limited_cycle_keeps_last_good_with_original_as_of(state):
    cfg = _cfg()
    with patch.object(sidecar_main, "publish_snapshot", return_value=(True, "ok")) as pub:
        good = sidecar_main.run_once(cfg, _client(FeatureFetchResult(features=_good_features(), meta={})))
        assert good["measured"] is True
        assert pub.call_count == 1
        as_of = good["as_of"]

        # 429 cycle, heartbeat not due -> nothing published, last good kept.
        held = sidecar_main.run_once(cfg, _client(_rl_result(rate_limit_monthly_exhausted=True)))
        assert pub.call_count == 1
        assert held["as_of"] == as_of
        assert held["measured"] is True
        assert held["held"] is True and held["hold_reason"] == "rate_limited"
        assert held["age_sec"] is not None and held["age_sec"] >= 0
        assert state["holding_last_good"] is True
        assert state["rate_limited"] is True
        assert state["next_backoff_sec"] > 7200  # month-start fallback, not 2 h cap

        # Heartbeat due -> re-publish last good, still with its original as_of.
        state["last_push_at"] = 0.0
        sidecar_main.run_once(cfg, _client(_rl_result()))
        assert pub.call_count == 2
        pushed = pub.call_args[0][0]
        assert pushed["as_of"] == as_of
        assert pushed["held"] is True
        assert all(c[0][0].get("measured") for c in pub.call_args_list)


def test_unmeasured_cycle_keeps_last_good(state):
    cfg = _cfg()
    with patch.object(sidecar_main, "publish_snapshot", return_value=(True, "ok")):
        good = sidecar_main.run_once(cfg, _client(FeatureFetchResult(features=_good_features(), meta={})))
        held = sidecar_main.run_once(
            cfg, _client(FeatureFetchResult(features={}, meta={"metrics_failed": ["btc_daa"]}))
        )
    assert held["as_of"] == good["as_of"]
    assert held["hold_reason"] == "unmeasured"


def test_held_age_reflects_original_timestamp(state):
    old = (datetime.now(timezone.utc) - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    state["last_good_snapshot"] = {"as_of": old, "ttl_sec": 7200, "measured": True, "regime": "NEUTRAL"}
    state["last_push_at"] = 1e18  # heartbeat not due
    with patch.object(sidecar_main, "publish_snapshot") as pub:
        held = sidecar_main.run_once(_cfg(), _client(_rl_result()))
    pub.assert_not_called()
    assert held["as_of"] == old
    assert 5 * 3600 - 60 <= held["age_sec"] <= 5 * 3600 + 60


def test_cold_start_rate_limited_publishes_unmeasured(state):
    with patch.object(sidecar_main, "publish_snapshot", return_value=(True, "ok")) as pub:
        snap = sidecar_main.run_once(_cfg(), _client(_rl_result()))
    assert pub.call_count == 1
    assert snap["measured"] is False
    assert "held" not in snap
    assert state["last_good_snapshot"] is None


def test_recovery_after_rate_limit_resets_state(state):
    cfg = _cfg()
    with patch.object(sidecar_main, "publish_snapshot", return_value=(True, "ok")):
        sidecar_main.run_once(cfg, _client(FeatureFetchResult(features=_good_features(), meta={})))
        sidecar_main.run_once(cfg, _client(_rl_result()))
        sidecar_main.run_once(cfg, _client(_rl_result()))
        assert state["consecutive_rate_limits"] == 2
        assert state["next_backoff_sec"] == 14400  # unknown reset: exponential
        fresh = sidecar_main.run_once(cfg, _client(FeatureFetchResult(features=_good_features(), meta={})))
    assert state["consecutive_rate_limits"] == 0
    assert state["rate_limited"] is False
    assert state["holding_last_good"] is False
    assert state["last_good_snapshot"] is fresh


def test_health_exposes_last_good_and_rate_limit(state):
    import io
    import json

    state["last_good_snapshot"] = {"as_of": "2026-12-01T00:00:00Z", "measured": True}
    state["rate_limited"] = True
    state["rate_limit_resume_at"] = "2027-01-01T00:02:00Z"
    state["holding_last_good"] = True
    handler = sidecar_main._HealthHandler.__new__(sidecar_main._HealthHandler)
    handler.path = "/health"
    handler.wfile = io.BytesIO()
    handler.send_response = lambda *a, **k: None
    handler.send_header = lambda *a, **k: None
    handler.end_headers = lambda: None
    handler.do_GET()
    body = json.loads(handler.wfile.getvalue())
    assert body["last_good_as_of"] == "2026-12-01T00:00:00Z"
    assert body["last_good_age_sec"] > 0
    assert body["rate_limited"] is True
    assert body["rate_limit_resume_at"] == "2027-01-01T00:02:00Z"
    assert body["holding_last_good"] is True


# ---------------------------------------------------------------- AC6 bot side unchanged


def _deny_cfg():
    return {
        "architecture": {
            "santiment_risk_enabled": True,
            "market_oracle_risk_enabled": False,
        },
        "risk": {"fail_closed_guards": "deny"},
    }


def _held(age_sec: float, ttl: int = 7200):
    as_of = (datetime.now(timezone.utc) - timedelta(seconds=age_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "source": "santiment",
        "regime": "NEUTRAL",
        "size_mult": 1.0,
        "sensor_policy": "active",
        "ttl_sec": ttl,
        "as_of": as_of,
        "measured": True,
        "held": True,
        "age_sec": age_sec,
    }


def test_stale_held_snapshot_still_degraded_fail_closed():
    from services.market_policy_fusion import get_global_market_bias
    from services.santiment.store import reset_for_tests, snapshot_is_fresh, store_snapshot

    reset_for_tests()
    try:
        snap = _held(age_sec=5 * 3600)  # older than 2x TTL (4 h)
        store_snapshot(snap)
        assert not snapshot_is_fresh(snap)
        with patch("services.santiment.store._redis_get", return_value=None):
            bias = get_global_market_bias(_deny_cfg())
        assert bias["degraded"] is True
        assert bias["sentiment"] is None
    finally:
        reset_for_tests()


def test_fresh_held_snapshot_not_degraded():
    from services.market_policy_fusion import get_global_market_bias
    from services.santiment.store import reset_for_tests, store_snapshot

    reset_for_tests()
    try:
        store_snapshot(_held(age_sec=2 * 3600))
        bias = get_global_market_bias(_deny_cfg())
        assert bias["degraded"] is False
    finally:
        reset_for_tests()


def test_healthy_hourly_poll_never_stale_between_polls(clean_env):
    from services.santiment.store import snapshot_is_fresh

    cfg = load_config()
    # Just before the next poll (+ a slow cycle), the previous snapshot is still fresh.
    snap = _held(age_sec=cfg["poll_interval_sec"] + 300, ttl=cfg["ttl_sec"])
    assert snapshot_is_fresh(snap)
    assert os.environ.get("POLL_INTERVAL_SEC") is None
