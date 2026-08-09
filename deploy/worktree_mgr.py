#!/usr/bin/env python3
"""Audited worktree lifecycle - the ONLY sanctioned `git -C $SDDC_OUT worktree`.

The autoswe live-repo write invariant (orchestrator_authoring_guard) denies
*every* agent from running raw git mutations whose common gitdir resolves to
``$SDDC_OUT/.git`` - including worktree-launched ``worktree remove`` /
``update-ref`` / ``reset`` that never name ``~/sddc`` in argv. Routine
per-iteration worktree management still needs to mutate that gitdir's metadata,
so it goes through this single audited wrapper, which the guard allowlists by
exact command shape (``python3 .../deploy/worktree_mgr.py {add|remove} ...``).

Strict, fail-closed argument validation:
  - iter is a positive integer
  - the worktree path is ALWAYS computed here as
    ``$RUNTIME/worktrees/iter-<N>`` (never taken from argv)
  - on ``add``, the branch is ``iter-<N>/<module_slug>`` with a slug that
    matches a conservative charset; base is always ``dev``

Usage::

    worktree_mgr.py add <iterN> <module_slug>
    worktree_mgr.py remove <iterN>

Prints a single-line JSON result and exits 0 on success, non-zero on any
validation or git failure.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

SDDC_OUT = Path(os.environ.get("SDDC_OUT", str(Path.home() / "sddc")))
_RUNTIME_DEFAULT = Path.home() / ".autoswe" / "rebuild" / "runtime"
RUNTIME = Path(os.environ.get("AUTOSWE_RUNTIME_ROOT", str(_RUNTIME_DEFAULT)))
BASE_BRANCH = "dev"

# Conservative slug: lowercase path-ish segment (module slugs look like
# "internal/domain/inventory" → caller passes a slug, often with '/').
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,80}$")


def _fail(msg: str) -> int:
    print(json.dumps({"ok": False, "error": msg}))
    return 1


def _worktree_path(iter_n: int) -> Path:
    return RUNTIME / "worktrees" / f"iter-{iter_n}"


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(SDDC_OUT), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _parse_iter(raw: str) -> int | None:
    try:
        n = int(raw)
    except ValueError:
        return None
    return n if n > 0 else None


def _ensure_base_clean() -> list[str]:
    """Restore the OUTPUT checkout ($SDDC_OUT main) to a clean HEAD at iteration start.

    The writer authors the per-iter worktree; the main checkout must stay clean so ACCEPT's
    fast-forward sees a clean tree. A stray write into the main checkout (blocked at source by
    the worktree_write_guard hook, but possible via Bash) would otherwise leave untracked files
    that fail ACCEPT ("working tree not clean") and PERSIST across iterations (REVERT only cleans
    the worktree) - a silent revert-loop. Discarding stray work here is correct: it was never
    committed to the worktree branch, so nothing of value is lost. Returns the stray paths cleaned
    (empty when already clean) for visibility. Respects .gitignore (no -x), so ignored build
    artifacts survive; never touches .git or the worktrees (which live outside $SDDC_OUT)."""
    st = _git("status", "--porcelain")
    stray = [ln[3:] for ln in st.stdout.splitlines() if ln.strip()]
    if not stray:
        return []
    _git("checkout", "--", ".")      # restore tracked-but-modified files
    _git("clean", "-fd")             # remove untracked files/dirs (keeps .gitignored)
    return stray


def cmd_add(iter_n: int, slug: str) -> int:
    if not _SLUG_RE.match(slug):
        return _fail(f"invalid module_slug {slug!r}")
    cleaned = _ensure_base_clean()
    wt = _worktree_path(iter_n)
    branch = f"iter-{iter_n}/{slug}"
    # Idempotent: drop any stale worktree at this path first (best-effort).
    _git("worktree", "remove", "--force", str(wt))
    wt.parent.mkdir(parents=True, exist_ok=True)
    r = _git("worktree", "add", "-B", branch, str(wt), BASE_BRANCH)
    if r.returncode != 0:
        return _fail(f"git worktree add failed: {(r.stdout + r.stderr).strip()[:400]}")
    out = {"ok": True, "worktree_path": str(wt), "branch": branch}
    if cleaned:
        out["cleaned_stray"] = cleaned[:20]
    print(json.dumps(out))
    return 0


def _git_wt(wt: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, timeout=120, check=False)


def cmd_commit(iter_n: int, slug: str) -> int:
    """Stage + commit whatever the writer left in its worktree (decoupled commit).

    The local model reliably WRITES code but routinely runs out of turns mid
    write-test loop before reaching its own ``git commit`` (observed 2026-06-08:
    cluster writer hit maxTurns=50 with tests still failing, never committed -> the
    whole 50-turn turn was discarded as writer_empty, zero incremental progress).
    Committing here instead preserves the work so the judge can evaluate it and the
    REVISE loop can continue on the committed worktree across rounds. Content is
    still authored by sddc-writer (it wrote the files); this only packages them onto
    the iter-N worktree branch, exactly as the writer's own commit would. Idempotent:
    a no-op when there is nothing uncommitted (e.g. the writer already committed).
    """
    if not _SLUG_RE.match(slug):
        return _fail(f"invalid module_slug {slug!r}")
    wt = _worktree_path(iter_n)
    if not wt.exists():
        return _fail(f"worktree {wt} does not exist")
    add = _git_wt(wt, "add", "-A")
    if add.returncode != 0:
        return _fail(f"git add failed: {(add.stdout + add.stderr).strip()[:300]}")
    # `git diff --cached --quiet` exits 0 when NOTHING is staged, 1 when there are
    # staged changes - so rc 0 here means there is nothing to commit.
    if _git_wt(wt, "diff", "--cached", "--quiet").returncode == 0:
        head = _git_wt(wt, "rev-parse", "HEAD")
        print(json.dumps({"ok": True, "committed": False, "reason": "no_changes",
                          "head_sha": head.stdout.strip() if head.returncode == 0 else ""}))
        return 0
    c = _git_wt(wt, "commit", "-m", f"feat({slug}): implement per PLAN.md")
    if c.returncode != 0:
        return _fail(f"git commit failed: {(c.stdout + c.stderr).strip()[:300]}")
    head = _git_wt(wt, "rev-parse", "HEAD")
    print(json.dumps({"ok": True, "committed": True, "head_sha": head.stdout.strip()}))
    return 0


def cmd_remove(iter_n: int) -> int:
    wt = _worktree_path(iter_n)
    r = _git("worktree", "remove", "--force", str(wt))
    # `remove` of an absent worktree is non-fatal (idempotent cleanup).
    ok = r.returncode == 0 or "is not a working tree" in (r.stdout + r.stderr).lower()
    if not ok:
        return _fail(f"git worktree remove failed: {(r.stdout + r.stderr).strip()[:400]}")
    print(json.dumps({"ok": True, "worktree_path": str(wt), "removed": True}))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        return _fail("usage: worktree_mgr.py {add <iterN> <slug>|remove <iterN>}")
    action = argv[1]
    iter_n = _parse_iter(argv[2])
    if iter_n is None:
        return _fail(f"iter must be a positive integer, got {argv[2]!r}")
    if action == "add":
        if len(argv) != 4:
            return _fail("usage: worktree_mgr.py add <iterN> <slug>")
        return cmd_add(iter_n, argv[3])
    if action == "commit":
        if len(argv) != 4:
            return _fail("usage: worktree_mgr.py commit <iterN> <slug>")
        return cmd_commit(iter_n, argv[3])
    if action == "remove":
        return cmd_remove(iter_n)
    return _fail(f"unknown action {action!r}")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
