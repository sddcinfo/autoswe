#!/usr/bin/env python3
"""Audited ACCEPT - the ONLY sanctioned mutation of ``$SDDC_OUT``'s ``dev`` line.

The live-repo write invariant (orchestrator_authoring_guard) denies every agent
from running raw git mutations on the ``$SDDC_OUT/.git`` object store. The
single legitimate way a writer-authored commit lands on ``dev`` is this wrapper,
invoked by the ``sddc-accept`` agent during the ACCEPT vertex. Its git runs as a
subprocess (invisible to the Bash hook), and it self-gates fail-closed.

Substeps it owns (recorded in the finalization journal, idempotent on re-entry):
  1. ``cherry_pick``    - cherry-pick the iteration worktree's HEAD onto ``dev``
  2. ``sandbox_validate`` - run the bwrap sandbox test on the resulting tree;
     roll back to the pre-pick HEAD on regression

Downstream finalization substeps (parity flip, verdict append, source reindex,
worktree archive, state commit) are NON-live-repo and are performed by the
``stateio`` agent - they share the same per-iteration journal so a crash between
substeps replays only what's missing (see plan §finalization journal).

Preconditions (ALL must hold, else REVERT without touching the repo):
  * ``state.json.current_vertex == ACCEPT``
  * ``$SDDC_OUT`` checked out on ``dev``
  * working tree clean (``git status --porcelain`` empty)
  * no in-progress cherry-pick / rebase / merge
  * the iteration worktree HEAD equals ``<expected_sha>``

Usage::  accept_cherry_pick.py <iterN> <expected_sha>

Prints a single-line JSON verdict: ``{"ok":bool,"verdict":"ACCEPT"|"REVERT",
"sha":...,"reason":...}``. Exit 0 on ACCEPT, 1 on REVERT/precondition failure.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SDDC_OUT = Path(os.environ.get("SDDC_OUT", str(Path.home() / "sddc")))
_RUNTIME_DEFAULT = Path.home() / ".autoswe" / "rebuild" / "runtime"
RUNTIME = Path(os.environ.get("AUTOSWE_RUNTIME_ROOT", str(_RUNTIME_DEFAULT)))
SANDBOX = Path(os.environ.get(
    "AUTOSWE_SANDBOX",
    str(Path(__file__).resolve().parent / "sandbox-bwrap.sh"),
))
STATE_FILE = RUNTIME / "state.json"
LAST_GOOD = RUNTIME / ".last-good-sddc-head"
RECOVERY_DIR = RUNTIME / "recovery"
BASE_BRANCH = "dev"


def _emit(ok: bool, verdict: str, **extra: object) -> int:
    print(json.dumps({"ok": ok, "verdict": verdict, **extra}))
    return 0 if ok else 1


def _git(*args: str) -> tuple[int, str]:
    p = subprocess.run(
        ["git", "-C", str(SDDC_OUT), *args],
        capture_output=True, text=True, timeout=120, check=False,
    )
    return p.returncode, (p.stdout + p.stderr).strip()


def _worktree_head(iter_n: int) -> str | None:
    wt = RUNTIME / "worktrees" / f"iter-{iter_n}"
    p = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    return p.stdout.strip() if p.returncode == 0 else None


def _journal_path(iter_n: int) -> Path:
    return RUNTIME / "finalization" / f"iter-{iter_n}.json"


def _read_journal(iter_n: int) -> dict:
    p = _journal_path(iter_n)
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return {"iter": iter_n, "vertex": "ACCEPT", "substeps": {}}


def _write_journal(iter_n: int, j: dict) -> None:
    p = _journal_path(iter_n)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(j))
    tmp.replace(p)


def _mark(j: dict, step: str, **fields: object) -> None:
    j.setdefault("substeps", {})[step] = {"done": True, "ts": time.time(), **fields}


def _current_vertex() -> str | None:
    try:
        return json.loads(STATE_FILE.read_text()).get("current_vertex")
    except (OSError, json.JSONDecodeError):
        return None


def _in_progress_op() -> str | None:
    """Detect an in-progress cherry-pick/rebase/merge via git's marker files."""
    rc, gitdir = _git("rev-parse", "--git-dir")
    if rc != 0:
        return "unknown"
    gd = Path(gitdir) if Path(gitdir).is_absolute() else (SDDC_OUT / gitdir)
    for marker, label in (
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("MERGE_HEAD", "merge"),
        ("REVERT_HEAD", "revert"),
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("sequencer", "cherry-pick-sequence"),
    ):
        if (gd / marker).exists():
            return label
    return None


