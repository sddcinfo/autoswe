"""Shared status helpers + operator actions for the autoswe CLI.

Relocated verbatim (logic-preserving) from the original ``scripts/autoswe.py`` so
both the Click commands (``ops.py``) and the interactive TUI (``tui.py``) share one
implementation. New control-flow (loop/sandbox/journey) lives in sibling modules.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .paths import (
    PARITY,
    PAUSE,
    PAUSE_HARD,
    REPO,
    RULES_QUEUE,
    RUNTIME,
    STATE,
    TMUX_SESSION,
    VERDICTS,
    proxy_base,
)

console = Console()


def _state() -> dict:
    if not STATE.exists():
        return {"status": "UNINITIALIZED"}
    try:
        return json.loads(STATE.read_text())
    except json.JSONDecodeError as e:
        return {"error": f"state.json malformed: {e}"}


def _pause_status() -> str:
    if PAUSE_HARD.exists():
        return "[bold red]HARD PAUSED[/]"
    if PAUSE.exists():
        state = _state()
        if state.get("status") == "WEDGE_PAUSED":
            reason = state.get("wedge_reason", "wedge")
            return f"[bold red]WEDGE-PAUSED[/] - {reason}"
        try:
            sentinel_text = PAUSE.read_text().strip()
        except OSError:
            sentinel_text = ""
        if sentinel_text:
            return f"[bold yellow]SOFT PAUSED[/] - {sentinel_text[:80]}"
        return "[bold yellow]SOFT PAUSED[/]"
    return "[bold green]running[/]"


def _parity_counts() -> tuple[int, int, int]:
    """Return (green, red, total) cell counts. Cheap grep, not a YAML parse."""
    if not PARITY.exists():
        return (0, 0, 0)
    text = PARITY.read_text()
    green = text.count("GREEN")
    red = text.count("RED")
    return (green, red, green + red)


def _last_verdict() -> dict | None:
    if not VERDICTS.exists():
        return None
    try:
        lines = [ln for ln in VERDICTS.read_text().splitlines() if ln.strip()]
        if not lines:
            return None
        return json.loads(lines[-1])
    except (json.JSONDecodeError, OSError):
        return None


def _pending_refinements() -> list[dict]:
    if not RULES_QUEUE.exists():
        return []
    out = []
    for raw in RULES_QUEUE.read_text().splitlines():
        if not raw.strip():
            continue
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out


def _gpu_brief() -> str:
    try:
        r = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,memory.used,memory.free,temperature.gpu",
                "--format=csv,noheader",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        return r.stdout.strip() if r.returncode == 0 else "(nvidia-smi failed)"
    except (OSError, subprocess.TimeoutExpired):
        return "(nvidia-smi unavailable)"


def _proxy_health() -> str:
    try:
        import urllib.request

        with urllib.request.urlopen(f"{proxy_base()}/health", timeout=2) as resp:
            return resp.read().decode().strip()
    except Exception as e:  # noqa: BLE001
        return f"(proxy unreachable: {e})"


def render_status() -> None:
    state = _state()
    green, red, total = _parity_counts()
    pct = (100 * green // total) if total else 0

    t = Table(show_header=False, box=None, pad_edge=False)
    t.add_column(style="bold cyan", min_width=18)
    t.add_column()
    t.add_row("status", _pause_status())
    t.add_row("iter", str(state.get("iter", "?")))
    t.add_row("module", str(state.get("module", "-")))
    t.add_row("current_vertex", str(state.get("current_vertex", "-")))
    t.add_row("parity progress", f"{green}/{total} GREEN ({pct}%) - {red} RED remaining")
    last = state.get("last_heartbeat_unix")
    if last:
        age = int(time.time() - float(last))
        t.add_row("last heartbeat", f"{age}s ago")
    t.add_row("GPU", _gpu_brief())
    t.add_row("proxy :8011", _proxy_health())

    console.print(Panel(t, title="[bold]sddc-rebuild status[/]", border_style="cyan"))

    v = _last_verdict()
    if v:
        vp = Table(show_header=False, box=None, pad_edge=False)
        vp.add_column(style="bold magenta", min_width=18)
        vp.add_column()
        for k in ("iter", "module", "outcome"):
            if k in v:
                vp.add_row(k, str(v[k]))
        console.print(Panel(vp, title="[bold]last verdict[/]", border_style="magenta"))


def action_pause(hard: bool) -> None:
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    PAUSE.write_text(f"soft pause via autoswe at {time.time()}\n")
    if hard:
        PAUSE_HARD.write_text(f"HARD pause via autoswe at {time.time()}\n")
        console.print("[bold red]HARD PAUSED[/] - every tool call denies at next hook fire.")
    else:
        console.print("[bold yellow]SOFT PAUSED[/] - in-flight vertex finishes, next vertex blocks.")


def action_resume() -> None:
    removed = []
    for s in (PAUSE, PAUSE_HARD):
        if s.exists():
            s.unlink()
            removed.append(s.name)
    if removed:
        console.print(f"[bold green]resumed[/] (removed: {', '.join(removed)})")
        console.print("loop wakes within 60s from its next ScheduleWakeup tick.")
    else:
        console.print("nothing to resume - no pause sentinels present.")


def _ensure_tmux_session() -> None:
    """Create the autoswe monitoring tmux session if it doesn't exist (4-pane watch
    layout for the operator's `attach`)."""
    r = subprocess.run(
        ["tmux", "has-session", "-t", TMUX_SESSION],
        capture_output=True,
        check=False,
    )
    if r.returncode == 0:
        return

    subprocess.run(
        ["tmux", "new-session", "-d", "-s", TMUX_SESSION, "-x", "240", "-y", "60",
         f"python3 {REPO}/scripts/watch_active.py"],
        check=False,
    )
    subprocess.run(
        ["tmux", "split-window", "-h", "-t", f"{TMUX_SESSION}:0", "-l", "30%",
         f"watch -n5 'echo === STATE ===; cat {RUNTIME}/state.json; echo; "
         f"echo === PARITY ===; "
         f"R=$(grep -oE \"\\\"?(RED|red)\\\"?\" {PARITY} | wc -l); "
         f"G=$(grep -oE \"\\\"?(GREEN|green)\\\"?\" {PARITY} | wc -l); "
         f"T=$((R+G)); "
         f"if [ $T -gt 0 ]; then echo \"$G/$T GREEN ($((100*G/T))%) - $R RED\"; else echo no cells; fi'"],
        check=False,
    )
    subprocess.run(
        ["tmux", "split-window", "-v", "-t", f"{TMUX_SESSION}:0.1", "-l", "50%",
         "watch -n5 'echo === GPU ===; "
         "nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.free,temperature.gpu --format=csv,noheader; "
         f"echo; echo === Proxy ===; curl -s --max-time 2 {proxy_base()}/health; echo; "
         "echo; echo === Sentinels ===; "
         "ls ~/.autoswe/rebuild/runtime/PAUSE* 2>/dev/null && echo PAUSED || echo running'"],
        check=False,
    )
    subprocess.run(
        ["tmux", "split-window", "-v", "-t", f"{TMUX_SESSION}:0.0", "-l", "30%",
         f"touch {VERDICTS}; tail -F {VERDICTS}"],
        check=False,
    )


