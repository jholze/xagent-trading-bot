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


def load_config() -> dict:
    # lean (default): 4 policy metrics/poll. full: +dev +social +leverage (~10–12 calls).
    profile = (os.getenv("SANTIMENT_METRIC_PROFILE") or "lean").strip().lower()
    if profile not in ("lean", "full"):
        profile = "lean"
    poll_interval_sec = max(60, _int("POLL_INTERVAL_SEC", DEFAULT_POLL_INTERVAL_SEC))
    ttl_default = poll_interval_sec * DEFAULT_TTL_POLL_FACTOR
    ttl_sec = max(300, _int("SNAPSHOT_TTL_SEC", ttl_default))
    # TTL must exceed the poll interval, or a healthy poll goes stale between polls.
    ttl_raised_from = None
    if ttl_sec <= poll_interval_sec:
        ttl_raised_from = ttl_sec
        ttl_sec = ttl_default
    rate_limit_backoff_sec = max(300, _int("SANTIMENT_RATE_LIMIT_BACKOFF_SEC", 7200))
    return {
        "api_key": (os.getenv("SANTIMENT_API_KEY") or "").strip(),
        "bot_ingest_url": (os.getenv("BOT_INGEST_URL") or "").strip(),
        "bot_ingest_token": (os.getenv("BOT_INGEST_TOKEN") or os.getenv("SANTIMENT_INGEST_TOKEN") or "").strip(),
        # Default 1h (#840; was 30m, which exhausted the monthly quota).
        "poll_interval_sec": poll_interval_sec,
        "heartbeat_sec": max(300, _int("HEARTBEAT_SEC", 3600)),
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
        "monthly_call_budget": max(
            0, _int("SANTIMENT_MONTHLY_CALL_BUDGET", DEFAULT_MONTHLY_CALL_BUDGET)
        ),
        "fetch_social": _bool("SANTIMENT_FETCH_SOCIAL", profile == "full"),
        "fetch_leverage": _bool("SANTIMENT_FETCH_LEVERAGE", profile == "full"),
        "fetch_dev": _bool("SANTIMENT_FETCH_DEV", profile == "full"),
        # Lagged leverage research window doubles calls — off in thrifty mode.
        "leverage_research_fallback": _bool(
            "SANTIMENT_LEVERAGE_RESEARCH_FALLBACK", profile == "full"
        ),
    }
