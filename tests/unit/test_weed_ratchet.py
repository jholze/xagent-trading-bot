"""scripts/ci/weed_ratchet.py: the checker flags known past mistakes and the repo holds the baseline."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import subprocess
import sys
from pathlib import Path

from scripts.ci import weed_ratchet as w

ROOT = Path(__file__).resolve().parents[2]
QUIET = "def f():\n    try:\n        g()\n    except Exception:\n        return 1\n"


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


def _run(argv: list[str]) -> tuple[int, str]:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = w.main(argv)
    return rc, err.getvalue()


def test_missing_baseline_fails_closed(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(w, "REPO_ROOT", repo)
    monkeypatch.setattr(w, "scan_worktree", lambda: ([], []))
    rc, err = _run([])
    assert rc == 1 and "missing baseline" in err
    assert not (repo / "ci" / "weed_baseline.json").exists()
    rc, err = _run(["--update-baseline"])
    assert rc == 1 and "missing baseline" in err
    assert not (repo / "ci" / "weed_baseline.json").exists()


def test_update_baseline_rejects_increases(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    path = repo / "ci" / "weed_baseline.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(w, "REPO_ROOT", repo)
    hit = w.Hit("quiet-except", "a.py", 4)
    monkeypatch.setattr(w, "scan_worktree", lambda: ([hit], []))
    rc, err = _run(["--update-baseline"])
    assert rc == 1 and "refusing to raise" in err
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_rebaseline_permits_a_deliberate_increase(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    path = repo / "ci" / "weed_baseline.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(w, "REPO_ROOT", repo)
    hit = w.Hit("quiet-except", "a.py", 4)
    monkeypatch.setattr(w, "scan_worktree", lambda: ([hit], []))
    rc, err = _run(["--rebaseline"])
    assert rc == 0 and "rebaseline raised" in err and "a.py [quiet-except] 0 -> 1" in err
    assert json.loads(path.read_text(encoding="utf-8"))["quiet-except"]["a.py"] == 1

    missing = tmp_path / "fresh"
    monkeypatch.setattr(w, "REPO_ROOT", missing)
    rc, err = _run(["--rebaseline"])
    assert rc == 0
    written = missing / "ci" / "weed_baseline.json"
    assert written.is_file()
    assert json.loads(written.read_text(encoding="utf-8"))["quiet-except"]["a.py"] == 1


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Weed Test", "-c", "user.email=weed@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-b", "base")
    (repo / "pkg").mkdir()
    (repo / "ci").mkdir()
    (repo / "pkg" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "ci" / "weed_baseline.json").write_text(
        json.dumps({"iso-parse": {}, "quiet-except": {}, "tenant-default": {}}) + "\n",
        encoding="utf-8",
    )
    _commit_all(repo, "base")


def _write_baseline(repo: Path, quiet: dict[str, int]) -> None:
    (repo / "ci" / "weed_baseline.json").write_text(
        json.dumps({"iso-parse": {}, "quiet-except": quiet, "tenant-default": {}}) + "\n",
        encoding="utf-8",
    )


def test_against_base_rejects_hits_two_prs_would_each_baseline(tmp_path, monkeypatch):
    """Each branch matches its own baseline and still fails --against the shared base.

    An unrelated branch that adds no hit stays green, including when it is behind
    a base that already recorded a hit. A stale baseline that rewrites the file
    conflicts and asks for a rebase instead of landing a count the base no longer allows.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setattr(w, "REPO_ROOT", repo)

    _git(repo, "checkout", "-b", "adds-a")
    (repo / "pkg" / "a.py").write_text(QUIET, encoding="utf-8")
    _write_baseline(repo, {"pkg/a.py": 1})
    _commit_all(repo, "add a")
    assert _run([])[0] == 0
    rc, err = _run(["--against", "base"])
    assert rc == 1 and "adds weeds relative to base" in err and "pkg/a.py" in err

    _git(repo, "checkout", "base")
    _git(repo, "checkout", "-b", "adds-b")
    (repo / "pkg" / "b.py").write_text(QUIET, encoding="utf-8")
    _write_baseline(repo, {"pkg/b.py": 1})
    _commit_all(repo, "add b")
    assert _run([])[0] == 0
    rc, err = _run(["--against", "base"])
    assert rc == 1 and "pkg/b.py" in err

    _git(repo, "checkout", "base")
    (repo / "pkg" / "a.py").write_text(QUIET, encoding="utf-8")
    _write_baseline(repo, {"pkg/a.py": 1})
    _commit_all(repo, "base records a")
    _git(repo, "checkout", "-b", "unrelated")
    (repo / "pkg" / "note.py").write_text("note = 1\n", encoding="utf-8")
    _commit_all(repo, "note only")
    assert _run(["--against", "base"])[0] == 0

    _git(repo, "checkout", "-b", "behind", "base~1")
    (repo / "pkg" / "note.py").write_text("note = 2\n", encoding="utf-8")
    _commit_all(repo, "behind, no new hit")
    assert _run(["--against", "base"])[0] == 0

    _git(repo, "checkout", "-b", "stale-baseline", "base~1")
    _write_baseline(repo, {"pkg/z.py": 1})
    (repo / "pkg" / "note.py").write_text("note = 3\n", encoding="utf-8")
    _commit_all(repo, "stale baseline")
    rc, err = _run(["--against", "base"])
    assert rc == 1 and "Rebase onto base" in err


