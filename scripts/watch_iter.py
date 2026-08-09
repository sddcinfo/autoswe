#!/usr/bin/env python3
"""Bounded progress watcher for a live autoswe run (operator validation aid).

Samples the durable run signals every INTERVAL seconds for a fixed WINDOW, then
exits (NOT an unbounded daemon): the current state vertex, the distinct Workflow
agent labels seen this run (so you can watch PLAN -> plan-status -> WRITE ->
write-status -> JUDGE -> judge-verdict flow through the new decoupled pipeline),
and any new verdicts. Purpose: confirm the decoupled heavy-agent pipeline runs an
iteration end-to-end without an agent_crash.

Usage: python3 scripts/watch_iter.py [window_seconds] [interval_seconds]
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

RT = Path.home() / ".autoswe" / "rebuild" / "runtime"
# Claude Code names a session's projects dir after its cwd, with every
# non-alphanumeric char replaced by '-'. Derive it from this repo's path
# (scripts/ lives at the repo root) so the watcher works from any checkout
# location and never hardcodes an operator-specific home (no identity leak).
_REPO_ROOT = Path(__file__).resolve().parent.parent
PROJ = Path.home() / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(_REPO_ROOT))


def _newest_journal() -> Path | None:
    cands = sorted(PROJ.glob("*/subagents/workflows/wf_*/journal.jsonl"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0] if cands else None


def _labels(journal: Path) -> list[str]:
    """Distinct agent labels in order of first appearance (from the started events)."""
    seen: list[str] = []
    try:
        for raw in journal.read_text().splitlines():
            if not raw.strip():
                continue
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            lbl = ev.get("label") or ev.get("key", "")[:24]
            if lbl and lbl not in seen:
                seen.append(lbl)
    except OSError:
        pass
    return seen


def _state() -> dict:
    try:
        return json.loads((RT / "state.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _verdict_count() -> int:
    try:
        return sum(1 for ln in (RT / "verdicts.jsonl").read_text().splitlines() if ln.strip())
    except OSError:
        return 0


def main() -> int:
    window = int(sys.argv[1]) if len(sys.argv) > 1 else 1500
    interval = int(sys.argv[2]) if len(sys.argv) > 2 else 90
    start = time.monotonic()
    base_verdicts = _verdict_count()
    last_labels: list[str] = []
    print(f"watch start: window={window}s interval={interval}s base_verdicts={base_verdicts}", flush=True)
    while time.monotonic() - start < window:
        s = _state()
        j = _newest_journal()
        labels = _labels(j) if j else []
        new_labels = [x for x in labels if x not in last_labels]
        last_labels = labels
        vc = _verdict_count()
        ts = time.strftime("%H:%M:%SZ", time.gmtime())
        wf = j.parent.name if j else "-"
        print(f"[{ts}] vertex={s.get('current_vertex')} iter={s.get('iter')} "
              f"module={s.get('module')} status={s.get('status')} verdicts={vc} wf={wf}",
              flush=True)
        if new_labels:
            print(f"          +agents: {', '.join(new_labels)}", flush=True)
        if vc > base_verdicts:
            try:
                last = [ln for ln in (RT / "verdicts.jsonl").read_text().splitlines() if ln.strip()][-1]
                print(f"          NEW VERDICT: {last}", flush=True)
            except OSError:
                pass
            base_verdicts = vc
        for sentinel in ("PAUSE_HARD", "PAUSE"):
            if (RT / sentinel).exists():
                print(f"          !! {sentinel} present: {(RT / sentinel).read_text()[:120]}", flush=True)
        time.sleep(interval)
    print("watch done", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
