"""Ratchet for mistake classes that recurred in fix commits.

Each rule counts violations per file. ``ci/weed_baseline.json`` records the
current count. A change fails when a count grows or a new file appears.
Counts may only shrink: ``--update-baseline`` refuses to raise a number and
refuses a missing file. ``--rebaseline`` is the explicit write that may raise
numbers, used after a reviewed rebase onto a base that already contains the
hits. Deleting the JSON is not a way through: a missing file is an error.

``--against REF`` checks the merge of HEAD into REF, not the PR head on its
own. A file may not exceed its count on REF, so editing the baseline does not
admit a new hit. Two branches that each match their own baseline still fail
here when either one adds a hit REF does not have, and they cannot both land
and leave the base over the ratchet. A branch that adds no hits stays within
REF after the merge, including when it is behind REF, so an unrelated PR does
not go red because the base moved. A pure rename keeps the old path's
allowance. A split that leaves hits on a new path is growth: waive those
lines with ``weed-ok``, or land the new path on the base first.
``--rebaseline`` does not waive ``--against``. A conflict means the branch is
not up to date: rebase onto REF and run this again. ``--against`` reads
committed trees. It does not see uncommitted edits, and it does not write
the file.

CI passes ``--pr-base-ref`` and ``--pr-base-sha``. The merge comparison runs
only when the base branch is ``staging``. Any other base, including the
``staging`` to ``main`` release, runs the plain baseline check. That job
always runs.

Run the same command locally and in CI::

    python3 scripts/ci/weed_ratchet.py                         # worktree vs baseline
    python3 scripts/ci/weed_ratchet.py --against origin/staging
    python3 scripts/ci/weed_ratchet.py --pr-base-ref staging --pr-base-sha origin/staging
    python3 scripts/ci/weed_ratchet.py --update-baseline       # lock in a reduction
    python3 scripts/ci/weed_ratchet.py --rebaseline            # adopt reviewed hits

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
_TREE_OID = re.compile(r"[0-9a-f]{40}")


def baseline_file() -> Path:
    return REPO_ROOT / "ci" / "weed_baseline.json"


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


def scan_worktree() -> tuple[list[Hit], list[str]]:
    files = tracked_python()
    return scan_tree(files, lambda p: (REPO_ROOT / p).read_text(encoding="utf-8", errors="replace"))


def counts(hits: list[Hit]) -> dict[str, dict[str, int]]:
    c: dict[str, Counter] = {r: Counter() for r in FIX}
    for h in hits:
        c[h.rule][h.path] += 1
    return {r: dict(sorted(v.items())) for r, v in c.items()}


def check(hits: list[Hit], allowed: dict[str, dict[str, int]], *, noun: str = "baseline") -> list[str]:
    errors = []
    current = counts(hits)
    for rule, per_file in current.items():
        for path, n in per_file.items():
            cap = allowed.get(rule, {}).get(path, 0)
            if n > cap:
                lines = sorted(h.line for h in hits if h.rule == rule and h.path == path)
                errors.append(f"{path} [{rule}] {n} > {noun} {cap} (lines {lines}). {FIX[rule]}")
    return errors


def raised_lines(current: dict[str, dict[str, int]], previous: dict[str, dict[str, int]]) -> list[str]:
    lines = []
    for rule, per_file in current.items():
        for path, n in per_file.items():
            old = previous.get(rule, {}).get(path, 0)
            if n > old:
                lines.append(f"{path} [{rule}] {old} -> {n}")
    return lines


def parse_baseline(raw: str, label: str) -> tuple[dict | None, str | None]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"{label} is not JSON: {exc}"
    if not isinstance(data, dict):
        return None, f"{label} must be a JSON object"
    return data, None


def load_baseline_file(path: Path) -> tuple[dict | None, str | None]:
    if not path.is_file():
        return None, (
            f"missing baseline {path}. A missing file is not an empty baseline. "
            "Write one with --rebaseline after reviewing the hits."
        )
    return parse_baseline(path.read_text(encoding="utf-8"), f"baseline {path}")


def write_baseline(current: dict[str, dict[str, int]]) -> None:
    path = baseline_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _git_blob(tree: str, path: str) -> str | None:
    raw = subprocess.check_output(
        ["git", "cat-file", "--batch"],
        cwd=REPO_ROOT,
        input=f"{tree}:{path}\n".encode(),
    )
    nl = raw.find(b"\n")
    header = raw[:nl].decode()
    if header.endswith(" missing"):
        return None
    parts = header.split()
    if len(parts) < 3 or parts[-2] != "blob":
        raise RuntimeError(f"unexpected cat-file header {header!r} for {path}")
    size = int(parts[-1])
    return raw[nl + 1 : nl + 1 + size].decode("utf-8", "replace")


def _git_blobs(tree: str, paths: list[str]) -> dict[str, str]:
    if not paths:
        return {}
    raw = subprocess.check_output(
        ["git", "cat-file", "--batch"],
        cwd=REPO_ROOT,
        input="".join(f"{tree}:{path}\n" for path in paths).encode(),
    )
    out: dict[str, str] = {}
    pos = 0
    for path in paths:
        nl = raw.find(b"\n", pos)
        if nl < 0:
            raise RuntimeError(f"short cat-file response for {path}")
        header = raw[pos:nl].decode()
        pos = nl + 1
        if header.endswith(" missing"):
            out[path] = ""
            continue
        parts = header.split()
        if len(parts) < 3 or parts[-2] != "blob":
            raise RuntimeError(f"unexpected cat-file header {header!r} for {path}")
        size = int(parts[-1])
        out[path] = raw[pos : pos + size].decode("utf-8", "replace")
        pos += size + 1
    return out


def _tree_python(tree: str) -> list[str]:
    raw = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", tree],
        cwd=REPO_ROOT,
        text=True,
    )
    return [p for p in raw.splitlines() if p.endswith(".py") and not p.startswith(SKIP_PREFIXES)]


def scan_treeish(tree: str) -> tuple[list[Hit], list[str]]:
    files = _tree_python(tree)
    blobs = _git_blobs(tree, files)
    return scan_tree(files, blobs.__getitem__)


def _git_detail(proc: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(part for part in (proc.stderr.strip(), proc.stdout.strip()) if part)


def _merge_tree(ref: str) -> tuple[str | None, str | None]:
    proc = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--messages", ref, "HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    tree = next((line.strip() for line in proc.stdout.splitlines() if _TREE_OID.fullmatch(line.strip())), "")
    detail = _git_detail(proc)
    if proc.returncode not in (0, 1) or not tree:
        return None, f"could not merge HEAD with {ref}.\n{detail}".rstrip()
    if proc.returncode == 1:
        return None, (
            f"merge with {ref} conflicts. Rebase onto {ref} so the branch is up to date, "
            f"then re-run the ratchet.\n{detail}"
        )
    return tree, None


def rename_map(base: str, head: str) -> tuple[dict[str, str], str | None]:
    """Old path to new path for pure renames between two trees."""
    proc = subprocess.run(
        ["git", "diff", "-z", "-M", "--name-status", "--diff-filter=R", base, head],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return {}, _git_detail(proc) or f"git diff failed ({proc.returncode})"
    parts = proc.stdout.split("\0")
    mapping: dict[str, str] = {}
    index = 0
    while index + 2 < len(parts):
        status, old, new = parts[index], parts[index + 1], parts[index + 2]
        index += 3
        if status.startswith("R") and old and new:
            mapping[old] = new
    return mapping, None


def counts_with_renames(
    base_counts: dict[str, dict[str, int]], renames: dict[str, str]
) -> dict[str, dict[str, int]]:
    allowed = {rule: dict(files) for rule, files in base_counts.items()}
    for files in allowed.values():
        for old, new in renames.items():
            if old in files:
                files[new] = files.get(new, 0) + files[old]
    return allowed


def against_ref_for_pr(base_ref: str, base_sha: str) -> str | None:
    """Ref for the merge comparison. Only a PR into staging uses it.

    A release PR into main compares two trees that diverged on purpose.
    ``--against main`` then reports every hit staging holds above main.
    That PR runs the plain baseline check instead. The job still runs.
    """
    if base_ref == "staging":
        return base_sha
    return None


def check_against(ref: str) -> int:
    tree, err = _merge_tree(ref)
    if err:
        print(err, file=sys.stderr)
        return 1
    assert tree is not None
    merged_hits, problems = scan_treeish(tree)
    base_hits, _base_problems = scan_treeish(ref)
    renames, rename_err = rename_map(ref, tree)
    if rename_err:
        print(f"could not read renames between {ref} and the merge.\n{rename_err}", file=sys.stderr)
        return 1
    raw = _git_blob(tree, "ci/weed_baseline.json")
    if raw is None:
        print(
            "missing baseline ci/weed_baseline.json on the merged tree. "
            "A missing file is not an empty baseline.",
            file=sys.stderr,
        )
        return 1
    baseline, parse_err = parse_baseline(raw, "merged ci/weed_baseline.json")
    if parse_err or baseline is None:
        print(parse_err, file=sys.stderr)
        return 1
    errors = list(problems)
    grew_vs_base = check(
        merged_hits, counts_with_renames(counts(base_hits), renames), noun=f"base {ref}"
    )
    if grew_vs_base:
        errors.append(
            f"this change adds weeds relative to {ref}. "
            "Editing ci/weed_baseline.json does not allow that. "
            "Hits that are already on the base are recorded only after a rebase, with --rebaseline."
        )
        errors.extend(grew_vs_base)
    errors.extend(check(merged_hits, baseline))
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ratchet recurring mistake classes.")
    ap.add_argument(
        "--update-baseline",
        action="store_true",
        help="Record a reduction. Refuses a missing baseline or any increase.",
    )
    ap.add_argument(
        "--rebaseline",
        action="store_true",
        help="Write the current counts. May raise numbers. Use after reviewing a rebase.",
    )
    ap.add_argument(
        "--against",
        metavar="REF",
        help="Check the merge of HEAD into REF. Counts may not grow past REF or the merged baseline.",
    )
    ap.add_argument(
        "--pr-base-ref",
        help="PR base branch name. The merge comparison runs only when this is staging.",
    )
    ap.add_argument(
        "--pr-base-sha",
        help="PR base commit, used when --pr-base-ref is staging.",
    )
    args = ap.parse_args(argv)
    if args.update_baseline and args.rebaseline:
        print("pass only one of --update-baseline and --rebaseline", file=sys.stderr)
        return 1
    if (args.against or args.pr_base_ref) and (args.update_baseline or args.rebaseline):
        print("the check flags do not write the baseline", file=sys.stderr)
        return 1
    if args.against and args.pr_base_ref:
        print("pass either --against or --pr-base-ref, not both", file=sys.stderr)
        return 1
    against = args.against
    if args.pr_base_ref:
        if args.pr_base_ref == "staging" and not args.pr_base_sha:
            print("--pr-base-ref staging needs --pr-base-sha", file=sys.stderr)
            return 1
        against = against_ref_for_pr(args.pr_base_ref, args.pr_base_sha or "")
    if against:
        return check_against(against)

    hits, problems = scan_worktree()
    current = counts(hits)
    if args.rebaseline:
        previous: dict = {}
        if baseline_file().is_file():
            loaded, err = load_baseline_file(baseline_file())
            if err or loaded is None:
                print(err, file=sys.stderr)
                return 1
            previous = loaded
        raised = raised_lines(current, previous)
        write_baseline(current)
        if raised:
            print("rebaseline raised:\n" + "\n".join(raised), file=sys.stderr)
        return 0

    loaded, err = load_baseline_file(baseline_file())
    if err or loaded is None:
        print(err, file=sys.stderr)
        return 1
    if args.update_baseline:
        grew = check(hits, loaded)
        if grew:
            print("refusing to raise the baseline:\n" + "\n".join(grew), file=sys.stderr)
            return 1
        write_baseline(current)
        return 0
    errors = problems + check(hits, loaded)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
