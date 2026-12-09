"""K2 watch-list parity. Imports the pinned KLTB-17 script. Does not edit its criteria.

  python3 auswertungen/kltb18_shared_watchlist/bt_k2.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
K17_DIR = REPO.parent / "kltb17-sensor-hold-policy" / "auswertungen" / "kltb17_sensor_hold"
K17_FILE = K17_DIR / "bt_sensor_hold.py"
PIN = "0b16386257947e1aee5383ab9e15ecac05e376e8"
DAY = 86400

sys.path.insert(0, str(REPO))

from services.shared_sensor_watchlist import (  # noqa: E402
    rank_shared_candidates,
    resolve_min_quote_volume,
    shared_watchlist_section,
)


def _load_py(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_frozen() -> str:
    text = (ROOT / "addendum.md").read_bytes()
    digest = hashlib.sha256(text).hexdigest()
    recorded = (ROOT / "addendum.md.sha256").read_text().split()[0]
    if digest != recorded:
        raise SystemExit(f"addendum hash changed: {digest} != {recorded}")
    plan = hashlib.sha256((REPO / "auswertungen/kltb15_henry_entries/plan.md").read_bytes()).hexdigest()
    if plan != "b9df7c9ea8050daca99f2af38a36423558517536ed8fd1caf659c7c543a9c190":
        raise SystemExit(f"plan.md hash is not the frozen parent: {plan}")
    blob = subprocess.check_output(
        ["git", "show", f"{PIN}:auswertungen/kltb17_sensor_hold/bt_sensor_hold.py"],
        cwd=REPO,
    )
    file_digest = hashlib.sha256(K17_FILE.read_bytes()).hexdigest()
    if hashlib.sha256(blob).hexdigest() != file_digest:
        raise SystemExit("KLTB-17 script on disk does not match the pinned commit")
    return digest


def _daily_membership(k17, frames: dict, sensor_cfg: dict, raw: dict) -> dict[int, set[str]]:
    section = shared_watchlist_section(sensor_cfg)
    try:
        cap = int(sensor_cfg.get("max_watched_coins") or 0)
    except (TypeError, ValueError):
        cap = 0
    floor = resolve_min_quote_volume(sensor_cfg, raw)
    by_day: dict[int, list[dict]] = defaultdict(list)
    for symbol, frame in frames.items():
        if symbol == "BTC/USDT":
            continue
        daily = k17._resample(frame, k17.DAY)
        closes = {int(row.ts): float(row.close) for row in daily.itertuples(index=False)}
        quotes = {int(row.ts): float(row.qv) for row in daily.itertuples(index=False)}
        for day_ts, close in closes.items():
            prev = closes.get(day_ts - DAY)
            if prev is None or prev <= 0 or close <= 0:
                continue
            by_day[day_ts].append(
                {
                    "symbol": symbol,
                    "relative_strength": close / prev - 1.0,
                    "quote_volume_24h": quotes[day_ts],
                }
            )
    membership: dict[int, set[str]] = {}
    for day_ts, rows in by_day.items():
        ranked = rank_shared_candidates(
            rows,
            rank_by=str(section.get("rank_by") or ""),
            seed_sources=list(section.get("seed_sources") or []),
            max_coins=cap,
            min_quote_volume=floor,
        )
        membership[day_ts + DAY] = {str(item["symbol"]) for item in ranked}
    return membership


def _keep(row: dict, allowed: set[str] | None, by_day: dict[int, set[str]] | None) -> bool:
    if allowed is not None:
        return row["sym"] in allowed
    day = (int(row["sig"]) // DAY) * DAY
    return row["sym"] in (by_day or {}).get(day, set())


def _sleeve(k17, name: str, rows: list[dict], frames: dict) -> dict:
    oos0, oos1, extra = k17._ts(k17.OOS0), k17._ts(k17.OOS1), k17._ts(k17.EXTRA1)
    block: dict = {}
    for model in ("T72", "S1"):
        primary = k17.simulate(rows, frames, model, oos0, oos1)
        block[model] = k17.summarize(primary, frames, f"{name}-{model}")
        extra_tr = k17.simulate(rows, frames, model, oos1, extra + 1)
        block[model]["extra_n"] = len(extra_tr)
        block[model]["extra_pnl_usdt"] = round(sum(item["pnl"] for item in extra_tr), 2)
    btc = k17.btc_hold(frames, oos0, oos1)
    if name == "henry":
        nav = k17.henry_nav_compare(k17.simulate(rows, frames, "S1", oos0, oos1))
    else:
        nav = {"note": "no default NAV series in the repo"}
    both = block["T72"]["pnl_usdt"] > 0 and block["S1"]["pnl_usdt"] > 0
    block["btc_hold_pct"] = None if btc is None else round(btc, 4)
    block["nav"] = nav
    block["criteria"] = k17.criteria(
        block["S1"],
        btc,
        nav if name == "henry" else {},
        both_positive=both,
    )
    block["n_rows"] = len(rows)
    return block


def main() -> None:
    digest = _assert_frozen()
    print(f"addendum frozen {digest}", flush=True)
    replay = _load_py("kltb18_replay", REPO / "scripts" / "replay_shared_sensor_watchlist.py")
    k17 = _load_py("bt_sensor_hold_k17", K17_FILE)
    k17.assert_addendum_frozen()
    raw = json.loads((REPO / "config.json").read_text())
    sensor_cfg = raw["entry_sensor_15m"]
    legacy = set(replay.legacy_seed_symbols(sensor_cfg))
    symbols = k17.universe_symbols()
    if "BTC/USDT" not in symbols:
        symbols.append("BTC/USDT")
    frames: dict = {}
    checked = False
    henry_rows: list[dict] = []
    default_rows: list[dict] = []
    for symbol in symbols:
        path = k17.CANDLE_DIR / f"{symbol.replace('/', '_')}.json"
        if not path.exists():
            print(f"missing candle {symbol}", flush=True)
            continue
        frame = k17._frame_from_rows(k17._load_gate_rows(path))
        if frame is None:
            continue
        if not checked and symbol != "BTC/USDT":
            k17.parity_or_die(frame)
            checked = True
        frames[symbol] = frame
        if symbol == "BTC/USDT":
            continue
        for row in k17.candidates_for(symbol, frame):
            if k17._pass_henry(row):
                henry_rows.append(row)
            default_rows.append(row)
        if len(default_rows) and len(default_rows) % 100 < 3:
            print(f"  {symbol} default_rows {len(default_rows)}", flush=True)
    henry_rows.sort(key=lambda row: row["sig"])
    default_rows.sort(key=lambda row: row["sig"])
    after_days = _daily_membership(k17, frames, sensor_cfg, raw)
    out: dict = {
        "addendum_sha256": digest,
        "k17_pin": PIN,
        "plan_sha256": "b9df7c9ea8050daca99f2af38a36423558517536ed8fd1caf659c7c543a9c190",
        "legacy_seed_n": len(legacy),
        "n_frames": len(frames),
        "raw_henry": len(henry_rows),
        "raw_default": len(default_rows),
        "criteria_function": "bt_sensor_hold.criteria",
        "sleeves": {},
    }
    for label, rows in (("henry", henry_rows), ("default", default_rows)):
        before_rows = [row for row in rows if _keep(row, legacy, None)]
        after_rows = [row for row in rows if _keep(row, None, after_days)]
        out["sleeves"][label] = {
            "before": _sleeve(k17, label, before_rows, frames),
            "after": _sleeve(k17, label, after_rows, frames),
        }
        for side in ("before", "after"):
            block = out["sleeves"][label][side]
            print(
                label,
                side,
                "S1",
                block["S1"]["n"],
                block["S1"]["pnl_usdt"],
                "T72",
                block["T72"]["n"],
                block["T72"]["pnl_usdt"],
                "pass",
                block["criteria"]["pass"],
                flush=True,
            )
    henry_pass = out["sleeves"]["henry"]["after"]["criteria"]["pass"] is True
    default_pass = out["sleeves"]["default"]["after"]["criteria"]["pass"] is True
    out["commit_on"] = bool(henry_pass and default_pass)
    dest = ROOT / "out"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "k2_results.json").write_text(json.dumps(out, indent=1))
    print("wrote", dest / "k2_results.json", "commit_on", out["commit_on"], flush=True)


if __name__ == "__main__":
    main()
