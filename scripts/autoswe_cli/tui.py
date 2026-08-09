"""The interactive rich-based operator TUI (default when `autoswe` is run with no
subcommand). Logic-preserving move of the menu loop from the original autoswe.py."""
from __future__ import annotations

import time

from rich.prompt import Prompt

from . import core
from .core import console

MENU = """
[bold cyan]s[/] status        [bold cyan]p[/] pause       [bold cyan]P[/] pause HARD
[bold cyan]r[/] resume        [bold cyan]a[/] attach tmux
[bold cyan]v[/] verdicts      [bold cyan]j[/] journey     [bold cyan]R[/] rules review
[bold cyan]q[/] quit

[dim]CLI: autoswe {run|start|stop|restart|status|pause|resume|journey-synth|sandbox|serve|logs} for non-interactive control[/]
"""


def run_tui() -> None:
    while True:
        console.clear()
        console.rule(f"[bold]sddc-rebuild operator TUI[/]   {time.strftime('%H:%M:%S')}")
        core.render_status()
        console.print(MENU)
        try:
            choice = Prompt.ask("> ", default="s").strip()
        except (KeyboardInterrupt, EOFError):
            return

        if choice == "q":
            return
        if choice == "s":
            input("\npress Enter to refresh...")
            continue
        if choice == "p":
            core.action_pause(hard=False)
        elif choice == "P":
            core.action_pause(hard=True)
        elif choice == "r":
            core.action_resume()
        elif choice == "a":
            core.action_attach()  # never returns
        elif choice == "v":
            core.action_verdicts()
        elif choice == "j":
            core.action_journey()
        elif choice == "R":
            core.action_rules_review()
        else:
            console.print(f"[red]unknown choice: {choice!r}[/]")
        input("\npress Enter to continue...")
