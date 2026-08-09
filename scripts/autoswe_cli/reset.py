"""`autoswe reset-epoch` - start a clean rebuild epoch (codified, safety-gated).

Archives the previous epoch (reversible) and resets the loop to a fresh start:
  1. QUIESCE - stop all autoswe units + confirm no live loop/tmux/sandbox PIDs.
  2. ARCHIVE - ~/sddc → ~/sddc.archive-<stamp>; move runtime past-run artifacts aside
     (keep the toolchain cache, baselines, fixtures); rotate iter-indexed stores
     (docs/journey, the transcript slug) so old/new evidence never co-mingle.
  3. FRESH ~/sddc - rebuild at the bootstrap skeleton via a `.fresh` clone (all git
     surgery on the clone, never on ~/sddc → sidesteps the live-repo guard + never
     `git reset`s the live tree; the archive is preserved intact).
  4. FRESH state.json - epoch bumped, iter MONOTONIC (no reuse), status UNINITIALIZED.
  5. RESET parity matrix - stale GREEN→RED, preserve n/a, set live/cli-surface dims to
     manual, empty the lock.

The dedicated-mode latch lives in state_dir() (outside runtime) and is NOT touched.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import click

from . import parity
from .baseline_capture import DIMENSION_CAPTURERS
from .core import console
from .paths import HOME, PARITY, RUNTIME, SDDC

BOOTSTRAP_REF_DEFAULT = "9a9b807"  # last bootstrap commit (skeleton + test scaffold, no domain impl)

# Runtime entries to PRESERVE across the epoch reset (infrastructure, not past-run state).
RUNTIME_KEEP = {"cache", "baselines", "sandbox-fixtures", "contract"}

# Empty scaffold dirs the loop's agents READ (must exist or a grep errors → turn
# exhaustion). Recreated after archiving so a fresh epoch has the expected layout.
SCAFFOLD_DIRS = ["priors/by-path", "worktrees", "transcripts", "archive",
                 "finalization", "sandbox-work", "recovery", "evidence"]

UNITS = [
    "autoswe.service", "autoswe-watchdog.timer", "autoswe-watchdog.service",
    "autoswe-meta-judge.timer", "autoswe-journey-synth.timer", "autoswe-journey-synth.service",
    "autoswe-synth-bridge.path", "autoswe-synth-bridge.service",
    "autoswe-monitor.timer", "autoswe-monitor.service",
]
# Live processes that must NOT be running before we move state.
PID_PATTERNS = ["autosre claude", "tmux.*autoswe", "sandbox-bwrap", "bwrap"]


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, check=False, **kw)


def _quiesce() -> list[str]:
    """Stop units + return a list of still-live PID descriptions (empty = quiesced)."""
    for u in UNITS:
        _run(["systemctl", "--user", "stop", u])
    live: list[str] = []
    ps = _run(["ps", "-eo", "pid,args"]).stdout
    import re
    for pat in PID_PATTERNS:
        rx = re.compile(pat)
        for line in ps.splitlines():
            # skip our own reset process + grep-likes
            if "reset-epoch" in line or "ps -eo" in line:
                continue
            if rx.search(line):
                live.append(line.strip()[:100])
    return live


def _archive_runtime(stamp: str) -> Path:
    dest = RUNTIME.parent / f"runtime.archive-{stamp}"
    dest.mkdir(parents=True, exist_ok=True)
    for child in sorted(RUNTIME.iterdir()):
        if child.name in RUNTIME_KEEP:
            continue
        shutil.move(str(child), str(dest / child.name))
    return dest


def _rotate_iter_stores(stamp: str, repo: Path) -> None:
    arch = HOME / ".autoswe" / "rebuild" / f"epoch-archive-{stamp}"
    arch.mkdir(parents=True, exist_ok=True)
    # repo-side journey entries
    jdir = repo / "docs" / "journey"
    if jdir.exists():
        moved = arch / "journey"
        moved.mkdir(exist_ok=True)
        for f in jdir.glob("iter-*.md"):
            shutil.move(str(f), str(moved / f.name))
    # the loop's transcript slug dir
    slug = HOME / ".claude" / "projects" / str(repo.resolve()).replace("/", "-")
    if slug.exists():
        shutil.move(str(slug), str(arch / slug.name))


def _fresh_sddc(stamp: str, bootstrap_ref: str) -> None:
    archive = HOME / f"sddc.archive-{stamp}"
    shutil.move(str(SDDC), str(archive))
    fresh = HOME / "sddc.fresh"
    if fresh.exists():
        shutil.rmtree(fresh)
    # Clone the archive, then do ALL surgery on the clone (never on ~/sddc).
    r = _run(["git", "clone", "--quiet", str(archive), str(fresh)])
    if r.returncode != 0:
        raise click.ClickException(f"git clone failed: {r.stderr}")
    _run(["git", "-C", str(fresh), "checkout", "--quiet", bootstrap_ref])
    _run(["git", "-C", str(fresh), "checkout", "--quiet", "-B", "dev", bootstrap_ref])
    # drop iter-* branches, the pre-reset tag, and the origin remote (it points at the archive)
    branches = _run(["git", "-C", str(fresh), "branch", "--format=%(refname:short)"]).stdout.split()
    for b in branches:
        if b != "dev":
            _run(["git", "-C", str(fresh), "branch", "-D", b])
    for tag in _run(["git", "-C", str(fresh), "tag"]).stdout.split():
        _run(["git", "-C", str(fresh), "tag", "-d", tag])
    _run(["git", "-C", str(fresh), "remote", "remove", "origin"])
    shutil.move(str(fresh), str(SDDC))


def _fresh_state(epoch: int, iter_n: int) -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    state = {
        "version": 1,
        "epoch": epoch,
        "iter": iter_n,
        "status": "UNINITIALIZED",
        "module": None,
        "current_vertex": "SELECT_MODULE",
        "revision_count": 0,
        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "history": [],
    }
    (RUNTIME / "state.json").write_text(json.dumps(state, indent=2) + "\n")
    for sentinel in ("PAUSE", "PAUSE_HARD"):
        p = RUNTIME / sentinel
        if p.exists():
            p.unlink()


def _reset_parity() -> tuple[int, int]:
    """Flip stale GREEN→RED, set live/cli-surface dims to manual, empty the lock.
    Returns (greens_flipped, dims_set_manual)."""
    greens = [(m, d) for m, d, st in parity.iter_cells(PARITY) if st == parity.GREEN]
    for m, d in greens:
        parity.set_scalar_cell(PARITY, m, d, parity.RED)
    manual = 0
    for m, d, st in parity.iter_cells(PARITY):
        if d in parity.DEFAULT_MANUAL_DIMENSIONS and d in DIMENSION_CAPTURERS and st == parity.RED:
            if parity.set_scalar_cell(PARITY, m, d, '{status: "manual"}'):
                manual += 1
        elif d in ("api-contract", "migration-safety") and st == parity.RED:
            if parity.set_scalar_cell(PARITY, m, d, '{status: "manual"}'):
                manual += 1
    parity.write_lock(PARITY, signed_by="", signed_at="", baseline_sha256="")
    return len(greens), manual


@click.command("reset-epoch")
@click.option("--yes", is_flag=True, help="Required - confirm this destructive (archived) reset.")
@click.option("--bootstrap-ref", default=BOOTSTRAP_REF_DEFAULT, show_default=True,
              help="The ~/sddc commit to reset the fresh tree to.")
def reset_epoch(yes: bool, bootstrap_ref: str) -> None:
    """Archive the current epoch and start a clean one (quiesce → archive → fresh → reset)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if not yes:
        console.print("[yellow]reset-epoch[/] will (reversibly) archive ~/sddc + runtime state and start fresh.")
        console.print(f"  archive stamp: {stamp}; bootstrap ref: {bootstrap_ref}")
        console.print("Re-run with [bold]--yes[/] to proceed.")
        raise SystemExit(2)
    if (HOME / f"sddc.archive-{stamp}").exists():
        raise click.ClickException(f"archive ~/sddc.archive-{stamp} already exists - aborting")

    console.print("[cyan]1/5 quiesce[/] - stopping units + checking for live processes…")
    live = _quiesce()
    if live:
        console.print("[red]ABORT: live processes still running (quiesce incomplete):[/]")
        for L in live:
            console.print(f"  {L}")
        raise SystemExit(1)

    # epoch + monotonic iter from the current state (before we overwrite it)
    try:
        cur = json.loads((RUNTIME / "state.json").read_text())
    except (OSError, json.JSONDecodeError):
        cur = {}
    new_epoch = int(cur.get("epoch", 0)) + 1
    iter_n = int(cur.get("iter", 0))  # keep monotonic - loop uses iter+1 for the next run

    # Preserve the CLOSING epoch's journey site before its content is overwritten
    # by the next epoch's synth. This is the only moment the old epoch's content
    # still exists; the snapshot is immutable and kept forever. Never blocks reset.
    old_epoch = int(cur.get("epoch", 0))
    if old_epoch >= 1:
        try:
            from journey_synth import snapshot as _snap
            console.print(f"[cyan]snapshot[/] - freezing closing epoch {old_epoch}…")
            _snap.freeze(f"epoch-{old_epoch}-{stamp}")
        except Exception as e:  # noqa: BLE001 - snapshot is best-effort, reset must proceed
            console.print(f"[yellow]snapshot of epoch {old_epoch} skipped: {e}[/]")

    console.print("[cyan]2/5 archive[/] - runtime past-run artifacts + iter-indexed stores…")
    rt_arch = _archive_runtime(stamp)
    _rotate_iter_stores(stamp, PARITY.parent.parent)

    console.print(f"[cyan]3/5 fresh ~/sddc[/] - rebuild at {bootstrap_ref}…")
    _fresh_sddc(stamp, bootstrap_ref)

    console.print(f"[cyan]4/5 fresh state[/] - epoch {new_epoch}, iter {iter_n} (monotonic)…")
    _fresh_state(new_epoch, iter_n)
    for d in SCAFFOLD_DIRS:  # recreate empty read-expected dirs (else agent greps error)
        (RUNTIME / d).mkdir(parents=True, exist_ok=True)

    console.print("[cyan]5/5 reset parity matrix[/] - GREEN→RED, n/a preserved, live dims→manual…")
    greens, manual = _reset_parity()

    console.print(
        f"\n[green]epoch {new_epoch} ready[/] - archived to ~/sddc.archive-{stamp} + {rt_arch.name}. "
        f"parity: {greens} GREEN→RED, {manual} dims→manual, lock cleared. "
        f"Next: `autoswe baseline-capture` → `autoswe enable-autonomous` (V3)."
    )
