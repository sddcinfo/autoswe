"""Operator lifecycle/status Click commands (start/stop/restart/status/pause/
resume/logs/serve/attach/verdicts/journey/rules-review). Thin wrappers over
``core.py``; service control via ``systemctl --user``."""
from __future__ import annotations

import subprocess

import click

from . import core
from .core import console
from .paths import REPO


@click.command()
def status() -> None:
    """Show the current state.json + parity progress + last verdict."""
    core.render_status()


@click.command()
@click.option("--hard", "-H", is_flag=True, help="HARD pause - deny every tool call immediately.")
def pause(hard: bool) -> None:
    """Pause the loop (soft by default; --hard for an incident stop)."""
    core.action_pause(hard=hard)


@click.command()
def resume() -> None:
    """Remove both PAUSE sentinels and let the loop continue."""
    core.action_resume()


def _refuse_if_config_env() -> None:
    """These commands control the LEGACY `autoswe` systemd unit. Refuse if a config run
    env is active (AUTOSWE_RUN_CONFIG set) so an operator in a config shell can't
    accidentally start/stop/restart the live Qwen service. Config runs are supervised
    (`autoswe run --config`), they have no systemd unit."""
    import os
    if os.environ.get("AUTOSWE_RUN_CONFIG"):
        console.print("[red]refusing: AUTOSWE_RUN_CONFIG is set (config-run shell). These commands "
                      "control the legacy `autoswe` unit; unset it to manage the legacy loop.[/]")
        raise SystemExit(2)


@click.command()
def start() -> None:
    """Start autoswe.service + the watchdog/meta-judge timers."""
    _refuse_if_config_env()
    rc = core.systemctl("start", "autoswe")
    if rc == 0:
        core.systemctl("start", "autoswe-watchdog.timer")
        core.systemctl("start", "autoswe-meta-judge.timer")
        console.print("[green]autoswe + watchdog + meta-judge timers started[/]")
    else:
        console.print(f"[red]systemctl start failed (rc={rc})[/]")
    raise SystemExit(rc)


@click.command()
def stop() -> None:
    """Stop autoswe.service + the watchdog/meta-judge timers."""
    _refuse_if_config_env()
    rc1 = core.systemctl("stop", "autoswe-watchdog.timer")
    rc2 = core.systemctl("stop", "autoswe-meta-judge.timer")
    rc3 = core.systemctl("stop", "autoswe")
    rc = max(rc1, rc2, rc3)
    console.print("[green]autoswe + timers stopped[/]" if rc == 0 else f"[red]systemctl stop had errors (worst rc={rc})[/]")
    raise SystemExit(rc)


@click.command()
def restart() -> None:
    """Restart autoswe.service."""
    _refuse_if_config_env()
    rc = core.systemctl("restart", "autoswe")
    console.print("[green]autoswe restarted[/]" if rc == 0 else f"[red]systemctl restart failed (rc={rc})[/]")
    raise SystemExit(rc)


@click.command()
def logs() -> None:
    """Tail journalctl for autoswe (-f)."""
    raise SystemExit(
        subprocess.run(["journalctl", "--user", "-u", "autoswe", "-f", "-n", "50"], check=False).returncode
    )


@click.command()
def attach() -> None:
    """Create-if-missing then attach to the autoswe monitoring tmux session."""
    core.action_attach()  # execs tmux; never returns


@click.command("watch-agent")
def watch_agent() -> None:
    """Live-tail whichever Workflow agent transcript is currently active (on-demand
    drill-down - the loop's 2-pane layout no longer shows this always-on)."""
    import os

    script = REPO / "scripts" / "watch_active.py"
    if not script.exists():
        console.print(f"[red]watch_active.py not found at {script}[/]")
        raise SystemExit(1)
    os.execvp("python3", ["python3", str(script)])  # never returns


@click.command()
def verdicts() -> None:
    """Show the recent verdicts (last 10)."""
    core.action_verdicts()


@click.command()
def journey() -> None:
    """Show the latest journey entry."""
    core.action_journey()


@click.command("rules-review")
def rules_review() -> None:
    """Show pending rule-refinement proposals."""
    core.action_rules_review()


@click.command()
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def serve(args: tuple[str, ...]) -> None:
    """Launch the journey HTTP server (foreground; default :8765). Passes through --bind/--port."""
    script = REPO / "scripts" / "journey_server.py"
    if not script.exists():
        console.print(f"[red]journey_server.py not found at {script}[/]")
        raise SystemExit(1)
    console.print(
        "[green]Launching journey HTTP server.[/] Default URL: [bold]http://localhost:8765/[/] "
        "(or http://<gb10-lan-ip>:8765/ from another machine).\n"
    )
    raise SystemExit(subprocess.run(["python3", str(script), *args], check=False).returncode)
