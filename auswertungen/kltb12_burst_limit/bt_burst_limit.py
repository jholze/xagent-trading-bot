"""KLTB-12 backtest: burst/cluster limit for henry gainer_relvol. Implements plan.md (sha256 in plan.md.sha256).

Run from repo root: python3 auswertungen/kltb12_burst_limit/bt_burst_limit.py
Writes out/results.json. Read-only: local candle cache + fill tape, no network, no bot state.
"""

from __future__ import annotations

import bisect
import itertools
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(REPO))

from services.gainer_universe.relvol_pure import detect_ignition_at_t  # noqa: E402
from services.gainer_universe.relvol_shadow import size_usdt_for_signal  # noqa: E402
from services.gainer_signal.pure import normalize_symbol  # noqa: E402

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
H = 3600


def ts(y, m, d, h=0):
    return int(datetime(y, m, d, h, tzinfo=UTC).timestamp())


# ---- pre-registered constants (plan.md §1-§5) ----
CFG = json.loads((REPO / "config.json").read_text())
RV = CFG["gainer_relvol_shadow"]
DET = dict(
    mult=float(RV["mult"]),
    win=int(RV["win"]),
    baseline_floor=float(RV["baseline_floor"]),
    min_ign_qvol=float(RV["min_ign_qvol"]),
    min_nonzero=float(RV["min_nonzero"]),
    require_green=bool(RV["require_green"]),
)
COOLDOWN_BARS = int(RV["cooldown_hours"])
SIZE_CFG = {**RV, "mode": "trade"}
MAX_USDT = float(CFG["max_usdt_per_trade"])
MIN_TRADE = float(CFG["risk"]["relvol_min_trade_usdt"])
MAX_OPEN = int(RV["max_open"])
MAX_DAY = int(RV["max_buys_per_day"])
CAPITAL = MAX_OPEN * MAX_USDT
COST_RT = 0.011  # 0.70 % fees + 2 x 0.20 % slippage
HOLD_H = 72
LAST_ENTRY = ts(2026, 11, 28, 23)
OOS0 = ts(2026, 7, 1)
FOLDS = [(OOS0 + 15 * k * 86400, OOS0 + 15 * (k + 1) * 86400) for k in range(10)]
TRAIN_D = 30 * 86400
GRID_N = (1, 2, 3)
GRID_W = (2, 4, 6)
GRID_K = (3, 5)
VARIANTS = [(n, w, k) for n in GRID_N for w in GRID_W for k in GRID_K]

assert DET == dict(mult=10.0, win=12, baseline_floor=100.0, min_ign_qvol=5000.0, min_nonzero=0.25,
                   require_green=True), DET
assert (COOLDOWN_BARS, MAX_USDT, MIN_TRADE, MAX_OPEN, MAX_DAY) == (8, 4500.0, 1000.0, 8, 8)


def vname(v):
    return "baseline" if v is None else f"N{v[0]}_W{v[1]}h_K{v[2]}"


# ---- data ----
class Series:
    __slots__ = ("t", "q", "o", "c", "idx")

    def __init__(self, rows):
        rows = [r for r in rows if str(r[7]).lower() == "true"] if rows and len(rows[0]) > 7 else rows
        self.t = [int(r[0]) for r in rows]
        self.q = [float(r[1] or 0) for r in rows]
        self.c = [float(r[2]) for r in rows]
        self.o = [float(r[5]) for r in rows]
        self.idx = {t: i for i, t in enumerate(self.t)}

    def close_at_or_before(self, bar_open_ts):
        i = bisect.bisect_right(self.t, bar_open_ts) - 1
        return self.c[i] if i >= 0 else None


def load_candles():
    out = {}
    for p in sorted((ROOT / "data" / "candles_1h").glob("*.json")):
        rows = json.loads(p.read_text())
        if rows:
            out[normalize_symbol(p.stem)] = Series(rows)
    return out


# ---- spikes ----
DETECTOR = __import__("os").environ.get("KLTB12_DETECTOR", "candle")  # candle = pre-registered; ws = post-hoc


