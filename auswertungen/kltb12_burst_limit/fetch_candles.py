"""KLTB-12: fetch Gate public 1h spot candles for all tradable *_USDT pairs (read-only, key-less).

Usage: python3 -m auswertungen.kltb12_burst_limit.fetch_candles  (from repo root)
Writes data/candles_1h/<PAIR>.json (list of Gate rows) and data/candles_manifest.json (sha256 per file).
"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data" / "candles_1h"
API = "https://api.gateio.ws/api/v4"
START = int(datetime(2026, 5, 31, tzinfo=timezone.utc).timestamp())
END = int(datetime(2026, 12, 4, tzinfo=timezone.utc).timestamp())
STEP = 900 * 3600  # < 1000 bars per request

sys.path.insert(0, str(ROOT.parents[1]))
from services.gainer_signal.pure import _STABLES, is_leverage_symbol  # noqa: E402

_lock = threading.Lock()
_next_slot = [0.0]
RATE = 12.0  # req/s, below Gate public limit (200 / 10 s)


def _get(url: str):
    with _lock:
        now = time.monotonic()
        wait = _next_slot[0] - now
        _next_slot[0] = max(now, _next_slot[0]) + 1.0 / RATE
    if wait > 0:
        time.sleep(wait)
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "backtest-client"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:  # noqa: BLE001
            if attempt == 4:
                raise
            time.sleep(2 * (attempt + 1))
            last = e  # noqa: F841


def pairs() -> list[str]:
    rows = _get(f"{API}/spot/currency_pairs")
    out = []
    for p in rows:
        if p.get("quote") != "USDT" or p.get("trade_status") != "tradable":
            continue
        base = str(p.get("base") or "").upper()
        if base in _STABLES or is_leverage_symbol(f"{base}/USDT"):
            continue
        out.append(p["id"])
    if "BTC_USDT" not in out:
        out.append("BTC_USDT")
    return sorted(set(out))


def fetch(pair: str) -> int:
    path = OUT / f"{pair}.json"
    if path.exists():
        return -1
    rows: dict[int, list] = {}
    t = START
    while t < END:
        to = min(END, t + STEP)
        url = f"{API}/spot/candlesticks?currency_pair={pair}&interval=1h&from={t}&to={to}"
        try:
            data = _get(url)
        except Exception:  # noqa: BLE001
            data = []
        if isinstance(data, list):
            for r in data:
                rows[int(r[0])] = r
        t = to + 3600
    ordered = [rows[k] for k in sorted(rows)]
    path.write_text(json.dumps(ordered))
    return len(ordered)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    ps = pairs()
    print("pairs", len(ps), flush=True)
    done = [0]

    def job(p):
        n = fetch(p)
        done[0] += 1
        if done[0] % 200 == 0:
            print("done", done[0], flush=True)
        return n

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(job, ps))
    manifest = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(OUT.glob("*.json"))
    }
    (ROOT / "data" / "candles_manifest.json").write_text(
        json.dumps({"start": START, "end": END, "n_pairs": len(manifest), "files": manifest}, indent=0)
    )
    print("manifest", len(manifest))


if __name__ == "__main__":
    main()
