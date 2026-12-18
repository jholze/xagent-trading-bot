"""Santiment GraphQL client — realtime-first metrics + lag-aware meta."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

log = logging.getLogger("santiment_sidecar.client")

GRAPHQL_URL = "https://api.santiment.net/graphql"

# Last point must be within this many days of "now" to count as policy-fresh.
FRESH_MAX_AGE_DAYS = 2.5

# Core policy metrics (lean profile — enough for onchain + vol regime).
LEAN_REALTIME_QUERIES: list[tuple[str, str, str]] = [
    ("btc_daa", "bitcoin", "daily_active_addresses"),
    ("eth_daa", "ethereum", "daily_active_addresses"),
    ("btc_vol_1d", "bitcoin", "price_volatility_1d"),
    ("eth_vol_1d", "ethereum", "price_volatility_1d"),
]

# Optional realtime extras (full profile).
DEV_QUERIES: list[tuple[str, str, str]] = [
    ("btc_dev_activity", "bitcoin", "dev_activity"),
    ("eth_dev_activity", "ethereum", "dev_activity"),
]

# Back-compat alias (tests / callers).
REALTIME_QUERIES: list[tuple[str, str, str]] = LEAN_REALTIME_QUERIES + DEV_QUERIES

# Social: try recent window only; only policy-fresh if last point is fresh.
SOCIAL_QUERIES: list[tuple[str, str, str]] = [
    ("btc_social_volume", "bitcoin", "social_volume_total"),
    ("eth_social_volume", "ethereum", "social_volume_total"),
]

# Leverage (restricted on many plans): funding + OI. Live → policy; lag → research_only.
LEVERAGE_QUERIES: list[tuple[str, str, str, str]] = [
    # key, slug, metric, interval
    ("btc_funding_rate", "bitcoin", "total_funding_rates_aggregated_per_asset", "1h"),
    ("btc_open_interest", "bitcoin", "total_open_interest", "1h"),
]


@dataclass
class FeatureFetchResult:
    features: dict[str, float] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)


def _parse_dt(raw: Any) -> datetime | None:
    if raw is None:
        return None
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts
    except Exception:
        return None


def series_lag_days(series: list[dict], *, now: datetime | None = None) -> float | None:
    """Days between now and last timeseries point."""
    if not series:
        return None
    now = now or datetime.now(timezone.utc)
    last = series[-1]
    ts = _parse_dt(last.get("datetime"))
    if ts is None:
        return None
    return max(0.0, (now - ts).total_seconds() / 86400.0)


def is_series_fresh(
    series: list[dict],
    *,
    now: datetime | None = None,
    max_age_days: float = FRESH_MAX_AGE_DAYS,
) -> bool:
    lag = series_lag_days(series, now=now)
    return lag is not None and lag <= max_age_days


# SanAPI rate-limit headers (academy.santiment.net/sanapi/rate-limits):
# x-ratelimit-{limit,remaining}-{month,hour,minute}; on 429 also x-ratelimit-reset
# (seconds until the limit refreshes). Monthly limits reset 00:00:00 UTC on the 1st.
_QUOTA_HEADERS: dict[str, str] = {
    "remaining_month": "x-ratelimit-remaining-month",
    "remaining_hour": "x-ratelimit-remaining-hour",
    "remaining_minute": "x-ratelimit-remaining-minute",
    "limit_month": "x-ratelimit-limit-month",
    "limit_hour": "x-ratelimit-limit-hour",
    "limit_minute": "x-ratelimit-limit-minute",
}
# Generic reset headers in priority order. Values may be seconds or an epoch timestamp.
_RESET_HEADERS: tuple[str, ...] = (
    "x-ratelimit-reset",
    "retry-after",
)
# Per-window reset headers (not documented by SanAPI; used only for a window whose
# x-ratelimit-remaining-<window> is <= 0). Longest window first: it is the binding one.
_WINDOW_RESET_HEADERS: tuple[tuple[str, str], ...] = (
    ("month", "x-ratelimit-reset-month"),
    ("hour", "x-ratelimit-reset-hour"),
    ("minute", "x-ratelimit-reset-minute"),
)
# A numeric reset value above this is an epoch timestamp, not a duration.
_EPOCH_THRESHOLD = 1_000_000_000

_UNIT_SECONDS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
}


def _header(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    try:
        val = headers.get(name)
        if val is None and isinstance(headers, dict):
            low = {str(k).lower(): v for k, v in headers.items()}
            val = low.get(name.lower())
    except Exception:
        return None
    if val is None:
        return None
    val = str(val).strip()
    return val or None


def parse_reset_value(raw: Any, *, now_epoch: float | None = None) -> float | None:
    """Seconds until reset from a header value.

    Accepts seconds (``"3600"``), an epoch timestamp (``"1764547200"``, also in
    ms) or an HTTP-date (``Retry-After``). Returns None when unparseable.
    """
    if raw is None:
        return None
    import time

    now_epoch = time.time() if now_epoch is None else float(now_epoch)
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        val = None
    if val is not None:
        if not math.isfinite(val) or val < 0:  # NaN / inf / negative
            return None
        if val > _EPOCH_THRESHOLD * 1000:  # epoch milliseconds
            val = val / 1000.0
        if val > _EPOCH_THRESHOLD:
            return max(0.0, val - now_epoch)
        return val
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(text)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, dt.timestamp() - now_epoch)
    except Exception:
        pass
    parsed = _parse_iso_epoch(text)
    if parsed is not None:
        return max(0.0, parsed - now_epoch)
    return None


def _parse_iso_epoch(text: str) -> float | None:
    ts = _parse_dt(text)
    return ts.timestamp() if ts is not None else None


def parse_retry_text(text: str | None) -> float | None:
    """Seconds from a 429 body such as ``Try again in 108 seconds (2 minutes)``.

    Also accepts compound durations (``Try again in 3 days, 4 hours``).
    """
    if not text:
        return None
    import re

    m = re.search(r"try\s+again\s+in\s+(.{1,120})", str(text), re.I | re.S)
    if not m:
        return None
    tail = m.group(1)
    # Stop at the first bracket / sentence end: "(2 minutes)" repeats the value.
    tail = re.split(r"[()\[\]\n\"]|\.(?:\s|$)", tail, maxsplit=1)[0]
    total = 0.0
    found = False
    for num, unit in re.findall(r"(\d[\d,_]*(?:\.\d+)?)\s*([a-zA-Z]+)", tail):
        mult = _UNIT_SECONDS.get(unit.lower())
        if mult is None:
            continue
        try:
            total += float(num.replace(",", "").replace("_", "")) * mult
            found = True
        except ValueError:
            continue
    return total if found and math.isfinite(total) else None


def parse_quota_headers(headers: Any) -> dict[str, int]:
    """Integer ``x-ratelimit-*`` remaining/limit values present in ``headers``."""
    out: dict[str, int] = {}
    for key, name in _QUOTA_HEADERS.items():
        raw = _header(headers, name)
        if raw is None:
            continue
        try:
            out[key] = int(float(raw))
        except ValueError:
            continue
    return out


def next_month_start_utc(now: datetime | None = None) -> datetime:
    """00:00:00 UTC on the 1st of the next calendar month."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    if now.month == 12:
        return datetime(now.year + 1, 1, 1, tzinfo=timezone.utc)
    return datetime(now.year, now.month + 1, 1, tzinfo=timezone.utc)