def action_attach() -> None:
    """Create-if-missing then attach to the autoswe monitoring tmux session."""
    _ensure_tmux_session()
    console.print(f"attaching to tmux session [bold]{TMUX_SESSION}[/]...")
    os.execvp("tmux", ["tmux", "attach", "-t", TMUX_SESSION])


def action_verdicts() -> None:
    if not VERDICTS.exists() or VERDICTS.stat().st_size == 0:
        console.print("[dim]no verdicts yet[/]")
        return
    lines = [ln for ln in VERDICTS.read_text().splitlines() if ln.strip()]
    t = Table(title="recent verdicts (last 10)", show_lines=False)
    t.add_column("iter", style="cyan")
    t.add_column("module")
    t.add_column("outcome", style="bold")
    for raw in lines[-10:]:
        try:
            v = json.loads(raw)
        except json.JSONDecodeError:
            continue
        outcome = str(v.get("outcome", "?"))
        color = {"ACCEPT": "green", "REVISE": "yellow", "REVERT": "red"}.get(outcome, "white")
        t.add_row(
            str(v.get("iter", "?")),
            str(v.get("module", "-")),
            Text(outcome, style=color),
        )
    console.print(t)


def action_journey() -> None:
    jdir = REPO / "docs" / "journey"
    if not jdir.exists():
        console.print("[dim]no journey directory yet[/]")
        return
    entries = sorted(jdir.glob("iter-*.md"))
    if not entries:
        console.print("[dim]no journey entries yet[/]")
        return
    latest = entries[-1]
    console.print(Panel(latest.read_text(), title=f"[bold]{latest.name}[/]", border_style="blue"))


def action_rules_review() -> None:
    pending = _pending_refinements()
    if not pending:
        console.print("[dim]no pending rule-refinement proposals[/]")
        return
    t = Table(title=f"{len(pending)} pending rule-refinement proposals", show_lines=True)
    t.add_column("iter", style="cyan", max_width=6)
    t.add_column("kind", style="bold")
    t.add_column("target", style="magenta", max_width=30)
    t.add_column("title")
    t.add_column("confidence", max_width=4)
    for p in pending[-20:]:
        kind = str(p.get("kind", "?"))
        color = {"additive": "green", "relaxation": "yellow", "removal": "red"}.get(kind, "white")
        t.add_row(
            str(p.get("iter", "?")),
            Text(kind, style=color),
            str(p.get("target", "-")),
            str(p.get("title", "-")),
            str(p.get("self_assessment_confidence", "?")),
        )
    console.print(t)
    console.print(
        "\n[dim]additive proposals auto-apply after 3 consistent iters; "
        "relaxation/removal require explicit operator approval.[/]"
    )


def systemctl(*args: str) -> int:
    return subprocess.run(["systemctl", "--user", *args], check=False).returncode
