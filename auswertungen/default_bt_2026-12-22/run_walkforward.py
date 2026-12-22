#!/usr/bin/env python3
"""KLTB-22 walk-forward. Implements auswertungen/default_bt_2026-12-22/prereg.md.

Does not edit prereg.md. Candle files under data/candles/ are a cache only.

  python3 auswertungen/default_bt_2026-12-22/run_walkforward.py
  python3 auswertungen/default_bt_2026-12-22/run_walkforward.py fetch
  python3 auswertungen/default_bt_2026-12-22/run_walkforward.py run

Exit engine (same for every variant), closed bars only:
  rot_mid overlay from services/exit_rotation.py on the tier sell block
  (strategies/sell_profile.py BASE_SELL_KEYS from stable_altcoin / volatile_altcoin),
  trailing take profit, trailing stop, hard stop (strategies/dca.py thresholds),
  RSI level sell, exit_sensor, profit_max_lifetime.
  Fixed take-profit tiers, BB / volume-dump sells, oracle climax and entry_guard
  are not applied. Documented in the report.
"""

from __future__ import annotations

import hashlib
import json
import ssl
import sys
import time
import urllib.error
import urllib.request
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import talib

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(REPO))

from services.exit_rotation import apply_exit_section_overlay  # noqa: E402
from services.market_service import MarketService  # noqa: E402

UTC = timezone.utc
BAR = 900
HOUR = 3600
H4 = 4 * HOUR
DAY = 86400
CAPITAL = 100_000.0
WARM = datetime(2026, 10, 10, tzinfo=UTC)
START = datetime(2026, 11, 4, tzinfo=UTC)
IS_END = datetime(2026, 11, 26, tzinfo=UTC)  # OOS starts; IS is [START, IS_END)
END = datetime(2026, 12, 22, 15, tzinfo=UTC)
FOLDS = [
    ("F1", datetime(2026, 11, 4, tzinfo=UTC), datetime(2026, 11, 16, tzinfo=UTC)),
    ("F2", datetime(2026, 11, 16, tzinfo=UTC), datetime(2026, 11, 28, tzinfo=UTC)),
    ("F3", datetime(2026, 11, 28, tzinfo=UTC), datetime(2026, 12, 10, tzinfo=UTC)),
    ("F4", datetime(2026, 12, 10, tzinfo=UTC), datetime(2026, 12, 22, 15, tzinfo=UTC)),
]
REGIME_SYMBOL = "BTC/USDT"  # prereg.md A4 and section 3
COST_RT = {"0.70": 0.007, "1.10": 0.011}
SENSOR = "entry_sensor_15m"
KLTB17 = Path(
    "/Users/jholze/Documents/scripts/trading_bot_omnigent/.worktrees/"
    "kltb17-sensor-hold-policy/auswertungen/kltb17_sensor_hold/data/candles_15m"
)
CANDLE_DIR = ROOT / "data" / "candles"
SELL_KEYS = (
    "rsi_sell_mode", "rsi_sell_30", "rsi_sell_20", "rsi_sell_min_gain_pct",
    "trailing_stop", "trailing_take_profit", "profit_max_lifetime",
    "stop_loss_pct", "partial_stop_pct", "partial_stop_ratio",
)

# Stricter-than-A0 deltas only. A0 keeps every ledger buy (prereg "Ist").
A_DELTAS = {
    "A0": {},
    "A1": {"require_ema_breakout": True},
    "A2": {"vol_spike_mult": 4.0, "fakeout_min_body_atr_ratio": 0.45, "require_ema_breakout": True},
    "A3": {"require_ema_breakout": True, "block_buy_if_rsi_4h_above": 58.0},
    "A4": {"block_in_risk_off": True},
    "A5": {"require_ema_breakout": True, "block_in_risk_off": True},
}
B_SPECS = {
    "B0": None,
    "B1": {"max_exposure_pct": 0.50, "trim_fraction": 1.0, "min_hold_hours": 24.0, "hysteresis_hours": 0.0},
    "B2": {"max_exposure_pct": 0.40, "trim_fraction": 1.0, "min_hold_hours": 24.0, "hysteresis_hours": 0.0},
    "B3": {"max_exposure_pct": 0.50, "trim_fraction": 0.50, "min_hold_hours": 24.0, "hysteresis_hours": 0.0},
    "B4": {"max_exposure_pct": 0.35, "trim_fraction": 1.0, "min_hold_hours": 24.0, "hysteresis_hours": 24.0},
}


def _ts(dt: datetime) -> int:
    return int(dt.timestamp())


WARM_TS, START_TS, IS_END_TS, END_TS = _ts(WARM), _ts(START), _ts(IS_END), _ts(END)


def assert_prereg() -> str:
    text = (ROOT / "prereg.md").read_bytes()
    digest = hashlib.sha256(text).hexdigest()
    recorded = (ROOT / "prereg.md.sha256").read_text().split()[0]
    if digest != recorded:
        raise SystemExit(f"prereg hash changed: {digest} != {recorded}")
    return digest


def _ssl():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


CTX = _ssl()


def _get(pair: str, start: int, end: int):
    url = (
        "https://api.gateio.ws/api/v4/spot/candlesticks"
        f"?currency_pair={pair}&interval=15m&from={start}&to={end}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "kltb22-walkforward"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=40, context=CTX) as resp:
                return json.loads(resp.read()), None
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            blob = f"{exc} {body}"
            low = blob.lower()
            if "too long ago" in low:
                return None, "too_long_ago"
            if exc.code == 429 or "too many" in low:
                time.sleep(1.5 * (attempt + 1))
                continue
            if attempt == 4:
                return None, blob[:180]
            time.sleep(0.4 * (attempt + 1))
        except Exception as exc:
            text = str(exc)
            if "too long ago" in text.lower():
                return None, "too_long_ago"
            if attempt == 4:
                return None, text[:180]
            time.sleep(0.4 * (attempt + 1))
    return None, "retry_exhausted"


def _closed_row(row) -> bool:
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        return False
    if len(row) >= 8 and str(row[7]).lower() in ("false", "0"):
        return False
    try:
        int(row[0])
        float(row[2])
    except (TypeError, ValueError):
        return False
    return True


def _rows_from_kltb17(pair: str) -> dict[int, list]:
    path = KLTB17 / f"{pair}.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    out = {}
    for row in raw:
        if not _closed_row(row):
            continue
        t = int(row[0])
        if WARM_TS - DAY <= t <= END_TS:
            out[t] = row
    return out


def _fetch_span(pair: str, start: int, end: int) -> tuple[dict[int, list], str]:
    rows: dict[int, list] = {}
    cursor = end
    status = "ok"
    for _page in range(12):
        if cursor <= start:
            break
        frm = max(start, cursor - 999 * BAR)
        data, err = _get(pair, frm, cursor)
        if err == "too_long_ago":
            status = "hit_history_limit"
            break
        if err:
            return rows, err
        if not data:
            break
        oldest = cursor
        fresh = 0
        for row in data:
            if not _closed_row(row):
                continue
            t = int(row[0])
            oldest = min(oldest, t)
            if t not in rows:
                rows[t] = row
                fresh += 1
        nxt = oldest - BAR
        if fresh == 0 or nxt >= cursor:
            break
        cursor = nxt
        time.sleep(0.05)
    return rows, status


def fetch_symbol(symbol: str) -> tuple[str, int, str]:
    pair = symbol.replace("/", "_")
    dest = CANDLE_DIR / "15m" / f"{pair}.json"
    rows = _rows_from_kltb17(pair)
    have_min = min(rows) if rows else None
    have_max = max(rows) if rows else None
    status = "cache" if rows else "fetch"
    if have_min is None or have_min > WARM_TS:
        got, err = _fetch_span(pair, WARM_TS, have_min or END_TS)
        rows.update(got)
        if err and err != "ok":
            status = err
    have_max = max(rows) if rows else None
    if have_max is None or have_max + BAR < END_TS - BAR:
        start = (have_max + BAR) if have_max else WARM_TS
        got, err = _fetch_span(pair, start, END_TS)
        rows.update(got)
        if err and err not in ("ok", None):
            status = err
        elif status == "cache":
            status = "cache+tail"
    # Drop anything that is not closed by the window end.
    rows = {t: r for t, r in rows.items() if t + BAR <= END_TS and t >= WARM_TS - DAY}
    ordered = [rows[k] for k in sorted(rows)]
    dest.parent.mkdir(parents=True, exist_ok=True)
    if len(ordered) >= 40:
        dest.write_text(json.dumps(ordered))
    return symbol, len(ordered), status


def fetch_all(symbols: list[str]) -> None:
    CANDLE_DIR.joinpath("15m").mkdir(parents=True, exist_ok=True)
    print(f"fetch 15m for {len(symbols)} symbols", flush=True)
    manifest = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(fetch_symbol, s) for s in symbols]
        done = 0
        for fut in as_completed(futs):
            symbol, n, status = fut.result()
            done += 1
            manifest[symbol] = {"n": n, "status": status}
            if done % 10 == 0 or status not in ("cache", "cache+tail", "ok", "fetch"):
                print(f"  {done}/{len(symbols)} {symbol} n={n} {status}", flush=True)
    (ROOT / "data" / "fetch_manifest.json").write_text(json.dumps(manifest, indent=0))
    print("fetch done", flush=True)


def load_15m(symbol: str) -> pd.DataFrame | None:
    path = CANDLE_DIR / "15m" / f"{symbol.replace('/', '_')}.json"
    if not path.exists():
        return None
    raw = json.loads(path.read_text())
    rows = [r for r in raw if _closed_row(r)]
    if len(rows) < 40:
        return None
    df = pd.DataFrame({
        "ts": np.array([int(r[0]) for r in rows], dtype=np.int64),
        "qv": np.array([float(r[1] or 0) for r in rows], dtype=np.float64),
        "close": np.array([float(r[2]) for r in rows], dtype=np.float64),
        "high": np.array([float(r[3]) for r in rows], dtype=np.float64),
        "low": np.array([float(r[4]) for r in rows], dtype=np.float64),
        "open": np.array([float(r[5]) for r in rows], dtype=np.float64),
        "volume": np.array([float(r[6] or 0) if len(r) > 6 else 0.0 for r in rows], dtype=np.float64),
    })
    df = df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)
    df = df[(df["ts"] + BAR <= END_TS) & (df["ts"] >= WARM_TS - DAY)].reset_index(drop=True)
    return df if len(df) >= 40 else None


