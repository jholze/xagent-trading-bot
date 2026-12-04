"""Entrypoint: health server + poll loop.

  python -m services.santiment.sidecar
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

# Allow `python -m services.santiment.sidecar` from repo root.
_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from datetime import datetime, timezone

from services.santiment.sidecar.client import SantimentClient, next_month_start_utc
from services.santiment.sidecar.config import (
    calls_per_poll,
    load_config,
    projected_monthly_calls,
)
from services.santiment.sidecar.publisher import publish_snapshot
from services.santiment.sidecar.regime import should_push
from services.santiment.sidecar.snapshot import build_snapshot

log = logging.getLogger("santiment_sidecar")

_STATE = {
    "last_snapshot": None,
    "last_push_at": 0.0,
    "last_error": "",
    "polls": 0,
    "pushes": 0,
    "next_backoff_sec": None,
    # #840: last measured, non-rate-limited snapshot (original as_of, never refreshed).
    "last_good_snapshot": None,
    "holding_last_good": False,
    "hold_reason": None,
    "rate_limited": False,
    "consecutive_rate_limits": 0,
    "rate_limit_resume_at": None,
    "rate_limit_source": None,
    "quota": {},
    "projected_monthly_calls": None,
    "monthly_call_budget": None,
    # Meta of the last poll without good data (None after a good poll).
    "degraded_meta": None,
    "degraded_published": False,
    "current_cycle_measured": None,
    "consecutive_poll_errors": 0,
    # #844: configured (env) vs effective timing.
    "timing": {},
}

# The hold ends this long before the bot's freshness window (2 x ttl) would (#843).
# It absorbs push latency, the 120 s degraded-push retry, the 300 s cold-start retry
# and clock skew: the sidecar computes age from its own clock, the bot judges
# freshness from its own clock against the same `as_of`. Both run NTP-synced on
# Railway; a skew of more than a few seconds eats into this margin.
HOLD_SAFETY_SEC = 900
# Retry interval for a failed unmeasured push (must fit inside HOLD_SAFETY_SEC).
DEGRADED_PUSH_RETRY_SEC = 120
# Cold start: a first poll exception is retried after this delay before publishing
# unmeasured (a fresh process must not overwrite the bot's still-fresh snapshot
# because of one transient error).
COLD_START_RETRY_SEC = 300


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot_age_sec(snap: dict | None, *, now: float | None = None) -> float | None:
    """Seconds since the snapshot's own ``as_of`` (None if missing/unparseable)."""
    if not isinstance(snap, dict) or not snap.get("as_of"):
        return None
    try:
        ts = datetime.fromisoformat(str(snap["as_of"]).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    except Exception:
        return None
    now = time.time() if now is None else float(now)
    return max(0.0, now - ts.timestamp())


def compute_rate_limit_backoff(
    meta: dict,
    cfg: dict,
    *,
    consecutive: int = 1,
    now: float | None = None,
) -> tuple[float, float, str]:
    """Sleep after a 429: ``(seconds, resume_epoch, source)``.

    Known reset (header/body) -> until reset + margin. Monthly exhaustion with no
    parseable reset -> next calendar-month start UTC + margin. Otherwise
    exponential from ``rate_limit_backoff_sec``. Always bounded by
    ``rate_limit_max_backoff_sec`` (not by the 2 h base, #840).
    """
    now = time.time() if now is None else float(now)
    base = float(cfg.get("rate_limit_backoff_sec") or 7200)
    ceiling = float(cfg.get("rate_limit_max_backoff_sec") or 35 * 86400)
    margin = float(cfg.get("rate_limit_reset_margin_sec") or 0)

    wait: float | None = None
    source = "exponential"
    reset_at = meta.get("rate_limit_reset_at_epoch")
    retry = meta.get("rate_limit_retry_sec")
    try:
        if reset_at is not None:
            wait = float(reset_at) - now + margin
            source = str(meta.get("rate_limit_reset_source") or "reset")
        elif retry is not None:
            wait = float(retry) + margin
            source = str(meta.get("rate_limit_reset_source") or "retry_after")
    except (TypeError, ValueError):
        wait = None
    if wait is None and meta.get("rate_limit_monthly_exhausted"):
        nm = next_month_start_utc(datetime.fromtimestamp(now, tz=timezone.utc))
        wait = nm.timestamp() - now + margin
        source = "month_start_fallback"
    if wait is None:
        n = max(1, int(consecutive))
        wait = base * (2 ** min(n - 1, 16))
        source = "exponential"
    wait = max(60.0, min(ceiling, wait))
    return wait, now + wait, source


class _HealthHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A003
        return

    def do_GET(self):  # noqa: N802
        if self.path not in ("/health", "/", "/health/detail"):
            self.send_response(404)
            self.end_headers()
            return
        snap = _STATE["last_snapshot"] or {}
        meta = snap.get("meta") if isinstance(snap.get("meta"), dict) else {}
        last_good = _STATE.get("last_good_snapshot")
        body = {
            "status": "OK",
            "service": "xagent-santiment",
            "polls": _STATE["polls"],
            "pushes": _STATE["pushes"],
            "last_error": _STATE["last_error"],
            "last_regime": snap.get("regime"),
            "last_as_of": snap.get("as_of"),
            "size_mult": snap.get("size_mult"),
            "data_lag_days_max": meta.get("data_lag_days_max"),
            "metrics_ok": meta.get("metrics_ok") or [],
            "metrics_failed": meta.get("metrics_failed") or [],
            "policy_inputs": meta.get("policy_inputs") or [],
            "social_fresh": meta.get("social_fresh"),
            "scores": snap.get("scores") or {},
            "rationale": snap.get("rationale"),
            # False while holding: the current data is not measured (#840 review).
            "measured": bool(snap.get("measured")) and not _STATE.get("holding_last_good"),
            "current_cycle_measured": _STATE.get("current_cycle_measured"),
            "holding_last_good": bool(_STATE.get("holding_last_good")),
            "hold_reason": _STATE.get("hold_reason"),
            "last_good_as_of": (last_good or {}).get("as_of"),
            "last_good_age_sec": snapshot_age_sec(last_good),
            "rate_limited": bool(_STATE.get("rate_limited")),
            "consecutive_rate_limits": _STATE.get("consecutive_rate_limits") or 0,
            "rate_limit_resume_at": _STATE.get("rate_limit_resume_at"),
            "rate_limit_source": _STATE.get("rate_limit_source"),
            "quota": _STATE.get("quota") or {},
            "projected_monthly_calls": _STATE.get("projected_monthly_calls"),
            "timing": _STATE.get("timing") or {},
            "monthly_call_budget": _STATE.get("monthly_call_budget"),
        }
        raw = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _start_health_server(port: int) -> None:
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True, name="health")
    t.start()
    log.info("health server on :%s", port)


