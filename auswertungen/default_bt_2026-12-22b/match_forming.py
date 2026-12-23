#!/usr/bin/env python3
"""Match stored 15m spikes to a forming bar built from Gate public 5m candles.

Gate keeps about 10000 points. 5m history reaches back ~35 days, which covers
most of this window. 1m does not. Orders before that cutoff are counted as
not reconstructed.
"""

from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[2]
import sys

sys.path.insert(0, str(REPO))

from services.market_service import MarketService  # noqa: E402

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
BAR = 900
FIVE = 300
HERE = Path(__file__).resolve().parent
ORDERS = REPO / "auswertungen/default_bt_2026-12-22/data/default_orders_filled.json"
CANDLES = Path(
    "/Users/jholze/Documents/scripts/trading_bot_omnigent/.worktrees/"
    "kltb22-default-bt-818/auswertungen/default_bt_2026-12-22/data/candles/15m"
)
CACHE = HERE / "data" / "gate_5m"
OUT = HERE / "out" / "forming_match.json"


def _ssl():
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


CTX = _ssl()


def spike_from(text: str | None) -> float | None:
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


def stamp(text: str, clock: str) -> int:
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC if clock == "utc" else BERLIN)
    return int(dt.timestamp())


def get_5m(pair: str, start: int, end: int) -> list[dict] | None:
    CACHE.mkdir(parents=True, exist_ok=True)
    dest = CACHE / f"{pair}_{start}_{end}.json"
    if dest.exists():
        return json.loads(dest.read_text())
    url = (
        "https://api.gateio.ws/api/v4/spot/candlesticks"
        f"?currency_pair={pair}&interval=5m&from={start}&to={end}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "kltb22b-live-candle"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=40, context=CTX) as resp:
                raw = json.loads(resp.read())
            break
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if "too long ago" in body.lower():
                dest.write_text("null")
                return None
            if exc.code == 429 or "too many" in body.lower():
                time.sleep(1.5 * (attempt + 1))
                continue
            if attempt == 4:
                dest.write_text(json.dumps({"error": body[:180]}))
                return None
            time.sleep(0.4 * (attempt + 1))
        except Exception as exc:
            if attempt == 4:
                dest.write_text(json.dumps({"error": str(exc)[:180]}))
                return None
            time.sleep(0.4 * (attempt + 1))
    else:
        return None
    bars = []
    for row in raw:
        if not isinstance(row, list) or len(row) < 7:
            continue
        bars.append({
            "ts": int(row[0]),
            "open": float(row[5]),
            "high": float(row[3]),
            "low": float(row[4]),
            "close": float(row[2]),
            "volume": float(row[6] or 0),
        })
    bars.sort(key=lambda b: b["ts"])
    dest.write_text(json.dumps(bars))
    time.sleep(0.06)
    return bars


def load_15m(symbol: str) -> pd.DataFrame:
    raw = json.loads((CANDLES / f"{symbol.replace('/', '_')}.json").read_text())
    rows = [r for r in raw if not (len(r) >= 8 and str(r[7]).lower() in ("false", "0"))]
    df = pd.DataFrame({
        "ts": np.array([int(r[0]) for r in rows], dtype=np.int64),
        "open": np.array([float(r[5]) for r in rows]),
        "high": np.array([float(r[3]) for r in rows]),
        "low": np.array([float(r[4]) for r in rows]),
        "close": np.array([float(r[2]) for r in rows]),
        "volume": np.array([float(r[6] or 0) for r in rows]),
    })
    return df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def formed_from_5m(bars: list[dict], bucket: int, t: int, mode: str) -> dict | None:
    inside = [b for b in bars if bucket <= b["ts"] < bucket + BAR]
    closed = [b for b in inside if b["ts"] + FIVE <= t]
    partial = next((b for b in inside if b["ts"] <= t < b["ts"] + FIVE), None)
    use = list(closed)
    extra = 0.0
    if mode == "full" and partial is not None:
        use.append(partial)
    elif mode == "prorate" and partial is not None:
        frac = max(0.0, min(1.0, (t - partial["ts"]) / FIVE))
        extra = partial["volume"] * frac
    if not use and extra <= 0:
        return None
    if not use:
        return {
            "ts": bucket,
            "open": partial["open"],
            "high": partial["open"],
            "low": partial["open"],
            "close": partial["open"],
            "volume": extra,
        }
    return {
        "ts": bucket,
        "open": use[0]["open"],
        "high": max(b["high"] for b in use),
        "low": min(b["low"] for b in use),
        "close": use[-1]["close"],
        "volume": sum(b["volume"] for b in use) + extra,
    }


def metrics(df15: pd.DataFrame, formed: dict, t: int) -> dict | None:
    prior = df15[df15["ts"] + BAR <= t].tail(49)
    frame = pd.concat([prior, pd.DataFrame([formed])], ignore_index=True)
    if len(frame) < 22:
        return None
    return MarketService.compute_15m_sensor_metrics(frame, ema_period=9, vol_avg_period=20)


def rate(diffs: list[float]) -> dict:
    if not diffs:
        return {"n": 0}
    a = np.array(diffs)
    return {
        "n": int(len(a)),
        "median": round(float(np.median(a)), 4),
        "exact_2dp": round(float((a <= 0.005).mean()), 4),
        "within_0.05": round(float((a <= 0.05).mean()), 4),
        "within_0.15": round(float((a <= 0.15).mean()), 4),
    }


def main() -> None:
    now = int(time.time())
    earliest = now - 10000 * FIVE + FIVE
    raw = json.loads(ORDERS.read_text())
    buys = [o for o in raw["orders"] if o.get("side") == "buy" and o.get("source") == "entry_sensor_15m"]
    books = {s: load_15m(s) for s in {b["symbol"] for b in buys}}
    detail = []
    print(f"buys {len(buys)} 5m earliest {datetime.fromtimestamp(earliest, UTC).isoformat()}", flush=True)
    for i, buy in enumerate(buys):
        lin = buy.get("entry_lineage") or {}
        stored = spike_from(lin.get("rationale"))
        row = {"id": buy.get("id"), "symbol": buy["symbol"], "stored": stored, "has_lineage": bool(lin)}
        pair = buy["symbol"].replace("/", "_")
        for clock in ("utc", "berlin"):
            t = stamp(buy["timestamps"]["created"], clock)
            bucket = (t // BAR) * BAR
            row[f"{clock}_t"] = t
            if stored is None:
                continue
            if bucket < earliest:
                row[f"{clock}_coverage"] = "before_5m_retention"
                continue
            bars = get_5m(pair, bucket, bucket + BAR)
            if not bars:
                row[f"{clock}_coverage"] = "fetch_failed"
                continue
            row[f"{clock}_coverage"] = "ok"
            for mode in ("strict", "prorate", "full"):
                formed = formed_from_5m(bars, bucket, t, mode)
                if formed is None:
                    row[f"{clock}_{mode}"] = None
                    continue
                m = metrics(books[buy["symbol"]], formed, t)
                row[f"{clock}_{mode}"] = None if not m else round(float(m["volume_spike_ratio"]), 6)
                if mode == "prorate" and m:
                    row[f"{clock}_body"] = round(float(m["body_atr_ratio"]), 6)
                    row[f"{clock}_momentum"] = bool(m["price_momentum"])
        detail.append(row)
        if (i + 1) % 15 == 0:
            print(f"  {i + 1}/{len(buys)}", flush=True)
    summary = {"sensor_buys": len(buys), "with_spike": sum(1 for r in detail if r["stored"] is not None)}
    for clock in ("utc", "berlin"):
        summary[clock] = {}
        covered = [r for r in detail if r.get("stored") is not None and r.get(f"{clock}_coverage") == "ok"]
        summary[clock]["covered"] = len(covered)
        summary[clock]["before_retention"] = sum(
            1 for r in detail if r.get("stored") is not None and r.get(f"{clock}_coverage") == "before_5m_retention"
        )
        for mode in ("strict", "prorate", "full"):
            diffs = []
            for r in covered:
                value = r.get(f"{clock}_{mode}")
                if value is None:
                    continue
                diffs.append(abs(value - r["stored"]))
            # Rate against all stored spikes, uncovered counts as not a hit.
            all_diffs_note = rate(diffs)
            hits_05 = sum(1 for d in diffs if d <= 0.05)
            summary[clock][mode] = {
                **all_diffs_note,
                "rate_of_59_within_0.05": round(hits_05 / summary["with_spike"], 4) if summary["with_spike"] else None,
            }
    OUT.write_text(json.dumps({"summary": summary, "rows": detail}, indent=1))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
