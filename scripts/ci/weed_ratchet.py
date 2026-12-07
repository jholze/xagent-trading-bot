"""Ratchet for mistake classes that recurred in fix commits.

Each rule counts violations per file. ``ci/weed_baseline.json`` records the
current count. A change fails when a count grows or a new file appears.
Counts may only shrink: ``--update-baseline`` refuses to raise a number.

Run the same command locally and in CI::

    python3 scripts/ci/weed_ratchet.py            # check
    python3 scripts/ci/weed_ratchet.py --update-baseline   # lock in a reduction

Exception on one line: ``# weed-ok[rule]: reason; expires=YYYY-MM-DD; approved=name``.
Expired or incomplete exceptions fail.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE = REPO_ROOT / "ci" / "weed_baseline.json"
SKIP_PREFIXES = ("tests/", "archive/", "experiments/")
EXCEPT_SKIP_PREFIXES = ("scripts/", "backtest/", "hermes/")

FIX = {
    "iso-parse": (
        "datetime.fromisoformat parses a stamp without the ledger contract (naive = "
        "process-local wall clock). Use core.time_utils.ledger_datetime_utc(value)."
    ),
    "tenant-default": (
        "`<tenant> or \"default\"` collapses every tenant to the operator tenant. "
        "Use core.tenant_context.resolve_tenant_id(tenant_id)."
    ),
    "quiet-except": (
        "Broad except that neither re-raises nor logs at WARNING or above hides a guard "
        "failure and usually fails open. Catch the specific exception, or log at WARNING "
        "and return the guard's deny value (example: services/universe/split.py "
        "is_trade_eligible, #436)."
    ),
}
EXEMPT_FILES = {
    "iso-parse": {"core/time_utils.py"},
    "tenant-default": {"core/tenant_context.py"},
    "quiet-except": set(),
}
WAIVER = re.compile(
    r"#\s*weed-ok\[(?P<rule>[a-z-]+)\]:\s*(?P<why>[^;]+);\s*expires=(?P<exp>\d{4}-\d{2}-\d{2});\s*approved=(?P<who>\S+)"
)


@dataclass(frozen=True)
class Hit:
    rule: str
    path: str
    line: int


def tracked_python() -> list[str]:
    out = subprocess.check_output(["git", "ls-files", "*.py"], cwd=REPO_ROOT, text=True)
    return [p for p in out.split() if not p.startswith(SKIP_PREFIXES)]


def _is_broad(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    return t is None or (isinstance(t, ast.Name) and t.id in {"Exception", "BaseException"})


LOUD_MARKERS = ("WARNING", "ERROR", "CRITICAL", ".warning(", ".error(", ".exception(", ".critical(")


def _is_quiet(handler: ast.ExceptHandler) -> bool:
    for node in ast.walk(ast.Module(body=handler.body, type_ignores=[])):
        if isinstance(node, ast.Raise):
            return False
        if isinstance(node, ast.Call) and any(m in ast.unparse(node) for m in LOUD_MARKERS):
            return False
    return True


def _mentions_tenant(node: ast.AST) -> bool:
    return any(
        (isinstance(n, ast.Name) and "tenant" in n.id.lower())
        or (isinstance(n, ast.Attribute) and "tenant" in n.attr.lower())
        for n in ast.walk(node)
    )


def scan_source(path: str, source: str) -> list[Hit]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    hits: list[Hit] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "fromisoformat"
            and "datetime" in ast.unparse(node.func.value)
        ):
            hits.append(Hit("iso-parse", path, node.lineno))
        elif (
            isinstance(node, ast.BoolOp)
            and isinstance(node.op, ast.Or)
            and len(node.values) >= 2
            and isinstance(node.values[-1], ast.Constant)
            and node.values[-1].value == "default"
            and any(_mentions_tenant(v) for v in node.values[:-1])
        ):
            hits.append(Hit("tenant-default", path, node.lineno))
        elif (
            isinstance(node, ast.ExceptHandler)
            and not path.startswith(EXCEPT_SKIP_PREFIXES)
            and _is_broad(node)
            and _is_quiet(node)
        ):
            hits.append(Hit("quiet-except", path, node.lineno))
    return hits


def apply_waivers(hits: list[Hit], source: str, today: dt.date) -> tuple[list[Hit], list[str]]:
    lines = source.splitlines()
    kept, problems = [], []
    for h in hits:
        window = lines[max(h.line - 2, 0) : h.line + 2]
        match = next((m for m in map(WAIVER.search, window) if m and m["rule"] == h.rule), None)
        if match is None:
            kept.append(h)
        elif dt.date.fromisoformat(match["exp"]) < today:
            problems.append(f"{h.path}:{h.line} [{h.rule}] waiver expired {match['exp']}")
    return kept, problems


def scan_tree(files: list[str], read) -> tuple[list[Hit], list[str]]:
    today = dt.date.today()
    all_hits: list[Hit] = []
    problems: list[str] = []
    for path in files:
        source = read(path)
        hits = [h for h in scan_source(path, source) if path not in EXEMPT_FILES[h.rule]]
        kept, bad = apply_waivers(hits, source, today)
        all_hits += kept
        problems += bad
    return all_hits, problems


def counts(hits: list[Hit]) -> dict[str, dict[str, int]]:
    c: dict[str, Counter] = {r: Counter() for r in FIX}
    for h in hits:
        c[h.rule][h.path] += 1
    return {r: dict(sorted(v.items())) for r, v in c.items()}


def check(hits: list[Hit], baseline: dict[str, dict[str, int]]) -> list[str]:
    errors = []
    current = counts(hits)
    for rule, per_file in current.items():
        for path, n in per_file.items():
            allowed = baseline.get(rule, {}).get(path, 0)
            if n > allowed:
                lines = sorted(h.line for h in hits if h.rule == rule and h.path == path)
                errors.append(f"{path} [{rule}] {n} > baseline {allowed} (lines {lines}). {FIX[rule]}")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--update-baseline", action="store_true")
    args = ap.parse_args(argv)
    files = tracked_python()
    hits, problems = scan_tree(files, lambda p: (REPO_ROOT / p).read_text(encoding="utf-8", errors="replace"))
    baseline = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.exists() else {}
    current = counts(hits)
    if args.update_baseline:
        grew = check(hits, baseline) if baseline else []
        if grew:
            print("refusing to raise the baseline:\n" + "\n".join(grew), file=sys.stderr)
            return 1
        BASELINE.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return 0
    errors = problems + check(hits, baseline)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