def run_once(cfg: dict, client: SantimentClient) -> dict:
    """One poll cycle. Returns snapshot; sets _STATE['next_backoff_sec'] on 429."""
    _STATE["next_backoff_sec"] = None
    if client.available():
        fetched = client.fetch_features()
        features = fetched.features
        meta = fetched.meta
    else:
        log.warning("no SANTIMENT_API_KEY — neutral snapshot")
        features = {}
        meta = {
            "data_lag_days_max": None,
            "metrics_ok": [],
            "metrics_failed": ["no_api_key"],
            "policy_inputs": [],
            "social_fresh": False,
            "lagged_excluded_from_policy": True,
        }
    _STATE["consecutive_poll_errors"] = 0  # the fetch itself did not raise
    if meta.get("quota"):
        _STATE["quota"] = dict(meta["quota"])
    if meta.get("rate_limited"):
        _STATE["rate_limited"] = True
        _STATE["consecutive_rate_limits"] = int(_STATE.get("consecutive_rate_limits") or 0) + 1
        wait, resume_at, source = compute_rate_limit_backoff(
            meta, cfg, consecutive=_STATE["consecutive_rate_limits"]
        )
        _STATE["next_backoff_sec"] = wait
        _STATE["rate_limit_resume_at"] = _utc_iso(resume_at)
        _STATE["rate_limit_source"] = source
        log.warning(
            "Santiment rate limited (#%d in a row, monthly=%s): next poll at %s UTC "
            "(in %.0fs, source=%s)",
            _STATE["consecutive_rate_limits"],
            bool(meta.get("rate_limit_monthly_exhausted")),
            _STATE["rate_limit_resume_at"],
            wait,
            source,
        )
    else:
        _STATE["rate_limited"] = False
        _STATE["consecutive_rate_limits"] = 0
        _STATE["rate_limit_resume_at"] = None
        _STATE["rate_limit_source"] = None
    snap = build_snapshot(
        features,
        meta=meta,
        schema_version=cfg["schema_version"],
        ttl_sec=cfg["ttl_sec"],
    )
    _STATE["polls"] += 1
    now = time.time()
    good = bool(snap.get("measured")) and not meta.get("rate_limited")
    _STATE["current_cycle_measured"] = good
    if good:
        prev = _STATE.get("_prev_pushed") or {}
        # Recovery from a hold / unmeasured phase: push at once. should_push only
        # compares regime/sensor/size, so an unchanged regime would otherwise wait
        # for the heartbeat while the bot's held copy ages out (#841 review r2).
        was_degraded = (
            _STATE.get("degraded_meta") is not None
            or bool(prev.get("held"))
            or (bool(prev) and not prev.get("measured", True))
        )
        _STATE["last_good_snapshot"] = snap
        _STATE["degraded_meta"] = None
        _STATE["degraded_published"] = False
        _STATE["holding_last_good"] = False
        _STATE["hold_reason"] = None
        _STATE["last_snapshot"] = snap
        _push(cfg, snap, now, force=was_degraded)
        return snap
    _STATE["degraded_meta"] = dict(meta)
    return publish_degraded(cfg, now, built=snap)


