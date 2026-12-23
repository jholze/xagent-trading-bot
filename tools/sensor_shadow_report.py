#!/usr/bin/env python3
"""Join entry_sensor_15m shadow rows to paper fills.

Reads the observe JSONL and the bot's filled orders (and optional lots).
For each named variant, reports real buys the variant would have blocked
and the realised exit pnl plus open mark-to-market of those fills.
A real HOLD is not treated as a trade the variant blocked.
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", required=True, help="shadow JSONL path")
    parser.add_argument("--orders", required=True, help="filled orders JSON")
    parser.add_argument("--lots", help="optional lots JSON")
    args = parser.parse_args(argv)
    lots = load_lots(load_payload(args.lots)) if args.lots else []
    report = build_report(
        load_jsonl(args.records),
        load_orders(load_payload(args.orders)),
        lots,
    )
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
