import threading
import time

import ccxt
import pandas as pd
import talib

from logger import log

_TF_HOURS = {
    "15m": 0.25,
    "30m": 0.5,
    "1h": 1.0,
    "2h": 2.0,
    "4h": 4.0,
    "6h": 6.0,
    "12h": 12.0,
    "1d": 24.0,
}

def _timeframe_ms(timeframe: str) -> float:
    hours = float(_TF_HOURS.get(str(timeframe or "").strip(), 1.0))
    return hours * 3600.0 * 1000.0


_24H_BARS = {
    "15m": 96,
    "30m": 48,
    "1h": 24,
    "2h": 12,
    "4h": 6,
    "6h": 4,
    "12h": 2,
    "1d": 1,
}
# Public alias — the single bars-per-day source shared with strategies.ctx_axes (#375).
BARS_PER_DAY = _24H_BARS

_exchange_lock = threading.Lock()
_exchanges: dict[str, object] = {}
_funding_lock = threading.Lock()
_funding_cache: dict[str, tuple[float, float]] = {}


def _funding_ttl_sec(config_raw: dict | None = None) -> float:
    arch = ((config_raw or {}).get("architecture") or {})
    return float(arch.get("funding_cache_ttl_sec", 300))


# Epoch seconds of the OHLCV fetch, carried on the frame. The 15m cache can
# serve a partial candle for up to its TTL after the close; the still-open
# flag is compared to this stamp, not to the later score time.
_FETCHED_AT_ATTR = "ohlcv_fetched_at"


def _attach_fetched_at(df: pd.DataFrame | None, fetched_at) -> pd.DataFrame | None:
    """Stamp the cache or network fetch time on the frame. Never raises."""
    if df is None or fetched_at is None or isinstance(fetched_at, bool):
        return df
    try:
        stamp = float(fetched_at)
    except (TypeError, ValueError, OverflowError):
        return df
    if stamp != stamp or stamp in (float("inf"), float("-inf")):
        return df
    try:
        df.attrs[_FETCHED_AT_ATTR] = stamp
    except Exception as exc:
        log(f"ohlcv fetched_at stamp failed: {exc}", "WARNING")
    return df


def _fetched_at_epoch(df) -> float | None:
    attrs = getattr(df, "attrs", None)
    if not isinstance(attrs, dict):
        return None
    raw = attrs.get(_FETCHED_AT_ATTR)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        stamp = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if stamp != stamp or stamp in (float("inf"), float("-inf")):
        return None
    return stamp


