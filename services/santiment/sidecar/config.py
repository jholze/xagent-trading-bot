"""Environment config for the Santiment sidecar (no bot imports)."""

from __future__ import annotations

import os


def _bool(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


# Default poll: hourly. Lean = 4 calls/poll -> 4 * 744 polls (31-day month) = 2,976
# calls/month, well below the ~5,000/month SanAPI quota (#840). 1800 s burnt ~5,950.
DEFAULT_POLL_INTERVAL_SEC = 3600
# Snapshot TTL default = 2x poll interval (bot treats a snapshot as fresh up to 2x TTL).
DEFAULT_TTL_POLL_FACTOR = 2
# Upper bound for one rate-limit sleep (monthly exhaustion waits up to ~1 month).
DEFAULT_RATE_LIMIT_MAX_BACKOFF_SEC = 35 * 86400
DEFAULT_RATE_LIMIT_RESET_MARGIN_SEC = 120
DEFAULT_MONTHLY_CALL_BUDGET = 4500
# Floor for the effective poll interval (#844). 0 = no floor (budget still enforced).
DEFAULT_MIN_POLL_INTERVAL_SEC = 3600
# Hard lower bound of any poll interval.
_POLL_HARD_MIN_SEC = 60
# Calls per poll by group (see client.LEAN_REALTIME_QUERIES etc.).
_CALLS_LEAN = 4
_CALLS_DEV = 2
_CALLS_SOCIAL = 2
_CALLS_LEVERAGE = 2
_CALLS_LEVERAGE_RESEARCH = 2
# Worst-case month length for the projection.
_SECONDS_PER_MONTH = 31 * 86400


def calls_per_poll(cfg: dict) -> int:
    """Upper bound of GraphQL calls one poll cycle spends for this config."""
    n = _CALLS_LEAN
    if cfg.get("fetch_dev"):
        n += _CALLS_DEV
    if cfg.get("fetch_social"):
        n += _CALLS_SOCIAL
    if cfg.get("fetch_leverage"):
        n += _CALLS_LEVERAGE
        if cfg.get("leverage_research_fallback"):
            n += _CALLS_LEVERAGE_RESEARCH
    return n


def projected_monthly_calls(cfg: dict) -> int:
    """Projected calls in a 31-day month at the configured poll interval."""
    poll = max(1, int(cfg.get("poll_interval_sec") or DEFAULT_POLL_INTERVAL_SEC))
    polls = -(-_SECONDS_PER_MONTH // poll)  # ceil
    return int(calls_per_poll(cfg) * polls)


def budget_poll_interval_sec(calls: int, budget: int) -> int:
    """Smallest poll interval whose 31-day projection stays strictly below ``budget``.

    ``polls_max = floor((budget - 1) / calls)``; interval = ceil(31 d / polls_max), so
    ``calls * ceil(31 d / interval) <= calls * polls_max <= budget - 1``.
    """
    calls = max(1, int(calls))
    budget = int(budget) if budget and int(budget) > 0 else DEFAULT_MONTHLY_CALL_BUDGET
    polls_max = max(1, (budget - 1) // calls)
    return int(-(-_SECONDS_PER_MONTH // polls_max))


def effective_timing(
    *,
    configured_poll_sec: int,
    configured_ttl_sec: int,
    configured_heartbeat_sec: int,
    calls: int,
    budget: int,
    min_poll_sec: int,
) -> dict:
    """Effective poll / ttl / heartbeat enforced in code (#844).

    Env values can only make the sidecar poll *less* often than the budget allows:
    poll = max(configured, budget-derived, floor); ttl = max(configured, 2 x poll);
    heartbeat = min(configured, ttl) so held / unmeasured re-pushes stay inside the
    bot freshness window (2 x ttl). Returns the values plus ``overrides``: one
    ``(env, configured, effective, reason)`` per value that differs.
    """
    budget_poll = budget_poll_interval_sec(calls, budget)
    floor = max(0, int(min_poll_sec))
    poll = max(_POLL_HARD_MIN_SEC, int(configured_poll_sec), budget_poll, floor)
    overrides: list[tuple[str, int, int, str]] = []
    if poll != int(configured_poll_sec):
        reason = "budget" if budget_poll >= floor and budget_poll == poll else "floor"
        overrides.append(("POLL_INTERVAL_SEC", int(configured_poll_sec), poll, reason))
    ttl = max(int(configured_ttl_sec), DEFAULT_TTL_POLL_FACTOR * poll)
    if ttl != int(configured_ttl_sec):
        overrides.append(("SNAPSHOT_TTL_SEC", int(configured_ttl_sec), ttl, "ttl"))
    heartbeat = min(int(configured_heartbeat_sec), ttl)
    if heartbeat != int(configured_heartbeat_sec):
        overrides.append(("HEARTBEAT_SEC", int(configured_heartbeat_sec), heartbeat, "ttl"))
    return {
        "poll_interval_sec": poll,
        "ttl_sec": ttl,
        "heartbeat_sec": heartbeat,
        "budget_poll_interval_sec": budget_poll,
        "overrides": overrides,
    }


def load_config() -> dict:
    # lean (default): 4 policy metrics/poll. full: +dev +social +leverage (~10–12 calls).
    profile = (os.getenv("SANTIMENT_METRIC_PROFILE") or "lean").strip().lower()
    if profile not in ("lean", "full"):
        profile = "lean"
    fetch_flags = {
        "fetch_social": _bool("SANTIMENT_FETCH_SOCIAL", profile == "full"),
        "fetch_leverage": _bool("SANTIMENT_FETCH_LEVERAGE", profile == "full"),
        "fetch_dev": _bool("SANTIMENT_FETCH_DEV", profile == "full"),
        # Lagged leverage research window doubles calls — off in thrifty mode.
        "leverage_research_fallback": _bool(
            "SANTIMENT_LEVERAGE_RESEARCH_FALLBACK", profile == "full"
        ),
    }
    budget = _int("SANTIMENT_MONTHLY_CALL_BUDGET", DEFAULT_MONTHLY_CALL_BUDGET)
    if budget <= 0:  # the budget cannot be disabled (#844)
        budget = DEFAULT_MONTHLY_CALL_BUDGET
    configured_poll = max(_POLL_HARD_MIN_SEC, _int("POLL_INTERVAL_SEC", DEFAULT_POLL_INTERVAL_SEC))
    configured_ttl = max(300, _int("SNAPSHOT_TTL_SEC", configured_poll * DEFAULT_TTL_POLL_FACTOR))
    configured_heartbeat = max(300, _int("HEARTBEAT_SEC", 3600))
    eff = effective_timing(
        configured_poll_sec=configured_poll,
        configured_ttl_sec=configured_ttl,
        configured_heartbeat_sec=configured_heartbeat,
        calls=calls_per_poll(fetch_flags),
        budget=budget,
        min_poll_sec=max(0, _int("SANTIMENT_MIN_POLL_INTERVAL_SEC", DEFAULT_MIN_POLL_INTERVAL_SEC)),
    )
    poll_interval_sec = eff["poll_interval_sec"]
    ttl_sec = eff["ttl_sec"]
    ttl_raised_from = configured_ttl if ttl_sec != configured_ttl else None
    rate_limit_backoff_sec = max(300, _int("SANTIMENT_RATE_LIMIT_BACKOFF_SEC", 7200))
    return {
        "api_key": (os.getenv("SANTIMENT_API_KEY") or "").strip(),
        "bot_ingest_url": (os.getenv("BOT_INGEST_URL") or "").strip(),
        "bot_ingest_token": (os.getenv("BOT_INGEST_TOKEN") or os.getenv("SANTIMENT_INGEST_TOKEN") or "").strip(),
        # Effective values (#844): env can only lower the call rate, never raise it.
        "poll_interval_sec": poll_interval_sec,
        "configured_poll_interval_sec": configured_poll,
        "budget_poll_interval_sec": eff["budget_poll_interval_sec"],
        "min_poll_interval_sec": max(
            0, _int("SANTIMENT_MIN_POLL_INTERVAL_SEC", DEFAULT_MIN_POLL_INTERVAL_SEC)
        ),
        "heartbeat_sec": eff["heartbeat_sec"],
        "configured_heartbeat_sec": configured_heartbeat,
        "configured_ttl_sec": configured_ttl,
        "timing_overrides": eff["overrides"],
        "size_delta_push": float(os.getenv("SIZE_DELTA_PUSH", "0.1") or 0.1),
        "dry_run": _bool("DRY_RUN", False),
        "port": _int("PORT", 8080),
        "log_level": (os.getenv("LOG_LEVEL") or "INFO").upper(),
        "schema_version": 1,
        "ttl_sec": ttl_sec,
        "ttl_raised_from": ttl_raised_from,
        "metric_profile": profile,
        # Space GraphQL calls to stay under per-minute limits.
        "inter_request_delay_sec": max(
            0.0, float(os.getenv("SANTIMENT_INTER_REQUEST_DELAY_SEC", "0.35") or 0.35)
        ),
        "abort_on_rate_limit": _bool("SANTIMENT_ABORT_ON_429", True),
        # After 429 with unknown reset: first sleep; doubles per consecutive 429.
        "rate_limit_backoff_sec": rate_limit_backoff_sec,
        # Ceiling for any rate-limit sleep (known reset or exponential).
        "rate_limit_max_backoff_sec": max(
            rate_limit_backoff_sec,
            _int("SANTIMENT_RATE_LIMIT_MAX_BACKOFF_SEC", DEFAULT_RATE_LIMIT_MAX_BACKOFF_SEC),
        ),
        # Added to a known reset time before the next poll.
        "rate_limit_reset_margin_sec": max(
            0, _int("SANTIMENT_RATE_LIMIT_RESET_MARGIN_SEC", DEFAULT_RATE_LIMIT_RESET_MARGIN_SEC)
        ),
        # Max age of the last good snapshot kept while polls fail (default 2 x ttl,
        # capped at the bot freshness window 2 x ttl minus a safety margin).
        "hold_max_age_sec": max(0, _int("SANTIMENT_HOLD_MAX_AGE_SEC", 2 * ttl_sec)),
        "monthly_call_budget": budget,
        **fetch_flags,
    }