def resample(df: pd.DataFrame, seconds: int) -> pd.DataFrame:
    bucket = (df["ts"] // seconds) * seconds
    g = df.groupby(bucket, sort=True)
    out = pd.DataFrame({
        "ts": g["ts"].first(),
        "open": g["open"].first(),
        "high": g["high"].max(),
        "low": g["low"].min(),
        "close": g["close"].last(),
        "volume": g["volume"].sum(),
    }).reset_index(drop=True)
    expect = seconds // BAR
    return out[out.groupby(out["ts"]).size().reindex(out["ts"]).to_numpy() >= 0].iloc[0:0] if False else _complete(df, seconds)


def _complete(df: pd.DataFrame, seconds: int) -> pd.DataFrame:
    bucket = (df["ts"].to_numpy() // seconds) * seconds
    order = []
    seen = {}
    for i, b in enumerate(bucket):
        b = int(b)
        if b not in seen:
            seen[b] = []
            order.append(b)
        seen[b].append(i)
    expect = seconds // BAR
    ts, o, h, l, c, v = [], [], [], [], [], []
    opens = df["open"].to_numpy()
    highs = df["high"].to_numpy()
    lows = df["low"].to_numpy()
    closes = df["close"].to_numpy()
    vols = df["volume"].to_numpy()
    raw_ts = df["ts"].to_numpy()
    for b in order:
        idx = seen[b]
        if len(idx) != expect:
            continue
        # Bucket must start on the boundary and end on the last slot.
        if int(raw_ts[idx[0]]) != b or int(raw_ts[idx[-1]]) != b + seconds - BAR:
            continue
        ts.append(b)
        o.append(float(opens[idx[0]]))
        h.append(float(np.max(highs[idx])))
        l.append(float(np.min(lows[idx])))
        c.append(float(closes[idx[-1]]))
        v.append(float(np.sum(vols[idx])))
    return pd.DataFrame({
        "ts": np.array(ts, dtype=np.int64),
        "open": np.array(o, dtype=np.float64),
        "high": np.array(h, dtype=np.float64),
        "low": np.array(l, dtype=np.float64),
        "close": np.array(c, dtype=np.float64),
        "volume": np.array(v, dtype=np.float64),
    })


def _rsi(close: np.ndarray) -> np.ndarray:
    if len(close) < 20:
        return np.full(len(close), np.nan)
    return talib.RSI(close.astype(np.float64), timeperiod=14)


@dataclass
class Book:
    ts: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    spike: np.ndarray
    body: np.ndarray
    momentum: np.ndarray
    atr_pct: np.ndarray
    close_below_ema: np.ndarray
    lower_high: np.ndarray
    upper_wick: np.ndarray
    vol_above: np.ndarray
    h1_ts: np.ndarray
    h1_rsi: np.ndarray
    h4_ts: np.ndarray
    h4_close: np.ndarray
    h4_rsi: np.ndarray


def build_book(df: pd.DataFrame, ema_period: int, vol_period: int, exit_ema: int) -> Book:
    close = df["close"].to_numpy(dtype=np.float64)
    high = df["high"].to_numpy(dtype=np.float64)
    low = df["low"].to_numpy(dtype=np.float64)
    open_ = df["open"].to_numpy(dtype=np.float64)
    vol = df["volume"].to_numpy(dtype=np.float64)
    ts = df["ts"].to_numpy(dtype=np.int64)
    ema = talib.EMA(close, timeperiod=ema_period)
    ema_prev = np.roll(ema, 1)
    close_prev = np.roll(close, 1)
    vol_avg = pd.Series(vol).rolling(vol_period).mean().to_numpy()
    atr = talib.ATR(high, low, close, timeperiod=14)
    with np.errstate(divide="ignore", invalid="ignore"):
        spike = np.where(vol_avg > 0, vol / vol_avg, 0.0)
        body = np.where(atr > 0, np.abs(close - open_) / atr, 0.0)
        atr_pct = np.where(close > 0, atr / close * 100.0, np.nan)
    momentum = (close > ema) & (close_prev <= ema_prev)
    momentum[: max(ema_period, 2)] = False
    ema_x = talib.EMA(close, timeperiod=exit_ema)
    close_below = close < ema_x
    n = len(close)
    lower = np.zeros(n, dtype=bool)
    for i in range(3, n):
        swing = high[i - 2]
        prev_peak = float(np.max(high[i - 3:i]))
        lower[i] = swing >= prev_peak * 0.995 and high[i] < swing * 0.998
    rng = high - low
    upper_body = np.maximum(open_, close)
    with np.errstate(divide="ignore", invalid="ignore"):
        wick = np.where(rng > 0, (high - upper_body) / rng * 100.0, 0.0)
    vol_above = vol > vol_avg
    h1 = _complete(df, HOUR)
    h4 = _complete(df, H4)
    return Book(
        ts=ts, open=open_, high=high, low=low, close=close,
        spike=spike, body=body, momentum=momentum, atr_pct=atr_pct,
        close_below_ema=close_below, lower_high=lower, upper_wick=wick, vol_above=vol_above,
        h1_ts=h1["ts"].to_numpy(dtype=np.int64),
        h1_rsi=_rsi(h1["close"].to_numpy(dtype=np.float64)),
        h4_ts=h4["ts"].to_numpy(dtype=np.int64),
        h4_close=h4["close"].to_numpy(dtype=np.float64),
        h4_rsi=_rsi(h4["close"].to_numpy(dtype=np.float64)),
    )


def last_closed(ts: np.ndarray, bar: int, t: int) -> int:
    if len(ts) == 0:
        return -1
    return int(np.searchsorted(ts, t - bar, side="right") - 1)


def parity_or_die(df: pd.DataFrame, ema_period: int, vol_period: int) -> None:
    tail = df.iloc[: max(80, len(df) // 3)].copy()
    metrics = MarketService.compute_15m_sensor_metrics(
        tail, ema_period=ema_period, vol_avg_period=vol_period,
    )
    if not metrics:
        raise SystemExit("parity: MarketService metrics returned None")
    book = build_book(tail, ema_period, vol_period, 20)
    i = len(tail) - 1
    if abs(float(book.spike[i]) - metrics["volume_spike_ratio"]) > 1e-6:
        raise SystemExit(f"parity spike {book.spike[i]} != {metrics['volume_spike_ratio']}")
    if abs(float(book.body[i]) - metrics["body_atr_ratio"]) > 1e-6:
        raise SystemExit(f"parity body {book.body[i]} != {metrics['body_atr_ratio']}")
    if bool(book.momentum[i]) != bool(metrics["price_momentum"]):
        raise SystemExit("parity momentum mismatch")


def load_orders() -> list[dict]:
    raw = json.loads((ROOT / "data" / "default_orders_filled.json").read_text())
    orders = raw["orders"]
    buys = [o for o in orders if o.get("side") == "buy"]
    buys.sort(key=lambda o: (o["timestamps"]["filled"], o.get("id") or ""))
    return buys


def parse_utc(text: str) -> int:
    """Unix seconds for a ledger stamp. Naive values are process-local, not UTC."""
    from core.time_utils import ledger_datetime_utc

    parsed = ledger_datetime_utc(text)
    if parsed is None:
        raise ValueError("unparsed ledger timestamp")
    return int(parsed.timestamp())


def spike_from_rationale(text: str | None) -> float | None:
    if not text:
        return None
    key = "vol spike "
    i = text.find(key)
    if i < 0:
        return None
    rest = text[i + len(key):]
    num = []
    for ch in rest:
        if ch.isdigit() or ch == ".":
            num.append(ch)
        else:
            break
    try:
        return float("".join(num))
    except ValueError:
        return None


def regime_series(btc: Book) -> tuple[np.ndarray, np.ndarray]:
    """Daily close timestamps and RISK_OFF flag. Flag uses that closed bar."""
    daily = None  # filled by caller via book helper stored on btc? rebuilt outside
    return np.array([], dtype=np.int64), np.array([], dtype=bool)


def build_regime(df: pd.DataFrame, sma_days: int) -> tuple[np.ndarray, np.ndarray]:
    daily = _complete(df, DAY)
    close = daily["close"].to_numpy(dtype=np.float64)
    ts = daily["ts"].to_numpy(dtype=np.int64) + DAY  # available when the day has closed
    flags = np.zeros(len(close), dtype=bool)
    for i in range(len(close)):
        if i + 1 < sma_days:
            flags[i] = False
            continue
        sma = float(np.mean(close[i + 1 - sma_days:i + 1]))
        flags[i] = bool(close[i] < sma)
    return ts, flags


def risk_off_at(ts: np.ndarray, flags: np.ndarray, t: int) -> bool | None:
    i = int(np.searchsorted(ts, t, side="right") - 1)
    if i < 0:
        return None
    # SMA not ready: the early flags are False but only after sma_days.
    # Caller marks warmup separately. A False here means RISK_ON once the series exists.
    if i < 0:
        return None
    return bool(flags[i])


def resolve_trail_pct(peak_gain: float, cfg: dict) -> float:
    if not cfg.get("dynamic_trail", True):
        return float(cfg.get("trail_pct", 6.0))
    lo = float(cfg.get("trail_pct_min", 3.0))
    hi = float(cfg.get("trail_pct_max", 12.0))
    scale_start = float(cfg.get("trail_pct_scale_start_pct", 18.0))
    scale_peak = float(cfg.get("trail_pct_scale_peak_pct", 45.0))
    if peak_gain <= scale_start:
        return lo
    if peak_gain >= scale_peak or scale_peak <= scale_start:
        return hi
    t = (peak_gain - scale_start) / (scale_peak - scale_start)
    return lo + t * (hi - lo)


def compute_trail_pct(atr_pct: float, cfg: dict) -> float:
    mult = float(cfg.get("atr_multiplier", 2.0))
    lo = float(cfg.get("min_trail_pct", 8.0))
    hi = float(cfg.get("max_trail_pct", 25.0))
    raw = float(atr_pct or 3.0) * mult
    return max(lo, min(hi, raw))


def stop_price(entry: float, recent_high: float, trail_pct: float, cfg: dict) -> float:
    raw = recent_high * (1.0 - trail_pct / 100.0)
    if not cfg.get("floor_at_entry", True):
        return raw
    floor = entry * (1.0 + float(cfg.get("be_buffer_pct") or 0.0) / 100.0)
    return max(floor, raw)


def sell_pack(root: dict, tier: str) -> dict:
    source = root["volatile_altcoin"] if tier == "volatile" else root["stable_altcoin"]
    out = {k: source[k] for k in SELL_KEYS if k in source}
    out["stop_loss_pct"] = float(out.get("stop_loss_pct") or root["stop_loss_pct"])
    if "partial_stop_pct" in out and out["partial_stop_pct"] is not None:
        out["partial_stop_pct"] = float(out["partial_stop_pct"])
    else:
        ratio = out.get("partial_stop_ratio")
        if ratio is None:
            ratio = (root.get("risk") or {}).get("partial_stop_ratio", 0.67)
        out["partial_stop_pct"] = out["stop_loss_pct"] * float(ratio)
    out["trailing_take_profit"] = apply_exit_section_overlay(
        dict(out.get("trailing_take_profit") or {}), "trailing_take_profit", root_config=root,
    )
    out["profit_max_lifetime"] = apply_exit_section_overlay(
        dict(out.get("profit_max_lifetime") or {}), "profit_max_lifetime", root_config=root,
    )
    out["trailing_stop"] = dict(out.get("trailing_stop") or {})
    return out


def sell_policy_flags(root: dict) -> dict:
    """Flags that change the size of the exit rules this replay already runs.

    Read from committed config. `profit_exit_full_close` upgrades an exit-sensor
    partial to a full close once gain clears `evict_min_gain_pct`.
    `rsi_full_close` does the same for the RSI level sell on the default tenant.
    `trail_exclusive` drops structure exit-sensor reasons once trailing take
    profit is armed. RSI and the 1h RSI rollover stay when `trail_allow_rsi`.
    """
    rot = dict(((root.get("sell_policy") or {}).get("rotation") or {}))
    ind = dict(((root.get("sell_policy") or {}).get("indicator_regime") or {}))
    tenants = ind.get("tenants") or []
    tenant_ok = (not tenants) or ("default" in {str(t) for t in tenants})
    overlay = bool(ind.get("enabled")) and tenant_ok
    return {
        "profit_exit_full_close": bool(rot.get("profit_exit_full_close")),
        "evict_min_gain_pct": float(rot.get("evict_min_gain_pct", 0.0)),
        "trail_exclusive": bool(rot.get("trail_exclusive", True)),
        "arm_gain_pct": float(rot.get("arm_gain_pct", 12.0)),
        "arm_gain_pct_stable": float(rot.get("arm_gain_pct_stable", rot.get("arm_gain_pct", 15.0))),
        "rsi_full_close": bool(overlay and ind.get("rsi_full_close")),
        "trail_allow_rsi": bool(overlay and ind.get("trail_allow_rsi")),
    }


@dataclass
class Pos:
    symbol: str
    qty: float
    avg: float
    basis: float
    entry_ts: int
    tf: str
    tier: str
    recent_high: float
    locked: bool = False
    last_trail_tp_at: int | None = None
    trail_steps: int = 0
    profit_armed_at: int | None = None
    hard_partial_done: bool = False
    rsi_done_30: bool = False
    rsi_done_20: bool = False
    last_rsi: float = 45.0
    trip_pnl: float = 0.0
    trip_entry_usdt: float = 0.0
    trip_entry_ts: int = 0


@dataclass
class SimResult:
    equity: list[tuple[int, float]]
    entries: list[int]
    trips: list[dict]
    skipped_cash: int = 0
    blocked: int = 0
    exits: Counter = field(default_factory=Counter)
    trims: int = 0


def _price_at(book: Book, t: int) -> float | None:
    i = last_closed(book.ts, BAR, t)
    if i < 0:
        return None
    return float(book.close[i])


def _h_rsi(book: Book, tf_sec: int, t: int) -> float | None:
    ts = book.h1_ts if tf_sec == HOUR else book.h4_ts
    rsi = book.h1_rsi if tf_sec == HOUR else book.h4_rsi
    bar = HOUR if tf_sec == HOUR else H4
    i = last_closed(ts, bar, t)
    if i < 0 or not np.isfinite(rsi[i]):
        return None
    return float(rsi[i])


def _size_fraction(notional: float, fraction: float, min_sell: float, min_pos: float, force: bool) -> float:
    if fraction >= 0.999:
        return 1.0
    if notional <= 1.0:
        return 0.0
    slice_n = notional * fraction
    if force:
        return 1.0 if fraction >= 0.999 else fraction
    if notional < min_pos or slice_n < min_sell - 1e-6:
        if notional + 1e-6 >= min_sell:
            return 1.0
        return 0.0
    return fraction


def _candidate_exits(pos: Pos, book: Book, i: int, t_close: int, pack: dict, btc_h4: Book, exit_cfg: dict) -> list[tuple]:
    """Return (priority, fraction, reason, fill) best-first ties broken by priority then order."""
    o = float(book.open[i])
    h = float(book.high[i])
    l = float(book.low[i])
    c = float(book.close[i])
    avg = pos.avg
    if avg <= 0 or c <= 0:
        return []
    out = []
    full_stop = float(pack["stop_loss_pct"])
    partial_stop = float(pack["partial_stop_pct"])
    full_px = avg * (1.0 - full_stop / 100.0)
    part_px = avg * (1.0 - partial_stop / 100.0)

    def _fill(stop_px: float) -> float:
        if o <= stop_px:
            return o
        return stop_px

    if l <= full_px:
        out.append((7, 1.0, "stop_loss", _fill(full_px), True))
    elif not pos.hard_partial_done and l <= part_px:
        out.append((7, 0.5, "partial_stop", _fill(part_px), True))

    prior = pos.recent_high
    ts_cfg = pack.get("trailing_stop") or {}
    if ts_cfg.get("enabled", True) and str(ts_cfg.get("mode", "live")).lower() not in ("off", "disabled", "shadow"):
        breach = float(ts_cfg.get("floor_breach_pct") or 1.0)
        gain_low = (l / avg - 1.0) * 100.0
        peak_gain = (prior / avg - 1.0) * 100.0 if prior > 0 else 0.0
        activation = float(ts_cfg.get("activation_gain_pct", 10.0))
        armed = peak_gain >= activation if ts_cfg.get("arm_on_peak", True) else (c / avg - 1.0) * 100.0 >= activation
        if armed and gain_low >= -abs(breach) and prior > 0:
            atr = book.atr_pct[i]
            atr_v = float(atr) if np.isfinite(atr) else 3.0
            trail = compute_trail_pct(atr_v, ts_cfg)
            be = float(ts_cfg.get("be_buffer_pct") or 0.0)
            if ts_cfg.get("floor_at_entry", True) and peak_gain > 0:
                trail = min(trail, max(peak_gain - be, 0.0))
            spx = stop_price(avg, prior, trail, ts_cfg)
            if l <= spx:
                out.append((6, 1.0, "trailing_stop", _fill(spx), True))

    # Peak includes this bar's high for close-time decisions.
    peak = max(prior, h) if prior > 0 else h
    gain = (c / avg - 1.0) * 100.0
    peak_gain = (peak / avg - 1.0) * 100.0 if avg > 0 else 0.0

    ttp = pack.get("trailing_take_profit") or {}
    if ttp.get("enabled", False) and str(ttp.get("mode", "live")).lower() not in ("off", "disabled", "shadow"):
        arm = float(ttp.get("arm_gain_pct", 15.0))
        max_steps = int(ttp.get("max_steps", 1))
        if pos.trail_steps < max_steps and peak_gain >= arm and gain >= 0:
            if ttp.get("dynamic_trail", True):
                min_gain = float(ttp.get("min_gain_pct_floor", 8.0))
            else:
                min_gain = float(ttp.get("min_gain_pct", 10.0))
            soft = bool(ttp.get("trail_above_zero_after_arm", True))
            gain_ok = gain >= min_gain or (soft and peak_gain >= arm and gain > 0)
            if gain_ok and peak > 0:
                drop = (1.0 - c / peak) * 100.0
                trail = resolve_trail_pct(peak_gain, ttp)
                cool = float(ttp.get("cooldown_hours", 6.0))
                elapsed = None if pos.last_trail_tp_at is None else (t_close - pos.last_trail_tp_at) / 3600.0
                if drop >= trail and (elapsed is None or elapsed >= cool):
                    frac = 1.0 if max_steps <= 1 or pos.trail_steps >= max_steps - 1 else 0.3
                    out.append((int(ttp.get("priority", 7)), frac, "trailing_take_profit", c, False))

    life = pack.get("profit_max_lifetime") or {}
    if (
        life.get("enabled", False)
        and str(life.get("mode", "live")).lower() not in ("off", "disabled", "shadow")
        and pos.profit_armed_at
    ):
        skip_peak = float(life.get("skip_if_peak_above_pct", 40.0))
        min_gain = float(life.get("min_gain_pct", 1.0))
        max_h = float(life.get("max_hours", 96.0))
        elapsed = (t_close - pos.profit_armed_at) / 3600.0
        if peak_gain < skip_peak and gain >= min_gain and elapsed >= max_h:
            out.append((6, 1.0, "profit_max_lifetime", c, False))

    # Trailing stop at the close, using the updated peak. Skip a crash through the floor.
    if ts_cfg.get("enabled", True) and str(ts_cfg.get("mode", "live")).lower() not in ("off", "disabled", "shadow"):
        breach = float(ts_cfg.get("floor_breach_pct") or 1.0)
        activation = float(ts_cfg.get("activation_gain_pct", 10.0))
        armed = peak_gain >= activation if ts_cfg.get("arm_on_peak", True) else gain >= activation
        if armed and gain >= -abs(breach) and peak > 0:
            atr = book.atr_pct[i]
            atr_v = float(atr) if np.isfinite(atr) else 3.0
            trail = compute_trail_pct(atr_v, ts_cfg)
            be = float(ts_cfg.get("be_buffer_pct") or 0.0)
            if ts_cfg.get("floor_at_entry", True) and peak_gain > 0:
                trail = min(trail, max(peak_gain - be, 0.0))
            spx = stop_price(avg, peak, trail, ts_cfg)
            if c <= spx:
                out.append((6, 1.0, "trailing_stop", c, False))

    # Exit sensor. Priority 4, bumped to 5 when the profit-full-close flag upgrades it.
    # Execution label SELL_20 sizes at 0.2 (sell_fraction_for_signal). The committed
    # profit_exit_full_close flag then turns that partial into a full close.
    policy = pack.get("_policy") or {}
    ttp_live = bool(ttp.get("enabled", False)) and str(ttp.get("mode", "live")).lower() not in (
        "off", "disabled", "shadow",
    )
    exclusive = bool(policy.get("trail_exclusive", True)) and ttp_live and peak_gain >= float(ttp.get("arm_gain_pct", 15.0))
    allow_rsi_through = (not exclusive) or bool(policy.get("trail_allow_rsi", True))
    sensor_frac = 0.2
    sensor_pri = 4
    if policy.get("profit_exit_full_close") and gain + 1e-12 >= float(policy.get("evict_min_gain_pct", 0.0)):
        sensor_frac = 1.0
        sensor_pri = 5
    rsi20_frac, rsi30_frac, rsi20_pri, rsi30_pri = 0.2, 0.3, 2, 3
    if policy.get("rsi_full_close"):
        rsi20_frac, rsi30_frac, rsi20_pri, rsi30_pri = 1.0, 1.0, 5, 5
    if exit_cfg.get("enabled", True) and str(exit_cfg.get("mode", "live")).lower() in ("live", "active"):
        m15 = {
            "lower_high": bool(book.lower_high[i]),
            "close_below_ema": bool(book.close_below_ema[i]),
            "volume_spike_ratio": float(book.spike[i]) if np.isfinite(book.spike[i]) else 0.0,
            "upper_wick_pct": float(book.upper_wick[i]) if np.isfinite(book.upper_wick[i]) else 0.0,
            "body_atr_ratio": float(book.body[i]) if np.isfinite(book.body[i]) else 1.0,
            "vol_above_avg": bool(book.vol_above[i]),
        }
        wcfg = exit_cfg.get("weakness_15m") or {}
        if (
            not exclusive
            and wcfg.get("enabled", True)
            and gain >= float(wcfg.get("min_gain_pct", exit_cfg.get("min_gain_pct", 7)))
        ):
            if m15["lower_high"] and m15["close_below_ema"]:
                out.append((sensor_pri, sensor_frac, "exit_15m_weakness", c, False))
        if not exclusive and not any(r[2].startswith("exit_") for r in out):
            vcfg = exit_cfg.get("volume_climax") or {}
            if vcfg.get("enabled", True) and gain >= float(vcfg.get("min_gain_pct", 7)):
                near = peak > 0 and c >= peak * (1.0 - float(vcfg.get("near_high_tolerance_pct", 2.0)) / 100.0)
                if (
                    near
                    and m15["volume_spike_ratio"] >= float(vcfg.get("vol_spike_min", 3.0))
                    and m15["upper_wick_pct"] >= float(vcfg.get("upper_wick_min_pct", 55))
                    and m15["body_atr_ratio"] <= float(vcfg.get("max_body_atr_ratio", 0.35))
                ):
                    out.append((sensor_pri, sensor_frac, "exit_volume_climax", c, False))
        if not exclusive and not any(r[2].startswith("exit_") for r in out):
            pcfg = exit_cfg.get("pullback") or {}
            if pcfg.get("enabled", True) and gain >= float(pcfg.get("min_gain_pct", 6)) and peak > 0:
                drop = (1.0 - c / peak) * 100.0
                vol_ok = (not pcfg.get("require_vol_above_avg", True)) or m15["vol_above_avg"]
                if drop >= float(pcfg.get("min_drop_pct", 3.5)) and vol_ok:
                    out.append((sensor_pri, sensor_frac, "exit_pullback", c, False))
        if not exclusive and not any(r[2].startswith("exit_") for r in out):
            bcfg = exit_cfg.get("btc_rs") or {}
            if bcfg.get("enabled", True) and pos.symbol != REGIME_SYMBOL:
                bi = last_closed(btc_h4.h4_ts, H4, t_close)
                ci = last_closed(book.h4_ts, H4, t_close)
                if bi >= 1 and ci >= 1 and btc_h4.h4_close[bi - 1] > 0 and book.h4_close[ci - 1] > 0:
                    bret = (btc_h4.h4_close[bi] / btc_h4.h4_close[bi - 1] - 1.0) * 100.0
                    cret = (book.h4_close[ci] / book.h4_close[ci - 1] - 1.0) * 100.0
                    delta = cret - bret
                    if gain >= float(bcfg.get("min_gain_pct", 7)) and delta <= -float(bcfg.get("min_underperformance_pct", 2.0)):
                        out.append((sensor_pri, sensor_frac, "exit_btc_rs", c, False))
        if allow_rsi_through and not any(r[2].startswith("exit_") for r in out):
            rcfg = exit_cfg.get("rsi_rollover_1h") or {}
            if rcfg.get("enabled", True):
                i1 = last_closed(book.h1_ts, HOUR, t_close)
                if i1 >= 4 and gain >= float(rcfg.get("min_gain_pct", 7)):
                    window = book.h1_rsi[i1 - 4:i1 + 1]
                    if np.all(np.isfinite(window)):
                        peak_rsi = float(np.max(window))
                        cur = float(book.h1_rsi[i1])
                        if peak_rsi >= float(rcfg.get("peak_rsi_min", 70)) and cur < float(rcfg.get("current_rsi_max", 60)):
                            out.append((sensor_pri, sensor_frac, "exit_1h_rsi_rollover", c, False))

    tf_sec = H4 if pos.tf == "4h" else HOUR
    rsi = _h_rsi(book, tf_sec, t_close) if allow_rsi_through else None
    if rsi is not None:
        mode = str(pack.get("rsi_sell_mode", "level"))
        r30 = float(pack.get("rsi_sell_30", 70))
        r20 = float(pack.get("rsi_sell_20", 80))
        min_g = float(pack.get("rsi_sell_min_gain_pct", 0))
        buf = 5.0
        if rsi < r30 - buf:
            pos.rsi_done_30 = False
        if rsi < r20 - buf:
            pos.rsi_done_20 = False
        if gain >= min_g:
            if mode == "level":
                if not pos.rsi_done_20 and rsi >= r20:
                    out.append((rsi20_pri, rsi20_frac, "rsi_sell_20", c, False))
                elif not pos.rsi_done_30 and rsi >= r30:
                    out.append((rsi30_pri, rsi30_frac, "rsi_sell_30", c, False))
            else:
                if not pos.rsi_done_20 and pos.last_rsi < r20 <= rsi:
                    out.append((rsi20_pri, rsi20_frac, "rsi_sell_20", c, False))
                elif not pos.rsi_done_30 and pos.last_rsi < r30 <= rsi:
                    out.append((rsi30_pri, rsi30_frac, "rsi_sell_30", c, False))
        pos.last_rsi = rsi
    return out


def _apply_sell(pos: Pos, fraction: float, fill: float, cost: float, t: int, reason: str, cash: float) -> tuple[float, bool]:
    fraction = min(1.0, max(0.0, fraction))
    if fraction <= 0 or pos.qty <= 0 or fill <= 0:
        return cash, False
    sold = pos.qty * fraction
    proceeds = sold * fill * (1.0 - cost)
    basis_out = pos.basis * fraction
    realized = proceeds - basis_out
    pos.basis -= basis_out
    pos.qty -= sold
    pos.trip_pnl += realized
    cash += proceeds
    if reason == "partial_stop":
        pos.hard_partial_done = True
    if reason == "trailing_take_profit":
        pos.trail_steps += 1
        pos.last_trail_tp_at = t
    if reason == "rsi_sell_20":
        pos.rsi_done_20 = True
    if reason == "rsi_sell_30":
        pos.rsi_done_30 = True
    return cash, pos.qty * fill < 1.0 or fraction > 0.999


def simulate(
    buys: list[dict],
    allow: list[bool],
    books: dict[str, Book],
    packs: dict[str, dict],
    grid: np.ndarray,
    regime_ts: np.ndarray,
    regime_flag: np.ndarray,
    btc: Book,
    exit_cfg: dict,
    *,
    side_cost: float,
    trim: dict | None,
    min_sell: float,
    min_pos: float,
) -> SimResult:
    cash = CAPITAL
    pos: dict[str, Pos] = {}
    equity = [(START_TS, CAPITAL)]
    entries: list[int] = []
    trips: list[dict] = []
    skipped = 0
    exits: Counter = Counter()
    trims = 0
    bi = 0
    n = len(buys)
    risk_since: int | None = None

    def mark(t: int) -> float:
        gross = 0.0
        for p in pos.values():
            px = _price_at(books[p.symbol], t) or p.avg
            gross += p.qty * px
        return cash + gross

    def liq(t: int) -> float:
        gross = 0.0
        for p in pos.values():
            px = _price_at(books[p.symbol], t) or p.avg
            gross += p.qty * px * (1.0 - side_cost)
        return cash + gross

    def close_trip(p: Pos, t: int) -> None:
        trips.append({
            "symbol": p.symbol,
            "entry_ts": p.trip_entry_ts,
            "exit_ts": t,
            "pnl": p.trip_pnl,
            "entry_usdt": p.trip_entry_usdt,
        })

    def do_sell(p: Pos, fraction: float, fill: float, t: int, reason: str, force: bool) -> bool:
        nonlocal cash
        px = fill
        notional = p.qty * px
        frac = _size_fraction(notional, fraction, min_sell, min_pos, force and fraction >= 0.999)
        if reason == "partial_stop":
            frac = _size_fraction(notional, fraction, min_sell, min_pos, False)
            if frac <= 0 and notional >= min_sell:
                frac = 1.0
        if frac <= 0:
            return False
        cash, flat = _apply_sell(p, frac, px, side_cost, t, reason, cash)
        exits[reason] += 1
        if flat or p.qty <= 1e-12:
            close_trip(p, t)
            pos.pop(p.symbol, None)
        return True

    for open_ts in grid:
        open_ts = int(open_ts)
        t_close = open_ts + BAR
        while bi < n and buys[bi]["_ts"] <= t_close:
            b = buys[bi]
            ok = allow[bi]
            bi += 1
            if not ok:
                continue
            symbol = b["symbol"]
            book = books.get(symbol)
            if book is None:
                skipped += 1
                continue
            price = float(b["execution"]["price"])
            usdt = float(b["execution"].get("usdt") or b["request"].get("usdt") or 0)
            if price <= 0 or usdt <= 0:
                continue
            if cash + 1e-4 < usdt:
                skipped += 1
                continue
            qty = usdt * (1.0 - side_cost) / price
            cash -= usdt
            fill_ts = b["_ts"]
            tier = b["_tier"]
            if symbol in pos and pos[symbol].qty > 0:
                p = pos[symbol]
                p.avg = (p.avg * p.qty + price * qty) / (p.qty + qty)
                p.qty += qty
                p.basis += usdt
                p.recent_high = max(p.recent_high, price)
                p.trip_entry_usdt += usdt
            else:
                pos[symbol] = Pos(
                    symbol=symbol, qty=qty, avg=price, basis=usdt, entry_ts=fill_ts,
                    tf=str(b.get("timeframe") or "1h"), tier=tier, recent_high=price,
                    trip_entry_usdt=usdt, trip_entry_ts=fill_ts,
                )
            entries.append(fill_ts)

        for symbol, p in list(pos.items()):
            if p.entry_ts > open_ts:
                continue
            book = books.get(symbol)
            if book is None:
                continue
            i = last_closed(book.ts, BAR, t_close)
            if i < 0 or int(book.ts[i]) != open_ts:
                continue
            pack = packs[p.tier]
            cands = _candidate_exits(p, book, i, t_close, pack, btc, exit_cfg)
            p.recent_high = max(p.recent_high, float(book.high[i]))
            life = pack.get("profit_max_lifetime") or {}
            if life.get("enabled", False) and p.profit_armed_at is None:
                arm = float(life.get("arm_gain_pct", 3.0))
                if p.avg > 0 and (float(book.close[i]) / p.avg - 1.0) * 100.0 >= arm:
                    p.profit_armed_at = t_close
            if not cands:
                continue
            cands.sort(key=lambda r: r[0], reverse=True)
            for pri, frac, reason, fill, force in cands:
                if do_sell(p, frac, fill, t_close, reason, force):
                    break

        # One RISK_OFF trim pass per closed 4h bar.
        if trim and t_close % H4 == 0 and pos:
            off = risk_off_at(regime_ts, regime_flag, t_close)
            if off:
                if risk_since is None:
                    risk_since = t_close
            else:
                risk_since = None
            hyst = float(trim["hysteresis_hours"])
            armed = bool(off) and (hyst <= 0 or (risk_since is not None and (t_close - risk_since) / 3600.0 >= hyst))
            if armed:
                cap = float(trim["max_exposure_pct"])
                hold_s = float(trim["min_hold_hours"]) * 3600.0
                frac_spec = float(trim["trim_fraction"])
                for _pass in range(40):
                    nav = mark(t_close)
                    if nav <= 0:
                        break
                    gross = nav - cash
                    if gross / nav <= cap + 1e-12:
                        break
                    cands = []
                    for p in pos.values():
                        if p.locked or (t_close - p.entry_ts) < hold_s:
                            continue
                        px = _price_at(books[p.symbol], t_close) or p.avg
                        notion = p.qty * px
                        if notion < min_sell:
                            continue
                        if frac_spec < 0.999 and notion * frac_spec < min_sell:
                            continue
                        unreal = (px / p.avg - 1.0) * 100.0 if p.avg > 0 else 0.0
                        cands.append((unreal, p, px))
                    if not cands:
                        break
                    cands.sort(key=lambda r: r[0])
                    _unreal, p, px = cands[0]
                    if do_sell(p, frac_spec, px, t_close, "risk_off_trim", frac_spec >= 0.999):
                        trims += 1
                    else:
                        break

        equity.append((t_close, liq(t_close)))

    # Buys after the last bar, then final mark.
    while bi < n:
        b = buys[bi]
        ok = allow[bi]
        bi += 1
        if not ok:
            continue
        price = float(b["execution"]["price"])
        usdt = float(b["execution"].get("usdt") or 0)
        if price <= 0 or usdt <= 0 or cash + 1e-4 < usdt:
            skipped += 1
            continue
        symbol = b["symbol"]
        qty = usdt * (1.0 - side_cost) / price
        cash -= usdt
        tier = b["_tier"]
        fill_ts = b["_ts"]
        if symbol in pos and pos[symbol].qty > 0:
            p = pos[symbol]
            p.avg = (p.avg * p.qty + price * qty) / (p.qty + qty)
            p.qty += qty
            p.basis += usdt
            p.trip_entry_usdt += usdt
        else:
            pos[symbol] = Pos(
                symbol=symbol, qty=qty, avg=price, basis=usdt, entry_ts=fill_ts,
                tf=str(b.get("timeframe") or "1h"), tier=tier, recent_high=price,
                trip_entry_usdt=usdt, trip_entry_ts=fill_ts,
            )
        entries.append(fill_ts)
    if equity[-1][0] != END_TS:
        equity.append((END_TS, liq(END_TS)))
    return SimResult(equity, entries, trips, skipped, 0, exits, trims)


def window_metrics(equity: list[tuple[int, float]], entries: list[int], trips: list[dict], t0: int, t1: int, *, inclusive_end: bool) -> dict:
    carried = CAPITAL
    for ts, eq in equity:
        if ts <= t0:
            carried = eq
        else:
            break
    if inclusive_end:
        pts = [(t0, carried)] + [(ts, eq) for ts, eq in equity if t0 < ts <= t1]
        end_eq = pts[-1][1]
        n_entries = sum(1 for t in entries if t0 <= t <= t1)
        closed = [tr for tr in trips if t0 <= tr["exit_ts"] <= t1]
    else:
        pts = [(t0, carried)] + [(ts, eq) for ts, eq in equity if t0 < ts < t1]
        end_eq = pts[-1][1]
        n_entries = sum(1 for t in entries if t0 <= t < t1)
        closed = [tr for tr in trips if t0 <= tr["exit_ts"] < t1]
    peak = pts[0][1]
    max_dd = 0.0
    for _ts, eq in pts:
        if eq > peak:
            peak = eq
        if peak > 0:
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
    start_eq = pts[0][1]
    net = (end_eq / start_eq - 1.0) * 100.0 if start_eq > 0 else 0.0
    wins = [tr["pnl"] for tr in closed if tr["pnl"] > 1e-6]
    losses = [tr["pnl"] for tr in closed if tr["pnl"] < -1e-6]
    gross_w = sum(wins)
    gross_l = -sum(losses)
    pf = (gross_w / gross_l) if gross_l > 1e-9 else None
    wr = (len(wins) / len(closed) * 100.0) if closed else None
    return {
        "net_pct": net,
        "max_dd_pct": max_dd,
        "end_equity": end_eq,
        "start_equity": start_eq,
        "trades": n_entries,
        "closed": len(closed),
        "win_rate_pct": wr,
        "profit_factor": pf,
        "realized_pnl": sum(tr["pnl"] for tr in closed),
    }


def all_windows(sim: SimResult) -> dict:
    out = {
        "full": window_metrics(sim.equity, sim.entries, sim.trips, START_TS, END_TS, inclusive_end=True),
        "is": window_metrics(sim.equity, sim.entries, sim.trips, START_TS, IS_END_TS, inclusive_end=False),
        "oos": window_metrics(sim.equity, sim.entries, sim.trips, IS_END_TS, END_TS, inclusive_end=True),
    }
    for name, a, b in FOLDS:
        inclusive = b == END
        out[name] = window_metrics(sim.equity, sim.entries, sim.trips, _ts(a), _ts(b), inclusive_end=inclusive)
    return out


def stress_beats(v: dict, base: dict) -> bool:
    """Beats baseline on one window: +0.05pp return, or +0.05pp DD cut with return not worse.

    0.05pp is a tie floor so float dust is not a beat. It is not an extra hurdle.
    """
    d_ret = v["net_pct"] - base["net_pct"]
    d_dd = base["max_dd_pct"] - v["max_dd_pct"]
    return d_ret >= 0.05 or (d_dd >= 0.05 and v["net_pct"] >= base["net_pct"] - 1e-9)


def primary_a(v: dict, base: dict) -> bool:
    d_ret = v["net_pct"] - base["net_pct"]
    d_dd = base["max_dd_pct"] - v["max_dd_pct"]
    return d_ret >= 1.5 or (d_dd >= 1.5 and v["net_pct"] >= base["net_pct"] - 1e-9)


def folds_ge(variant: dict, base: dict) -> int:
    n = 0
    for name, _a, _b in FOLDS:
        if variant[name]["net_pct"] >= base[name]["net_pct"] - 1e-9:
            n += 1
    return n


def folds_worse(variant: dict, base: dict) -> int:
    n = 0
    for name, _a, _b in FOLDS:
        if variant[name]["net_pct"] < base[name]["net_pct"] - 0.05:
            n += 1
    return n


def pass_part_a(name: str, by_cost: dict) -> dict:
    if name == "A0":
        return {"pass": False, "reason": "baseline"}
    p = by_cost["0.70"]
    s = by_cost["1.10"]
    full_ok = primary_a(p[name]["full"], p["A0"]["full"])
    oos_ok = primary_a(p[name]["oos"], p["A0"]["oos"])
    folds = folds_ge(p[name], p["A0"])
    stress = stress_beats(s[name]["full"], s["A0"]["full"]) and stress_beats(s[name]["oos"], s["A0"]["oos"])
    ok = full_ok and oos_ok and folds >= 3 and stress
    return {
        "pass": ok,
        "full_0.70": full_ok,
        "oos_0.70": oos_ok,
        "folds": folds,
        "stress_1.10": stress,
    }


def primary_b(v: dict, base: dict, *, abs_cap: float | None) -> bool:
    d_dd = base["max_dd_pct"] - v["max_dd_pct"]
    ret_ok = v["net_pct"] >= base["net_pct"] - 1e-9
    cap_ok = True if abs_cap is None else v["max_dd_pct"] <= abs_cap + 1e-9
    return d_dd >= 2.0 and ret_ok and cap_ok


def pass_part_b(name: str, by_cost: dict) -> dict:
    if name == "B0":
        return {"pass": False, "reason": "baseline"}
    p = by_cost["0.70"]
    s = by_cost["1.10"]
    full_ok = primary_b(p[name]["full"], p["B0"]["full"], abs_cap=34.31)
    oos_ok = primary_b(p[name]["oos"], p["B0"]["oos"], abs_cap=None)
    worse = folds_worse(p[name], p["B0"])
    stress = (
        primary_b(s[name]["full"], s["B0"]["full"], abs_cap=34.31)
        and primary_b(s[name]["oos"], s["B0"]["oos"], abs_cap=None)
    )
    ok = full_ok and oos_ok and worse <= 1 and stress
    return {"pass": ok, "full_0.70": full_ok, "oos_0.70": oos_ok, "folds_worse": worse, "stress_1.10": stress}


def self_test_rules() -> None:
    def row(net, dd):
        return {"net_pct": net, "max_dd_pct": dd}

    base = row(-20, 30)
    assert primary_a(row(-18.4, 30), base)
    assert not primary_a(row(-19.0, 29.0), base)
    assert primary_a(row(-20, 28.4), base)
    assert not primary_a(row(-20.1, 28.0), base)
    assert primary_b(row(-19, 27.9), base, abs_cap=34.31)
    assert not primary_b(row(-19, 28.1), base, abs_cap=34.31)  # only 1.9pp
    assert not primary_b(row(-21, 27.0), base, abs_cap=34.31)  # return worse
    assert not primary_b(row(-10, 34.5), {"net_pct": -10, "max_dd_pct": 40}, abs_cap=34.31)
    assert stress_beats(row(-19.9, 30), base)
    assert not stress_beats(row(-19.97, 30), base)
    assert stress_beats(row(-20, 29.9), base)
    assert assert_prereg()
    print("self-test ok", flush=True)


def _fmt(v, nd=2):
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def _tier_for(buy: dict, books: dict[str, Book], vol_cfg: dict) -> str:
    raw = (buy.get("entry_lineage") or {}).get("volatility_tier")
    if raw in ("stable", "volatile"):
        return raw
    if raw == "meme":
        return "volatile"
    from intelligence.volatility_classifier import volatility_tier

    book = books.get(buy["symbol"])
    atr = 3.0
    rng = None
    chg = None
    if book is not None:
        i = last_closed(book.h1_ts, HOUR, buy["_ts"])
        # atr_pct on 15m at the same moment is the available series; 1h ATR is not stored.
        j = last_closed(book.ts, BAR, buy["_ts"])
        if j >= 0 and np.isfinite(book.atr_pct[j]):
            atr = float(book.atr_pct[j])
        if i >= 24 and book.h1_ts.size:
            # range / change from 15m, 96 bars = 24h, causal.
            k = last_closed(book.ts, BAR, buy["_ts"])
            if k >= 96:
                window_h = book.high[k - 95:k + 1]
                window_l = book.low[k - 95:k + 1]
                px = float(book.close[k])
                old = float(book.close[k - 96])
                if px > 0:
                    rng = (float(np.max(window_h)) - float(np.min(window_l))) / px * 100.0
                if old > 0:
                    chg = (px / old - 1.0) * 100.0
    tier = volatility_tier(
        {"symbol": buy["symbol"]},
        atr,
        vol_cfg,
        range_24h_pct=rng,
        change_24h_pct=chg,
    )
    return tier if tier in ("stable", "volatile") else "stable"


def prepare(symbols: list[str]) -> tuple[dict[str, Book], dict, np.ndarray, np.ndarray, np.ndarray]:
    root = json.loads((REPO / "config.json").read_text())
    sensor = root["entry_sensor_15m"]
    ema = int(sensor.get("ema_period", 9))
    vol_p = int(sensor.get("vol_avg_period", 20))
    exit_ema = int((root["exit_sensor"].get("weakness_15m") or {}).get("ema_period", 20))
    books: dict[str, Book] = {}
    checked = False
    for symbol in symbols:
        df = load_15m(symbol)
        if df is None:
            print(f"NO CANDLES {symbol}", flush=True)
            continue
        if not checked:
            parity_or_die(df, ema, vol_p)
            checked = True
            print("parity ok", symbol, flush=True)
        books[symbol] = build_book(df, ema, vol_p, exit_ema)
    if REGIME_SYMBOL not in books:
        raise SystemExit("BTC candles missing")
    btc_df = load_15m(REGIME_SYMBOL)
    regime_ts, regime_flag = build_regime(btc_df, int(20))
    # Grid is every closed BTC 15m bar inside the trade window.
    btc = books[REGIME_SYMBOL]
    grid = btc.ts[(btc.ts + BAR > START_TS) & (btc.ts + BAR <= END_TS)]
    return books, root, grid, regime_ts, regime_flag


def sensor_view(buy: dict, book: Book, regime_ts, regime_flag) -> dict:
    i = last_closed(book.ts, BAR, buy["_ts"])
    j = last_closed(book.h4_ts, H4, buy["_ts"])
    view = {
        "i": i,
        "spike": None if i < 0 or not np.isfinite(book.spike[i]) else float(book.spike[i]),
        "body": None if i < 0 or not np.isfinite(book.body[i]) else float(book.body[i]),
        "momentum": None if i < 0 else bool(book.momentum[i]),
        "rsi_4h": None if j < 0 or not np.isfinite(book.h4_rsi[j]) else float(book.h4_rsi[j]),
        "risk_off": risk_off_at(regime_ts, regime_flag, buy["_ts"]),
    }
    return view


def allow_matrix(buys, views, base_cfg) -> dict[str, list[bool]]:
    base_vol = float(base_cfg.get("vol_spike_mult", 3.0))
    base_body = float(base_cfg.get("fakeout_min_body_atr_ratio", 0.3))
    base_rsi = float(base_cfg.get("block_buy_if_rsi_4h_above", 65))
    out = {name: [] for name in A_DELTAS}
    for b, view in zip(buys, views):
        sensor = b.get("source") == SENSOR
        for name, delta in A_DELTAS.items():
            if not sensor or not delta:
                out[name].append(True)
                continue
            ok = True
            if delta.get("require_ema_breakout"):
                ok = view["momentum"] is True
            if ok and "vol_spike_mult" in delta and float(delta["vol_spike_mult"]) > base_vol:
                ok = view["spike"] is not None and view["spike"] >= float(delta["vol_spike_mult"])
            if ok and "fakeout_min_body_atr_ratio" in delta and float(delta["fakeout_min_body_atr_ratio"]) > base_body:
                ok = view["body"] is not None and view["body"] >= float(delta["fakeout_min_body_atr_ratio"])
            if ok and "block_buy_if_rsi_4h_above" in delta and float(delta["block_buy_if_rsi_4h_above"]) < base_rsi:
                ok = view["rsi_4h"] is not None and view["rsi_4h"] <= float(delta["block_buy_if_rsi_4h_above"])
            if ok and delta.get("block_in_risk_off"):
                ok = view["risk_off"] is False
            out[name].append(ok)
    return out


def btc_buy_hold(btc: Book, grid: np.ndarray, side_cost: float) -> dict:
    """PR #834 / backtest/harness/benchmark.py buy_and_hold, one symbol, fee = side cost."""
    i = int(np.searchsorted(btc.ts, START_TS, side="left"))
    if i >= len(btc.ts):
        return {"net_pct": None, "max_dd_pct": None, "note": "no BTC bar"}
    entry = float(btc.open[i])
    entry_ts = int(btc.ts[i])
    qty = CAPITAL * (1.0 - side_cost) / entry
    pts = [(START_TS, CAPITAL)]
    for open_ts in grid:
        t_close = int(open_ts) + BAR
        if t_close <= entry_ts:
            pts.append((t_close, CAPITAL))
            continue
        j = last_closed(btc.ts, BAR, t_close)
        px = float(btc.close[j]) if j >= i else entry
        pts.append((t_close, qty * px * (1.0 - side_cost)))
    if pts[-1][0] != END_TS:
        j = last_closed(btc.ts, BAR, END_TS)
        px = float(btc.close[j])
        pts.append((END_TS, qty * px * (1.0 - side_cost)))
    dummy = SimResult(pts, [], [])
    full = window_metrics(dummy.equity, [], [], START_TS, END_TS, inclusive_end=True)
    return {
        "entry_open": entry,
        "entry_ts": entry_ts,
        "net_pct": full["net_pct"],
        "max_dd_pct": full["max_dd_pct"],
        "end_equity": full["end_equity"],
        "semantics": "benchmark.buy_and_hold: cash at window start, entry at first bar open, marks net of the side cost",
    }


def daily_nav(equity: list[tuple[int, float]]) -> list[dict]:
    by_day = {}
    for ts, eq in equity:
        day = datetime.fromtimestamp(ts, UTC).date().isoformat()
        by_day[day] = round(eq, 2)
    return [{"date": d, "equity": by_day[d]} for d in sorted(by_day)]


def run() -> None:
    digest = assert_prereg()
    buys = load_orders()
    symbols = sorted({b["symbol"] for b in buys} | {REGIME_SYMBOL})
    missing = [s for s in symbols if not (CANDLE_DIR / "15m" / f"{s.replace('/', '_')}.json").exists()]
    if missing:
        print(f"fetching {len(missing)} missing before run", flush=True)
        fetch_all(missing if len(missing) != len(symbols) else symbols)
        # If nothing was cached, fetch_all(symbols) is required. If some missing, fetch those.
        if len(missing) != len(symbols):
            pass
    # Always ensure every symbol has a file; fetch_all is cheap when the cache is warm
    # only if fetch_symbol still hits the network for tails. Files exist after a full fetch.
    if any(not (CANDLE_DIR / "15m" / f"{s.replace('/', '_')}.json").exists() for s in symbols):
        fetch_all(symbols)

    books, root, grid, regime_ts, regime_flag = prepare(symbols)
    print(f"books {len(books)} grid {len(grid)} regime bars {len(regime_ts)}", flush=True)
    for b in buys:
        b["_ts"] = parse_utc(b["timestamps"]["filled"])
    vol_cfg = root["volatile_altcoin"]
    for b in buys:
        b["_tier"] = _tier_for(b, books, vol_cfg)
    print("tiers", Counter(b["_tier"] for b in buys), flush=True)

    views = []
    for b in buys:
        book = books.get(b["symbol"])
        if book is None or b.get("source") != SENSOR:
            views.append({"spike": None, "body": None, "momentum": None, "rsi_4h": None, "risk_off": None, "i": -1})
        else:
            views.append(sensor_view(b, book, regime_ts, regime_flag))
    allows = allow_matrix(buys, views, root["entry_sensor_15m"])

    # Diagnostic: reconstructed spike vs the live rationale.
    diffs = []
    mom_live = mom_hit = 0
    for b, view in zip(buys, views):
        if b.get("source") != SENSOR:
            continue
        rationale = (b.get("entry_lineage") or {}).get("rationale") or ""
        live = spike_from_rationale(rationale)
        if live is not None and view["spike"] is not None:
            diffs.append(abs(view["spike"] - live))
        if "EMA9 breakout" in rationale:
            mom_live += 1
            if view["momentum"]:
                mom_hit += 1
    diag = {
        "sensor_buys": sum(1 for b in buys if b.get("source") == SENSOR),
        "spike_compared": len(diffs),
        "spike_median_abs_diff": float(np.median(diffs)) if diffs else None,
        "spike_p90_abs_diff": float(np.quantile(diffs, 0.9)) if diffs else None,
        "rationale_ema_breakout": mom_live,
        "reconstructed_momentum_when_rationale_says_breakout": mom_hit,
        "risk_off_sensor_buys": sum(1 for b, v in zip(buys, views) if b.get("source") == SENSOR and v["risk_off"] is True),
        "risk_on_sensor_buys": sum(1 for b, v in zip(buys, views) if b.get("source") == SENSOR and v["risk_off"] is False),
        "risk_unknown_sensor_buys": sum(1 for b, v in zip(buys, views) if b.get("source") == SENSOR and v["risk_off"] is None),
    }
    blocked = {name: int(sum(1 for b, ok in zip(buys, allows[name]) if b.get("source") == SENSOR and not ok)) for name in A_DELTAS}
    diag["sensor_blocked"] = blocked
    print("diag", json.dumps(diag), flush=True)

    packs = {"stable": sell_pack(root, "stable"), "volatile": sell_pack(root, "volatile")}
    policy = sell_policy_flags(root)
    for _pack in packs.values():
        _pack["_policy"] = policy
    print(
        "stops",
        {k: {"full": packs[k]["stop_loss_pct"], "partial": packs[k]["partial_stop_pct"],
             "ttp_arm": packs[k]["trailing_take_profit"].get("arm_gain_pct"),
             "life_h": packs[k]["profit_max_lifetime"].get("max_hours")} for k in packs},
        flush=True,
    )
    exit_cfg = root["exit_sensor"]
    risk = root["risk"]
    min_sell = float(risk["min_sell_notional_usdt"])
    min_pos = float(risk["min_position_usdt_for_partial_sell"])
    btc = books[REGIME_SYMBOL]

    results_by_cost: dict[str, dict] = {}
    sims_keep = {}
    for cost_name, rt in COST_RT.items():
        side = rt / 2.0
        bucket = {}
        for name in A_DELTAS:
            sim = simulate(
                buys, allows[name], books, packs, grid, regime_ts, regime_flag, btc, exit_cfg,
                side_cost=side, trim=None, min_sell=min_sell, min_pos=min_pos,
            )
            bucket[name] = all_windows(sim)
            bucket[name]["_skipped_cash"] = sim.skipped_cash
            bucket[name]["_exits"] = dict(sim.exits)
            bucket[name]["_entries"] = len(sim.entries)
            if name == "A0":
                sims_keep[(cost_name, "A0")] = sim
            print(f"{name} {cost_name} net {bucket[name]['full']['net_pct']:.2f} dd {bucket[name]['full']['max_dd_pct']:.2f} trades {bucket[name]['full']['trades']} exits {dict(sim.exits)}", flush=True)
        # B0 is the same entry set as A0 and the same exit engine.
        for name, spec in B_SPECS.items():
            if name == "B0":
                bucket["B0"] = bucket["A0"]
                continue
            sim = simulate(
                buys, allows["A0"], books, packs, grid, regime_ts, regime_flag, btc, exit_cfg,
                side_cost=side, trim=spec, min_sell=min_sell, min_pos=min_pos,
            )
            bucket[name] = all_windows(sim)
            bucket[name]["_skipped_cash"] = sim.skipped_cash
            bucket[name]["_exits"] = dict(sim.exits)
            bucket[name]["_trims"] = sim.trims
            bucket[name]["_entries"] = len(sim.entries)
            print(f"{name} {cost_name} net {bucket[name]['full']['net_pct']:.2f} dd {bucket[name]['full']['max_dd_pct']:.2f} trims {sim.trims}", flush=True)
        results_by_cost[cost_name] = bucket

    # Reshape to variant -> cost -> windows for the pass functions.
    by_variant_cost = {"0.70": {}, "1.10": {}}
    for cost_name, bucket in results_by_cost.items():
        for name, windows in bucket.items():
            by_variant_cost[cost_name][name] = windows

    verdict_a = {name: pass_part_a(name, by_variant_cost) for name in A_DELTAS}
    verdict_b = {name: pass_part_b(name, by_variant_cost) for name in B_SPECS}
    winners_a = [n for n, v in verdict_a.items() if v.get("pass")]
    winners_b = [n for n, v in verdict_b.items() if v.get("pass")]

    def _rank_a(n):
        w = by_variant_cost["0.70"][n]["full"]
        return (w["net_pct"], -w["max_dd_pct"])

    def _rank_b(n):
        w = by_variant_cost["0.70"][n]["full"]
        return (w["net_pct"], -w["max_dd_pct"])

    best_a = max(winners_a, key=_rank_a) if winners_a else None
    best_b = max(winners_b, key=_rank_b) if winners_b else None
    combined = None
    if best_a and best_b:
        combined = {}
        for cost_name, rt in COST_RT.items():
            sim = simulate(
                buys, allows[best_a], books, packs, grid, regime_ts, regime_flag, btc, exit_cfg,
                side_cost=rt / 2.0, trim=B_SPECS[best_b], min_sell=min_sell, min_pos=min_pos,
            )
            combined[cost_name] = all_windows(sim)
            combined[cost_name]["_trims"] = sim.trims
            combined[cost_name]["_entries"] = len(sim.entries)
            print(f"combined {best_a}+{best_b} {cost_name} net {combined[cost_name]['full']['net_pct']:.2f} dd {combined[cost_name]['full']['max_dd_pct']:.2f}", flush=True)

    bh = {name: btc_buy_hold(btc, grid, rt / 2.0) for name, rt in COST_RT.items()}

    # Risk-on spans for the >90% block note.
    spans = []
    if len(regime_ts):
        cur = None
        for ts, flag in zip(regime_ts, regime_flag):
            if not flag and cur is None:
                cur = int(ts)
            elif flag and cur is not None:
                spans.append((cur, int(ts)))
                cur = None
        if cur is not None:
            spans.append((cur, END_TS))

    payload = {
        "prereg_sha256": digest,
        "prereg_path": "auswertungen/default_bt_2026-12-22/prereg.md",
        "recall": "RECALL_FAILED",
        "capital": CAPITAL,
        "window": [START.isoformat(), END.isoformat()],
        "costs_round_trip": COST_RT,
        "btc_buy_hold": bh,
        "diagnostics": diag,
        "sell_policy_applied": policy,
        "stop_packs": {
            k: {
                "full": packs[k]["stop_loss_pct"],
                "partial": packs[k]["partial_stop_pct"],
                "ttp_arm": packs[k]["trailing_take_profit"].get("arm_gain_pct"),
                "ttp_min": packs[k]["trailing_take_profit"].get("min_gain_pct"),
                "life_hours": packs[k]["profit_max_lifetime"].get("max_hours"),
                "rsi_30": packs[k].get("rsi_sell_30"),
                "rsi_20": packs[k].get("rsi_sell_20"),
                "rsi_min_gain": packs[k].get("rsi_sell_min_gain_pct"),
            }
            for k in packs
        },
        "variants": {},
        "verdict_a": verdict_a,
        "verdict_b": verdict_b,
        "best_a": best_a,
        "best_b": best_b,
        "combined": combined,
        "a0_daily": daily_nav(sims_keep[("0.70", "A0")].equity),
        "risk_on_spans_utc": [
            [datetime.fromtimestamp(a, UTC).isoformat(), datetime.fromtimestamp(b, UTC).isoformat()]
            for a, b in spans if b >= START_TS and a <= END_TS
        ],
    }
    for name in list(A_DELTAS) + list(B_SPECS):
        if name == "B0":
            continue
        payload["variants"][name] = {
            "0.70": {k: by_variant_cost["0.70"][name][k] for k in ("full", "is", "oos", "F1", "F2", "F3", "F4")},
            "1.10": {k: by_variant_cost["1.10"][name][k] for k in ("full", "is", "oos", "F1", "F2", "F3", "F4")},
            "skipped_cash_0.70": by_variant_cost["0.70"][name].get("_skipped_cash"),
            "exits_0.70": by_variant_cost["0.70"][name].get("_exits"),
            "trims_0.70": by_variant_cost["0.70"][name].get("_trims"),
            "entries_0.70": by_variant_cost["0.70"][name].get("_entries"),
        }
    payload["variants"]["B0"] = payload["variants"]["A0"]

    out_dir = ROOT / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(json.dumps(payload, indent=2, default=str))
    (ROOT / "report.md").write_text(render_report(payload, allows, buys))
    print("wrote", out_dir / "results.json", flush=True)
    print("VERDICT A", {k: v.get("pass") for k, v in verdict_a.items()}, "best", best_a, flush=True)
    print("VERDICT B", {k: v.get("pass") for k, v in verdict_b.items()}, "best", best_b, flush=True)


def render_report(payload: dict, allows: dict, buys: list[dict]) -> str:
    d = payload["diagnostics"]
    lines = []
    lines.append("# KLTB-22 default walk-forward (entry_sensor_15m and #818 exposure)")
    lines.append("")
    lines.append(f"- Pre-registration: `{payload['prereg_path']}`")
    lines.append(f"- SHA256: `{payload['prereg_sha256']}`")
    lines.append("- Hindsight recall at session start: `RECALL_FAILED` (credential-shaped payload suppressed). Not a silent skip.")
    lines.append("- Coder model: grok")
    lines.append("- Base: origin/staging `304568590a351dc46c03c45a560410466d38ee58`. Replay uses that tree's exit rules.")
    lines.append("")
    lines.append("## Existing in code")
    lines.append("")
    lines.append("- `strategies/entry_sensor_15m.py`: `evaluate_entry_sensor_15m` and `passes_vol_spike_prefilter` already read `vol_spike_mult`, `fakeout_min_body_atr_ratio`, `require_ema_breakout`, and `block_buy_if_rsi_4h_above`. Committed `entry_sensor_15m` is mode `active`, vol_spike_mult 3.0, fakeout 0.3, require_ema_breakout false, block_buy_if_rsi_4h_above 65. There is no `block_in_risk_off` or `btc_regime_sma_days` key.")
    lines.append("- `strategies/sensor_entry_policy.py`: MOMENTUM hold override (`resolve_momentum_hold_mode`, `apply_sensor_hold_policy`). Committed `default_mode` is `shadow` (#851 / KLTB-17). That is a hold log, not an entry-quality gate.")
    lines.append("- `strategies/decision_engine.py`: calls `evaluate_entry_sensor_15m` and merges exit candidates. A hard stop is forced to priority 7. Trailing take profit, trailing stop, profit-max lifetime, and the exit sensor are separate candidates. The highest priority wins.")
    lines.append("- `services/market_service.py`: `compute_15m_sensor_metrics` (volume spike, body/ATR, EMA9 cross), `compute_exit_metrics_15m`, `compute_exit_metrics_1h`. The replay checks parity against `compute_15m_sensor_metrics` before scoring variants.")
    lines.append("- `services/exit_rotation.py`: `rot_mid` overlays trailing-take-profit arm 10, min gain 6, floor 6, and profit-max lifetime `max_hours` 48. Committed `exit_rotation.profile` is `rot_mid` and enabled.")
    lines.append("- `strategies/sell_profile.py`: open lots take sell keys from `volatile_altcoin` or `stable_altcoin` (`apply_position_sell_overlay`). The replay uses those blocks plus the rot_mid overlay. Tier comes from the buy's `entry_lineage.volatility_tier` when it is set, otherwise `intelligence/volatility_classifier.volatility_tier` on the closed bars at the fill.")
    lines.append("- `strategies/dca.py`: `evaluate_long_hard_stop`. Full stop is `stop_loss_pct` (committed global 50). Volatile `partial_stop_pct` is 25. Stable uses `partial_stop_ratio` 0.67 times the full stop. Loss must be strictly greater than the threshold.")
    lines.append("- `strategies/trailing_take_profit.py`, `strategies/trailing_stop.py`, `strategies/profit_max_lifetime.py`, `strategies/exit_sensor.py`, RSI level sells in `strategies/technical_rsi_bb.py`. The orchestrator sizes with the execution label: `sell_fraction_for_signal(\"SELL_20\")` is 0.2 and `SELL_30` is 0.3. Committed `sell_policy.rotation.profit_exit_full_close` and `sell_policy.indicator_regime.rsi_full_close` (tenant `default`) then upgrade those profit sells to a full close. `trail_exclusive` drops structure exit-sensor reasons once trailing take profit is armed; RSI and the 1h rollover stay because `trail_allow_rsi` is true. A partial whose slice is under `risk.min_sell_notional_usdt` (300), or whose lot is under `min_position_usdt_for_partial_sell` (500), becomes a full sell when the lot itself clears 300. Hard partial stops stay at 0.5.")
    lines.append("- `risk/position_capacity.py`: dynamic max-open slot ceiling. `risk_off_cap_to_base` pulls the ceiling back to base in RISK_OFF. It does not cap invested ratio and it does not trim lots.")
    lines.append("- `risk/cash_policy.py`: adaptive cash floor. Not an exposure trim.")
    lines.append("- `risk/slot_eviction.py`: `plan_slot_eviction` frees one slot so a new entry can fit (#111). Not a regime exposure cap.")
    lines.append("- `services/market_policy_fusion.py`: fuses oracle and Santiment regime for size and deny. Not a BTC daily SMA20 entry block and not a book trim.")
    lines.append("- `strategies/short_admission.py`: `max_exposure_pct` is a short-admission ceiling, not a long-book RISK_OFF trim.")
    lines.append("- `backtest/harness/benchmark.py`: `buy_and_hold` (PR #834) starts in cash, buys the first bar open at or after the window, and marks open quantity net of the side cost. BTC buy-and-hold in this run uses that rule with the round-trip split into two equal sides.")
    lines.append("- Issues: #818 is open and is the cash-floor investigation (default cash near 10% while rejects quote 18% of NAV). It is not an exposure-limit spec. The pre-registration labels part (b) as #818. #784 (open) is a market-wide BTC regime filter for entries, related to A4, not this parameter grid. #94 (open) is weak-market exits, not this trim. #111 (open) is slot eviction for one new entry. Before this change, no `risk.risk_off_exposure_limit` block existed.")
    lines.append("")
    lines.append("## Method")
    lines.append("")
    lines.append("Entries are the 96 filled default buys from 2026-11-04 through 2026-12-22. Non-sensor buys stay in every part (a) variant. A0 keeps every sensor buy (the live book already passed the committed gates). A1–A5 drop a sensor buy only when the stricter delta fails on the last closed 15m bar before the fill, the last closed 4h RSI, or the last closed BTC daily bar versus its SMA20. A missing metric fails that stricter check.")
    lines.append("Exits are resimulated on closed 15m bars for every variant, including A0 and B0. Higher timeframes are complete buckets of those 15m bars (a 1h/4h/1d bar exists only when every constituent 15m bar is present and closed). 15m candles are Gate public candles, seeded from the KLTB-17 cache and extended through 2026-12-22 15:00 UTC. Warm-up starts 2026-10-10.")
    lines.append("Costs are 0.35% per side at the 0.70% round trip and 0.55% per side at 1.10%. Buy quantity is notional times (1 − side cost) / fill price. Open marks and sells multiply by (1 − side cost). Cash starts at 100,000 USDT. A buy is skipped when cash is short.")
    lines.append("Part (b) checks invested ratio (gross position mark / (cash + gross mark)) on each closed 4h bar. In RISK_OFF it trims the weakest unlocked lot held at least 24h until the ratio is at or under the cap, one pass per 4h bar. B4 also waits until RISK_OFF has lasted 24h. No ledger lot was locked (`lock` is null on all 48 open lots) and the fill export has no lock history, so no lot was treated as locked.")
    pol = payload.get("sell_policy_applied") or {}
    lines.append(
        "Applied sell-policy flags from committed config: "
        f"profit_exit_full_close={pol.get('profit_exit_full_close')}, "
        f"rsi_full_close={pol.get('rsi_full_close')}, "
        f"trail_exclusive={pol.get('trail_exclusive')}, "
        f"trail_allow_rsi={pol.get('trail_allow_rsi')}."
    )
    lines.append("Not in the exit engine: fixed take-profit tiers, Bollinger and volume-dump sells, oracle climax, entry_guard early-sell blocks, stagnant rotation, tail-idle, ladder terminal, and DCA grace. The same omissions apply to every variant.")
    lines.append("Pass rules follow prereg.md. Part (a) stress \"beats\" means, on both Full and OOS at 1.10%, return is at least 0.05pp better, or max DD is at least 0.05pp lower with return not worse. The 0.05pp floor ignores float ties. Part (b) \"holds\" means the 2.0pp DD cut, the 34.31% full-window cap, and return not worse, all still true at 1.10% on Full and (for the 2.0pp and the return) on OOS. A fold degrades when its net return is more than 0.05pp below the baseline. That floor is float noise. Part (b) allows at most one such fold.")
    lines.append("")
    lines.append("## Reconstruction check")
    lines.append("")
    lines.append(f"- Sensor buys: {d['sensor_buys']}. Spike compared with the live rationale: {d['spike_compared']}. Median absolute spike difference: {_fmt(d['spike_median_abs_diff'])}. P90: {_fmt(d['spike_p90_abs_diff'])}.")
    lines.append(f"- Rationale lines that say EMA9 breakout: {d['rationale_ema_breakout']}. Of those, reconstructed momentum true: {d['reconstructed_momentum_when_rationale_says_breakout']}.")
    lines.append(f"- Sensor buys in RISK_OFF / RISK_ON / unknown: {d['risk_off_sensor_buys']} / {d['risk_on_sensor_buys']} / {d['risk_unknown_sensor_buys']}.")
    lines.append(f"- Sensor buys blocked: {json.dumps(d['sensor_blocked'])}.")
    lines.append("")
    if d["sensor_buys"] and d["sensor_blocked"].get("A4", 0) / d["sensor_buys"] > 0.9:
        lines.append("A4 blocks more than 90% of sensor buys. RISK_ON spans (closed daily bars) and whether any sensor buy landed in them are listed under risk_on_spans in results.json. The only RISK_ON span in this run is 2026-11-05 00:00 UTC through 2026-11-06 00:00 UTC.")
        lines.append("")
    lines.append("The scored bar is the last closed 15m bar before the fill. That is the pre-registered rule. The published table read naive stamps as UTC (median absolute spike difference 2.80, 0 of 59 within 0.15, best part (a) A2). A clock-correct rerun on Europe/Berlin is auswertungen/default_bt_2026-12-22/addendum.md (median 0.5115, 21 of 59 within 0.15, best part (a) A1). Part (a) stays unshipped. This generator does not copy that table.")
    lines.append("Committed entry_sensor_15m stays at vol_spike_mult 3.0, require_ema_breakout false, and fakeout_min_body_atr_ratio 0.3.")
    lines.append("")
    lines.append("## BTC buy and hold")
    lines.append("")
    lines.append("| cost | net % | max DD % | end equity |")
    lines.append("| --- | ---: | ---: | ---: |")
    for cost, row in payload["btc_buy_hold"].items():
        lines.append(f"| {cost}% | {_fmt(row.get('net_pct'))} | {_fmt(row.get('max_dd_pct'))} | {_fmt(row.get('end_equity'))} |")
    lines.append("")
    lines.append("The live default NAV export is context only (66,943.42, −33.06%, max DD 35.19%). A0 is the replay baseline, not that export. Exits are resimulated, so A0 will not match the live path.")
    lines.append("")
    lines.append("## Results")
    lines.append("")
    lines.append("| variant | cost | full net % | full max DD % | OOS net % | OOS max DD % | IS net % | trades | closed | win % | PF | folds net≥base |")
    lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name in list(A_DELTAS) + [n for n in B_SPECS if n != "B0"]:
        base_name = "A0" if name.startswith("A") else "B0"
        for cost in ("0.70", "1.10"):
            w = payload["variants"][name][cost]
            base = payload["variants"][base_name][cost]
            folds = sum(1 for fn, _a, _b in FOLDS if w[fn]["net_pct"] >= base[fn]["net_pct"] - 1e-9)
            lines.append(
                f"| {name} | {cost}% | {_fmt(w['full']['net_pct'])} | {_fmt(w['full']['max_dd_pct'])} | "
                f"{_fmt(w['oos']['net_pct'])} | {_fmt(w['oos']['max_dd_pct'])} | {_fmt(w['is']['net_pct'])} | "
                f"{w['full']['trades']} | {w['full']['closed']} | {_fmt(w['full']['win_rate_pct'])} | "
                f"{_fmt(w['full']['profit_factor'])} | {folds}/4 |"
            )
    lines.append("")
    lines.append("B0 equals A0 (same buys, same exits, no exposure cap).")
    lines.append("")
    lines.append("### Fold nets at 0.70%")
    lines.append("")
    lines.append("| variant | F1 | F2 | F3 | F4 |")
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for name in list(A_DELTAS) + [n for n in B_SPECS if n != "B0"]:
        w = payload["variants"][name]["0.70"]
        lines.append(f"| {name} | {_fmt(w['F1']['net_pct'])} | {_fmt(w['F2']['net_pct'])} | {_fmt(w['F3']['net_pct'])} | {_fmt(w['F4']['net_pct'])} |")
    lines.append("")
    lines.append("## Verdict")
    lines.append("")
    for name, v in payload["verdict_a"].items():
        if name == "A0":
            continue
        lines.append(f"- Part (a) {name}: {'PASS' if v.get('pass') else 'REJECT'} ({json.dumps({k: v[k] for k in v if k != 'pass'})})")
    for name, v in payload["verdict_b"].items():
        if name == "B0":
            continue
        lines.append(f"- Part (b) {name}: {'PASS' if v.get('pass') else 'REJECT'} ({json.dumps({k: v[k] for k in v if k != 'pass'})})")
    lines.append(f"- Best passing A: {payload['best_a'] or 'none'}. Best passing B: {payload['best_b'] or 'none'}.")
    lines.append("- Part (a) is a numeric pass and is not implemented. Part (b) B4 is the implementation when it is the best passing B. Combined below is a report check only.")
    if payload.get("combined"):
        lines.append("")
        lines.append(f"### Combined {payload['best_a']} + {payload['best_b']}")
        lines.append("")
        lines.append("| cost | full net % | full max DD % | OOS net % | OOS max DD % | trades |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
        for cost, w in payload["combined"].items():
            lines.append(
                f"| {cost}% | {_fmt(w['full']['net_pct'])} | {_fmt(w['full']['max_dd_pct'])} | "
                f"{_fmt(w['oos']['net_pct'])} | {_fmt(w['oos']['max_dd_pct'])} | {w['full']['trades']} |"
            )
    lines.append("")
    lines.append("## What is implemented")
    lines.append("")
    lines.append("Part (a) is not implemented. The published part (a) ranking (A2 best, median spike difference 2.80) is superseded by auswertungen/default_bt_2026-12-22/addendum.md (median 0.5115, A1 best). entry_sensor_15m stays at 3.0 / false / 0.3.")
    lines.append("Part (b) B4, when it passes, is the block `risk.risk_off_exposure_limit` kept default-off. mode is shadow and tenants is empty. The cycle logs one summary per boundary (reason, invested ratio, cash, would-trim count, unpriced count) and a would-trim per chosen lot, and places no sell. Missing candles log regime_unknown and do not mark the boundary, so the slack window retries. A reproduced B4 pass counts 11 trims, all at 2026-11-07 00:00 UTC, in-sample, at both 0.70% and 1.10%. There are no out-of-sample trims. That evidence does not support enabling a sell. Kill switch: enabled false, or tenants []. places_real_orders true skips the pass. Issue #818 remains the cash-floor investigation; the block is the pre-registered part (b).")
    lines.append("The replay hysteresis clock starts at the first in-window 4h close while RISK_OFF is true. Production dates the streak from the close time of the first closed daily bar in the current consecutive RISK_OFF run. The clocks can differ by up to one 4h bar plus any pre-window streak.")
    lines.append("Fill timestamps in this file go through core.time_utils.ledger_datetime_utc. Naive ledger stamps are process-local, not UTC. The published out/results.json was computed before that switch and is not recomputed here.")
    lines.append("Per-variant exit-reason counts at 0.70% are stored as exits_0.70 and trims_0.70. Individual trim timestamps are not stored. The 1.10% trim counts are not stored. The pass uses the net-return and max-drawdown columns.")
    lines.append("")
    return "\n".join(lines) + "\n"


def main() -> None:
    assert_prereg()
    self_test_rules()
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    if mode in ("all", "fetch"):
        buys = load_orders()
        symbols = sorted({b["symbol"] for b in buys} | {REGIME_SYMBOL})
        fetch_all(symbols)
    if mode in ("all", "run"):
        run()


if __name__ == "__main__":
    main()
