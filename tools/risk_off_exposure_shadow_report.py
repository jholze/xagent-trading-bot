#!/usr/bin/env python3
"""Read RISK_OFF exposure shadow logs. Does not place or change an order.

The runtime lines are:

``risk_off_exposure summary tenant=<id> reason=<reason> invested_ratio=<ratio|na> cash=<cash|na> would_trim=<n> unpriced=<n|na>``

``risk_off_exposure would_trim tenant=<id> symbol=<symbol> timeframe=<tf> fraction=<f> price=<p> unreal_pct=<u>``

The logger prefix ``[YYYY-MM-DD HH:MM:SS]`` is ``observability.display_timezone`` from ``--config``. This tool converts that stamp to UTC. The cap is not on the line. It is ``risk.risk_off_exposure_limit.max_exposure_pct`` in the same file. Quantity is not on the line. ``compare_per_unit`` reports proceeds for one unit of the base asset.

Planned read on 2027-01-06: pass the paper log, the config that was running, ``--as-of 2027-01-06T00:00:00Z``, ``--round-trip-cost`` as a fraction (the KLTB-22 0.70% round trip is 0.007), and ``--prices`` mapping each symbol to its mark or realized exit at that instant. Side cost is half of the round trip you pass. Trim proceeds are ``decision_price * (1 - side)``. Hold proceeds are ``later_price * (1 - side)``. A missing later price stays unevaluated.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_PREFIX = re.compile(
    r"^\[(?P<stamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[[A-Z]+\] (?P<message>.*)$"
)
_SUMMARY = re.compile(
    r"risk_off_exposure summary "
    r"tenant=(?P<tenant>\S+) "
    r"reason=(?P<reason>\S+) "
    r"invested_ratio=(?P<ratio>\S+) "
    r"cash=(?P<cash>\S+) "
    r"would_trim=(?P<n>\d+) "
    r"unpriced=(?P<unpriced>\S+)"
)
_TRIM = re.compile(
    r"risk_off_exposure would_trim "
    r"tenant=(?P<tenant>\S+) "
    r"symbol=(?P<symbol>\S+) "
    r"timeframe=(?P<timeframe>\S+) "
    r"fraction=(?P<fraction>[-+0-9.eE]+) "
    r"price=(?P<price>[-+0-9.eE]+) "
    r"unreal_pct=(?P<unreal>[-+0-9.eE]+)"
)


def _num(raw: str) -> float | None:
    if raw == "na":
        return None
    return float(raw)


def stamp_to_utc(stamp: str | None, display_tz: str | None) -> str | None:
    """Convert a display-zone logger prefix to UTC. Missing pieces stay None."""
    if not stamp or not display_tz:
        return None
    local = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(display_tz))
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_measurement_config(path: str) -> dict:
    """Cap and display zone from a config file. Missing keys stay None."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    risk = payload.get("risk") if isinstance(payload, dict) else None
    block = risk.get("risk_off_exposure_limit") if isinstance(risk, dict) else None
    cap = None
    if isinstance(block, dict) and block.get("max_exposure_pct") is not None:
        cap = float(block["max_exposure_pct"])
    obs = payload.get("observability") if isinstance(payload, dict) else None
    zone = None
    if isinstance(obs, dict):
        text = str(obs.get("display_timezone") or "").strip()
        zone = text or None
    return {"cap": cap, "display_timezone": zone}


def compare_per_unit(
    decision_price: float,
    later_price: float,
    round_trip_cost: float,
) -> dict:
    """Proceeds for one base unit. ``round_trip_cost`` is a fraction, split in half per side.

    Both paths already hold the lot. The trim path sells at ``decision_price``.
    The hold path sells or marks at ``later_price``. Each sale multiplies by
    ``(1 - side)``. The caller supplies the fraction. This function has no default.
    """
    cost = float(round_trip_cost)
    if cost < 0.0 or cost >= 2.0:
        raise ValueError("round_trip_cost must be a fraction in [0, 2)")
    side = cost / 2.0
    trim = float(decision_price) * (1.0 - side)
    hold = float(later_price) * (1.0 - side)
    return {
        "trim_proceeds_per_unit": trim,
        "hold_proceeds_per_unit": hold,
        "trim_minus_hold_per_unit": trim - hold,
        "side_cost": side,
    }


