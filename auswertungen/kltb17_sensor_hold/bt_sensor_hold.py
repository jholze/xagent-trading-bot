"""KLTB-17 walk-forward. Implements addendum.md. Does not edit the addendum.

  python3 auswertungen/kltb17_sensor_hold/bt_sensor_hold.py universe
  python3 auswertungen/kltb17_sensor_hold/bt_sensor_hold.py fetch
  python3 auswertungen/kltb17_sensor_hold/bt_sensor_hold.py run
"""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.request
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import talib

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(REPO))

from intelligence.strategy_backtest import classify_coin  # noqa: E402
from intelligence.volatility_classifier import volatility_tier  # noqa: E402
from risk.rule_switches import DAY, HOUR, closed_bars, evaluate_trend_filter  # noqa: E402
from services.market_service import MarketService  # noqa: E402
from strategies.entry_sensor_15m import evaluate_entry_sensor_15m  # noqa: E402
from strategies.sensor_entry_policy import resolve_sensor_usdt  # noqa: E402
from strategies.trading_modes import MODE_MOMENTUM, resolve_trading_mode  # noqa: E402

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
BAR = 900
COST = 0.011
VOL_FLOOR = 600_000.0
CAPITAL = 16 * 1000
MAX_OPEN = 16
OOS0 = datetime(2026, 8, 1, tzinfo=UTC)
OOS1 = datetime(2026, 12, 6, tzinfo=UTC)
EXTRA1 = datetime(2026, 12, 9, 23, 59, tzinfo=UTC)
JULY0 = datetime(2026, 7, 1, tzinfo=UTC)
JULY1 = datetime(2026, 8, 1, tzinfo=UTC)
KLTB12 = Path(os.environ.get(
    "KLTB12_CANDLES",
    "/Users/jholze/Documents/scripts/trading_bot_omnigent/.worktrees/"
    "kltb12-burst-limit-bt/auswertungen/kltb12_burst_limit/data/candles_1h",
))
CANDLE_DIR = ROOT / "data" / "candles_15m"
NAV_PATH = REPO / "auswertungen/kltb13_relvol_shadow/data/henry_nav_curve.json"

FOLD_STARTS = [datetime(2026, 8, 1, tzinfo=UTC) + pd.Timedelta(days=15 * k) for k in range(10)]


def _ts(dt: datetime) -> int:
    return int(dt.timestamp())


def _ssl():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


CTX = _ssl()
CFG = json.loads((REPO / "config.json").read_text())
SENSOR_CFG = dict(CFG["entry_sensor_15m"])
SENSOR_CFG["mode"] = "active"
VOL_CFG = CFG["volatile_altcoin"]
SIZE = resolve_sensor_usdt(
    MODE_MOMENTUM,
    volatility_tier="volatile",
    max_usdt_per_trade=float(CFG["max_usdt_per_trade"]),
    cfg=SENSOR_CFG,
)
RSI_LO = float(VOL_CFG["rsi_buy_low"])
RSI_HI = float(VOL_CFG["rsi_buy_high"])
VOL_MULT_MIN = float(VOL_CFG["volume_multiplier"])
CHASE_PCT = float(CFG["gainer_universe"]["chase_max_gain_from_prev_close_pct"])
HENRY_TREND = {"sma_days": 3, "max_extension_pct": 20.0, "max_pump_24h_pct": 20.0}
ALLOC = {"strategy_weights": {"grid": 0.4, "momentum": 0.6}, "defensive_mode": False}


def assert_addendum_frozen() -> str:
    text = (ROOT / "addendum.md").read_bytes()
    digest = hashlib.sha256(text).hexdigest()
    recorded = (ROOT / "addendum.md.sha256").read_text().split()[0]
    if digest != recorded:
        raise SystemExit(f"addendum hash changed: {digest} != {recorded}")
    plan = hashlib.sha256((REPO / "auswertungen/kltb15_henry_entries/plan.md").read_bytes()).hexdigest()
    if not plan.startswith("b9df7c9e") or not plan.endswith("c190"):
        raise SystemExit(f"plan.md hash is not the frozen parent: {plan}")
    return digest