def ws_hit(s, t):
    """POST-HOC (not pre-registered): RelvolTracker.evaluate on candles.

    Tracker qvol_1h = max(0, qv24(t) - qv24(t-1h)) = max(0, q[t] - q[t-24]); baseline = median of the same
    value at the 12 prior hours (>= 3 needed), floored at baseline_floor; green proxy = close >= price 1h ago.
    """
    if t < 24 + 12:
        return None
    d = lambda i: max(0.0, s.q[i] - s.q[i - 24])  # noqa: E731
    q1 = d(t)
    if q1 < DET["min_ign_qvol"]:
        return None
    base = max(statistics.median([d(t - h) for h in range(1, 13)]), DET["baseline_floor"])
    if q1 < DET["mult"] * base:
        return None
    if s.c[t] < s.o[t]:
        return None
    return {"qvol": q1, "factor": q1 / base}


def find_spikes(cs):
    """Detector spikes (all) and tradable spikes per plan §1."""
    raw, trad = [], []
    for sym, s in cs.items():
        last = -10**9
        for t in range(DET["win"], len(s.t)):
            if t - last < COOLDOWN_BARS:
                continue
            if DETECTOR == "ws":
                hit = ws_hit(s, t)
            else:
                hit = detect_ignition_at_t(s.q, s.o, s.c, t, **DET)
            if not hit:
                continue
            last = t
            sig = s.t[t] + H
            raw.append((sig, sym))
            vol24 = sum(s.q[max(0, t - 23): t + 1])
            size = size_usdt_for_signal(qvol_1h=hit["qvol"], abs_vol_24h=vol24, cfg=SIZE_CFG,
                                        max_usdt_per_trade=MAX_USDT)
            if size >= MIN_TRADE:
                trad.append({"sig": sig, "sym": sym, "size": size, "factor": hit["factor"],
                             "px": s.c[t], "bar": s.t[t]})
    raw.sort()
    trad.sort(key=lambda e: (e["sig"], -e["factor"], e["sym"]))
    return raw, trad


class SpikeWindow:
    """Distinct tradable-spike symbols with signal time in (t-W, t]."""

    def __init__(self, trad):
        self.times = [e["sig"] for e in trad]
        self.syms = [e["sym"] for e in trad]

    def distinct(self, t, w_h, extra=()):
        lo = bisect.bisect_right(self.times, t - w_h * H)
        hi = bisect.bisect_right(self.times, t)
        return len(set(self.syms[lo:hi]) | set(extra))


# ---- trade outcome ----
def exit_px(s, entry_bar, hold_h):
    return s.close_at_or_before(entry_bar + hold_h * H)


def simulate(trad, sw, cs, variant, hold_h=HOLD_H):
    trades = []
    open_lots = []  # (exit_sig, sym)
    buy_times = []
    day_n = defaultdict(int)
    for e in trad:
        t = e["sig"]
        if t > LAST_ENTRY:
            break
        open_lots = [lot for lot in open_lots if lot[0] > t]
        if any(lot[1] == e["sym"] for lot in open_lots):
            continue
        if len(open_lots) >= MAX_OPEN:
            continue
        day = datetime.fromtimestamp(t, UTC).astimezone(BERLIN).date()
        if day_n[day] >= MAX_DAY:
            continue
        if variant is not None:
            n, w, k = variant
            if sw.distinct(t, w) >= k:
                recent = len(buy_times) - bisect.bisect_right(buy_times, t - w * H)
                if recent >= n:
                    continue
        s = cs[e["sym"]]
        px_out = exit_px(s, e["bar"], hold_h)
        net = px_out / e["px"] - 1 - COST_RT
        exit_sig = e["bar"] + hold_h * H + H
        trades.append({"entry": t, "exit": exit_sig, "sym": e["sym"], "size": e["size"],
                       "px": e["px"], "bar": e["bar"], "net": net, "pnl": e["size"] * net})
        open_lots.append((exit_sig, e["sym"]))
        buy_times.append(t)
        day_n[day] += 1
    return trades


