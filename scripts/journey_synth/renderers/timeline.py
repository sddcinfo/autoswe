"""timeline.md - chronological log of significant events across the run."""
from __future__ import annotations

from datetime import datetime, timezone

from journey_synth.models import GitCommit, Iter, LivenessRestart, WedgeEvent


def _ts_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def render(
    iters: list[Iter],
    all_wedges: list[WedgeEvent],
    all_restarts: list[LivenessRestart],
    all_commits: list[GitCommit],
) -> str:
    events: list[tuple[str, str, str]] = []  # (iso, event_type, description)

    for i in iters:
        if i.started_at:
            events.append((i.started_at, "iter-start", f"iter-{i.n} `{i.module or '?'}`"))
        if i.outcome and i.outcome != "IN_PROGRESS" and i.ended_at:
            events.append((i.ended_at, "iter-end", f"iter-{i.n} → {i.outcome}"))

    for w in all_wedges:
        events.append(
            (
                _ts_to_iso(w.ts),
                "wedge",
                f"{w.tool} × {w.occurrences} (hash {w.input_hash[:8]})",
            )
        )
    for r in all_restarts:
        events.append(
            (
                _ts_to_iso(r.ts),
                "watchdog-restart",
                f"heartbeat {r.heartbeat_age_seconds}s stale; iter={r.iter_n}",
            )
        )
    for c in all_commits:
        events.append(
            (c.ts_iso or "", "commit", f"`{c.sha}` {c.subject}")
        )

    events.sort(key=lambda e: e[0])

    lines = ["# autoswe - chronological timeline\n"]
    lines.append(f"_{len(events)} events_\n\n")
    lines.append("| iso ts | event | description |")
    lines.append("|--------|-------|-------------|")
    for iso, kind, desc in events:
        lines.append(f"| `{iso}` | {kind} | {desc} |")
    return "\n".join(lines) + "\n"
