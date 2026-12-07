"""scripts/ci/weed_ratchet.py: the checker flags known past mistakes and the repo holds the baseline."""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
from pathlib import Path

from scripts.ci import weed_ratchet as w

ROOT = Path(__file__).resolve().parents[2]


def rules(source: str, path: str = "strategies/x.py") -> list[str]:
    return [h.rule for h in w.scan_source(path, source)]


def test_naive_iso_parse_is_flagged_with_the_replacement_named():
    # Pre-fix shape of strategies/short_cover.py before #590.
    src = "from datetime import datetime\nt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))\n"
    assert rules(src) == ["iso-parse"]
    assert "core.time_utils.ledger_datetime_utc" in w.FIX["iso-parse"]


def test_tenant_default_fallback_is_flagged():
    # Pre-fix shape of data_manager.py before #434.
    assert rules("x = f(tenant_id=tenant_id or 'default')\n") == ["tenant-default"]
    assert rules("x = other or 'default'\n") == []


def test_quiet_broad_except_is_flagged_but_warning_or_reraise_is_not():
    # Pre-fix shape of services/universe/split.py is_trade_eligible before #436.
    quiet = "try:\n    f()\nexcept Exception:\n    return True  # fail-open\n"
    debug = "try:\n    f()\nexcept Exception as e:\n    log(str(e), 'DEBUG')\n"
    loud = "try:\n    f()\nexcept Exception as e:\n    log(str(e), 'WARNING')\n    return False\n"
    reraise = "try:\n    f()\nexcept Exception:\n    raise\n"
    narrow = "try:\n    f()\nexcept KeyError:\n    pass\n"
    assert rules(quiet) == ["quiet-except"]
    assert rules(debug) == ["quiet-except"]
    assert rules(loud) == rules(reraise) == rules(narrow) == []


def test_ratchet_fails_on_growth_and_new_files_only():
    hit = w.Hit("iso-parse", "a.py", 3)
    assert w.check([hit], {"iso-parse": {"a.py": 1}}) == []
    assert w.check([hit, hit], {"iso-parse": {"a.py": 1}})
    assert w.check([hit], {})


def test_waiver_needs_future_expiry():
    src = "x = datetime.fromisoformat(s)  # weed-ok[iso-parse]: vendor format; expires=2000-01-01; approved=jens\n"
    hits = w.scan_source("a.py", src)
    kept, problems = w.apply_waivers(hits, src, dt.date(2026, 12, 7))
    assert kept == [] and "expired" in problems[0]
    kept, problems = w.apply_waivers(hits, src, dt.date(1999, 1, 1))
    assert kept == [] and problems == []


def test_repo_stays_within_baseline():
    proc = subprocess.run(
        [sys.executable, "scripts/ci/weed_ratchet.py"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