def window(trades, a, b):
    return [x for x in trades if a <= x["entry"] < b]


def mtm_dd(trades, cs, a, b_end, hold_h=HOLD_H):
    """Max drawdown (USDT) of hourly MTM equity of the given trades over [a, b_end]."""
    if not trades:
        return 0.0
    hours = range(a, b_end + H, H)
    eq = defaultdict(float)
    for x in trades:
        s = cs[x["sym"]]
        for k in range(hold_h + 1):
            bo = x["bar"] + k * H
            p = s.close_at_or_before(bo)
            h_close = bo + H
            val = x["size"] * (p / x["px"] - 1 - COST_RT)
            if k < hold_h:
                eq[("u", h_close)] += val
        eq[("r", x["exit"])] += x["pnl"]
    realized = 0.0
    peak = 0.0
    dd = 0.0
    r_by_h = defaultdict(float)
    u_by_h = defaultdict(float)
    for (kind, h), v in eq.items():
        (r_by_h if kind == "r" else u_by_h)[h] += v
    for h in hours:
        realized += r_by_h.get(h, 0.0)
        e = realized + u_by_h.get(h, 0.0)
        peak = max(peak, e)
        dd = max(dd, peak - e)
    return dd


def summ(trades, cs, a, b, hold_h=HOLD_H):
    w = window(trades, a, b)
    pnl = sum(x["pnl"] for x in w)
    b_end = b + hold_h * H + H
    dd = mtm_dd(w, cs, a, b_end, hold_h)
    nets = [x["net"] for x in w]
    return {"n": len(w), "pnl_usdt": round(pnl, 2), "ret_pct": round(100 * pnl / CAPITAL, 3),
            "max_dd_usdt": round(dd, 2), "max_dd_pct": round(100 * dd / CAPITAL, 3),
            "median_net_pct": round(100 * statistics.median(nets), 2) if nets else None,
            "hit_rate_pct": round(100 * sum(1 for v in nets if v > 0) / len(nets), 1) if nets else None}


def btc_hold(cs, a, b_end):
    s = cs["BTC/USDT"]
    p0 = s.close_at_or_before(a - H)
    p1 = s.close_at_or_before(b_end - H)
    ret = p1 / p0 - 1 - COST_RT
    peak, dd = 0.0, 0.0
    for h in range(a, b_end + H, H):
        e = CAPITAL * (s.close_at_or_before(h - H) / p0 - 1)
        peak = max(peak, e)
        dd = max(dd, peak - e)
    return {"ret_pct": round(100 * ret, 3), "pnl_usdt": round(CAPITAL * ret, 2),
            "max_dd_usdt": round(dd, 2), "max_dd_pct": round(100 * dd / CAPITAL, 3)}


def neighbours(v):
    n, w, k = v
    out = []
    for gi, grid, val in ((0, GRID_N, n), (1, GRID_W, w), (2, GRID_K, k)):
        i = grid.index(val)
        for j in (i - 1, i + 1):
            if 0 <= j < len(grid):
                nv = list(v)
                nv[gi] = grid[j]
                out.append(tuple(nv))
    return out


def run_partb(trad, sw, cs, hold_h):
    sims = {None: simulate(trad, sw, cs, None, hold_h)}
    for v in VARIANTS:
        sims[v] = simulate(trad, sw, cs, v, hold_h)
    oos_a, oos_b = FOLDS[0][0], FOLDS[-1][1]
    fixed = {vname(v): summ(tr, cs, oos_a, oos_b, hold_h) for v, tr in sims.items()}
    # walk-forward selector
    folds, sel_trades = [], []
    for a, b in FOLDS:
        def key(v):
            pnl = round(sum(x["pnl"] for x in window(sims[v], a - TRAIN_D, a)), 6)
            if v is None:
                return (pnl, 1, 0, 0, 0)
            return (pnl, 0, v[0], v[2], -v[1])
        best = max(sims, key=key)
        st = window(sims[best], a, b)
        bt = window(sims[None], a, b)
        sp, bp = sum(x["pnl"] for x in st), sum(x["pnl"] for x in bt)
        folds.append({"test_start": datetime.fromtimestamp(a, UTC).date().isoformat(),
                      "selected": vname(best), "sel_pnl": round(sp, 2), "base_pnl": round(bp, 2),
                      "n_sel": len(st), "n_base": len(bt), "better": round(sp, 2) > round(bp, 2)})
        sel_trades.extend(st)
    sel = summ(sel_trades, cs, oos_a, oos_b, hold_h)
    btc = btc_hold(cs, oos_a, oos_b + hold_h * H + H)
    return sims, fixed, folds, sel, btc