def hold_window_sec(cfg: dict, last_good: dict) -> float:
    """Max age of the last good snapshot the sidecar keeps publishing (#840).

    ``SANTIMENT_HOLD_MAX_AGE_SEC`` (default 2 x ttl), never beyond the bot's own
    freshness window (``2 x ttl_sec`` of that snapshot) minus ``HOLD_SAFETY_SEC``.
    The hold must end while the bot still sees the snapshot as fresh: a stale
    Santiment layer with ``santiment_risk_fail_open=true`` is dropped (inactive),
    and fusion would then not degrade. Ending the hold early and publishing an
    unmeasured snapshot keeps the layer active + unmeasured -> degraded -> deny.
    """
    ttl = int(last_good.get("ttl_sec") or cfg.get("ttl_sec") or 0)
    bot_window = 2.0 * ttl - HOLD_SAFETY_SEC
    configured = cfg.get("hold_max_age_sec")
    if configured is None:
        configured = 2.0 * ttl
    return max(0.0, min(float(configured), bot_window))


def publish_degraded(cfg: dict, now: float, *, built: dict | None = None) -> dict:
    """Publish for a cycle without good data. Makes no API call.

    Called after a rate-limited / unmeasured / failed poll (``built`` = that
    cycle's snapshot) and between polls by ``publish_tick`` (``built`` = None ->
    a fresh unmeasured snapshot). Holds the last good snapshot inside the hold
    window; afterwards (and on cold start) publishes the unmeasured snapshot as
    before #840, so the bot's Santiment layer stays active + unmeasured.
    """
    meta = _STATE.get("degraded_meta") or {}
    last_good = _STATE.get("last_good_snapshot")
    if last_good is not None:
        age = snapshot_age_sec(last_good, now=now)
        if age is not None and age <= hold_window_sec(cfg, last_good):
            return _hold_last_good(cfg, last_good, meta=meta, now=now)
        if _STATE.get("holding_last_good"):
            log.warning(
                "hold window expired for last good as_of=%s age=%ss — publishing unmeasured "
                "(bot degrades; fail_closed applies)",
                last_good.get("as_of"),
                round(age, 1) if age is not None else None,
            )
    _STATE["holding_last_good"] = False
    _STATE["hold_reason"] = None
    if built is None:
        built = build_snapshot(
            {},
            meta=meta,
            schema_version=cfg["schema_version"],
            ttl_sec=cfg["ttl_sec"],
        )
    _STATE["last_snapshot"] = built
    # First unmeasured publish after a hold / good poll goes out at once:
    # should_push does not compare `measured`.
    if _push(cfg, built, now, force=not _STATE.get("degraded_published")):
        _STATE["degraded_published"] = True
    return built


