"""The `autoswe` Click group. No subcommand → interactive TUI (preserves the old
default). Mirrors the autosre CLI conventions (group + lazy imports in bodies)."""
from __future__ import annotations

import click

from . import __version__


@click.group(invoke_without_command=True)
@click.version_option(version=__version__)
@click.pass_context
def cli(ctx: click.Context) -> None:
    """autoswe - operator interface for the autonomous Go-rewrite loop."""
    if ctx.invoked_subcommand is None:
        from .tui import run_tui

        run_tui()


@cli.command()
def tui() -> None:
    """Open the interactive operator TUI."""
    from .tui import run_tui

    run_tui()


from .gating import baseline_capture_cmd, enable_autonomous_cmd, lock_check_cmd  # noqa: E402
from .images import images  # noqa: E402
from .journey import journey_synth  # noqa: E402
from .lease import lease_ready_cmd  # noqa: E402
from .loop import run  # noqa: E402
from .reset import reset_epoch  # noqa: E402
from .ops import (  # noqa: E402
    attach,
    journey,
    logs,
    pause,
    restart,
    resume,
    rules_review,
    serve,
    start,
    status,
    stop,
    verdicts,
    watch_agent,
)
from .sandbox import sandbox  # noqa: E402
from .state import (  # noqa: E402
    judge_status,
    plan_status,
    select_module,
    state_merge,
    state_read,
    verify_cells,
    write_status,
)
from .units import install_units_cmd  # noqa: E402
from .runs import parity_flip_cmd, preflight_cmd, runs_group  # noqa: E402

for _cmd in (
    status, pause, resume, start, stop, restart, logs, serve,
    attach, verdicts, journey, rules_review, run, sandbox, journey_synth,
    baseline_capture_cmd, enable_autonomous_cmd, lock_check_cmd, reset_epoch,
    watch_agent, state_read, state_merge, select_module, install_units_cmd,
    plan_status, write_status, judge_status, verify_cells,
    preflight_cmd, runs_group, parity_flip_cmd, images, lease_ready_cmd,
):
    cli.add_command(_cmd)