def _monthly_exhaustion(quota: dict[str, int], text: str | None) -> bool:
    if quota.get("remaining_month") is not None:
        return quota["remaining_month"] <= 0
    return "month" in (text or "").lower()


def parse_rate_limit_response(
    headers: Any,
    text: str | None,
    *,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Reset info from a 429 response.

    Returns ``retry_after_sec`` (None if unknown), ``reset_at_epoch``,
    ``reset_source`` (header name / ``body``), ``monthly_exhausted``, ``quota``.
    A monthly exhaustion with no parseable reset is left unknown here; the
    caller falls back to the next calendar-month start.
    """
    import time

    now_epoch = time.time() if now_epoch is None else float(now_epoch)
    retry: float | None = None
    source: str | None = None
    quota = parse_quota_headers(headers)
    for name in _RESET_HEADERS:
        retry = parse_reset_value(_header(headers, name), now_epoch=now_epoch)
        if retry is not None:
            source = name
            break
    if retry is None:
        for window, name in _WINDOW_RESET_HEADERS:
            remaining = quota.get(f"remaining_{window}")
            if remaining is None or remaining > 0:
                continue
            retry = parse_reset_value(_header(headers, name), now_epoch=now_epoch)
            if retry is not None:
                source = name
                break
    if retry is None:
        retry = parse_retry_text(text)
        if retry is not None:
            source = "body"
    return {
        "retry_after_sec": retry,
        "reset_at_epoch": (now_epoch + retry) if retry is not None else None,
        "reset_source": source,
        "monthly_exhausted": _monthly_exhaustion(quota, text),
        "quota": quota,
    }


class RateLimitError(RuntimeError):
    """Santiment HTTP 429 — stop remaining fetches in this cycle."""

    def __init__(
        self,
        message: str = "Santiment rate limited (429)",
        *,
        retry_after_sec: float | None = None,
        reset_at_epoch: float | None = None,
        reset_source: str | None = None,
        monthly_exhausted: bool = False,
        quota: dict[str, int] | None = None,
    ):
        super().__init__(message)
        self.retry_after_sec = retry_after_sec
        self.reset_at_epoch = reset_at_epoch
        self.reset_source = reset_source
        self.monthly_exhausted = bool(monthly_exhausted)
        self.quota = dict(quota or {})


class SantimentClient:
    def __init__(
        self,
        api_key: str,
        *,
        timeout: float = 30.0,
        inter_request_delay_sec: float = 0.35,
        abort_on_rate_limit: bool = True,
        fetch_social: bool = False,
        fetch_leverage: bool = False,
        fetch_dev: bool = False,
        leverage_research_fallback: bool = False,
    ):
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        self.inter_request_delay_sec = max(0.0, float(inter_request_delay_sec or 0))
        self.abort_on_rate_limit = bool(abort_on_rate_limit)
        self.fetch_social = bool(fetch_social)
        self.fetch_leverage = bool(fetch_leverage)
        self.fetch_dev = bool(fetch_dev)
        self.leverage_research_fallback = bool(leverage_research_fallback)
        self._session = requests.Session()
        self._last_request_at = 0.0
        # Last x-ratelimit-* remaining/limit values seen (for /health and logs).
        self.quota: dict[str, int] = {}
        if self.api_key:
            self._session.headers.update(
                {
                    "Authorization": f"Apikey {self.api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                }
            )

    def available(self) -> bool:
        return bool(self.api_key)

    def _throttle(self) -> None:
        if self.inter_request_delay_sec <= 0:
            return
        import time

        now = time.monotonic()
        wait = self.inter_request_delay_sec - (now - self._last_request_at)
        if wait > 0:
            time.sleep(wait)
        self._last_request_at = time.monotonic()

    def _post(self, query: str, variables: dict | None = None) -> dict:
        if not self.api_key:
            raise RuntimeError("SANTIMENT_API_KEY not set")
        self._throttle()
        resp = self._session.post(
            GRAPHQL_URL,
            json={"query": query, "variables": variables or {}},
            timeout=self.timeout,
        )
        if resp.status_code == 429:
            try:
                text = resp.text or ""
            except Exception:
                text = ""
            info = parse_rate_limit_response(resp.headers, text)
            if info["quota"]:
                self.quota = dict(info["quota"])
            raise RateLimitError(
                "Santiment rate limited (429)",
                retry_after_sec=info["retry_after_sec"],
                reset_at_epoch=info["reset_at_epoch"],
                reset_source=info["reset_source"],
                monthly_exhausted=info["monthly_exhausted"],
                quota=info["quota"],
            )
        quota = parse_quota_headers(resp.headers)
        if quota:
            self.quota = quota
        if resp.status_code != 200:
            raise RuntimeError(f"Santiment HTTP {resp.status_code}: {resp.text[:200]}")
        body = resp.json()
        if body.get("errors"):
            raise RuntimeError(f"Santiment GraphQL errors: {body['errors'][:2]}")
        return body.get("data") or {}

    def get_metric_timeseries(
        self,
        *,
        metric: str,
        slug: str,
        from_iso: str,
        to_iso: str,
        interval: str = "1d",
    ) -> list[dict[str, Any]]:
        query = """
        query($metric: String!, $slug: String!, $from: DateTime!, $to: DateTime!, $interval: interval!) {
          getMetric(metric: $metric) {
            timeseriesData(
              slug: $slug
              from: $from
              to: $to
              interval: $interval
            ) {
              datetime
              value
            }
          }
        }
        """
        data = self._post(
            query,
            {
                "metric": metric,
                "slug": slug,
                "from": from_iso,
                "to": to_iso,
                "interval": interval,
            },
        )
        series = ((data.get("getMetric") or {}).get("timeseriesData")) or []
        return list(series)

    def _recent_window(self) -> tuple[str, str]:
        now = datetime.now(timezone.utc)
        a = now - timedelta(days=14)
        b = now - timedelta(hours=1)
        return (
            a.strftime("%Y-%m-%dT%H:%M:%SZ"),
            b.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    def _apply_series(
        self,
        features: dict[str, float],
        key: str,
        series: list[dict],
    ) -> float | None:
        """Write last value + delta; return lag_days of last point."""
        last = series[-1]
        val = last.get("value")
        if val is None:
            return None
        features[key] = float(val)
        if len(series) >= 2 and series[-2].get("value") is not None:
            prev = float(series[-2]["value"])
            if prev != 0:
                features[f"{key}_delta_1d"] = (float(val) - prev) / abs(prev)
        return series_lag_days(series)

    def _fetch_one(
        self,
        key: str,
        slug: str,
        metric: str,
        from_iso: str,
        to_iso: str,
        *,
        interval: str = "1d",
    ) -> tuple[list[dict], Exception | None]:
        try:
            series = self.get_metric_timeseries(
                metric=metric,
                slug=slug,
                from_iso=from_iso,
                to_iso=to_iso,
                interval=interval,
            )
            return series, None
        except RateLimitError as e:
            # Propagate identity so fetch_features can abort remaining calls.
            return [], e
        except Exception as e:
            return [], e

    def _lagged_research_window(self) -> tuple[str, str]:
        """~30d lag window for restricted SanAPI tiers (research_only)."""
        now = datetime.now(timezone.utc)
        a = now - timedelta(days=34)
        b = now - timedelta(days=31)
        return (
            a.strftime("%Y-%m-%dT%H:%M:%SZ"),
            b.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    def _consume_metric(
        self,
        *,
        key: str,
        slug: str,
        metric: str,
        from_iso: str,
        to_iso: str,
        interval: str = "1d",
        features: dict[str, float],
        metrics_ok: list[str],
        metrics_failed: list[str],
        lags: list[float],
        require_fresh: bool = True,
    ) -> None:
        series, err = self._fetch_one(
            key, slug, metric, from_iso, to_iso, interval=interval
        )
        if err and self.abort_on_rate_limit and isinstance(err, RateLimitError):
            metrics_failed.append(key)
            log.warning("metric %s/%s failed: %s — aborting remaining fetches", slug, metric, err)
            raise err
        if not series or (require_fresh and not is_series_fresh(series)):
            metrics_failed.append(key)
            if err:
                log.warning("metric %s/%s failed: %s", slug, metric, err)
            elif series:
                log.warning(
                    "metric %s/%s stale lag=%.1fd",
                    slug,
                    metric,
                    series_lag_days(series) or -1,
                )
            return
        lag = self._apply_series(features, key, series)
        metrics_ok.append(key)
        if lag is not None:
            lags.append(lag)

    def fetch_features(self) -> FeatureFetchResult:
        """Fetch thrifty realtime-first features + meta for health/policy.

        Lean default: 4 GraphQL calls (BTC/ETH DAA + vol). Optional social/dev/leverage
        only when enabled. Stops remaining calls on 429 when abort_on_rate_limit.
        """
        features: dict[str, float] = {}
        metrics_ok: list[str] = []
        metrics_failed: list[str] = []
        lags: list[float] = []
        policy_inputs: list[str] = []
        social_fresh = False
        leverage_fresh = False
        research_only: list[str] = []
        rate_limited = False
        rate_limit_retry_sec: float | None = None
        rate_limit_info: dict[str, Any] = {}

        from_iso, to_iso = self._recent_window()

        realtime = list(LEAN_REALTIME_QUERIES)
        if self.fetch_dev:
            realtime = realtime + list(DEV_QUERIES)

        try:
            for key, slug, metric in realtime:
                self._consume_metric(
                    key=key,
                    slug=slug,
                    metric=metric,
                    from_iso=from_iso,
                    to_iso=to_iso,
                    features=features,
                    metrics_ok=metrics_ok,
                    metrics_failed=metrics_failed,
                    lags=lags,
                )

            if any(k.endswith("_daa_delta_1d") or k.endswith("_daa") for k in features):
                if "btc_daa_delta_1d" in features or "eth_daa_delta_1d" in features:
                    policy_inputs.append("daa")
            if "btc_vol_1d" in features or "eth_vol_1d" in features:
                policy_inputs.append("vol")
            if any(k.startswith("btc_dev") or k.startswith("eth_dev") for k in features):
                policy_inputs.append("dev")

            if self.fetch_social:
                for key, slug, metric in SOCIAL_QUERIES:
                    series, err = self._fetch_one(key, slug, metric, from_iso, to_iso)
                    if err and self.abort_on_rate_limit and isinstance(err, RateLimitError):
                        metrics_failed.append(key)
                        raise err
                    if not series:
                        metrics_failed.append(key)
                        if err:
                            log.warning("metric %s/%s failed: %s", slug, metric, err)
                        continue
                    if not is_series_fresh(series):
                        metrics_failed.append(key)
                        log.info(
                            "social %s/%s not policy-fresh lag=%.1fd — excluded from policy",
                            slug,
                            metric,
                            series_lag_days(series) or -1,
                        )
                        continue
                    lag = self._apply_series(features, key, series)
                    metrics_ok.append(key)
                    if lag is not None:
                        lags.append(lag)

                if "btc_social_volume_delta_1d" in features or "eth_social_volume_delta_1d" in features:
                    social_fresh = True
                    policy_inputs.append("social")

            if self.fetch_leverage:
                for key, slug, metric, interval in LEVERAGE_QUERIES:
                    series, err = self._fetch_one(
                        key, slug, metric, from_iso, to_iso, interval=interval
                    )
                    if err and self.abort_on_rate_limit and isinstance(err, RateLimitError):
                        metrics_failed.append(key)
                        raise err
                    if series and is_series_fresh(series):
                        lag = self._apply_series(features, key, series)
                        metrics_ok.append(key)
                        if lag is not None:
                            lags.append(lag)
                        leverage_fresh = True
                        continue
                    if not self.leverage_research_fallback:
                        metrics_failed.append(key)
                        if err:
                            log.warning("metric %s/%s failed: %s", slug, metric, err)
                        continue
                    # Restricted plans: optional lagged snapshot for research, not policy.
                    lag_from, lag_to = self._lagged_research_window()
                    series_lag, err_lag = self._fetch_one(
                        key, slug, metric, lag_from, lag_to, interval=interval
                    )
                    if err_lag and self.abort_on_rate_limit and isinstance(err_lag, RateLimitError):
                        metrics_failed.append(key)
                        raise err_lag
                    if series_lag:
                        rkey = f"research_{key}"
                        self._apply_series(features, rkey, series_lag)
                        metrics_ok.append(rkey)
                        research_only.append(key)
                        log.info(
                            "leverage %s/%s research_only (lagged, not policy)",
                            slug,
                            metric,
                        )
                    else:
                        metrics_failed.append(key)
                        if err or err_lag:
                            log.warning(
                                "metric %s/%s failed: %s",
                                slug,
                                metric,
                                err or err_lag,
                            )

                if leverage_fresh:
                    policy_inputs.append("leverage")
        except RateLimitError as e:
            rate_limited = True
            rate_limit_retry_sec = e.retry_after_sec
            rate_limit_info = {
                "rate_limit_reset_at_epoch": getattr(e, "reset_at_epoch", None),
                "rate_limit_reset_source": getattr(e, "reset_source", None),
                "rate_limit_monthly_exhausted": bool(getattr(e, "monthly_exhausted", False)),
            }
            log.warning(
                "Santiment rate limit — stopping cycle early (ok=%s fail=%s retry=%s "
                "source=%s monthly=%s quota=%s)",
                len(metrics_ok),
                len(metrics_failed),
                rate_limit_retry_sec,
                rate_limit_info["rate_limit_reset_source"],
                rate_limit_info["rate_limit_monthly_exhausted"],
                getattr(e, "quota", None) or {},
            )

        meta: dict[str, Any] = {
            "data_lag_days_max": round(max(lags), 3) if lags else None,
            "metrics_ok": metrics_ok,
            "metrics_failed": metrics_failed,
            "policy_inputs": policy_inputs,
            "social_fresh": social_fresh,
            "leverage_fresh": leverage_fresh,
            "research_only": research_only,
            "lagged_excluded_from_policy": (not social_fresh)
            or (not leverage_fresh and bool(research_only)),
            "fresh_max_age_days": FRESH_MAX_AGE_DAYS,
            "rate_limited": rate_limited,
            "rate_limit_retry_sec": rate_limit_retry_sec,
            **rate_limit_info,
            "quota": dict(self.quota),
            "metric_profile": (
                "full"
                if (self.fetch_dev or self.fetch_social or self.fetch_leverage)
                else "lean"
            ),
        }
        return FeatureFetchResult(features=features, meta=meta)

    def fetch_mvp_features(self) -> dict[str, float]:
        """Back-compat: features dict only."""
        return self.fetch_features().features

    # Per-asset (DCA sniper opt-in). Prefer micro — 1 call/slug, no research lag.
    ASSET_SIGNAL_METRICS: list[tuple[str, str, str]] = [
        ("daa", "daily_active_addresses", "1d"),
        ("vol_1d", "price_volatility_1d", "1d"),
        ("dev_activity", "dev_activity", "1d"),
        ("social_volume", "social_volume_total", "1d"),
        ("exchange_inflow", "exchange_inflow", "1d"),
        ("exchange_outflow", "exchange_outflow", "1d"),
        ("mvrv", "mvrv_usd", "1d"),
    ]
    ASSET_SIGNAL_METRICS_LEAN: list[tuple[str, str, str]] = [
        ("daa", "daily_active_addresses", "1d"),
        ("vol_1d", "price_volatility_1d", "1d"),
        ("social_volume", "social_volume_total", "1d"),
    ]
    ASSET_SIGNAL_METRICS_MICRO: list[tuple[str, str, str]] = [
        ("daa", "daily_active_addresses", "1d"),
    ]

    def fetch_asset_signals(
        self,
        slug: str,
        *,
        metrics: list[tuple[str, str, str]] | None = None,
        lean: bool = True,
        micro: bool = True,
        try_research: bool = False,
    ) -> dict[str, Any]:
        """Per-asset SanAPI bundle for sniper (default: 1 DAA call, no lag retry)."""
        slug = str(slug or "").strip().lower()
        out_features: dict[str, float] = {}
        ok: list[str] = []
        failed: list[str] = []
        research_keys: list[str] = []
        lags: list[float] = []
        calls = 0
        if not slug or not self.available():
            return {
                "slug": slug,
                "features": {},
                "meta": {
                    "metrics_ok": [],
                    "metrics_failed": ["no_slug_or_key"],
                    "research_only": [],
                    "fresh": False,
                    "api_calls_this_fetch": 0,
                },
            }
        from_iso, to_iso = self._recent_window()
        if metrics is not None:
            metric_list = metrics
        elif micro:
            metric_list = self.ASSET_SIGNAL_METRICS_MICRO
        elif lean:
            metric_list = self.ASSET_SIGNAL_METRICS_LEAN
        else:
            metric_list = self.ASSET_SIGNAL_METRICS

        for key, metric, interval in metric_list:
            series, err = self._fetch_one(
                key, slug, metric, from_iso, to_iso, interval=interval
            )
            calls += 1
            if err and isinstance(err, RateLimitError):
                failed.append(f"{key}_rate_limited")
                break
            if not series:
                if try_research:
                    lag_from, lag_to = self._lagged_research_window()
                    series_lag, err_lag = self._fetch_one(
                        key, slug, metric, lag_from, lag_to, interval=interval
                    )
                    calls += 1
                    if err_lag and isinstance(err_lag, RateLimitError):
                        failed.append(f"{key}_rate_limited")
                        break
                    if series_lag:
                        rkey = f"research_{key}"
                        self._apply_series(out_features, rkey, series_lag)
                        research_keys.append(key)
                        ok.append(rkey)
                        continue
                failed.append(key)
                if err:
                    log.debug("asset %s %s fail: %s", slug, metric, err)
                continue
            if not is_series_fresh(series):
                failed.append(f"{key}_stale")
                if try_research:
                    rkey = f"research_{key}"
                    lag = self._apply_series(out_features, rkey, series)
                    research_keys.append(key)
                    if lag is not None:
                        lags.append(lag)
                continue
            lag = self._apply_series(out_features, key, series)
            ok.append(key)
            if lag is not None:
                lags.append(lag)

        return {
            "slug": slug,
            "features": out_features,
            "meta": {
                "metrics_ok": ok,
                "metrics_failed": failed,
                "research_only": research_keys,
                "fresh": bool(ok) and any(not k.startswith("research_") for k in ok),
                "data_lag_days_max": round(max(lags), 3) if lags else None,
                "api_calls_this_fetch": calls,
                "micro": micro,
            },
        }