def publish_tick(cfg: dict, now: float | None = None) -> dict | None:
    """Between polls (no API call): keep what the bot sees honest during a long backoff.

    A monthly back-off can last weeks. Without this, the last published snapshot
    would age past the bot's freshness window and the layer would be dropped.
    """
    if _STATE.get("degraded_meta") is None:
        return None
    return publish_degraded(cfg, time.time() if now is None else float(now))


def next_sleep_sec(cfg: dict, next_poll_at: float, *, now: float | None = None) -> float:
    """Sleep until the next poll; while degraded, wake for heartbeats / hold expiry."""
    now = time.time() if now is None else float(now)
    wait = max(0.0, next_poll_at - now)
    if _STATE.get("degraded_meta") is not None:
        tick = max(60.0, float(min(cfg["heartbeat_sec"], cfg["ttl_sec"])))
        if not _STATE.get("holding_last_good") and not _STATE.get("degraded_published"):
            # The forced unmeasured push failed: retry soon, inside HOLD_SAFETY_SEC.
            tick = min(tick, DEGRADED_PUSH_RETRY_SEC)
        wait = min(wait, tick)
        last_good = _STATE.get("last_good_snapshot")
        if _STATE.get("holding_last_good") and last_good is not None:
            age = snapshot_age_sec(last_good, now=now) or 0.0
            wait = min(wait, max(0.0, hold_window_sec(cfg, last_good) - age) + 1.0)
    return max(1.0, wait)


def _push(cfg: dict, snap: dict, now: float, *, force: bool = False) -> bool:
    heartbeat_due = (now - float(_STATE["last_push_at"] or 0)) >= cfg["heartbeat_sec"]
    if not (
        force
        or should_push(
            None if _STATE["pushes"] == 0 else _STATE.get("_prev_pushed"),
            snap,
            size_delta=cfg["size_delta_push"],
            heartbeat_due=heartbeat_due or _STATE["pushes"] == 0,
        )
    ):
        log.info("no push (unchanged) regime=%s", snap.get("regime"))
        return False
    ok, msg = publish_snapshot(
        snap,
        url=cfg["bot_ingest_url"],
        token=cfg["bot_ingest_token"],
        dry_run=cfg["dry_run"] or not cfg["bot_ingest_url"],
    )
    if not ok:
        _STATE["last_error"] = msg
        log.warning("push failed: %s", msg)
        return False
    _STATE["pushes"] += 1
    _STATE["last_push_at"] = now
    _STATE["_prev_pushed"] = snap
    _STATE["last_error"] = ""
    log.info(
        "pushed regime=%s size_mult=%s conf=%.2f measured=%s held=%s as_of=%s lag=%s ok=%s "
        "profile=%s (%s)",
        snap.get("regime"),
        snap.get("size_mult"),
        float(snap.get("confidence") or 0),
        snap.get("measured"),
        bool(snap.get("held")),
        snap.get("as_of"),
        (snap.get("meta") or {}).get("data_lag_days_max"),
        len((snap.get("meta") or {}).get("metrics_ok") or []),
        (snap.get("meta") or {}).get("metric_profile"),
        msg,
    )
    return True


