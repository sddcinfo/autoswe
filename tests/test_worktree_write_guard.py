"""Tests for worktree_write_guard - the writer must author the worktree, never $SDDC_OUT main.

Regression for 2026-06-15: a writer split its Go authoring between the per-iter worktree and the
output checkout ($SDDC_OUT) main, leaving untracked files that made ACCEPT revert ("working tree
not clean") every iteration - a silent revert-loop. This guard denies any Write/Edit under the
output checkout while leaving the worktree (under $AUTOSWE_RUNTIME_ROOT/worktrees) writable.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "worktree_write_guard.py"


def _run(payload: dict, sddc_out: Path, runtime: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "AUTOSWE_SDDC_OUT": str(sddc_out),
        "AUTOSWE_RUNTIME_ROOT": str(runtime),
        "PATH": "/usr/bin:/bin",
    }
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        capture_output=True, text=True, env=env, timeout=30, check=False,
    )


def test_denies_write_under_output_checkout(tmp_path: Path) -> None:
    sddc_out = tmp_path / "sddc_out"
    runtime = tmp_path / "runtime"
    r = _run({"tool_input": {"file_path": str(sddc_out / "internal/domain/quantity/quantity.go")}},
             sddc_out, runtime)
    assert r.returncode == 2
    assert "OUTPUT checkout" in r.stderr


def test_allows_write_under_worktree(tmp_path: Path) -> None:
    sddc_out = tmp_path / "sddc_out"
    runtime = tmp_path / "runtime"
    r = _run({"tool_input": {"file_path": str(runtime / "worktrees/iter-2/internal/quantity.go")}},
             sddc_out, runtime)
    assert r.returncode == 0
    assert r.stderr.strip() == ""


def test_allows_write_elsewhere(tmp_path: Path) -> None:
    sddc_out = tmp_path / "sddc_out"
    runtime = tmp_path / "runtime"
    r = _run({"tool_input": {"file_path": str(tmp_path / "harness/PLAN.md")}}, sddc_out, runtime)
    assert r.returncode == 0


def test_denies_multiedit_nested_edit(tmp_path: Path) -> None:
    sddc_out = tmp_path / "sddc_out"
    runtime = tmp_path / "runtime"
    r = _run({"tool_input": {"edits": [{"file_path": str(sddc_out / "go.mod")}]}}, sddc_out, runtime)
    assert r.returncode == 2


def test_malformed_payload_is_allowed(tmp_path: Path) -> None:
    # A non-JSON / empty payload must not crash the tool call (fail open: not our job to police).
    r = subprocess.run(
        [sys.executable, str(HOOK)], input="not json",
        capture_output=True, text=True,
        env={"AUTOSWE_SDDC_OUT": str(tmp_path), "PATH": "/usr/bin:/bin"}, timeout=30, check=False,
    )
    assert r.returncode == 0
