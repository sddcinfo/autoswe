"""Integration tests for the audited ACCEPT wrapper (deploy/accept_cherry_pick.py).

Real temp git repo + iteration worktree + a stub sandbox script. Covers the
happy path, sandbox-failure rollback, every fail-closed precondition, the
empty-cherry-pick case, and idempotent re-entry (no double-apply on reboot).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_ACCEPT = _REPO / "deploy" / "accept_cherry_pick.py"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _make_sandbox(path: Path, *, passes: bool) -> Path:
    path.write_text("#!/bin/bash\nexit %d\n" % (0 if passes else 1))
    path.chmod(0o755)
    return path


@pytest.fixture
def world(tmp_path: Path) -> dict:
    sddc = tmp_path / "sddc"
    sddc.mkdir()
    _git(sddc, "init", "-q", "-b", "dev")
    _git(sddc, "config", "user.email", "t@t")
    _git(sddc, "config", "user.name", "t")
    (sddc / "seed.txt").write_text("seed")
    _git(sddc, "add", "-A")
    _git(sddc, "commit", "-qm", "seed")

    runtime = tmp_path / "runtime"
    (runtime / "worktrees").mkdir(parents=True)
    wt = runtime / "worktrees" / "iter-1"
    _git(sddc, "worktree", "add", "-q", "-B", "iter-1/mod", str(wt), "dev")
    # writer authors a new commit in the worktree
    (wt / "new.go").write_text("package x\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "iter-1 work")
    wt_head = _git(wt, "rev-parse", "HEAD")

    (runtime / "state.json").write_text(json.dumps({"current_vertex": "ACCEPT", "iter": 1}))

    env = {
        "SDDC_OUT": str(sddc),
        "AUTOSWE_RUNTIME_ROOT": str(runtime),
        "AUTOSWE_SANDBOX": str(_make_sandbox(tmp_path / "sandbox-pass.sh", passes=True)),
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
    }
    return {"sddc": sddc, "wt": wt, "wt_head": wt_head, "runtime": runtime, "env": env, "tmp": tmp_path}


def _run(world: dict, *args: str, env_over: dict | None = None) -> tuple[int, dict]:
    env = {**world["env"], **(env_over or {})}
    p = subprocess.run(
        [sys.executable, str(_ACCEPT), *args],
        env=env, capture_output=True, text=True, timeout=60,
    )
    try:
        out = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
    except (json.JSONDecodeError, IndexError):
        out = {}
    return p.returncode, out


def test_happy_path_accept(world: dict) -> None:
    rc, out = _run(world, "1", world["wt_head"])
    assert rc == 0 and out["verdict"] == "ACCEPT"
    # dev advanced + LAST_GOOD recorded
    dev_head = _git(world["sddc"], "rev-parse", "HEAD")
    assert out["sha"] == dev_head
    assert (world["runtime"] / ".last-good-sddc-head").read_text().strip() == dev_head
    assert (world["sddc"] / "new.go").exists()


def test_sandbox_failure_reverts(world: dict) -> None:
    pre = _git(world["sddc"], "rev-parse", "HEAD")
    fail_sb = str(_make_sandbox(world["tmp"] / "sandbox-fail.sh", passes=False))
    rc, out = _run(world, "1", world["wt_head"], env_over={"AUTOSWE_SANDBOX": fail_sb})
    assert rc == 1 and out["verdict"] == "REVERT"
    # dev reset back to pre-pick HEAD; cherry-picked file gone
    assert _git(world["sddc"], "rev-parse", "HEAD") == pre
    assert not (world["sddc"] / "new.go").exists()
    assert list((world["runtime"] / "recovery").glob("*.bundle"))


def test_wrong_vertex_reverts_untouched(world: dict) -> None:
    (world["runtime"] / "state.json").write_text(json.dumps({"current_vertex": "JUDGE"}))
    pre = _git(world["sddc"], "rev-parse", "HEAD")
    rc, out = _run(world, "1", world["wt_head"])
    assert rc == 1 and out["verdict"] == "REVERT" and "ACCEPT" in out["reason"]
    assert _git(world["sddc"], "rev-parse", "HEAD") == pre  # untouched


def test_dirty_tree_reverts(world: dict) -> None:
    (world["sddc"] / "dirty.txt").write_text("x")
    rc, out = _run(world, "1", world["wt_head"])
    assert rc == 1 and "clean" in out["reason"]


def test_wrong_sha_reverts(world: dict) -> None:
    rc, out = _run(world, "1", "deadbeefdeadbeef")
    assert rc == 1 and out["verdict"] == "REVERT"
    assert not (world["sddc"] / "new.go").exists()  # never cherry-picked


def test_idempotent_reentry_after_accept(world: dict) -> None:
    rc, out = _run(world, "1", world["wt_head"])
    assert rc == 0 and out["verdict"] == "ACCEPT"
    dev_after_first = _git(world["sddc"], "rev-parse", "HEAD")
    # re-run (simulating a reboot after ACCEPT): must NOT double-apply
    rc2, out2 = _run(world, "1", world["wt_head"])
    assert rc2 == 0 and out2["verdict"] == "ACCEPT" and out2.get("resumed")
    assert _git(world["sddc"], "rev-parse", "HEAD") == dev_after_first  # no second commit


def test_empty_cherry_pick_reverts(world: dict) -> None:
    # worktree HEAD == dev HEAD (no new commit) → nothing to apply
    empty_wt = world["runtime"] / "worktrees" / "iter-2"
    _git(world["sddc"], "worktree", "add", "-q", "-B", "iter-2/mod", str(empty_wt), "dev")
    (world["runtime"] / "state.json").write_text(json.dumps({"current_vertex": "ACCEPT", "iter": 2}))
    head = _git(empty_wt, "rev-parse", "HEAD")
    rc, out = _run(world, "2", head)
    # ff-only merge of a worktree with no commits beyond dev is a no-op REVERT
    # ("no writer commits beyond dev"); the older single-commit cherry-pick said
    # "empty". Accept either so the test tracks the ff-only behavior.
    reason = out["reason"].lower()
    assert rc == 1 and out["verdict"] == "REVERT" and ("no writer commits" in reason or "empty" in reason)