# ---- Part A ----
def load_real_buys():
    d = json.loads((ROOT / "data" / "henry_orders_filled_700h.json").read_text())
    out = []
    for r in d["orders"]:
        if r["side"] != "buy" or r["source"] != "gainer_relvol":
            continue
        t = datetime.fromisoformat(r["timestamps"]["filled"]).replace(tzinfo=BERLIN).astimezone(UTC)
        out.append({"t": int(t.timestamp()), "sym": normalize_symbol(r["symbol"]),
                    "px": float(r["execution"]["price"]), "usdt": float(r["execution"]["usdt"])})
    return sorted(out, key=lambda x: x["t"])


def part_a(buys, cs, sw, raw, hold_h=HOLD_H):
    rows = []
    for b in buys:
        s = cs.get(b["sym"])
        bar0 = b["t"] // H * H
        p1 = s.close_at_or_before((b["t"] + hold_h * H) // H * H) if s else None
        net = (p1 * 0.998 / b["px"] - 1 - 0.007) if p1 else None
        rows.append({**b, "bar": bar0, "net": net, "pnl": b["usdt"] * net if net is not None else None})
    raw_by_sym = defaultdict(list)
    for t, sym in raw:
        raw_by_sym[sym].append(t)
    trad_by_sym = defaultdict(list)
    for t, sym in zip(sw.times, sw.syms):
        trad_by_sym[sym].append(t)

    def near(lst, t):
        return any(abs(x - t) <= 3 * H for x in lst)

    validation = {"n": len(rows),
                  "with_detector_spike_pm3h": sum(near(raw_by_sym[r["sym"]], r["t"]) for r in rows),
                  "with_tradable_spike_pm3h": sum(near(trad_by_sym[r["sym"]], r["t"]) for r in rows)}

    def evaluate(variant):
        kept = []
        for r in rows:
            if variant is not None:
                n, w, k = variant
                real_syms = [x["sym"] for x in rows if r["t"] - w * H < x["t"] <= r["t"]]
                if sw.distinct(r["t"], w, extra=real_syms) >= k:
                    recent = sum(1 for x in kept if r["t"] - w * H < x["t"] <= r["t"])
                    if recent >= n:
                        continue
            kept.append(r)
        ok = [x for x in kept if x["net"] is not None]
        pnl = sum(x["pnl"] for x in ok)
        trades = [{"sym": x["sym"], "bar": x["bar"], "px": x["px"] / 1.0, "size": x["usdt"],
                   "exit": x["bar"] + hold_h * H + H, "pnl": x["pnl"]} for x in ok]
        a = rows[0]["bar"]
        dd = mtm_dd(trades, cs, a, a + 700 * H, hold_h) if trades else 0.0
        nets = [x["net"] for x in ok]
        return {"n": len(ok), "pnl_usdt": round(pnl, 2), "ret_pct": round(100 * pnl / CAPITAL, 3),
                "max_dd_usdt": round(dd, 2),
                "median_net_pct": round(100 * statistics.median(nets), 2) if nets else None,
                "n_positive": sum(1 for v in nets if v > 0),
                "skipped": [f"{datetime.fromtimestamp(x['t'], BERLIN):%m-%d %H:%M} {x['sym']}"
                            for x in rows if x not in kept]}

    res = {vname(v): evaluate(v) for v in [None] + VARIANTS}
    a = ts(2026, 11, 5)
    res_btc = btc_hold(cs, a, ts(2026, 12, 4) - H)
    per_buy = [{"time_berlin": f"{datetime.fromtimestamp(r['t'], BERLIN):%Y-%m-%d %H:%M}", "sym": r["sym"],
                "usdt": r["usdt"], "net_72h_pct": round(100 * r["net"], 2) if r["net"] is not None else None}
               for r in rows]
    return res, res_btc, validation, per_buy


def main():
    cs = load_candles()
    raw, trad = find_spikes(cs)
    sw = SpikeWindow(trad)
    out = {"detector": DETECTOR, "plan_sha256": (ROOT / "plan.md.sha256").read_text().split()[0], "n_pairs": len(cs),
           "n_detector_spikes": len(raw), "n_tradable_spikes": len(trad),
           "grid_size": len(VARIANTS), "rule_variants_tested": len(VARIANTS) + 1}
    # descriptive: share of tradable-spike events with burst active per (W, K)
    out["burst_active_share_of_candidates"] = {
        f"W{w}h_K{k}": round(sum(sw.distinct(e["sig"], w) >= k for e in trad) / max(1, len(trad)), 3)
        for w in GRID_W for k in GRID_K}

    sims, fixed, folds, sel, btc = run_partb(trad, sw, cs, HOLD_H)
    out["partB_72h"] = {"fixed_oos": fixed, "folds": folds, "selector_oos": sel, "btc_hold_oos": btc,
                        "baseline_oos": fixed["baseline"]}
    base = fixed["baseline"]
    best_v = max(VARIANTS, key=lambda v: (fixed[vname(v)]["pnl_usdt"], v[0], v[2], -v[1]))
    nb = {vname(v): fixed[vname(v)]["pnl_usdt"] for v in neighbours(best_v)}

    pa, pa_btc, val, per_buy = part_a(load_real_buys(), cs, sw, raw)
    out["partA_real_fills_72h"] = {"variants": pa, "btc_hold": pa_btc, "validation": val, "per_buy": per_buy}

    crit = {
        "c1_ret_gt_baseline": sel["ret_pct"] > base["ret_pct"],
        "c1_ret_gt_btc": sel["ret_pct"] > btc["ret_pct"],
        "c2_dd_le_baseline": sel["max_dd_usdt"] <= base["max_dd_usdt"],
        "c3_n_ge_30": sel["n"] >= 30,
        "c4_majority_folds": sum(f["better"] for f in folds) >= 6,
        "c5_best_fixed_beats_baseline": fixed[vname(best_v)]["pnl_usdt"] > base["pnl_usdt"],
        "c5_neighbour_beats_baseline": any(p > base["pnl_usdt"] for p in nb.values()),
        "c6_partA_not_worse": pa[vname(best_v)]["pnl_usdt"] >= pa["baseline"]["pnl_usdt"],
    }
    out["criterion"] = {"best_fixed_variant": vname(best_v), "neighbours_pnl": nb,
                        "folds_better": sum(f["better"] for f in folds), "checks": crit,
                        "all_pass": all(crit.values())}

    # sensitivity (not part of the decision): 24h hold
    _, fixed24, folds24, sel24, btc24 = run_partb(trad, sw, cs, 24)
    out["sensitivity_24h"] = {"baseline_oos": fixed24["baseline"], "selector_oos": sel24, "btc_hold_oos": btc24,
                              "best_fixed": max(((k, v) for k, v in fixed24.items() if k != "baseline"),
                                                key=lambda kv: kv[1]["pnl_usdt"]),
                              "folds_better": sum(f["better"] for f in folds24)}
    (ROOT / "out").mkdir(exist_ok=True)
    (ROOT / "out" / ("results.json" if DETECTOR == "candle" else f"results_posthoc_{DETECTOR}.json")).write_text(json.dumps(out, indent=1, default=str))
    print(json.dumps({k: out[k] for k in ("n_pairs", "n_detector_spikes", "n_tradable_spikes", "criterion")},
                     indent=1))


if __name__ == "__main__":
    main()
