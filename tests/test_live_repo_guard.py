"""Integration tests for the live-repo write invariant.

Exercises `orchestrator_authoring_guard.py` against a REAL temp git repo +
worktree (the gitdir-identity logic can't be unit-mocked meaningfully) and the
`worktree_mgr.py` audited wrapper. The guard is invoked as a subprocess with a
JSON payload on stdin and SDDC_OUT / AUTOSWE_RUNTIME_ROOT pointed at the fixture.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_GUARD = _REPO / ".claude" / "hooks" / "orchestrator_authoring_guard.py"
_WT_MGR = _REPO / "deploy" / "worktree_mgr.py"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def world(tmp_path: Path) -> dict:
    """A fake $SDDC_OUT on `dev` with one iteration worktree, plus an unrelated
    repo, plus the env the guard/wrapper read."""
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

    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _git(other, "config", "user.email", "t@t")
    _git(other, "config", "user.name", "t")
    (other / "f.txt").write_text("x")
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "x")

    env = {
        "SDDC_OUT": str(sddc),
        "AUTOSWE_RUNTIME_ROOT": str(runtime),
        "PATH": __import__("os").environ["PATH"],
        "HOME": str(tmp_path),
    }
    return {"sddc": sddc, "wt": wt, "other": other, "runtime": runtime, "env": env}


def _run_guard(world: dict, tool: str, tool_input: dict, cwd: str | None = None) -> int:
    payload = {"tool_name": tool, "tool_input": tool_input}
    if cwd:
        payload["cwd"] = cwd
    p = subprocess.run(
        [sys.executable, str(_GUARD)],
        input=json.dumps(payload),
        env=world["env"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return p.returncode


DENY, ALLOW = 2, 0


def test_edit_under_sddc_denied(world: dict) -> None:
    assert _run_guard(world, "Edit", {"file_path": str(world["sddc"] / "internal/x.go")}) == DENY


def test_write_outside_sddc_allowed(world: dict) -> None:
    assert _run_guard(world, "Write", {"file_path": str(world["wt"] / "x.go")}) == ALLOW


def test_edit_in_worktree_allowed(world: dict) -> None:
    # Worktree path is NOT under $SDDC_OUT → writer authoring is fine.
    assert _run_guard(world, "Edit", {"file_path": str(world["wt"] / "internal/x.go")}) == ALLOW


def test_raw_cherry_pick_on_sddc_denied(world: dict) -> None:
    assert _run_guard(world, "Bash", {"command": f"git -C {world['sddc']} cherry-pick HEAD"}) == DENY


def test_worktree_launched_bypass_denied(world: dict) -> None:
    # The P0 case: never names ~/sddc, but gitdir resolves to the shared store.
    assert _run_guard(world, "Bash", {"command": f"git -C {world['wt']} worktree remove --force ."}) == DENY
    assert _run_guard(world, "Bash", {"command": f"git -C {world['wt']} update-ref refs/heads/dev HEAD"}) == DENY
    assert _run_guard(world, "Bash", {"command": f"git -C {world['wt']} branch -f dev HEAD"}) == DENY
    assert _run_guard(world, "Bash", {"command": f"git -C {world['wt']} reset --hard HEAD~1"}) == DENY


def test_writer_commit_in_worktree_allowed(world: dict) -> None:
    assert _run_guard(world, "Bash", {"command": f"git -C {world['wt']} add -A"}) == ALLOW
    assert _run_guard(world, "Bash", {"command": f"git -C {world['wt']} commit -m wip"}) == ALLOW


def test_readonly_git_on_sddc_allowed(world: dict) -> None:
    assert _run_guard(world, "Bash", {"command": f"git -C {world['sddc']} status"}) == ALLOW
    assert _run_guard(world, "Bash", {"command": f"git -C {world['sddc']} log --oneline"}) == ALLOW


def test_mutating_git_in_other_repo_allowed(world: dict) -> None:
    assert _run_guard(world, "Bash", {"command": f"git -C {world['other']} commit --allow-empty -m x"}) == ALLOW


def test_audited_wrapper_invocation_allowed(world: dict) -> None:
    # The hook sees only the python invocation (its inner git is a subprocess).
    assert _run_guard(world, "Bash", {"command": f"python3 {_WT_MGR} add 2 internal/foo"}) == ALLOW


def test_nongit_write_into_sddc_denied(world: dict) -> None:
    assert _run_guard(world, "Bash", {"command": f"cp /tmp/x.go {world['sddc']}/internal/x.go"}) == DENY


# ── worktree_mgr.py wrapper ───────────────────────────────────────────

def _run_wt(world: dict, *args: str) -> tuple[int, dict]:
    p = subprocess.run(
        [sys.executable, str(_WT_MGR), *args],
        env=world["env"], capture_output=True, text=True, timeout=30,
    )
    try:
        out = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
    except (json.JSONDecodeError, IndexError):
        out = {}
    return p.returncode, out


def test_worktree_mgr_add_remove(world: dict) -> None:
    rc, out = _run_wt(world, "add", "2", "internal/foo")
    assert rc == 0 and out.get("ok") and out["branch"] == "iter-2/internal/foo"
    assert (world["runtime"] / "worktrees" / "iter-2").is_dir()
    rc, out = _run_wt(world, "remove", "2")
    assert rc == 0 and out.get("ok")
    assert not (world["runtime"] / "worktrees" / "iter-2").exists()


def test_worktree_mgr_rejects_bad_iter(world: dict) -> None:
    rc, out = _run_wt(world, "add", "notanint", "foo")
    assert rc != 0 and not out.get("ok")
    rc, _ = _run_wt(world, "add", "-1", "foo")
    assert rc != 0


def test_worktree_mgr_rejects_bad_slug(world: dict) -> None:
    rc, out = _run_wt(world, "add", "3", "Bad Slug!!")
    assert rc != 0 and not out.get("ok")