def parse_shadow_log(
    text: str,
    *,
    display_tz: str | None,
    cap: float | None,
) -> list[dict]:
    """One record per summary. Preceding would-trim lines for that tenant attach to it."""
    pending: dict[str, list[dict]] = {}
    rows: list[dict] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or "risk_off_exposure " not in line:
            continue
        prefix = _PREFIX.match(line)
        stamp = prefix.group("stamp") if prefix else None
        message = prefix.group("message") if prefix else line
        when = stamp_to_utc(stamp, display_tz)
        trim = _TRIM.search(message)
        if trim and " summary " not in message:
            tenant = trim.group("tenant")
            pending.setdefault(tenant, []).append({
                "symbol": trim.group("symbol"),
                "timeframe": trim.group("timeframe"),
                "fraction": float(trim.group("fraction")),
                "price": float(trim.group("price")),
                "unreal_pct": float(trim.group("unreal")),
                "timestamp_utc": when,
            })
            continue
        summary = _SUMMARY.search(message)
        if summary is None:
            continue
        tenant = summary.group("tenant")
        positions = pending.pop(tenant, [])
        rows.append({
            "tenant": tenant,
            "timestamp_utc": when,
            "reason": summary.group("reason"),
            "exposure": _num(summary.group("ratio")),
            "cash": _num(summary.group("cash")),
            "would_trim": int(summary.group("n")),
            "unpriced": _num(summary.group("unpriced")),
            "cap": cap,
            "positions": positions,
        })
    for tenant, positions in pending.items():
        rows.append({
            "tenant": tenant,
            "timestamp_utc": positions[-1].get("timestamp_utc") if positions else None,
            "reason": None,
            "exposure": None,
            "cash": None,
            "would_trim": len(positions),
            "unpriced": None,
            "cap": cap,
            "positions": positions,
        })
    return rows


def _apply_prices(rows: list[dict], prices: dict, round_trip_cost: float) -> None:
    for row in rows:
        for position in row["positions"]:
            later = prices.get(position["symbol"])
            if later is None:
                position["later_price"] = None
                position["comparison"] = None
                continue
            position["later_price"] = float(later)
            position["comparison"] = compare_per_unit(
                position["price"], float(later), round_trip_cost,
            )


def _load_prices(path: str) -> dict:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("prices file must be a JSON object of symbol to price")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", required=True, help="aria_log.txt or a pasted extract")
    parser.add_argument("--config", required=True, help="config.json that produced the rows")
    parser.add_argument(
        "--round-trip-cost",
        type=float,
        default=None,
        help="round-trip cost as a fraction, required with --prices",
    )
    parser.add_argument("--prices", help="JSON object of symbol to later price")
    parser.add_argument("--as-of", help="evaluation instant, ISO UTC, recorded on the report")
    parser.add_argument(
        "--all",
        action="store_true",
        help="include skip summaries; default keeps shadow rows and any row with a position",
    )
    args = parser.parse_args(argv)
    measured = load_measurement_config(args.config)
    text = Path(args.log).read_text(encoding="utf-8")
    rows = parse_shadow_log(text, display_tz=measured["display_timezone"], cap=measured["cap"])
    if not args.all:
        rows = [
            row for row in rows
            if row["reason"] == "shadow" or row["positions"]
        ]
    if args.prices:
        if args.round_trip_cost is None:
            print("round-trip-cost is required with --prices", file=sys.stderr)
            return 2
        _apply_prices(rows, _load_prices(args.prices), args.round_trip_cost)
    report = {
        "cap": measured["cap"],
        "display_timezone": measured["display_timezone"],
        "as_of": args.as_of,
        "round_trip_cost": args.round_trip_cost,
        "rows": rows,
    }
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