def _hold_last_good(cfg: dict, last_good: dict, *, meta: dict, now: float) -> dict:
    """Keep the last measured snapshot instead of publishing an unmeasured one (#840).

    The held copy keeps the ORIGINAL ``as_of``/``ttl_sec``/``measured``; it only adds
    ``held``/``age_sec``/``hold_reason``. Only used inside ``hold_window_sec``, i.e.
    while the bot still sees it as fresh. Re-published on heartbeat only (e.g. after
    a bot restart), never with a refreshed timestamp.
    """
    if meta.get("rate_limited"):
        reason = "rate_limited"
    elif "poll_error" in (meta.get("metrics_failed") or []):
        reason = "poll_error"
    else:
        reason = "unmeasured"
    age = snapshot_age_sec(last_good, now=now)
    held = dict(last_good)
    held["held"] = True
    held["hold_reason"] = reason
    held["age_sec"] = round(age, 1) if age is not None else None
    _STATE["holding_last_good"] = True
    _STATE["hold_reason"] = reason
    _STATE["last_snapshot"] = held
    if not _STATE.get("_hold_logged_for") == last_good.get("as_of"):
        log.warning(
            "keeping last good snapshot as_of=%s age=%ss (%s) until age %.0fs — "
            "not publishing unmeasured yet",
            last_good.get("as_of"),
            held["age_sec"],
            reason,
            hold_window_sec(cfg, last_good),
        )
        _STATE["_hold_logged_for"] = last_good.get("as_of")
    heartbeat_due = (now - float(_STATE["last_push_at"] or 0)) >= cfg["heartbeat_sec"]
    if heartbeat_due:
        _push(cfg, held, now, force=True)
    return held


def handle_poll_error(cfg: dict, exc: Exception, prev_backoff: float) -> float:
    """After a poll exception: publish degraded state and return the next back-off.

    First error: back off ``poll_interval_sec`` (not doubled). Cold start (no good
    snapshot yet) first error: publish nothing and retry after
    ``COLD_START_RETRY_SEC`` (pre-#840 behaviour for a single transient error).
    Later errors: doubling, capped at ``rate_limit_backoff_sec``; publish via
    ``publish_degraded`` (hold within the window, else unmeasured).
    """
    poll = float(cfg["poll_interval_sec"])
    _STATE["last_error"] = str(exc)
    _STATE["current_cycle_measured"] = False
    n = int(_STATE.get("consecutive_poll_errors") or 0) + 1
    _STATE["consecutive_poll_errors"] = n
    if n == 1 and _STATE.get("last_good_snapshot") is None:
        log.warning("first poll error on cold start — retry in %ss before publishing unmeasured", COLD_START_RETRY_SEC)
        return float(min(poll, COLD_START_RETRY_SEC))
    if n == 1:
        backoff = poll
    else:
        backoff = min(
            float(cfg.get("rate_limit_backoff_sec") or 7200),
            max(float(prev_backoff) * 2, poll),
        )
    _STATE["degraded_meta"] = {
        "metrics_ok": [],
        "metrics_failed": ["poll_error"],
        "policy_inputs": [],
        "social_fresh": False,
        "lagged_excluded_from_policy": True,
    }
    try:
        publish_degraded(cfg, time.time())
    except Exception as e2:
        log.exception("degraded publish failed: %s", e2)
    return backoff


def log_call_budget(cfg: dict) -> int:
    """Log projected monthly calls; warn above SANTIMENT_MONTHLY_CALL_BUDGET."""
    projected = projected_monthly_calls(cfg)
    budget = int(cfg.get("monthly_call_budget") or 0)
    _STATE["projected_monthly_calls"] = projected
    _STATE["monthly_call_budget"] = budget
    log.info(
        "projected Santiment calls/month=%d (calls/poll=%d poll=%ss, 31-day month) budget=%d",
        projected,
        calls_per_poll(cfg),
        cfg.get("poll_interval_sec"),
        budget,
    )
    if budget and projected > budget:
        log.warning(
            "projected Santiment calls/month %d exceed SANTIMENT_MONTHLY_CALL_BUDGET %d — "
            "raise POLL_INTERVAL_SEC or use the lean profile",
            projected,
            budget,
        )
    return projected


