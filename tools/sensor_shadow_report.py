#!/usr/bin/env python3
"""Join entry_sensor_15m shadow rows to paper fills.

The durable source is ``entry_lineage.sensor_shadow`` on filled orders.
``--records`` is the short JSONL copy (hold file, buy file, or both).
``--obs`` is an export of ``obs_entry_sensor_shadow_variants`` (a JSON list
or JSONL). Order snapshots overwrite JSONL rows that share a record id.

A real buy is a row matched to a filled order. Sensor-triggered rows with
no fill count once per tenant, symbol, and candle (`unmatched`). Open lots
without a price are counted.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from services.entry_sensor_shadow import build_report, load_jsonl, load_lots, load_orders


def load_payload(path: str) -> object:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def load_obs_export(path: str) -> list[dict]:
    """A JSON list, a ``{"records": [...]}`` object, or JSONL."""
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text[0] in "[{":
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, list):
            return [row for row in payload if isinstance(row, dict)]
        if isinstance(payload, dict):
            raw = payload.get("records") or payload.get("docs") or payload.get("rows")
            if isinstance(raw, list):
                return [row for row in raw if isinstance(row, dict)]
    return load_jsonl(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--records",
        action="append",
        default=[],
        help="shadow JSONL path; repeat for the hold file and the buy file",
    )
    parser.add_argument("--orders", required=True, help="filled orders JSON")
    parser.add_argument("--lots", help="optional lots JSON")
    parser.add_argument(
        "--obs",
        help="export of obs_entry_sensor_shadow_variants (JSON list or JSONL)",
    )
    args = parser.parse_args(argv)
    rows: list[dict] = []
    for path in args.records:
        rows.extend(load_jsonl(path))
    if args.obs:
        rows.extend(load_obs_export(args.obs))
    lots = load_lots(load_payload(args.lots)) if args.lots else []
    report = build_report(rows, load_orders(load_payload(args.orders)), lots)
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