def _run_sandbox() -> bool:
    if not SANDBOX.exists():
        return False
    try:
        env = {**os.environ, "RUNTIME_ROOT": str(RUNTIME)}
        p = subprocess.run(
            ["bash", str(SANDBOX), "test", str(SDDC_OUT)],
            capture_output=True, text=True, timeout=900, check=False, env=env,
        )
        return p.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _current_branch() -> str:
    rc, out = _git("rev-parse", "--abbrev-ref", "HEAD")
    return out if rc == 0 else ""


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        return _emit(False, "REVERT", reason="usage: accept_cherry_pick.py <iterN> <expected_sha>")
    try:
        iter_n = int(argv[1])
    except ValueError:
        return _emit(False, "REVERT", reason=f"bad iter {argv[1]!r}")
    expected_sha = argv[2]

    j = _read_journal(iter_n)
    # Discard a STALE journal from a different attempt. Iteration numbers recur
    # across runs/epochs, so finalization/iter-N.json may hold a PRIOR attempt's
    # completed ACCEPT. Without this guard the idempotent re-entry below short-
    # circuits to that prior verdict + its stale cherry_pick sha and never cherry-
    # picks the CURRENT worktree (observed 2026-06-08: run17 iter-2 cluster
    # "resumed":true with a run16 node sha ec2306d -> the writer's genuinely passing
    # cluster code never reached dev -> no flip). Re-entry is valid ONLY when the
    # journal was created for THIS exact expected_sha.
    if j.get("expected_sha") != expected_sha:
        j = {"iter": iter_n, "vertex": "ACCEPT", "substeps": {}, "expected_sha": expected_sha}
        _write_journal(iter_n, j)
    steps = j.get("substeps", {})

    # Idempotent re-entry: a prior run already reached a verdict.
    if steps.get("sandbox_validate", {}).get("done"):
        passed = steps["sandbox_validate"].get("passed")
        if passed:
            return _emit(True, "ACCEPT", sha=steps.get("cherry_pick", {}).get("new_head"),
                         resumed=True)
        return _emit(False, "REVERT", reason="sandbox failed (resumed)", resumed=True)

    # ── preconditions (fail closed; do not touch the repo on failure) ──
    if _current_vertex() != "ACCEPT":
        return _emit(False, "REVERT", reason="state.current_vertex != ACCEPT")
    branch = _current_branch()
    if branch != BASE_BRANCH:
        return _emit(False, "REVERT", reason=f"$SDDC_OUT on {branch!r}, expected {BASE_BRANCH!r}")
    rc, dirty = _git("status", "--porcelain")
    if rc != 0 or dirty:
        return _emit(False, "REVERT", reason="working tree not clean")
    op = _in_progress_op()
    if op:
        return _emit(False, "REVERT", reason=f"in-progress git op: {op}")
    wt_head = _worktree_head(iter_n)
    if wt_head is None:
        return _emit(False, "REVERT", reason=f"cannot read iter-{iter_n} worktree HEAD")
    # expected_sha is RELAYED by the model (from write-status' head_sha) and is sometimes
    # fabricated/truncated - observed 2026-06-09: "5" instead of 5dbad6b..., which
    # false-REVERTed redfish code that PASSED all five gates. The worktree HEAD above is
    # read DETERMINISTICALLY (and is what we cherry-pick), so treat expected_sha as
    # advisory: enforce it only when it is a plausible commit-ish (>= 7 hex chars) AND it
    # mismatches; a short/garbage relay is ignored in favour of the real worktree HEAD.
    plausible = bool(re.fullmatch(r"[0-9a-fA-F]{7,40}", expected_sha or ""))
    if plausible and not wt_head.startswith(expected_sha) and not expected_sha.startswith(wt_head):
        return _emit(False, "REVERT",
                     reason=f"worktree HEAD {wt_head[:12]} != expected {expected_sha[:12]}")

    rc, pre_head = _git("rev-parse", "HEAD")
    if rc != 0:
        return _emit(False, "REVERT", reason="cannot read dev HEAD")

    # ── substep 1: apply the worktree's commits onto dev (skip if a re-entry did) ──
    # FAST-FORWARD, not single-commit cherry-pick. The auto-commit step commits each
    # WRITE/REVISE round, so a module typically has SEVERAL commits on its worktree
    # branch. Cherry-picking only wt_head (the last commit) replays a diff whose context
    # - files created in an earlier round - is absent on dev, giving a spurious
    # "modify/delete" CONFLICT (this blocked every multi-round module, e.g. redfish). The
    # worktree branch is cut from dev and, under K=1, dev never advances during the
    # iteration, so dev is a strict ancestor of wt_head: a fast-forward applies ALL the
    # round commits in order (creations before modifications) and cannot conflict.
    cp = steps.get("cherry_pick", {})
    if cp.get("done") and cp.get("new_head"):
        new_head = cp["new_head"]
    else:
        rc, out = _git("merge", "--ff-only", wt_head)
        if rc != 0:
            # dev is not a strict ancestor of wt_head: the worktree base drifted from dev
            # (should not happen under K=1). REVERT; the next iteration cuts a fresh
            # worktree from current dev. (No partial state: --ff-only either moves the ref
            # or does nothing.)
            _git("merge", "--abort")
            _mark(j, "cherry_pick", done=False, conflict=True)
            _write_journal(iter_n, j)
            return _emit(False, "REVERT", reason=f"ff-merge failed (base drift): {out[:200]}")
        rc, new_head = _git("rev-parse", "HEAD")
        if new_head == pre_head:
            # no commits beyond dev → writer produced nothing new
            _mark(j, "cherry_pick", done=False, empty=True)
            _write_journal(iter_n, j)
            return _emit(False, "REVERT", reason="no writer commits beyond dev")
        _mark(j, "cherry_pick", new_head=new_head, pre_head=pre_head)
        _write_journal(iter_n, j)

    # ── substep 2: sandbox-validate (+ rollback on regression) ──
    if _run_sandbox():
        LAST_GOOD.write_text(new_head)
        _mark(j, "sandbox_validate", passed=True)
        _write_journal(iter_n, j)
        return _emit(True, "ACCEPT", sha=new_head)

    # regression: bundle + hard-reset to pre-pick HEAD
    RECOVERY_DIR.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bundle = RECOVERY_DIR / f"sddc-rejected-{ts}-{new_head[:10]}.bundle"
    _git("bundle", "create", str(bundle), "--all")
    rc, out = _git("reset", "--hard", pre_head)
    if rc != 0:
        # The revert itself failed: dev is still at the regressing commit. Do NOT
        # report a clean REVERT (that would leave the orchestrator believing dev is
        # back at pre_head while it is actually poisoned). Record the stuck head and
        # fail closed so the operator intervenes before the next iteration cuts a
        # worktree from the advanced ref.
        _mark(j, "sandbox_validate", passed=False, revert_failed=True,
              stuck_at=new_head, bundle=str(bundle))
        _write_journal(iter_n, j)
        return _emit(False, "REVERT",
                     reason=f"sandbox failed AND reset --hard to {pre_head[:12]} failed: {out[:200]}")
    _mark(j, "sandbox_validate", passed=False, reverted_to=pre_head, bundle=str(bundle))
    _write_journal(iter_n, j)
    return _emit(False, "REVERT", reason=f"sandbox tests failed; reverted to {pre_head[:12]}")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