def test_against_ref_for_pr_is_staging_only():
    assert w.against_ref_for_pr("staging", "abc") == "abc"
    assert w.against_ref_for_pr("main", "abc") is None
    assert w.against_ref_for_pr("release/v1", "abc") is None


def test_pr_base_other_than_staging_uses_the_baseline_check(tmp_path, monkeypatch):
    """A staging->main release stays inside its baseline and still fails --against main."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "branch", "main")
    _git(repo, "checkout", "-b", "staging")
    (repo / "pkg" / "a.py").write_text(QUIET, encoding="utf-8")
    _write_baseline(repo, {"pkg/a.py": 1})
    _commit_all(repo, "staging hit")
    monkeypatch.setattr(w, "REPO_ROOT", repo)

    rc, err = _run(["--against", "main"])
    assert rc == 1 and "pkg/a.py" in err
    rc, err = _run(["--pr-base-ref", "main", "--pr-base-sha", "main"])
    assert rc == 0, err
    rc, err = _run(["--pr-base-ref", "staging", "--pr-base-sha", "main"])
    assert rc == 1 and "pkg/a.py" in err


def test_workflow_runs_the_ratchet_for_every_base():
    text = (ROOT / ".github" / "workflows" / "unit-tests.yml").read_text(encoding="utf-8")
    job = text.split("\n  weed-ratchet:\n", 1)[1].split("\n  unit:\n", 1)[0]
    assert "--pr-base-ref" in job and "pull_request.base.ref" in job
    assert "--against" not in job
    assert "\n    if:" not in job


def test_invalid_against_ref_includes_git_stderr(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setattr(w, "REPO_ROOT", repo)
    rc, err = _run(["--against", "nope123"])
    assert rc == 1
    assert "Rebase onto nope123" not in err
    assert "conflict" not in err.lower()
    assert "nope123" in err
    assert "merge-tree" in err


def test_against_follows_a_pure_rename(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setattr(w, "REPO_ROOT", repo)
    (repo / "pkg" / "old.py").write_text(QUIET, encoding="utf-8")
    _write_baseline(repo, {"pkg/old.py": 1})
    _commit_all(repo, "hit on old")
    _git(repo, "checkout", "-b", "renamed")
    _git(repo, "mv", "pkg/old.py", "pkg/new.py")
    _write_baseline(repo, {"pkg/new.py": 1})
    _commit_all(repo, "rename")
    rc, err = _run(["--against", "base"])
    assert rc == 0, err

    (repo / "pkg" / "new.py").write_text(QUIET + QUIET, encoding="utf-8")
    _write_baseline(repo, {"pkg/new.py": 2})
    _commit_all(repo, "grew after rename")
    rc, err = _run(["--against", "base"])
    assert rc == 1 and "pkg/new.py" in err
