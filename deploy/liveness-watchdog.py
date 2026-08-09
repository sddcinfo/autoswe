#!/usr/bin/env python3
"""Liveness watchdog - PHASE-AWARE restart of autoswe.service (plan S1).

The Workflow loop blocks on ``await agent(...)`` while a subagent works, so the
main thread fires no tool calls and the global ``heartbeat.py`` can go stale
during a legitimately long vertex (e.g. a 5-15 min bwrap judge run). A flat
heartbeat-age trigger would false-restart good work. Instead we bound each
vertex by a per-vertex max duration using ``state.json.vertex_started_unix``
(written at every checkpoint): a vertex that exceeds its budget means the
in-flight agent is wedged → restart; the service respawns and the loop
re-enters via state.json (finalization vertices replay their journal).

Runs on a 5-min systemd timer. Honors PAUSE/PAUSE_HARD and AUTOSWE_RUNTIME_ROOT
(shadow-HOME isolation). Falls back to heartbeat-staleness when state lacks
``vertex_started_unix`` (pre-cutover prose loop).
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

_RUNTIME_DEFAULT = Path.home() / ".autoswe" / "rebuild" / "runtime"
RUNTIME = Path(os.environ.get("AUTOSWE_RUNTIME_ROOT", str(_RUNTIME_DEFAULT)))
# Only the legacy autonomous run (canonical runtime + the `autoswe` systemd unit) may
# escalate to `systemctl --user restart autoswe`. A config/supervised run shares no
# unit, so restarting it here would bounce the live Qwen service.
IS_LEGACY_AUTONOMOUS = RUNTIME.resolve() == _RUNTIME_DEFAULT.resolve()
STATE = RUNTIME / "state.json"
HEARTBEAT = RUNTIME / "state-heartbeat.json"
PAUSE = RUNTIME / "PAUSE"
PAUSE_HARD = RUNTIME / "PAUSE_HARD"
RESTARTS_LOG = RUNTIME / "liveness-restarts.jsonl"

# Per-vertex max duration (seconds). Mirrors VERTEX_BUDGET in the Workflow
# script (.claude/workflows/rebuild-iteration-loop.js) - keep in sync.
VERTEX_BUDGET = {
    "SELECT_MODULE": 120, "PLAN": 600, "PLAN_REVIEW": 300, "WRITE": 600,
    "JUDGE": 1200, "ACCEPT": 900, "REVERT": 300, "RETRO": 300,
}
DEFAULT_VERTEX_BUDGET = 1200
# Fallback flat staleness for pre-cutover state (no vertex_started_unix).
STALE_SECONDS = 900.0

# Self-bounding restart cap. The watchdog is the OTHER actor that can spawn a heavy
# orchestrator (via `systemctl restart`). Its own restart bound must NOT depend on the
# wrapper having written PAUSE_HARD (that write can fail on a full/RO disk, which is
# exactly when a runaway is most dangerous). So the watchdog counts its OWN recent
# restarts from RESTARTS_LOG and refuses past the cap - refusing-to-restart is itself
# fail-closed (it needs no sentinel file to hold). Same daily ceiling as the wrapper.
RESTART_WINDOW_S = 24 * 60 * 60
try:
    MAX_RESTARTS = max(1, int(os.environ.get("AUTOSWE_MAX_RELAUNCHES", "24")))
except ValueError:
    MAX_RESTARTS = 24


def _parse_ts(line: str) -> float | None:
    """Strictly parse one restart-log line to a finite epoch second, else None (corruption).
    Strict on purpose (see the wrapper's _parse_ts): a value that parses but is not a finite
    real number (bool, string, null, NaN, +-inf) is corruption, not data, and must fail
    closed - `false`->0.0 and `NaN`->nan would otherwise silently under-count."""
    try:
        raw = json.loads(line)["ts"]
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    ts = float(raw)
    return ts if math.isfinite(ts) else None


def _recent_restart_count(now: float) -> int:
    """Restarts recorded in RESTARTS_LOG within the rolling window. Fail-CLOSED: an absent
    log is a legitimate 0, but a present log that is unreadable or has ANY malformed/schema-
    invalid line returns a huge count so the watchdog refuses to restart rather than
    under-counting."""
    if not RESTARTS_LOG.exists():
        return 0
    try:
        text = RESTARTS_LOG.read_text()
    except OSError:
        return 1 << 30
    cutoff = now - RESTART_WINDOW_S
    n = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        ts = _parse_ts(line)
        if ts is None:
            return 1 << 30
        if ts >= cutoff:
            n += 1
    return n


# Terminal/done statuses: the loop is finished (or unrecoverably broken), so its
# heartbeat is SUPPOSED to be stale. Restarting would just respawn a session that
# re-detects the same state and self-exits, fighting the wrapper's self-stop.
DONE_STATUSES = {"COMPLETE", "UNLOCKED", "CONFIG_ERROR", "SUBSTRATE_BROKEN"}


def _should_restart(state: dict, hb_doc: dict, now: float) -> tuple[bool, str]:
    """Pure decision: should the loop be restarted? Returns (bool, reason)."""
    status = str(state.get("status") or "").upper()
    if status in DONE_STATUSES:
        return False, f"status {status} - loop finished, not restarting"
    vertex = state.get("current_vertex")
    vsu = state.get("vertex_started_unix")
    if isinstance(vsu, (int, float)) and isinstance(vertex, str):
        budget = VERTEX_BUDGET.get(vertex, DEFAULT_VERTEX_BUDGET)
        age = now - vsu
        if age > budget:
            return True, (
                f"vertex {vertex} ran {int(age)}s > budget {budget}s - "
                "in-flight agent wedged; restarting"
            )
        return False, ""
    # Fallback: heartbeat staleness (prose loop / no vertex timing yet).
    hb = hb_doc.get("last_heartbeat_unix")
    if not isinstance(hb, (int, float)):
        return False, ""
    age = now - hb
    if age > STALE_SECONDS:
        return True, f"heartbeat {int(age)}s stale (>{int(STALE_SECONDS)}s); restarting"
    return False, ""


def _read_json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def main() -> int:
    if PAUSE.exists() or PAUSE_HARD.exists():
        return 0  # operator paused - don't fight it
    state = _read_json(STATE)
    hb_doc = _read_json(HEARTBEAT)
    if not state and not hb_doc:
        return 0  # loop hasn't started

    now = time.time()
    restart, reason = _should_restart(state, hb_doc, now)
    if not restart:
        return 0

    # SELF-BOUNDING: refuse to restart once this watchdog has already done MAX_RESTARTS in
    # the rolling window. This is the runaway backstop that does NOT depend on the wrapper's
    # PAUSE_HARD write succeeding - a refusal needs no sentinel. We also best-effort write
    # PAUSE_HARD so the operator sees why, but the bound holds even if that write fails.
    if IS_LEGACY_AUTONOMOUS and _recent_restart_count(now) >= MAX_RESTARTS:
        msg = (f"liveness watchdog: {MAX_RESTARTS} restarts within {RESTART_WINDOW_S}s - "
               "refusing further restarts (storm backstop). Operator must intervene.")
        print(msg, file=sys.stderr)
        try:
            PAUSE_HARD.write_text("liveness watchdog restart cap reached\n")
        except OSError:
            pass
        return 0

    print(f"liveness watchdog: {reason}", file=sys.stderr)
    if not IS_LEGACY_AUTONOMOUS:
        # Config/supervised run: never touch the live `autoswe` unit. The operator (or
        # the wrapper's own liveness loop) handles a stalled supervised run.
        print("liveness watchdog: non-legacy runtime - not restarting any systemd unit", file=sys.stderr)
        return 0

    # Record the restart BEFORE issuing it, fail-CLOSED with fsync: if we cannot durably
    # record this restart we must NOT issue it, else the self-bounding count under-reports
    # and the cap can never fire (the runaway path). Recording first also means the count
    # includes restarts that then fail, which only tightens the bound.
    try:
        RESTARTS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with RESTARTS_LOG.open("a") as fh:
            fh.write(json.dumps({
                "ts": now, "iter": state.get("iter"), "status": state.get("status"),
                "module": state.get("module"), "vertex": state.get("current_vertex"),
                "reason": reason,
            }) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        print(f"liveness watchdog: cannot record restart ({exc}) - refusing to restart "
              "(fail closed).", file=sys.stderr)
        return 1
    try:
        subprocess.run(["systemctl", "--user", "restart", "autoswe"], check=False, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"restart failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