def _utc_stamp(moment) -> str | None:
    from datetime import datetime, timezone

    if not isinstance(moment, datetime):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _candle_open_fields(df: pd.DataFrame, now) -> dict:
    """Open time and still-open flag from the frame's own timestamps.

    Bar width is the gap between the last two ``ts`` values. A timestamp at
    or above 1e11 is treated as milliseconds. No width is invented.

    ``candle_still_open`` is compared to the frame's fetch time
    (``ohlcv_fetched_at``). ``now`` is used only when that stamp is absent.
    When neither clock is known the flag and ``metrics_at`` are null.
    A timestamp that cannot be converted yields no candle fields.
    """
    if df is None or "ts" not in getattr(df, "columns", []):
        return {}
    try:
        last = float(df["ts"].iloc[-1])
    except (TypeError, ValueError, OverflowError):
        return {}
    if last != last or last in (float("inf"), float("-inf")):
        return {}
    scale = 0.001 if abs(last) >= 10**11 else 1.0
    width = None
    if len(df) >= 2:
        try:
            prev = float(df["ts"].iloc[-2])
        except (TypeError, ValueError, OverflowError):
            prev = None
        if prev is not None and prev == prev and prev not in (float("inf"), float("-inf")):
            delta = (last - prev) * scale
            if delta > 0:
                width = delta
    from datetime import datetime, timezone

    try:
        open_dt = datetime.fromtimestamp(last * scale, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return {}
    clock = None
    metrics_at = None
    fetched = _fetched_at_epoch(df)
    if fetched is not None:
        try:
            clock = datetime.fromtimestamp(fetched, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            clock = None
        metrics_at = _utc_stamp(clock)
    elif now is not None:
        try:
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            else:
                now = now.astimezone(timezone.utc)
        except AttributeError:
            now = None
        clock = now
        metrics_at = _utc_stamp(clock)
    still = None
    if width is not None and clock is not None:
        still = (clock - open_dt).total_seconds() < width
    return {
        "candle_open": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "candle_still_open": still,
        "metrics_at": metrics_at,
    }


class MarketService:
    """Unified OHLCV and indicator access with multi-exchange fallback."""

    EXCHANGES = ["gate", "binance", "kucoin", "bybit"]
    FUNDING_EXCHANGES = ["gate", "binance", "bybit"]

    def __init__(self, config_raw: dict | None = None):
        self._config_raw = config_raw
        self._cycle_btc_cache: dict[tuple[str, int], pd.DataFrame | None] = {}

    def begin_cycle(self) -> None:
        """Reset per-tenant-cycle caches (BTC OHLCV reuse)."""
        self._cycle_btc_cache = {}

    def prefetch_btc_ohlcv(self, timeframe: str, limit: int) -> None:
        key = (timeframe, int(limit))
        if key not in self._cycle_btc_cache:
            self._cycle_btc_cache[key] = self._fetch_ohlcv("BTC/USDT", timeframe, limit)

    def _get_btc_ohlcv(self, timeframe: str, limit: int) -> pd.DataFrame | None:
        key = (timeframe, int(limit))
        if key in self._cycle_btc_cache:
            return self._cycle_btc_cache[key]
        return self._fetch_ohlcv("BTC/USDT", timeframe, limit)

    def _arch(self) -> dict:
        if self._config_raw is not None:
            return (self._config_raw.get("architecture") or {})
        try:
            from core.config import get_bot_config

            return get_bot_config().architecture_config
        except Exception:
            return {}

    @classmethod
    def _get_spot_exchange(cls, ex_name: str):
        with _exchange_lock:
            cached = _exchanges.get(f"spot:{ex_name}")
            if cached is not None:
                return cached
            exchange = getattr(ccxt, ex_name)({"enableRateLimit": True, "timeout": 12000})
            _exchanges[f"spot:{ex_name}"] = exchange
            return exchange

    @classmethod
    def _get_swap_exchange(cls, ex_name: str):
        with _exchange_lock:
            cached = _exchanges.get(f"swap:{ex_name}")
            if cached is not None:
                return cached
            exchange = getattr(ccxt, ex_name)(
                {"enableRateLimit": True, "timeout": 12000, "options": {"defaultType": "swap"}}
            )
            _exchanges[f"swap:{ex_name}"] = exchange
            return exchange

    @staticmethod
    def reset_exchange_cache_for_tests() -> None:
        with _exchange_lock:
            _exchanges.clear()
        with _funding_lock:
            _funding_cache.clear()

    @staticmethod
    def _bars_to_dataframe(bars: list) -> pd.DataFrame | None:
        if not bars:
            return None
        df = pd.DataFrame(bars, columns=["ts", "open", "high", "low", "close", "volume"])
        df["rsi"] = talib.RSI(df["close"], timeperiod=14)
        df["upper"], df["middle"], df["lower"] = talib.BBANDS(df["close"], timeperiod=20)
        df["vol_avg"] = df["volume"].rolling(window=20).mean()
        return df

    def indicators_from_df(
        self,
        df: pd.DataFrame | None,
        timeframe: str,
        current_price: float,
        *,
        symbol: str = "",
    ) -> dict:
        """Compute TA indicators from an existing OHLCV frame (no network)."""
        if df is None or df.empty:
            if symbol:
                log(f"All exchanges failed for {symbol}. Using fallback data.", "ERROR")
            return {
                "rsi": 45.0,
                "lower_bb": current_price * 0.97,
                "middle_bb": current_price,
                "upper_bb": current_price * 1.03,
                "vol_multiplier": 1.3,
                "atr": current_price * 0.03,
                "atr_pct": 3.0,
            }

        if "rsi" not in df.columns:
            df = df.copy()
            df["rsi"] = talib.RSI(df["close"], timeperiod=14)
            df["upper"], df["middle"], df["lower"] = talib.BBANDS(df["close"], timeperiod=20)
            df["vol_avg"] = df["volume"].rolling(window=20).mean()

        recent_vol_avg = df["volume"].tail(4).mean()
        long_vol_avg = df["vol_avg"].iloc[-1]
        vol_multiplier = recent_vol_avg / long_vol_avg if long_vol_avg and long_vol_avg > 0 else 1.0
        close = float(df["close"].iloc[-1])
        atr = float(talib.ATR(df["high"], df["low"], df["close"], timeperiod=14).iloc[-1])
        atr_pct = (atr / close * 100.0) if close > 0 else 3.0
        range_24h_pct, change_24h_pct = self._compute_24h_metrics(df, timeframe)
        if "upper" not in df.columns:
            upper, middle, lower = talib.BBANDS(df["close"], timeperiod=20)
            df["upper"], df["middle"], df["lower"] = upper, middle, lower
        lower_bb = float(df["lower"].iloc[-1]) if pd.notna(df["lower"].iloc[-1]) else close * 0.97
        middle_bb = float(df["middle"].iloc[-1]) if pd.notna(df["middle"].iloc[-1]) else close
        upper_bb = float(df["upper"].iloc[-1]) if pd.notna(df["upper"].iloc[-1]) else close * 1.03
        return {
            "rsi": float(df["rsi"].iloc[-1]),
            "lower_bb": lower_bb,
            "middle_bb": middle_bb,
            "upper_bb": upper_bb,
            "vol_multiplier": float(vol_multiplier),
            "atr": atr,
            "atr_pct": float(atr_pct),
            "range_24h_pct": range_24h_pct,
            "change_24h_pct": change_24h_pct,
        }

    def fetch_indicators(self, symbol: str, timeframe: str, current_price: float, limit: int = 100) -> dict:
        df = self._fetch_ohlcv(symbol, timeframe, limit)
        return self.indicators_from_df(df, timeframe, current_price, symbol=symbol)

    def fetch_ohlcv_and_indicators(
        self,
        symbol: str,
        timeframe: str,
        current_price: float,
        limit: int = 100,
    ) -> tuple[pd.DataFrame | None, dict]:
        """One network fetch: return (df, indicators) for reuse (PR-P2c / regime)."""
        df = self._fetch_ohlcv(symbol, timeframe, limit)
        return df, self.indicators_from_df(df, timeframe, current_price, symbol=symbol)

    @staticmethod
    def _compute_24h_metrics(df: pd.DataFrame, timeframe: str) -> tuple[float | None, float | None]:
        bars = _24H_BARS.get(timeframe, 24)
        if df is None or df.empty or len(df) < bars + 1:
            return None, None
        window = df.tail(bars)
        low = float(window["low"].min())
        high = float(window["high"].max())
        close_now = float(df["close"].iloc[-1])
        close_old = float(df["close"].iloc[-(bars + 1)])
        if close_now <= 0 or close_old <= 0 or low <= 0:
            return None, None
        range_pct = (high - low) / close_now * 100.0
        change_pct = (close_now / close_old - 1.0) * 100.0
        return float(range_pct), float(change_pct)

    def fetch_funding_rate(self, symbol: str) -> float | None:
        """Return perpetual funding rate in percent (e.g. -0.04 = -0.04%)."""
        now = time.time()
        ttl = _funding_ttl_sec(self._config_raw)
        with _funding_lock:
            cached = _funding_cache.get(symbol)
            if cached and now - cached[1] <= ttl:
                return cached[0]

        base = symbol.split("/")[0]
        swap_symbol = f"{base}/USDT:USDT"
        for ex_name in self.FUNDING_EXCHANGES:
            try:
                exchange = self._get_swap_exchange(ex_name)
                if not exchange.has.get("fetchFundingRate"):
                    continue
                data = exchange.fetch_funding_rate(swap_symbol)
                rate = data.get("fundingRate")
                if rate is None:
                    continue
                value = float(rate) * 100.0
                with _funding_lock:
                    _funding_cache[symbol] = (value, now)
                return value
            except Exception as e:
                log(f"{ex_name.capitalize()} funding fetch failed for {symbol}: {e}", "WARNING")
        return None

    def btc_underperformance_ratio(
        self,
        symbol: str,
        timeframe: str,
        lookback_hours: float = 8.0,
    ) -> float | None:
        """
        Return how much worse the coin performed vs BTC over lookback_hours.

        Example: BTC -2%, coin -5% → ratio 2.5.
        """
        if symbol.upper().startswith("BTC/"):
            return None
        tf_hours = _TF_HOURS.get(timeframe, 1.0)
        periods = max(2, int(lookback_hours / tf_hours))
        limit = periods + 5
        coin_df = self._fetch_ohlcv(symbol, timeframe, limit)
        btc_df = self._get_btc_ohlcv(timeframe, limit)
        if coin_df is None or btc_df is None or len(coin_df) < periods + 1 or len(btc_df) < periods + 1:
            return None

        coin_chg = self._pct_change(coin_df, periods)
        btc_chg = self._pct_change(btc_df, periods)
        if coin_chg is None or btc_chg is None:
            return None
        if coin_chg >= btc_chg:
            return None
        coin_drop = abs(coin_chg)
        btc_drop = abs(btc_chg) if btc_chg < 0 else max(abs(btc_chg), 0.5)
        if btc_drop <= 0:
            return coin_drop
        return coin_drop / btc_drop

    @staticmethod
    def _pct_change(df: pd.DataFrame, periods: int) -> float | None:
        if len(df) < periods + 1:
            return None
        old = float(df["close"].iloc[-(periods + 1)])
        new = float(df["close"].iloc[-1])
        if old <= 0:
            return None
        return (new / old - 1.0) * 100.0

    def fetch_ohlcv(self, symbol: str, timeframe: str, limit: int = 100):
        """Public OHLCV fetch (same pipeline as fetch_indicators)."""
        return self._fetch_ohlcv(symbol, timeframe, limit)

    def infer_ohlcv_peak_price(
        self,
        symbol: str,
        timeframe: str,
        since_iso: str | None = None,
        *,
        limit: int = 200,
        with_meta: bool = False,
        page_to_since: bool = False,
    ):
        """Highest candle high since *since_iso*.

        An unparseable ``since_iso`` is fail-closed (no full-window search).
        With ``page_to_since``, fetches back until a candle opens at or before
        the search start; otherwise the result is uncovered (V2). Highs count
        only for candles that open strictly after the search start. Candle
        times are naive process-local (``datetime.fromtimestamp``).

        Default return is ``float | None`` for existing callers. ``with_meta``
        returns a dict: price, candle_open, covered, reason.
        """
        from datetime import datetime

        from core.time_utils import process_local_tz

        def _pack(price, *, candle_open=None, covered=True, reason=None):
            if not with_meta:
                return price
            return {
                "price": price,
                "candle_open": candle_open,
                "covered": covered,
                "reason": reason,
            }

        since_dt = None
        since_ms = None
        if since_iso:
            try:
                raw = str(since_iso).strip().replace("Z", "+00:00")
                since_dt = datetime.fromisoformat(raw)
            except Exception:
                return _pack(None, covered=False, reason="unparseable_since")
            if since_dt.tzinfo is not None:
                since_dt = since_dt.astimezone(process_local_tz()).replace(tzinfo=None)
            since_ms = since_dt.timestamp() * 1000

        if page_to_since and since_ms is not None:
            bar_ms = _timeframe_ms(timeframe)
            cursor = max(0.0, since_ms - bar_ms)
            frames = []
            seen_last = None
            for _ in range(40):
                page = self._fetch_ohlcv(symbol, timeframe, limit, since_ms=cursor)
                if page is None or page.empty:
                    break
                frames.append(page)
                last = float(page["ts"].iloc[-1])
                if len(page) < limit or (seen_last is not None and last <= seen_last):
                    break
                seen_last = last
                cursor = last + 1
            if not frames:
                return _pack(None, covered=False, reason="no_candles")
            df = pd.concat(frames, ignore_index=True).drop_duplicates(subset=["ts"])
        else:
            df = self._fetch_ohlcv(symbol, timeframe, limit)
            if df is None or df.empty:
                return _pack(None, covered=False, reason="no_candles")

        if since_dt is None or since_ms is None:
            idx = df["high"].idxmax()
            open_at = datetime.fromtimestamp(float(df.loc[idx, "ts"]) / 1000.0)
            return _pack(float(df.loc[idx, "high"]), candle_open=open_at, covered=True)

        earliest = datetime.fromtimestamp(float(df["ts"].min()) / 1000.0)
        if earliest > since_dt:
            return _pack(None, covered=False, reason="not_covered")
        after = df[df["ts"] > since_ms]
        if after.empty:
            return _pack(None, candle_open=None, covered=True, reason="no_candle_after")
        idx = after["high"].idxmax()
        open_at = datetime.fromtimestamp(float(after.loc[idx, "ts"]) / 1000.0)
        return _pack(
            float(after.loc[idx, "high"]),
            candle_open=open_at,
            covered=True,
        )

    @staticmethod
    def compute_15m_sensor_metrics(
        df: pd.DataFrame,
        *,
        ema_period: int = 9,
        vol_avg_period: int = 20,
        now=None,
    ) -> dict | None:
        """Derive 15m volume/movement metrics from OHLCV (no network)."""
        if df is None or df.empty or len(df) < vol_avg_period + 2:
            return None
        close = df["close"]
        ema = talib.EMA(close, timeperiod=ema_period)
        vol_avg = df["volume"].rolling(window=vol_avg_period).mean()
        atr = talib.ATR(df["high"], df["low"], close, timeperiod=14)
        if pd.isna(ema.iloc[-1]) or pd.isna(vol_avg.iloc[-1]) or pd.isna(atr.iloc[-1]):
            return None

        volume = float(df["volume"].iloc[-1])
        vol_avg_val = float(vol_avg.iloc[-1])
        volume_spike_ratio = volume / vol_avg_val if vol_avg_val > 0 else 0.0

        ema_cur = float(ema.iloc[-1])
        ema_prev = float(ema.iloc[-2])
        close_val = float(close.iloc[-1])
        close_prev = float(close.iloc[-2])
        price_momentum = close_val > ema_cur and close_prev <= ema_prev

        atr_val = float(atr.iloc[-1])
        open_val = float(df["open"].iloc[-1])
        body = abs(close_val - open_val)
        body_atr_ratio = body / atr_val if atr_val > 0 else 0.0
        swing_low_5 = float(df["low"].tail(5).min())

        out = {
            "volume_spike_ratio": float(volume_spike_ratio),
            "ema9": ema_cur,
            "ema_prev": ema_prev,
            "price_momentum": bool(price_momentum),
            "body_atr_ratio": float(body_atr_ratio),
            "atr_15m": atr_val,
            "swing_low_5": swing_low_5,
            "close": close_val,
        }
        candle = _candle_open_fields(df, now)
        if candle:
            out.update(candle)
        return out

    def fetch_15m_sensor_metrics(self, symbol: str, cfg: dict | None = None) -> dict | None:
        cfg = cfg or {}
        vol_avg_period = int(cfg.get("vol_avg_period", 20))
        ema_period = int(cfg.get("ema_period", 9))
        limit = vol_avg_period + 30
        df = self._fetch_ohlcv(symbol, "15m", limit)
        return self.compute_15m_sensor_metrics(
            df, ema_period=ema_period, vol_avg_period=vol_avg_period
        )

    @staticmethod
    def compute_exit_metrics_15m(
        df: pd.DataFrame,
        *,
        ema_period: int = 20,
        vol_avg_period: int = 20,
    ) -> dict | None:
        """15m metrics for P1 exit sensor (weakness, climax, pullback)."""
        base = MarketService.compute_15m_sensor_metrics(
            df, ema_period=ema_period, vol_avg_period=vol_avg_period
        )
        if not base:
            return None

        ema = talib.EMA(df["close"], timeperiod=ema_period)
        if pd.isna(ema.iloc[-1]):
            return None

        highs = df["high"]
        lower_high = False
        if len(highs) >= 4:
            swing = float(highs.iloc[-3])
            last_high = float(highs.iloc[-1])
            prev_peak = float(highs.iloc[-4:-1].max())
            lower_high = swing >= prev_peak * 0.995 and last_high < swing * 0.998

        close_val = float(df["close"].iloc[-1])
        ema_val = float(ema.iloc[-1])
        open_val = float(df["open"].iloc[-1])
        high_val = float(df["high"].iloc[-1])
        low_val = float(df["low"].iloc[-1])
        candle_range = high_val - low_val
        upper_body = max(open_val, close_val)
        upper_wick_pct = (
            ((high_val - upper_body) / candle_range) * 100.0 if candle_range > 0 else 0.0
        )

        volume = float(df["volume"].iloc[-1])
        vol_avg = float(df["volume"].rolling(window=vol_avg_period).mean().iloc[-1])
        vol_above_avg = volume > vol_avg if vol_avg > 0 else False

        base.update({
            "ema": ema_val,
            "close_below_ema": close_val < ema_val,
            "lower_high": lower_high,
            "upper_wick_pct": float(upper_wick_pct),
            "vol_above_avg": bool(vol_above_avg),
        })
        return base

    @staticmethod
    def compute_exit_metrics_1h(df: pd.DataFrame) -> dict | None:
        if df is None or df.empty or len(df) < 20:
            return None
        rsi = talib.RSI(df["close"], timeperiod=14)
        if pd.isna(rsi.iloc[-1]):
            return None
        rsi_cur = float(rsi.iloc[-1])
        rsi_peak_5 = float(rsi.tail(5).max())
        peak_min = 70.0
        current_max = 60.0
        rsi_rollover = rsi_peak_5 >= peak_min and rsi_cur < current_max
        return {
            "rsi": rsi_cur,
            "rsi_peak_5": rsi_peak_5,
            "rsi_rollover": bool(rsi_rollover),
        }

    def fetch_exit_metrics_15m(self, symbol: str, cfg: dict | None = None) -> dict | None:
        cfg = cfg or {}
        vol_avg_period = int(cfg.get("vol_avg_period", 20))
        ema_period = int((cfg.get("weakness_15m") or {}).get("ema_period", 20))
        limit = max(vol_avg_period, ema_period) + 30
        df = self._fetch_ohlcv(symbol, "15m", limit)
        return self.compute_exit_metrics_15m(
            df, ema_period=ema_period, vol_avg_period=vol_avg_period
        )

    def fetch_exit_metrics_1h(self, symbol: str, *, limit: int = 40) -> dict | None:
        df = self._fetch_ohlcv(symbol, "1h", limit)
        return self.compute_exit_metrics_1h(df)

    def btc_relative_return_delta(
        self,
        symbol: str,
        timeframe: str = "4h",
        periods: int = 1,
    ) -> float | None:
        """Coin % change minus BTC % change over `periods` bars."""
        if symbol.upper().startswith("BTC/"):
            return None
        limit = periods + 5
        coin_df = self._fetch_ohlcv(symbol, timeframe, limit)
        btc_df = self._get_btc_ohlcv(timeframe, limit)
        if coin_df is None or btc_df is None:
            return None
        coin_chg = self._pct_change(coin_df, periods)
        btc_chg = self._pct_change(btc_df, periods)
        if coin_chg is None or btc_chg is None:
            return None
        return coin_chg - btc_chg

    def _fetch_ohlcv(self, symbol: str, timeframe: str, limit: int, since_ms: float | None = None):
        cache = None
        # A paged ``since`` window must not reuse the tail-only cache.
        if since_ms is None:
            try:
                from bus.ohlcv_cache import ohlcv_cache_enabled, ohlcv_cache_from_config

                if ohlcv_cache_enabled(self._config_raw):
                    cache = ohlcv_cache_from_config(self._config_raw)
                    cached = cache.get(symbol, timeframe, limit)
                    if cached and cached.bars:
                        return _attach_fetched_at(
                            self._bars_to_dataframe(cached.bars),
                            cached.fetched_at,
                        )
            except Exception:
                cache = None

        for ex_name in self.EXCHANGES:
            try:
                exchange = self._get_spot_exchange(ex_name)
                kwargs = {"timeframe": timeframe, "limit": limit}
                if since_ms is not None:
                    kwargs["since"] = int(since_ms)
                bars = exchange.fetch_ohlcv(symbol, **kwargs)
                fetched_at = time.time()
                if cache and bars and since_ms is None:
                    cache.set(symbol, timeframe, limit, bars, exchange=ex_name)
                return _attach_fetched_at(self._bars_to_dataframe(bars), fetched_at)
            except Exception as e:
                log(f"{ex_name.capitalize()} fetch failed for {symbol}: {e}", "WARNING")
        return None


def ohlcv_cache_stats() -> dict:
    try:
        from bus.ohlcv_cache import ohlcv_cache_from_config, ohlcv_cache_enabled

        if not ohlcv_cache_enabled():
            return {}
        return ohlcv_cache_from_config().stats()
    except Exception:
        return {}


def reset_ohlcv_cache_cycle_stats() -> None:
    try:
        from bus.ohlcv_cache import ohlcv_cache_from_config

        ohlcv_cache_from_config().reset_stats()
    except Exception:
        pass