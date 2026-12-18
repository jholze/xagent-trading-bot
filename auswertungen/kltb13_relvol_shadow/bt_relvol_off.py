"""KLTB-13: henry gainer_relvol on vs off (tenant level + replay). Implements plan.md (sha256 in plan.md.sha256).

Run from the repo root:
  python3 auswertungen/kltb13_relvol_shadow/bt_relvol_off.py fetch   # Part-A candles (public Gate REST, read-only)
  python3 auswertungen/kltb13_relvol_shadow/bt_relvol_off.py run     # needs KLTB12_CANDLES=<kltb12 candles_1h dir>
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import statistics
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(REPO))

from services.gainer_signal.pure import normalize_symbol  # noqa: E402
from services.gainer_universe.relvol_pure import detect_ignition_at_t  # noqa: E402
from services.gainer_universe.relvol_shadow import size_usdt_for_signal  # noqa: E402

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
H = 3600
DAY = 86400


def ts(y, m, d, h=0):
    return int(datetime(y, m, d, h, tzinfo=UTC).timestamp())


# ---- constants (KLTB-12 plan §3, KLTB-13 plan §1-§2) ----
CFG = json.loads((REPO / "config.json").read_text())
RV = CFG["gainer_relvol_shadow"]
DET = dict(mult=float(RV["mult"]), win=int(RV["win"]), baseline_floor=float(RV["baseline_floor"]),
           min_ign_qvol=float(RV["min_ign_qvol"]), min_nonzero=float(RV["min_nonzero"]),
           require_green=bool(RV["require_green"]))
COOLDOWN = int(RV["cooldown_hours"])
SIZE_CFG = {**RV, "mode": "trade"}
MAX_USDT = float(CFG["max_usdt_per_trade"])
MIN_TRADE = float(CFG["risk"]["relvol_min_trade_usdt"])
MAX_OPEN, MAX_DAY = int(RV["max_open"]), int(RV["max_buys_per_day"])
CAPITAL = MAX_OPEN * MAX_USDT
COST_RT = 0.011
LAST_ENTRY = ts(2026, 11, 28, 23)
OOS0 = ts(2026, 7, 1)
FOLDS = [(OOS0 + 15 * k * DAY, OOS0 + 15 * (k + 1) * DAY) for k in range(10)]
assert DET == dict(mult=10.0, win=12, baseline_floor=100.0, min_ign_qvol=5000.0, min_nonzero=0.25,
                   require_green=True)
assert (COOLDOWN, MAX_USDT, MIN_TRADE, MAX_OPEN, MAX_DAY) == (8, 4500.0, 1000.0, 8, 8)

PARTA_START = ts(2026, 11, 1)
PARTA_DIR = ROOT / "data" / "candles_parta"


# ---- candles ----
class Series:
    __slots__ = ("t", "q", "o", "h", "l", "c", "idx")

    def __init__(self, rows):
        rows = [r for r in rows if len(r) < 8 or str(r[7]).lower() == "true"]
        self.t = [int(r[0]) for r in rows]
        self.q = [float(r[1] or 0) for r in rows]
        self.c = [float(r[2]) for r in rows]
        self.h = [float(r[3]) for r in rows]
        self.l = [float(r[4]) for r in rows]
        self.o = [float(r[5]) for r in rows]
        self.idx = {t: i for i, t in enumerate(self.t)}

    def close_at_or_before(self, bar_open):
        i = bisect.bisect_right(self.t, bar_open) - 1
        return self.c[i] if i >= 0 else None


def load_dir(d: Path):
    out = {}
    for p in sorted(d.glob("*.json")):
        rows = json.loads(p.read_text())
        if rows:
            out[normalize_symbol(p.stem)] = Series(rows)
    return out


# ---- Part A ----
def load_tape():
    d = json.loads((ROOT / "data" / "henry_orders_filled_700h.json").read_text())
    return d["orders"]


def berlin_naive_to_unix(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=BERLIN).astimezone(UTC).timestamp())


def fetch_parta():
    PARTA_DIR.mkdir(parents=True, exist_ok=True)
    syms = sorted({o["symbol"] for o in load_tape() if o["source"] == "gainer_relvol" and o["side"] == "buy"})
    syms.append("BTC/USDT")
    end = int(time.time()) // H * H
    for s in syms:
        pair = s.replace("/", "_")
        url = (f"https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair={pair}&interval=1h"
               f"&from={PARTA_START}&to={end}")
        req = urllib.request.Request(url, headers={"User-Agent": "backtest-client"})
        with urllib.request.urlopen(req, timeout=30) as r:
            rows = json.loads(r.read())
        (PARTA_DIR / f"{pair}.json").write_text(json.dumps(rows))
        time.sleep(0.2)
    man = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(PARTA_DIR.glob("*.json"))}
    (ROOT / "data" / "candles_parta_manifest.json").write_text(json.dumps({"end": end, "files": man}, indent=0))
    print("fetched", len(man), "end", datetime.fromtimestamp(end, UTC))


DUST = 0.01  # residual < 1 % of the bought amount = fee dust, lot closed (deviation D1, report.md)


def part_a(attribution="fifo"):
    """attribution: 'plan' = exit_lineage only (plan §1); 'fifo' = plus symbol-FIFO for sells without lineage."""
    cs = load_dir(PARTA_DIR)
    tape = load_tape()
    nav = json.loads((ROOT / "data" / "henry_nav_curve.json").read_text())["curve"]
    buys = {}
    for o in tape:
        if o["side"] == "buy" and o["source"] == "gainer_relvol":
            e = o["execution"]
            buys[o["id"]] = {"id": o["id"], "sym": normalize_symbol(o["symbol"]),
                             "t": berlin_naive_to_unix(o["timestamps"]["filled"]),
                             "day_berlin": o["timestamps"]["filled"][:10],
                             "amount": float(e["amount"]), "px": float(e["price"]), "usdt": float(e["usdt"]),
                             "sells": []}
    for o in tape:
        if o["side"] != "sell":
            continue
        allocs = ((o.get("exit_lineage") or {}).get("allocations")) or []
        tot = sum(float(a.get("qty") or 0) for a in allocs) or 0.0
        for a in allocs:
            b = buys.get(str(a.get("entry_order_id") or ""))
            if b is None or a.get("entry_source") != "gainer_relvol" or tot <= 0:
                continue
            q = float(a.get("qty") or 0)
            b["sells"].append({"t": berlin_naive_to_unix(o["timestamps"]["filled"]), "qty": q,
                               "px": float(o["execution"]["price"]), "pnl_share": float(o.get("pnl") or 0) * q / tot})
    if attribution == "fifo":
        for o in sorted(tape, key=lambda o: o["timestamps"]["filled"]):
            if o["side"] != "sell" or ((o.get("exit_lineage") or {}).get("allocations")):
                continue
            t_s = berlin_naive_to_unix(o["timestamps"]["filled"])
            sym = normalize_symbol(o["symbol"])
            left = float(o["execution"]["amount"])
            sell_qty = left
            for b in sorted(buys.values(), key=lambda b: b["t"]):
                if b["sym"] != sym or b["t"] >= t_s or left <= 0:
                    continue
                rem = b["amount"] - sum(x["qty"] for x in b["sells"])
                if rem <= DUST * b["amount"]:
                    continue
                q = min(rem, left)
                if left - q <= DUST * b["amount"]:
                    q = left
                b["sells"].append({"t": t_s, "qty": q, "px": float(o["execution"]["price"]),
                                   "pnl_share": float(o.get("pnl") or 0) * q / sell_qty})
                left -= q

    def contrib(day_end, view, exclude_day=None):
        bar = day_end - H
        total = 0.0
        for b in buys.values():
            if b["t"] >= day_end or (exclude_day and b["day_berlin"] == exclude_day):
                continue
            sold = [s for s in b["sells"] if s["t"] < day_end]
            qty_sold = sum(s["qty"] for s in sold)
            open_q = max(0.0, b["amount"] - qty_sold)
            if open_q <= DUST * b["amount"]:
                open_q = 0.0
            px_close = cs[b["sym"]].close_at_or_before(bar)
            if view == "ledger":
                cost_unit = b["usdt"] * 1.002 / b["amount"]
                realized = sum(s["pnl_share"] for s in sold)
                unreal = open_q * (px_close * (1 - 0.004) - cost_unit)
            else:  # brief: 0.35 % fee per side on top of slipped fill prices
                cost_unit = b["px"] * 1.0035
                realized = sum(s["qty"] * (s["px"] * (1 - 0.0035) - cost_unit) for s in sold)
                unreal = open_q * (px_close * 0.998 * (1 - 0.0035) - cost_unit)
            total += realized + unreal
        return total

    last_bar_end = max(s.t[-1] for s in cs.values()) + H
    rows = []
    for p in nav:
        d0 = int(datetime.fromisoformat(p["date"]).replace(tzinfo=UTC).timestamp())
        day_end = min(d0 + DAY, last_bar_end)
        r = {"date": p["date"], "nav_mit": p["nav"]}
        for view in ("ledger", "brief"):
            c = contrib(day_end, view)
            r[f"C_{view}"] = round(c, 2)
            r[f"nav_ohne_{view}"] = round(p["nav"] - c, 2)
        rows.append(r)

    def max_dd(vals):
        peak, dd = vals[0], 0.0
        for v in vals:
            peak = max(peak, v)
            dd = max(dd, (peak - v) / peak)
        return round(100 * dd, 3)

    start, end = rows[0], rows[-1]
    btc = cs["BTC/USDT"]
    p0 = btc.close_at_or_before(ts(2026, 11, 4, 23))
    p1 = btc.c[-1]
    btc_ret = p1 / p0 - 1 - COST_RT
    res = {
        "n_relvol_buys": len(buys),
        "n_relvol_sells_linked": sum(len(b["sells"]) for b in buys.values()),
        "attribution": attribution,
        "open_relvol_lots_at_end": sorted(b["sym"] for b in buys.values()
                                          if b["amount"] - sum(x["qty"] for x in b["sells"]) > DUST * b["amount"]),
        "mark_bar_end_utc": datetime.fromtimestamp(last_bar_end, UTC).isoformat(),
        "nav_mit": {"start": start["nav_mit"], "end": end["nav_mit"],
                    "net_usdt": round(end["nav_mit"] - start["nav_mit"], 2),
                    "ret_pct": round(100 * (end["nav_mit"] / start["nav_mit"] - 1), 3),
                    "max_dd_pct": max_dd([r["nav_mit"] for r in rows])},
        "btc_hold": {"ret_pct": round(100 * btc_ret, 3), "net_usdt": round(start["nav_mit"] * btc_ret, 2)},
        "curve": rows,
    }
    for view in ("ledger", "brief"):
        vals = [r[f"nav_ohne_{view}"] for r in rows]
        res[f"nav_ohne_{view}"] = {"end": vals[-1], "net_usdt": round(vals[-1] - vals[0], 2),
                                   "ret_pct": round(100 * (vals[-1] / vals[0] - 1), 3), "max_dd_pct": max_dd(vals),
                                   "C_end": end[f"C_{view}"],
                                   "C_end_without_2026-11-23": round(contrib(last_bar_end, view, "2026-11-23"), 2)}
    return res


# ---- Part B ----
def ws_hit(s, t):
    if t < 36:
        return None
    d = lambda i: max(0.0, s.q[i] - s.q[i - 24])  # noqa: E731
    q1 = d(t)
    if q1 < DET["min_ign_qvol"]:
        return None
    base = max(statistics.median([d(t - h) for h in range(1, 13)]), DET["baseline_floor"])
    if q1 < DET["mult"] * base or s.c[t] < s.o[t]:
        return None
    return {"qvol": q1, "factor": q1 / base}


def find_tradable(cs, detector):
    trad = []
    for sym, s in cs.items():
        last = -10**9
        for t in range(DET["win"], len(s.t)):
            if t - last < COOLDOWN:
                continue
            hit = ws_hit(s, t) if detector == "ws" else detect_ignition_at_t(s.q, s.o, s.c, t, **DET)
            if not hit:
                continue
            last = t
            vol24 = sum(s.q[max(0, t - 23): t + 1])
            size = size_usdt_for_signal(qvol_1h=hit["qvol"], abs_vol_24h=vol24, cfg=SIZE_CFG,
                                        max_usdt_per_trade=MAX_USDT)
            if size >= MIN_TRADE:
                trad.append({"sig": s.t[t] + H, "sym": sym, "size": size, "factor": hit["factor"],
                             "px": s.c[t], "bar": s.t[t], "i": t})
    trad.sort(key=lambda e: (e["sig"], -e["factor"], e["sym"]))
    return trad


def exit_trade(s, i0, px, model):
    """Return (exit_px, exit_bar_index). Bars after the entry bar i0; TP/trail before stop."""
    n = len(s.t)
    if model == "T72" or model == "S2":
        horizon = 72
    else:
        horizon = 14 * 24
    peak, armed = px, False
    for i in range(i0 + 1, n):
        if s.t[i] - s.t[i0] > horizon * H:
            break
        hi, lo = s.h[i], s.l[i]
        if model == "S2":
            if hi >= px * 1.05:
                return px * 1.05, i
            if lo <= px * 0.95:
                return px * 0.95, i
        elif model == "S1":
            if hi >= px * 1.18:
                return px * 1.18, i
            peak = max(peak, hi)
            if peak >= px * 1.10:
                armed = True
            if armed and lo <= peak * 0.94:
                return max(peak * 0.94, px * 1.06), i
            if lo <= px * 0.75:
                return px * 0.75, i
        if s.t[i] - s.t[i0] == horizon * H:
            return s.c[i], i
    j = bisect.bisect_right(s.t, s.t[i0] + horizon * H) - 1
    j = max(i0, min(j, n - 1))
    return s.c[j], j


def simulate(trad, cs, model):
    trades, open_lots = [], []
    day_n = defaultdict(int)
    for e in trad:
        t = e["sig"]
        if t > LAST_ENTRY:
            break
        open_lots = [lot for lot in open_lots if lot[0] > t]
        if any(lot[1] == e["sym"] for lot in open_lots) or len(open_lots) >= MAX_OPEN:
            continue
        day = datetime.fromtimestamp(t, UTC).astimezone(BERLIN).date()
        if day_n[day] >= MAX_DAY:
            continue
        s = cs[e["sym"]]
        px_out, j = exit_trade(s, e["i"], e["px"], model)
        net = px_out / e["px"] - 1 - COST_RT
        exit_t = s.t[j] + H
        trades.append({"entry": t, "exit": exit_t, "sym": e["sym"], "size": e["size"], "px": e["px"],
                       "i0": e["i"], "j": j, "net": net, "pnl": e["size"] * net, "day": day.isoformat()})
        open_lots.append((exit_t, e["sym"]))
        day_n[day] += 1
    return trades


def mtm_dd(trades, cs):
    if not trades:
        return 0.0
    r_by, u_by = defaultdict(float), defaultdict(float)
    for x in trades:
        s = cs[x["sym"]]
        for i in range(x["i0"], x["j"]):
            u_by[s.t[i] + H] += x["size"] * (s.c[i] / x["px"] - 1 - COST_RT)
        r_by[x["exit"]] += x["pnl"]
    hours = sorted(set(r_by) | set(u_by))
    realized, peak, dd = 0.0, 0.0, 0.0
    for h in hours:
        realized += r_by.get(h, 0.0)
        e = realized + u_by.get(h, 0.0)
        peak = max(peak, e)
        dd = max(dd, peak - e)
    return dd


def part_b(cs, detector):
    trad = find_tradable(cs, detector)
    out = {"n_tradable_spikes": len(trad)}
    for model in ("T72", "S1", "S2"):
        tr = simulate(trad, cs, model)
        oos = [x for x in tr if FOLDS[0][0] <= x["entry"] < FOLDS[-1][1]]
        pnl = sum(x["pnl"] for x in oos)
        folds = []
        for a, b in FOLDS:
            f = [x for x in oos if a <= x["entry"] < b]
            folds.append({"test_start": datetime.fromtimestamp(a, UTC).date().isoformat(), "n": len(f),
                          "pnl_usdt": round(sum(x["pnl"] for x in f), 2)})
        by_day = defaultdict(float)
        for x in oos:
            by_day[x["day"]] += x["pnl"]
        worst = min(by_day, key=by_day.get) if by_day else None
        nets = [x["net"] for x in oos]
        out[model] = {
            "n": len(oos), "pnl_usdt": round(pnl, 2), "ret_pct": round(100 * pnl / CAPITAL, 3),
            "max_dd_usdt": round(mtm_dd(oos, cs), 2),
            "median_net_pct": round(100 * statistics.median(nets), 2) if nets else None,
            "hit_rate_pct": round(100 * sum(v > 0 for v in nets) / len(nets), 1) if nets else None,
            "folds_negative": sum(f["pnl_usdt"] < 0 for f in folds), "folds": folds,
            "worst_day": worst, "worst_day_pnl": round(by_day.get(worst, 0.0), 2),
            "pnl_without_worst_day": round(pnl - by_day.get(worst, 0.0), 2),
        }
    btc = cs["BTC/USDT"]
    p0 = btc.close_at_or_before(FOLDS[0][0] - H)
    p1 = btc.close_at_or_before(FOLDS[-1][1] + 72 * H)
    out["btc_hold_oos_ret_pct"] = round(100 * (p1 / p0 - 1 - COST_RT), 3)
    return out


def main():
    if sys.argv[1:] == ["fetch"]:
        fetch_parta()
        return
    res = {"plan_sha256": (ROOT / "plan.md.sha256").read_text().split()[0]}
    res["partA"] = part_a("fifo")
    res["partA_plan_strict"] = part_a("plan")
    cdir = Path(os.environ["KLTB12_CANDLES"])
    cs = load_dir(cdir)
    res["n_pairs_replay"] = len(cs)
    res["partB_ws"] = part_b(cs, "ws")
    res["partB_candle"] = part_b(cs, "candle")

    A, Bw, Bc = res["partA"], res["partB_ws"], res["partB_candle"]
    k = {
        "K1_nav_ohne_ge_mit_ledger": A["nav_ohne_ledger"]["end"] >= A["nav_mit"]["end"],
        "K1_nav_ohne_ge_mit_brief": A["nav_ohne_brief"]["end"] >= A["nav_mit"]["end"],
        "K2_dd_ohne_le_mit": max(A["nav_ohne_ledger"]["max_dd_pct"], A["nav_ohne_brief"]["max_dd_pct"])
        <= A["nav_mit"]["max_dd_pct"],
        "K3_T72_overall_neg": Bw["T72"]["pnl_usdt"] < 0,
        "K3_T72_folds_neg_ge6": Bw["T72"]["folds_negative"] >= 6,
        "K3_n_ge_30": Bw["T72"]["n"] >= 30,
        "K4_S1_overall_neg": Bw["S1"]["pnl_usdt"] < 0,
        "K4_S2_overall_neg": Bw["S2"]["pnl_usdt"] < 0,
        "K5_partA_without_1123_neg": max(A["nav_ohne_ledger"]["C_end_without_2026-11-23"],
                                          A["nav_ohne_brief"]["C_end_without_2026-11-23"]) < 0,
        "K5_partB_without_worst_day_neg": all(Bw[m]["pnl_without_worst_day"] < 0 for m in ("T72", "S1", "S2")),
        "K6_candle_T72_neg": Bc["T72"]["pnl_usdt"] < 0,
    }
    res["criterion"] = {"checks": k, "all_pass": all(k.values())}
    (ROOT / "out").mkdir(exist_ok=True)
    (ROOT / "out" / "results.json").write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps(res["criterion"], indent=1))


if __name__ == "__main__":
    main()
