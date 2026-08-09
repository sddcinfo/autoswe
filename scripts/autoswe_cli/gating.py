"""Seeding/gating Click commands: baseline-capture, enable-autonomous, lock-check."""
from __future__ import annotations

import getpass
import os

import click

from .core import console
from .paths import PARITY


@click.command("baseline-capture")
def baseline_capture_cmd() -> None:
    """Capture frozen Python ground-truth baselines for the parity dimensions."""
    from .baseline_capture import BASELINES, capture

    m = capture(PARITY)
    arts = sum(len(v["artifacts"]) for v in m["modules"].values())
    skips = sum(len(v["skips"]) for v in m["modules"].values())
    console.print(
        f"[green]baseline-capture[/]: {arts} artifacts, {skips} deliberate skips "
        f"across {len(m['modules'])} modules → {BASELINES}/manifest.json"
    )


@click.command("enable-autonomous")
@click.option("--signed-by", default=None, help="Operator identity recorded in the lock (default: $USER).")
def enable_autonomous_cmd(signed_by: str | None) -> None:
    """Validate + sign the parity-matrix lock - the gate the loop checks before iterating."""
    from . import parity_lock

    who = signed_by or os.environ.get("USER") or getpass.getuser()
    try:
        lock = parity_lock.sign(PARITY, who)
    except ValueError as e:
        console.print(f"[red]cannot enable autonomous mode:[/]\n  {e}")
        raise SystemExit(1)
    console.print(
        f"[green]autonomous mode ENABLED[/] - matrix locked "
        f"(signed_by={lock['signed_by']}, sha={lock['baseline_sha256'][:12]}…)"
    )


@click.command("lock-check")
def lock_check_cmd() -> None:
    """Verify the matrix is locked + consistent with baselines (exit 0 ok / 1 not)."""
    from . import parity_lock

    ok, msg = parity_lock.check(PARITY)
    console.print((f"[green]lock-check OK[/] - {msg}") if ok else (f"[red]lock-check FAIL[/] - {msg}"))
    raise SystemExit(0 if ok else 1)