def _load_gate_rows(path: Path) -> list:
    rows = json.loads(path.read_text())
    out = []
    for row in rows:
        if len(row) >= 8 and str(row[7]).lower() not in ("true", "1"):
            continue
        out.append(row)
    out.sort(key=lambda r: int(r[0]))
    return out


def universe_symbols() -> list[str]:
    july0, july1 = _ts(JULY0), _ts(JULY1)
    kept = []
    for path in sorted(KLTB12.glob("*_USDT.json")):
        daily: dict[int, float] = defaultdict(float)
        try:
            rows = _load_gate_rows(path)
        except (OSError, json.JSONDecodeError):
            continue
        for row in rows:
            t = int(row[0])
            if july0 <= t < july1:
                daily[t // 86400] += float(row[1] or 0)
        if len(daily) < 10:
            continue
        if statistics.median(daily.values()) >= VOL_FLOOR:
            base = path.name.replace("_USDT.json", "")
            kept.append(f"{base}/USDT")
    return kept


def _get(pair: str, start: int, end: int):
    url = (
        "https://api.gateio.ws/api/v4/spot/candlesticks"
        f"?currency_pair={pair}&interval=15m&from={start}&to={end}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "kltb17-backtest"})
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


def fetch_one(symbol: str) -> tuple[str, int, str]:
    pair = symbol.replace("/", "_")
    dest = CANDLE_DIR / f"{pair}.json"
    end = _ts(EXTRA1)
    rows: dict[int, list] = {}
    cursor = end
    status = "ok"
    for _page in range(12):
        start = cursor - 999 * BAR
        data, err = _get(pair, start, cursor)
        if err == "too_long_ago":
            status = "hit_history_limit"
            break
        if err:
            status = err
            break
        if not data:
            break
        fresh = 0
        oldest = cursor
        for row in data:
            t = int(row[0])
            if t not in rows:
                rows[t] = row
                fresh += 1
            oldest = min(oldest, t)
        if fresh == 0:
            break
        nxt = oldest - BAR
        if nxt >= cursor:
            break
        cursor = nxt
        time.sleep(0.05)
    ordered = [rows[k] for k in sorted(rows)]
    if status in ("ok", "hit_history_limit") and len(ordered) >= 40:
        dest.write_text(json.dumps(ordered))
    return symbol, len(ordered), status


def fetch_all(symbols: list[str]) -> None:
    CANDLE_DIR.mkdir(parents=True, exist_ok=True)
    pending = []
    for symbol in symbols:
        dest = CANDLE_DIR / f"{symbol.replace('/', '_')}.json"
        if dest.exists() and dest.stat().st_size > 20:
            continue
        pending.append(symbol)
    print(f"fetch {len(pending)} of {len(symbols)}", flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(fetch_one, symbol) for symbol in pending]
        done = 0
        for fut in as_completed(futures):
            symbol, n, status = fut.result()
            done += 1
            if done % 25 == 0 or status not in ("ok", "hit_history_limit"):
                print(f"  {done}/{len(pending)} {symbol} n={n} {status}", flush=True)
    man = {}
    for path in sorted(CANDLE_DIR.glob("*.json")):
        man[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (ROOT / "data" / "candles_15m_manifest.json").write_text(json.dumps(man, indent=0))
    print("manifest", len(man), flush=True)


def _frame_from_rows(rows: list) -> pd.DataFrame | None:
    if len(rows) < 40:
        return None
    df = pd.DataFrame({
        "ts": np.array([int(r[0]) for r in rows], dtype=np.int64),
        "qv": np.array([float(r[1] or 0) for r in rows], dtype=np.float64),
        "close": np.array([float(r[2]) for r in rows], dtype=np.float64),
        "high": np.array([float(r[3]) for r in rows], dtype=np.float64),
        "low": np.array([float(r[4]) for r in rows], dtype=np.float64),
        "open": np.array([float(r[5]) for r in rows], dtype=np.float64),
        "volume": np.array([float(r[6] or 0) for r in rows], dtype=np.float64),
    })
    df = df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)
    return df


def parity_or_die(df: pd.DataFrame) -> None:
    tail = df.iloc[: max(40, len(df) // 2)].copy()
    metrics = MarketService.compute_15m_sensor_metrics(
        tail, ema_period=int(SENSOR_CFG["ema_period"]), vol_avg_period=int(SENSOR_CFG["vol_avg_period"])
    )
    if not metrics:
        raise SystemExit("parity: imported metrics returned None")
    ema = talib.EMA(tail["close"], timeperiod=int(SENSOR_CFG["ema_period"]))
    vol_avg = tail["volume"].rolling(int(SENSOR_CFG["vol_avg_period"])).mean()
    atr = talib.ATR(tail["high"], tail["low"], tail["close"], timeperiod=14)
    spike = float(tail["volume"].iloc[-1] / vol_avg.iloc[-1])
    body = abs(float(tail["close"].iloc[-1] - tail["open"].iloc[-1])) / float(atr.iloc[-1])
    if abs(spike - metrics["volume_spike_ratio"]) > 1e-6:
        raise SystemExit(f"parity spike {spike} != {metrics['volume_spike_ratio']}")
    if abs(body - metrics["body_atr_ratio"]) > 1e-6:
        raise SystemExit(f"parity body {body} != {metrics['body_atr_ratio']}")
    _ = float(ema.iloc[-1])


def _resample(df: pd.DataFrame, seconds: int) -> pd.DataFrame:
    bucket = (df["ts"] // seconds) * seconds
    g = df.groupby(bucket, sort=True)
    out = pd.DataFrame({
        "ts": g["ts"].first(),
        "open": g["open"].first(),
        "high": g["high"].max(),
        "low": g["low"].min(),
        "close": g["close"].last(),
        "volume": g["volume"].sum(),
        "qv": g["qv"].sum(),
        "n": g["ts"].size(),
    }).reset_index(drop=True)
    expect = seconds // BAR
    out = out[out["n"] >= expect].reset_index(drop=True)
    return out


def _indicator_frame(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["rsi"] = talib.RSI(out["close"], timeperiod=14)
    upper, middle, lower = talib.BBANDS(out["close"], timeperiod=20)
    out["lower"] = lower
    out["vol4"] = out["volume"].rolling(4).mean()
    out["vol20"] = out["volume"].rolling(20).mean()
    out["vol_mult"] = out["vol4"] / out["vol20"]
    atr = talib.ATR(out["high"], out["low"], out["close"], timeperiod=14)
    out["atr_pct"] = atr / out["close"] * 100.0
    out["hi24"] = out["high"].rolling(24).max()
    out["lo24"] = out["low"].rolling(24).min()
    out["close_old"] = out["close"].shift(24)
    out["range_24h"] = (out["hi24"] - out["lo24"]) / out["close"] * 100.0
    out["change_24h"] = (out["close"] / out["close_old"] - 1.0) * 100.0
    return out


def _dip_buy(row) -> bool:
    if any(pd.isna(row[k]) for k in ("rsi", "lower", "vol_mult", "close")):
        return False
    return (
        float(row["close"]) <= float(row["lower"]) * 1.01
        and RSI_LO <= float(row["rsi"]) <= RSI_HI
        and float(row["vol_mult"]) >= VOL_MULT_MIN
    )


def candidates_for(symbol: str, df: pd.DataFrame) -> list[dict]:
    ema_p = int(SENSOR_CFG["ema_period"])
    vol_p = int(SENSOR_CFG["vol_avg_period"])
    work = df.copy()
    work["ema"] = talib.EMA(work["close"], timeperiod=ema_p)
    work["ema_prev"] = work["ema"].shift(1)
    work["vol_avg"] = work["volume"].rolling(vol_p).mean()
    work["atr"] = talib.ATR(work["high"], work["low"], work["close"], timeperiod=14)
    work["spike"] = work["volume"] / work["vol_avg"]
    work["body"] = (work["close"] - work["open"]).abs() / work["atr"]
    close_prev = work["close"].shift(1)
    work["momentum"] = (work["close"] > work["ema"]) & (close_prev <= work["ema_prev"])
    h1 = _indicator_frame(_resample(df, HOUR))
    h4 = _resample(df, 4 * HOUR)
    h4["rsi"] = talib.RSI(h4["close"], timeperiod=14)
    h1_ts = h1["ts"].to_numpy()
    h4_ts = h4["ts"].to_numpy()
    daily = _resample(df, DAY)
    daily_rows = [
        (int(r.ts), float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume))
        for r in daily.itertuples(index=False)
    ]
    hourly_rows = [
        (int(r.ts), float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume))
        for r in h1.itertuples(index=False)
    ]
    coin_class = classify_coin(symbol, None)
    prev_tier = None
    last_trigger = None
    mult = float(SENSOR_CFG["vol_spike_mult"])
    min_body = float(SENSOR_CFG["fakeout_min_body_atr_ratio"])
    rsi_cap = float(SENSOR_CFG["block_buy_if_rsi_4h_above"])
    found = []
    qv = work["qv"].to_numpy()
    ts = work["ts"].to_numpy()
    spike_a = work["spike"].to_numpy()
    body_a = work["body"].to_numpy()
    atr_a = work["atr"].to_numpy()
    mom_a = work["momentum"].to_numpy()
    open_a = work["open"].to_numpy()
    close_a = work["close"].to_numpy()
    h4_rsi = h4["rsi"].to_numpy()
    for i in range(vol_p + 2, len(work) - 1):
        spike = spike_a[i]
        body = body_a[i]
        atr = atr_a[i]
        if not np.isfinite(spike) or not np.isfinite(body) or not np.isfinite(atr) or atr <= 0:
            continue
        if spike < mult or body < min_body:
            continue
        sig_t = int(ts[i])
        decision = sig_t + BAR
        if last_trigger is not None and decision - last_trigger < 2 * HOUR:
            continue
        j4 = bisect_right(h4_ts, decision - 4 * HOUR) - 1
        if j4 < 0 or not np.isfinite(h4_rsi[j4]):
            continue
        rsi_4h = float(h4_rsi[j4])
        if rsi_4h > rsi_cap:
            continue
        result = evaluate_entry_sensor_15m(
            watched=True,
            metrics={
                "volume_spike_ratio": float(spike),
                "body_atr_ratio": float(body),
                "price_momentum": bool(mom_a[i]),
            },
            cfg=SENSOR_CFG,
            rsi_4h=rsi_4h,
            hours_since_reject=None if last_trigger is None else (decision - last_trigger) / HOUR,
            tech_already_buy=False,
            market_cap_usd=None,
            gate_tradeable=None,
            venue_ok=None,
        )
        if not result.triggered:
            continue
        last_trigger = decision
        j1 = bisect_right(h1_ts, decision - HOUR) - 1
        if j1 < 0:
            continue
        row = h1.iloc[j1]
        if int(row["ts"]) + HOUR > decision:
            continue
        if _dip_buy(row):
            continue
        atr_pct = float(row["atr_pct"]) if pd.notna(row["atr_pct"]) else None
        if atr_pct is None:
            continue
        range_24h = float(row["range_24h"]) if pd.notna(row["range_24h"]) else None
        change_24h = float(row["change_24h"]) if pd.notna(row["change_24h"]) else None
        tier = volatility_tier(
            {"symbol": symbol, "_volatility_tier_prev": prev_tier},
            atr_pct,
            VOL_CFG,
            range_24h_pct=range_24h,
            change_24h_pct=change_24h,
        )
        prev_tier = tier
        mode = resolve_trading_mode(
            ALLOC, volatility_tier=tier, coin_class=coin_class,
        )
        if mode != MODE_MOMENTUM:
            continue
        qsum = float(qv[max(0, i - 95): i + 1].sum())
        if not np.isfinite(qsum) or qsum <= 0 or SIZE > 0.02 * qsum:
            continue
        found.append({
            "sym": symbol,
            "i": i,
            "sig": sig_t,
            "decision": decision,
            "px": float(open_a[i + 1]),
            "spike": float(spike),
            "tier": tier,
            "h1_rows": hourly_rows,
            "daily_rows": daily_rows,
            "day_close_prev": _prev_day_close(daily_rows, decision),
            "signal_close": float(close_a[i]),
        })
    return found


def _prev_day_close(daily_rows: list[tuple], decision: int) -> float | None:
    day = (decision // DAY) * DAY
    prev = None
    for row in daily_rows:
        if row[0] + DAY <= day and row[4] > 0:
            prev = row[4]
        elif row[0] >= day:
            break
    return prev


def _pass_henry(row: dict) -> bool:
    hourly = closed_bars(row["h1_rows"], row["decision"], HOUR)
    daily = closed_bars(row["daily_rows"], row["decision"], DAY)
    check = evaluate_trend_filter(HENRY_TREND, daily, hourly)
    if check.block_code:
        return False
    prev = row["day_close_prev"]
    if prev is None or prev <= 0:
        return False
    chase = (row["signal_close"] / prev - 1.0) * 100.0
    if chase > CHASE_PCT:
        return False
    return True


def exit_trade(df: pd.DataFrame, entry_i: int, entry_px: float, model: str) -> tuple[float, int]:
    horizon = 72 * HOUR if model == "T72" else 14 * DAY
    ts = df["ts"].to_numpy()
    high = df["high"].to_numpy()
    low = df["low"].to_numpy()
    close = df["close"].to_numpy()
    t0 = int(ts[entry_i])
    peak = entry_px
    armed = False
    last = entry_i
    for j in range(entry_i, len(df)):
        if int(ts[j]) - t0 > horizon:
            break
        last = j
        hi = float(high[j])
        lo = float(low[j])
        if model == "S1":
            if hi >= entry_px * 1.18:
                return entry_px * 1.18, j
            peak = max(peak, hi)
            if peak >= entry_px * 1.10:
                armed = True
            if armed and lo <= peak * 0.94:
                return max(peak * 0.94, entry_px * 1.06), j
            if lo <= entry_px * 0.75:
                return entry_px * 0.75, j
        if int(ts[j]) + BAR - t0 >= horizon:
            return float(close[j]), j
    return float(close[last]), last


def simulate(cands: list[dict], frames: dict[str, pd.DataFrame], model: str, t0: int, t1: int) -> list[dict]:
    trades = []
    open_lots: list[tuple[int, str]] = []
    for row in cands:
        if row["sig"] < t0 or row["sig"] >= t1:
            continue
        open_lots = [lot for lot in open_lots if lot[0] > row["sig"]]
        if len(open_lots) >= MAX_OPEN or any(lot[1] == row["sym"] for lot in open_lots):
            continue
        df = frames[row["sym"]]
        px_out, j = exit_trade(df, row["i"] + 1, row["px"], model)
        net = px_out / row["px"] - 1.0 - COST
        exit_t = int(df["ts"].iloc[j]) + BAR
        day = datetime.fromtimestamp(row["sig"], UTC).astimezone(BERLIN).date().isoformat()
        trades.append({
            "sym": row["sym"], "sig": row["sig"], "exit": exit_t, "i0": row["i"] + 1, "j": j,
            "px": row["px"], "size": SIZE, "net": net, "pnl": SIZE * net, "day": day,
        })
        open_lots.append((exit_t, row["sym"]))
    return trades


def _mark_dd(trades: list[dict], frames: dict[str, pd.DataFrame]) -> float:
    if not trades:
        return 0.0
    events = []
    for tr in trades:
        df = frames[tr["sym"]]
        ts = df["ts"].to_numpy()
        close = df["close"].to_numpy()
        for k in range(tr["i0"], tr["j"] + 1):
            events.append((int(ts[k]) + BAR, tr["size"] * (float(close[k]) / tr["px"] - 1.0 - COST), False))
        events.append((tr["exit"], tr["pnl"], True))
    events.sort()
    # Approximate: book unrealized by last mark per open trade is heavy.
    # Use realized-only peak plus the per-bar unrealized snapshot below.
    return _equity_dd(trades, frames)


def _equity_dd(trades: list[dict], frames: dict[str, pd.DataFrame]) -> float:
    if not trades:
        return 0.0
    times = sorted({t for tr in trades for t in (tr["sig"], tr["exit"])})
    # Sample each trade's bar closes. Cap the curve at exit timestamps plus daily marks.
    marks = set()
    for tr in trades:
        df = frames[tr["sym"]]
        ts = df["ts"].to_numpy()
        for k in range(tr["i0"], min(tr["j"] + 1, tr["i0"] + 96 * 20), 4):
            marks.add(int(ts[k]) + BAR)
        marks.add(tr["exit"])
    curve = []
    realized_at = sorted((tr["exit"], tr["pnl"]) for tr in trades)
    ri = 0
    realized = 0.0
    peak = 0.0
    dd = 0.0
    for t in sorted(marks):
        while ri < len(realized_at) and realized_at[ri][0] <= t:
            realized += realized_at[ri][1]
            ri += 1
        unreal = 0.0
        for tr in trades:
            if tr["sig"] >= t or tr["exit"] <= t:
                continue
            df = frames[tr["sym"]]
            ts = df["ts"].to_numpy()
            k = bisect_right(ts, t - BAR) - 1
            if k < tr["i0"]:
                continue
            unreal += tr["size"] * (float(df["close"].iloc[k]) / tr["px"] - 1.0 - COST)
        equity = realized + unreal
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
        curve.append(equity)
    _ = times
    return dd


def summarize(trades: list[dict], frames: dict[str, pd.DataFrame], label: str) -> dict:
    pnl = sum(tr["pnl"] for tr in trades)
    by_day: dict[str, float] = defaultdict(float)
    by_sym: dict[str, float] = defaultdict(float)
    fold_rows = []
    for tr in trades:
        by_day[tr["day"]] += tr["pnl"]
        by_sym[tr["sym"]] += tr["pnl"]
    oos0, oos1 = _ts(OOS0), _ts(OOS1)
    data_start = min(int(frames[s]["ts"].iloc[0]) for s in frames) if frames else oos0
    data_end = max(int(frames[s]["ts"].iloc[-1]) for s in frames) if frames else oos0
    positive = 0
    for start in FOLD_STARTS:
        a = _ts(start)
        b = min(a + 15 * DAY, oos1)
        if a >= oos1:
            fold_rows.append({"start": start.date().isoformat(), "counted": False, "n": 0, "pnl": 0.0})
            continue
        counted = data_start <= a and data_end >= b - BAR
        chunk = [tr for tr in trades if a <= tr["sig"] < b]
        net = sum(tr["pnl"] for tr in chunk)
        if counted and net > 0:
            positive += 1
        fold_rows.append({
            "start": start.date().isoformat(),
            "counted": counted,
            "n": len(chunk),
            "pnl": round(net, 2),
        })
    best_day = max(by_day, key=by_day.get) if by_day else None
    best_sym = max(by_sym, key=by_sym.get) if by_sym else None
    dd = _equity_dd(trades, frames)
    return {
        "label": label,
        "n": len(trades),
        "pnl_usdt": round(pnl, 2),
        "ret_pct_of_sleeve": round(100.0 * pnl / CAPITAL, 4),
        "max_dd_usdt": round(dd, 2),
        "max_dd_pct_of_sleeve": round(100.0 * dd / CAPITAL, 4),
        "folds_positive_counted": positive,
        "folds": fold_rows,
        "best_day": best_day,
        "pnl_without_best_day": round(pnl - (by_day[best_day] if best_day else 0.0), 2),
        "best_symbol": best_sym,
        "pnl_without_best_symbol": round(pnl - (by_sym[best_sym] if best_sym else 0.0), 2),
        "data_start": datetime.fromtimestamp(data_start, UTC).isoformat() if frames else None,
        "data_end": datetime.fromtimestamp(data_end, UTC).isoformat() if frames else None,
    }


def btc_hold(frames: dict[str, pd.DataFrame], t0: int, t1: int) -> float | None:
    df = frames.get("BTC/USDT")
    if df is None or df.empty:
        return None
    ts = df["ts"].to_numpy()
    i0 = bisect_right(ts, t0) - 1
    i1 = bisect_right(ts, t1) - 1
    if i0 < 0 or i1 <= i0:
        return None
    p0 = float(df["close"].iloc[i0])
    p1 = float(df["close"].iloc[i1])
    if p0 <= 0:
        return None
    return (p1 / p0 - 1.0 - COST) * 100.0


def henry_nav_compare(trades: list[dict]) -> dict:
    nav = json.loads(NAV_PATH.read_text())["curve"]
    by_exit: dict[str, float] = defaultdict(float)
    for tr in trades:
        day = datetime.fromtimestamp(tr["exit"], UTC).date().isoformat()
        by_exit[day] += tr["pnl"]
    running = 0.0
    series = []
    for point in nav:
        running += by_exit.get(point["date"], 0.0)
        series.append((point["date"], float(point["nav"]), float(point["nav"]) + running))
    if not series:
        return {"overlap_days": 0}
    peak_i, dd_i = series[0][1], 0.0
    peak_c, dd_c = series[0][2], 0.0
    for _day, ist, combo in series:
        peak_i = max(peak_i, ist)
        peak_c = max(peak_c, combo)
        dd_i = max(dd_i, (peak_i - ist) / peak_i * 100.0)
        dd_c = max(dd_c, (peak_c - combo) / peak_c * 100.0)
    return {
        "overlap_days": len(series),
        "ist_end": series[-1][1],
        "combo_end": round(series[-1][2], 2),
        "sleeve_pnl_on_nav_dates": round(series[-1][2] - series[-1][1], 2),
        "ist_max_dd_pct_on_curve": round(dd_i, 4),
        "combo_max_dd_pct": round(dd_c, 4),
        "frozen_ist_dd_cap_pct": 6.33,
    }


def criteria(summary: dict, btc_pct: float | None, nav: dict, *, both_positive: bool) -> dict:
    reasons = []
    if summary["pnl_usdt"] <= 0:
        reasons.append("sleeve_net_not_positive")
    if nav.get("sleeve_pnl_on_nav_dates", 0) <= 0:
        reasons.append("tenant_plus_sleeve_not_above_ist_on_overlap")
    if btc_pct is None or summary["ret_pct_of_sleeve"] <= btc_pct:
        reasons.append("sleeve_not_above_btc")
    if summary["max_dd_pct_of_sleeve"] > 6.33:
        reasons.append("sleeve_dd_above_henry_cap")
    if nav.get("combo_max_dd_pct", 99) > 6.33:
        reasons.append("combo_dd_above_cap")
    if summary["n"] < 30:
        reasons.append("n_below_30")
    if summary["folds_positive_counted"] < 6 or sum(1 for f in summary["folds"] if f["counted"]) < 10:
        reasons.append("fewer_than_6_of_10_folds")
    if not both_positive:
        reasons.append("not_both_exit_models")
    if summary["pnl_without_best_day"] <= 0 or summary["pnl_without_best_symbol"] <= 0:
        reasons.append("depends_on_best_day_or_symbol")
    reasons.append("mcap_missing_excluded_or_not_applied")
    reasons.append("market_block_not_replayed")
    reasons.append("15m_history_does_not_cover_2026-08-01")
    return {"pass": False, "reasons": reasons}


def run() -> None:
    digest = assert_addendum_frozen()
    symbols = universe_symbols()
    if "BTC/USDT" not in symbols:
        symbols.append("BTC/USDT")
    (ROOT / "data").mkdir(parents=True, exist_ok=True)
    (ROOT / "data" / "universe.json").write_text(json.dumps(symbols, indent=0))
    print(f"universe {len(symbols)} size_usdt {SIZE}", flush=True)
    fetch_all(symbols)
    frames: dict[str, pd.DataFrame] = {}
    checked = False
    henry_rows: list[dict] = []
    default_rows: list[dict] = []
    raw_triggers = 0
    for symbol in symbols:
        path = CANDLE_DIR / f"{symbol.replace('/', '_')}.json"
        if not path.exists():
            continue
        df = _frame_from_rows(_load_gate_rows(path))
        if df is None:
            continue
        if not checked and symbol != "BTC/USDT":
            parity_or_die(df)
            checked = True
        frames[symbol] = df
        if symbol == "BTC/USDT":
            continue
        rows = candidates_for(symbol, df)
        raw_triggers += len(rows)
        for row in rows:
            # Decision sleeve drops every row: no point-in-time mcap.
            if _pass_henry(row):
                henry_rows.append(row)
            default_rows.append(row)
        if raw_triggers and raw_triggers % 500 < 5:
            print(f"  scanned {symbol} triggers_so_far {raw_triggers}", flush=True)
    henry_rows.sort(key=lambda r: r["sig"])
    default_rows.sort(key=lambda r: r["sig"])
    oos0, oos1, extra = _ts(OOS0), _ts(OOS1), _ts(EXTRA1)
    out: dict = {
        "addendum_sha256": digest,
        "plan_sha256": "b9df7c9ea8050daca99f2af38a36423558517536ed8fd1caf659c7c543a9c190",
        "size_usdt": SIZE,
        "n_universe": len(symbols),
        "n_frames": len(frames),
        "raw_momentum_triggers": raw_triggers,
        "decision": {
            "henry_n": 0,
            "default_n": 0,
            "reason": "missing mcap excludes every entry; market_block not replayed; 15m does not cover 2026-08-01",
            "committed_mode": "shadow",
        },
        "deviation_mcap_not_applied": {},
        "harness": "python -m backtest.harness replays a recorded tape and has no entry-sensor generator",
    }
    for name, rows in (("henry", henry_rows), ("default", default_rows)):
        block = {}
        summaries = {}
        for model in ("T72", "S1"):
            primary = simulate(rows, frames, model, oos0, oos1)
            extra_tr = simulate(rows, frames, model, oos1, extra + 1)
            summaries[model] = summarize(primary, frames, f"{name}-{model}")
            summaries[model]["extra_2026-12-06_to_12-09_n"] = len(extra_tr)
            summaries[model]["extra_pnl_usdt"] = round(sum(tr["pnl"] for tr in extra_tr), 2)
            block[model] = summaries[model]
        btc = btc_hold(frames, oos0, oos1)
        nav = henry_nav_compare(simulate(rows, frames, "S1", oos0, oos1)) if name == "henry" else {
            "note": "no default NAV series in the repo"
        }
        both = block["T72"]["pnl_usdt"] > 0 and block["S1"]["pnl_usdt"] > 0
        block["btc_hold_pct"] = None if btc is None else round(btc, 4)
        block["nav"] = nav
        block["criteria"] = criteria(block["S1"], btc, nav if name == "henry" else {}, both_positive=both)
        block["criteria_T72_net"] = block["T72"]["pnl_usdt"]
        out["deviation_mcap_not_applied"][name] = block
        print(name, "S1", block["S1"]["n"], block["S1"]["pnl_usdt"], "T72", block["T72"]["n"], block["T72"]["pnl_usdt"], flush=True)
    (ROOT / "out").mkdir(parents=True, exist_ok=True)
    (ROOT / "out" / "results.json").write_text(json.dumps(out, indent=1))
    print("wrote", ROOT / "out" / "results.json", flush=True)


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    assert_addendum_frozen()
    if cmd == "universe":
        symbols = universe_symbols()
        print(len(symbols))
        print("\n".join(symbols[:30]))
        return
    if cmd == "fetch":
        symbols = universe_symbols()
        if "BTC/USDT" not in symbols:
            symbols.append("BTC/USDT")
        fetch_all(symbols)
        return
    if cmd == "run":
        run()
        return
    raise SystemExit(f"unknown command {cmd}")


if __name__ == "__main__":
    main()