def log_startup(cfg: dict) -> dict:
    """One start-up line with configured vs effective timing (#844), then one
    WARNING per env value the sidecar overrides. Also feeds /health."""
    projected = projected_monthly_calls(cfg)
    hold_window = max(
        0.0,
        min(float(cfg.get("hold_max_age_sec") or 0), 2.0 * cfg["ttl_sec"] - HOLD_SAFETY_SEC),
    )
    timing = {
        "configured_poll_interval_sec": cfg.get("configured_poll_interval_sec", cfg["poll_interval_sec"]),
        "poll_interval_sec": cfg["poll_interval_sec"],
        "budget_poll_interval_sec": cfg.get("budget_poll_interval_sec"),
        "min_poll_interval_sec": cfg.get("min_poll_interval_sec"),
        "configured_ttl_sec": cfg.get("configured_ttl_sec", cfg["ttl_sec"]),
        "ttl_sec": cfg["ttl_sec"],
        "configured_heartbeat_sec": cfg.get("configured_heartbeat_sec", cfg["heartbeat_sec"]),
        "heartbeat_sec": cfg["heartbeat_sec"],
        "hold_window_sec": hold_window,
        "bot_fresh_window_sec": 2 * cfg["ttl_sec"],
        "calls_per_poll": calls_per_poll(cfg),
        "projected_monthly_calls": projected,
        "monthly_call_budget": cfg.get("monthly_call_budget"),
    }
    _STATE["timing"] = timing
    log.info(
        "starting santiment sidecar poll=%ss (configured %ss, budget-derived %ss, floor %ss) "
        "ttl=%ss (configured %ss) heartbeat=%ss hold_max_age=%ss hold_window=%.0fs "
        "projected_calls_month=%d budget=%s calls/poll=%d profile=%s delay=%.2fs dry_run=%s ingest=%s",
        cfg["poll_interval_sec"],
        timing["configured_poll_interval_sec"],
        timing["budget_poll_interval_sec"],
        timing["min_poll_interval_sec"],
        cfg["ttl_sec"],
        timing["configured_ttl_sec"],
        cfg["heartbeat_sec"],
        cfg.get("hold_max_age_sec"),
        hold_window,
        projected,
        cfg.get("monthly_call_budget"),
        timing["calls_per_poll"],
        cfg.get("metric_profile"),
        float(cfg.get("inter_request_delay_sec") or 0),
        cfg.get("dry_run"),
        bool(cfg.get("bot_ingest_url")),
    )
    for env_name, configured, effective, reason in cfg.get("timing_overrides") or []:
        log.warning(
            "%s=%s overridden -> %ss (reason=%s: %s)",
            env_name,
            configured,
            effective,
            reason,
            {
                "budget": "SANTIMENT_MONTHLY_CALL_BUDGET / calls per poll",
                "floor": "SANTIMENT_MIN_POLL_INTERVAL_SEC",
                "ttl": "must be >= 2 x effective poll / heartbeat <= ttl",
            }.get(reason, reason),
        )
    return timing


def main() -> None:
    cfg = load_config()
    logging.basicConfig(
        level=getattr(logging, cfg["log_level"], logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    log_startup(cfg)
    log_call_budget(cfg)
    _start_health_server(cfg["port"])
    client = SantimentClient(
        cfg["api_key"],
        inter_request_delay_sec=float(cfg.get("inter_request_delay_sec") or 0),
        abort_on_rate_limit=bool(cfg.get("abort_on_rate_limit", True)),
        fetch_social=bool(cfg.get("fetch_social")),
        fetch_leverage=bool(cfg.get("fetch_leverage")),
        fetch_dev=bool(cfg.get("fetch_dev")),
        leverage_research_fallback=bool(cfg.get("leverage_research_fallback")),
    )
    backoff = cfg["poll_interval_sec"]
    next_poll_at = 0.0
    while True:
        if time.time() >= next_poll_at:
            try:
                run_once(cfg, client)
                extra = _STATE.get("next_backoff_sec")
                if extra is not None:
                    backoff = max(cfg["poll_interval_sec"], float(extra))
                    log.info(
                        "next poll in %.0fs at %s UTC (rate-limit backoff)",
                        backoff,
                        _STATE.get("rate_limit_resume_at"),
                    )
                else:
                    backoff = cfg["poll_interval_sec"]
            except Exception as e:
                log.exception("poll cycle failed: %s", e)
                backoff = handle_poll_error(cfg, e, backoff)
            next_poll_at = time.time() + backoff
        else:
            try:
                publish_tick(cfg)
            except Exception as e:
                _STATE["last_error"] = str(e)
                log.exception("publish tick failed: %s", e)
        time.sleep(next_sleep_sec(cfg, next_poll_at))


if __name__ == "__main__":
    main()
