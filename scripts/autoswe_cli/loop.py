"""`autoswe run` - the systemd ExecStart loop wrapper (port of deploy/run-autoswe.sh).

Activates mise from ~/sddcinfo, loads the age-encrypted creds, writes the Workflow
path config, renders the iter prompt, then launches `autosre claude` INSIDE a tmux
session the operator can attach to (`tmux attach -t autoswe`). Blocks via
`tmux wait-for` until `autosre claude` exits, then tears down + returns so systemd
(Restart=always) respawns a fresh session. SIGTERM runs cleanup before exit so
systemd sees a clean stop within TimeoutStopSec.

tmux layout (3 panes - restores the transcript pane dropped from the 2-pane version,
per the Observability requirement):
  A (left)        autosre claude - orchestrator running the Workflow (subagents stream here)
  B (top-right)   watch_active.py - live tail of whichever subagent transcript is newest
  C (bot-right)   product-pane.py - ~/sddc commits + iter history + parity progress
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import click

from .paths import HOME, PAUSE_HARD, REPO, RUNTIME, SDDC, WORKFLOW_SCRIPT
from .runctx import RunContext

# These module globals are set authoritatively from the resolved RunContext at the
# top of run() (a fresh process). They default to the legacy/paths values so the
# helper functions keep working if imported standalone.
_CTX: RunContext | None = None
_IS_LEGACY = True
# For a direct `claude` (anthropic) launch we mint our OWN per-run --settings file and
# use it as the reaper key (the autosre wrapper mints one for the legacy path; a direct
# launch would otherwise have no run-scoped key to reap subagents by).
_LAUNCH_SETTINGS: str | None = None
SESS = "autoswe"
PROMPT_FILE = REPO / ".autoswe" / "scenarios" / "iter-prompt.md"
PRODUCT_PANE = REPO / "deploy" / "product-pane.py"
# Launch command for the orchestrator session. Legacy routes to the local Qwen proxy
# via `autosre claude`; a config run with anthropic roles launches the real `claude`.
_LAUNCH = ["autosre", "claude"]
# Pod mode (AUTOSWE_POD=1): run the orchestrator headless as a process-group leader
# instead of inside a tmux session, so autoswe can run as a k3s Deployment. The
# host/tmux path is unchanged. _POD_PROC holds the launched session so liveness can
# poll the PID and teardown can subtree-kill the group on SIGTERM/scale-down.
_POD = os.environ.get("AUTOSWE_POD") == "1"
_POD_PROC: subprocess.Popen | None = None
# The orchestrator runs claude INTERACTIVELY (so the live /workflows tree renders in
# pane A for `tmux attach`); it does not self-exit. It touches SENTINEL as its final
# action when the Workflow returns, and the wrapper polls for that to tear down +
# respawn. MAX_RUN is a fallback cap if the model ever forgets the sentinel.
SENTINEL = RUNTIME / ".workflow-done"
MAX_RUN_SECONDS = 3 * 60 * 60
# A single orchestrator session that produces NO progress (no sentinel, and no
# state write / verdict / orchestrator-message / agent-transcript growth) for this
# long is hung - most often the local Qwen orchestrator emitting the word "Workflow"
# as text and ending its turn WITHOUT invoking the Workflow tool (observed 2026-06-08:
# interactive claude then sits idle forever and the wrapper waited the full 3h). The
# watchdog kills it and relaunches a fresh session; a working orchestrator shows
# progress (an active agent's transcript grows continuously) well inside this window.
LIVENESS_TIMEOUT = 360
# Workflow exit kinds that mean "stop the loop" (vs relaunch for another cycle).
TERMINAL_EXITS = ('"COMPLETE"', '"PAUSE_HARD"', '"UNLOCKED"', '"CONFIG_ERROR"', '"SUBSTRATE_BROKEN"', '"SOURCE_INDEX_STALE"')
# Of those, the ones that are DONE/broken and must NOT be auto-restarted by
# systemd: respawning won't help (the matrix is green, or the config/substrate is
# broken). The wrapper exits DONE_EXIT_CODE on these, and autoswe.service sets
# RestartPreventExitStatus to it, so the service goes inactive and stays there.
# PAUSE_HARD is deliberately excluded: it respawns so the operator can clear the
# sentinel and resume without a manual start.
STOP_TERMINALS = ('"COMPLETE"', '"UNLOCKED"', '"CONFIG_ERROR"', '"SUBSTRATE_BROKEN"', '"SOURCE_INDEX_STALE"')
DONE_EXIT_CODE = 10
# STORM BRAKES (added after a runaway: a doomed run relaunched a heavy orchestrator every
# LIVENESS_TIMEOUT for the full MAX_RUN, spiking system load).
#  1. Give up after this many CONSECUTIVE cycles with no durable progress.
MAX_NOPROGRESS_RELAUNCHES = 2
#  1b. HARD BACKSTOP: an absolute ceiling on total orchestrator (re)launches per `autoswe
#     run`, independent of any progress heuristic. Guarantees the runaway is bounded even
#     if the no-progress detection ever has an edge case. Generous (a real run budget-
#     refreshes only a handful of times); env AUTOSWE_MAX_RELAUNCHES overrides.
def _max_relaunches() -> int:
    try:
        return max(1, int(os.environ.get("AUTOSWE_MAX_RELAUNCHES", "24")))
    except ValueError:
        return 24
#  2. Never launch/relaunch into an already-overloaded machine. Cap = AUTOSWE_MAX_LOADAVG,
#     else cpu_count * 6 (generous: allows a busy box's baseline, refuses runaway territory).


def _loadavg_cap() -> float:
    env = os.environ.get("AUTOSWE_MAX_LOADAVG")
    if env:
        try:
            return float(env)
        except ValueError:
            pass
    return (os.cpu_count() or 8) * 6.0


def _load_too_high() -> tuple[bool, float, float]:
    try:
        la = os.getloadavg()[0]
    except (OSError, AttributeError):
        return (False, 0.0, 0.0)
    cap = _loadavg_cap()
    return (la > cap, la, cap)


def _write_pause_hard(reason: str) -> None:
    try:
        PAUSE_HARD.parent.mkdir(parents=True, exist_ok=True)
        PAUSE_HARD.write_text(reason + "\n")
    except OSError:
        pass


# Persistent launch ledger - the cap must survive a systemd/watchdog RESTART (which
# resets in-process counters). Each orchestrator launch appends a timestamp; the cap is
# enforced on the COUNT within a rolling window, so total heavy launches are bounded
# across ALL restarts, not just one `autoswe run` process. This closes the legacy
# watchdog-restart runaway (a 5-min restart loop would otherwise reset the counters).
#
# The window is deliberately MUCH LARGER than MAX_RUN_SECONDS (a full single run). If the
# window equalled the max run length, back-to-back full-length runs would each age the
# prior launch out before the next, so the rolling cap could never fire (no provable
# bound). At 24h the cap is a true daily ceiling: at most `relaunch_cap` heavy launches
# per rolling 24h, regardless of cadence or how many restarts occur. A 360s-cadence storm
# (the incident) hits the cap in well under an hour; one run every few hours never storms.
_LAUNCH_WINDOW_S = 24 * 60 * 60  # rolling window for the persistent cap (daily ceiling)


def _launch_ledger() -> Path:
    return RUNTIME / ".launch-ledger.jsonl"


def _record_launch() -> None:
    """Append a launch timestamp. Raises on I/O failure - the caller MUST treat an
    unrecordable launch as fatal (a heavy session we cannot account for is exactly the
    runaway we are bounding), so this is deliberately NOT fail-open."""
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with _launch_ledger().open("a") as f:
        f.write(f'{{"ts": {time.time():.0f}}}\n')
        f.flush()
        os.fsync(f.fileno())


_LEDGER_FAIL_CLOSED = 1 << 30  # sentinel "count": >= any cap, so the caller refuses to launch


def _parse_ts(line: str) -> float | None:
    """Strictly parse one ledger line to a finite epoch second, else None (= corruption).

    Strict on purpose: the ledger is machine-written as `{"ts": <int>}`. A value that
    *parses* but is not a finite real number (bool, string, null, NaN, +-inf) is corruption
    or tamper, not data - returning None makes the caller fail closed. Otherwise `false` ->
    0.0 (skipped as stale) and `NaN` -> nan (nan >= cutoff is False) would silently
    under-count and re-open the runaway."""
    import json as _json
    import math
    try:
        raw = _json.loads(line)["ts"]
    except (ValueError, TypeError, KeyError):
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None  # bool/str/null/list - not a timestamp
    ts = float(raw)
    return ts if math.isfinite(ts) else None  # reject NaN / +-inf


def _recent_launch_count() -> int:
    """Launches recorded within the rolling window (persists across restarts).

    Fail-CLOSED in every anomalous state, because under-counting re-opens the runaway:
      - absent ledger -> 0 (the only legitimate zero; a fresh runtime has launched nothing);
      - present but unreadable -> refuse (huge);
      - present but ANY non-blank line is malformed/missing a numeric `ts` -> refuse (huge).
    The ledger is machine-written in a single fixed format, so a corrupt line means tamper
    or partial write, not normal data; refusing (operator clears the ledger/sentinel) is the
    safe direction. Returning a partial count on corruption is exactly the silent reset-to-0
    path that would let a doomed/looping run keep spawning heavy orchestrators."""
    ledger = _launch_ledger()
    if not ledger.exists():
        return 0
    try:
        text = ledger.read_text()
    except OSError:
        return _LEDGER_FAIL_CLOSED  # unreadable-but-present: refuse to launch
    cutoff = time.time() - _LAUNCH_WINDOW_S
    n = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        ts = _parse_ts(line)
        if ts is None:
            return _LEDGER_FAIL_CLOSED  # corrupt-but-readable: refuse (no silent under-count)
        if ts >= cutoff:
            n += 1
    return n


def _durable_fingerprint() -> tuple:
    """PRODUCT progress only: (parity-flip count, output-repo commit count). Deliberately
    EXCLUDES state.json iter and verdicts.jsonl - both advance on a DOOMED-but-iterating
    run (the workflow bumps iter before real work + appends a REVERT verdict per failed
    iteration), which would falsely reset the storm streak forever. A parity flip or an
    accepted output commit is the only signal of REAL progress; a run that produces neither
    across consecutive relaunches is doomed and must stop (no runaway). Also immune to the
    `claude_exited` fallback sentinel / idle-kill / vanished tmux (none touch these)."""
    def _lines(p: Path) -> int:
        try:
            return sum(1 for _ in p.open())
        except OSError:
            return 0

    commits = 0
    out = _CTX.sddc_out if _CTX is not None else SDDC
    try:
        r = subprocess.run(["git", "-C", str(out), "rev-list", "--count", "HEAD"],
                           capture_output=True, text=True, timeout=15, check=False)
        commits = int(r.stdout.strip() or 0)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return (_lines(RUNTIME / "parity-progress.jsonl"), commits)


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    print(f"[{_ts()}] {msg}", file=sys.stderr, flush=True)


def _apply_mise_env() -> None:
    """Activate mise from ~/sddcinfo exactly as the shell did: let bash run the
    `mise hook-env` eval, then adopt the resulting environment (most faithful +
    robust vs hand-parsing bash export statements)."""
    try:
        out = subprocess.run(
            ["bash", "-c",
             'cd "$HOME/sddcinfo" 2>/dev/null || exit 0; '
             'command -v mise >/dev/null 2>&1 && eval "$(mise hook-env --shell bash 2>/dev/null)" || true; '
             'env -0'],
            capture_output=True, text=True, check=False, timeout=60,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return
    for chunk in out.split("\0"):
        if not chunk or "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        os.environ[k] = v


def _load_creds() -> None:
    """Decrypt the sddcinfo creds env (GH_TOKEN, CLOUDFLARE_*, proxy URLs) - same
    pattern direnv uses; silent on failure (matches the shell `2>/dev/null`).

    POD MODE NEVER DECRYPTS. In a k3s pod the age private key + the full creds
    bundle are deliberately absent (least-privilege, plan Phase 0): the only
    secrets a pod gets are injected as env from a narrow k8s Secret. Bail before
    touching the keypair so an accidental key mount can't widen the surface."""
    if _POD:
        return
    key = HOME / ".config" / "sddcinfo" / "age-key.txt"
    enc = HOME / "sddcinfo" / ".credentials.env.age"
    if not (key.exists() and enc.exists()):
        return
    age_bin = shutil.which("age") or str(
        HOME / ".local" / "share" / "mise" / "installs" / "age" / "1.3.1" / "age" / "age"
    )
    if not (Path(age_bin).exists() or shutil.which(age_bin)):
        return
    try:
        out = subprocess.run(
            [age_bin, "-d", "-i", str(key), str(enc)],
            capture_output=True, text=True, check=False, timeout=30,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return
    for line in out.splitlines():
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k:
            os.environ[k] = v


def _sanity() -> None:
    for tool in (_LAUNCH[0], "tmux"):
        if not shutil.which(tool):
            _log(f"FATAL: {tool} not on PATH after mise activation. PATH={os.environ.get('PATH','')}")
            raise SystemExit(2)


def _prep() -> Path:
    """Write workflow-paths.json + render the prompt; return the rendered prompt path."""
    if not PROMPT_FILE.exists():
        _log(f"FATAL: iter prompt missing at {PROMPT_FILE}")
        raise SystemExit(3)
    RUNTIME.mkdir(parents=True, exist_ok=True)
    # Run-scoped workflow-paths.json (sddcOut points at THIS run's output tree, never
    # the live ~/sddc). Written by the resolver so finalize/verify can't touch the
    # wrong tree.
    if _CTX is not None:
        _CTX.write_workflow_paths()
    else:
        (RUNTIME / "workflow-paths.json").write_text(
            f'{{"repo": "{REPO}", "sddcOut": "{HOME / "sddc"}"}}\n'
        )
    # Explicit Workflow args so the loop NEVER falls back to the live-path
    # workflow-paths.json read (route 1 in rebuild-iteration-loop.js). Belt to the
    # env's suspenders.
    import json as _json
    wf_args = _CTX.workflow_args() if _CTX is not None else {
        "runtime": str(RUNTIME), "repo": str(REPO), "sddcOut": str(HOME / "sddc"), "runConfig": ""}
    rendered = RUNTIME / "iter-prompt.rendered.md"
    rendered.write_text(
        PROMPT_FILE.read_text()
        .replace("@@WORKFLOW_SCRIPT@@", str(WORKFLOW_SCRIPT))
        .replace("@@WORKFLOW_ARGS@@", _json.dumps(wf_args))
        .replace("@@SENTINEL@@", str(SENTINEL))
    )
    if _LAUNCH_SETTINGS:
        Path(_LAUNCH_SETTINGS).write_text("{}\n")  # unique per-run reaper key for direct claude
    SENTINEL.unlink(missing_ok=True)  # clear any stale done-marker before this run
    return rendered


def _block_on_pause_hard() -> None:
    if PAUSE_HARD.exists():
        _log("PAUSE_HARD sentinel present - wrapper blocking (no respawn). Remove sentinel to proceed.")
        while PAUSE_HARD.exists():
            time.sleep(30)
        _log("PAUSE_HARD cleared - launching autosre claude")


# The per-launch settings file `/tmp/autosre-settings-<UUID>.json` is shared by the
# orchestrator AND every Workflow-spawned subagent claude proc of THIS run (subagents
# inherit the parent's --settings), and is unique to this run - so it precisely scopes
# the reaper to our process group, never touching other autosre/`claude --resume`
# sessions. Discovered post-launch (autosre generates the UUID), stored here.
_RUN_SETTINGS: str | None = None


def _discover_run_settings(retries: int = 10) -> str | None:
    """Find THIS run's `/tmp/autosre-settings-<UUID>.json` path, scoped to the process
    SUBTREE of our own tmux session's pane - never a global newest-match (which could
    bind a concurrent/live run's settings and let cleanup pkill it)."""
    import re
    rx = re.compile(r"--settings=(/tmp/autosre-settings-[0-9a-f-]+\.json)")
    for _ in range(retries):
        pane_pids = [int(x) for x in _tmux("list-panes", "-t", SESS, "-F", "#{pane_pid}").stdout.split()
                     if x.strip().isdigit()]
        if pane_pids:
            # Build pid -> (ppid, args) and walk descendants of our pane pids only.
            ps = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True, check=False).stdout
            rows: dict[int, tuple[int, str]] = {}
            for line in ps.splitlines():
                parts = line.split(None, 2)
                if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                    rows[int(parts[0])] = (int(parts[1]), parts[2])
            children: dict[int, list[int]] = {}
            for pid, (ppid, _a) in rows.items():
                children.setdefault(ppid, []).append(pid)
            seen, stack = set(), list(pane_pids)
            while stack:
                pid = stack.pop()
                if pid in seen:
                    continue
                seen.add(pid)
                stack.extend(children.get(pid, []))
            for pid in seen:
                args = rows.get(pid, (0, ""))[1]
                m = rx.search(args)
                if m:
                    return m.group(1)
        time.sleep(1)
    return None


def _reap_orphans() -> None:
    """Reap THIS run's orphaned claude processes (orchestrator + Workflow subagents),
    scoped to the per-run settings file so other sessions are untouched."""
    pats = []
    if _RUN_SETTINGS:
        pats.append(_RUN_SETTINGS)
    for pat in pats:
        before = subprocess.run(["pgrep", "-fc", "--", pat], capture_output=True, text=True, check=False)
        try:
            n = int(before.stdout.strip() or "0")
        except ValueError:
            n = 0
        if n <= 0:
            continue
        _log(f"reaping {n} run procs matching {pat!r}")
        subprocess.run(["pkill", "-TERM", "-f", "--", pat], check=False)
        time.sleep(3)
        after = subprocess.run(["pgrep", "-fc", "--", pat], capture_output=True, text=True, check=False)
        try:
            m = int(after.stdout.strip() or "0")
        except ValueError:
            m = 0
        if m > 0:
            _log(f"{m} still alive after SIGTERM → SIGKILL")
            subprocess.run(["pkill", "-KILL", "-f", "--", pat], check=False)


def _reap_session_subtree() -> None:
    """Kill every process descended from THIS run's tmux pane(s). Run-scoped by
    construction (it is our own session), so it catches Workflow subagents whether or
    not their argv carries the --settings key, and can NEVER match the live legacy run."""
    pane_pids = [int(x) for x in _tmux("list-panes", "-t", SESS, "-F", "#{pane_pid}").stdout.split()
                 if x.strip().isdigit()]
    if not pane_pids:
        return
    ps = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, check=False).stdout
    children: dict[int, list[int]] = {}
    for line in ps.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    seen, stack = set(), list(pane_pids)
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(children.get(pid, []))
    targets = seen - set(pane_pids)  # descendants; the pane shells die with the session
    import signal as _sig
    for sig in (_sig.SIGTERM, _sig.SIGKILL):
        for pid in targets:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        if sig == _sig.SIGTERM:
            time.sleep(2)


def _cleanup() -> None:
    if _POD:
        _log("wrapper exiting - killing pod orchestrator process group")
        _kill_pod_group()
        _reap_orphans()
        return
    _log(f"wrapper exiting - killing tmux session '{SESS}'")
    _reap_session_subtree()  # run-scoped subtree reap BEFORE tearing down the session
    subprocess.run(["tmux", "kill-session", "-t", SESS], check=False)
    _reap_orphans()


def _progress_snapshot() -> tuple:
    """Cheap fingerprint of loop liveness. Any change between samples means the
    orchestrator is alive and advancing: a durable state write / new verdict, an
    orchestrator message, or (the key signal during a long agent turn) growth of the
    newest subagent transcript. Scoped to THIS session's transcript dir so it stays
    bounded regardless of how many historical sessions exist on disk."""
    def _ms(p: Path) -> tuple:
        try:
            st = p.stat()
            return (round(st.st_mtime, 1), st.st_size)
        except OSError:
            return (0.0, 0)
    sig: list = list(_ms(RUNTIME / "state.json")) + list(_ms(RUNTIME / "verdicts.jsonl"))
    try:
        # Claude Code encodes the project dir by replacing BOTH "/" and "." with "-"
        # (e.g. ~/.autoswe/runs/<id>/harness -> -home-user--autoswe-runs-<id>-harness).
        # Replacing only "/" (the old code) missed any path with a dot - which is EVERY
        # config-run harness (it lives under .autoswe) - so the watchdog never saw the
        # orchestrator's transcript, read no progress, and false-killed the live writer at
        # LIVENESS_TIMEOUT. Match claude's encoding exactly.
        proj = HOME / ".claude" / "projects" / str(REPO.resolve()).replace("/", "-").replace(".", "-")
        sessions = list(proj.glob("*.jsonl"))
        if sessions:
            newest_sess = max(sessions, key=lambda p: p.stat().st_mtime)
            sig += list(_ms(newest_sess))
            agents = list(newest_sess.with_suffix("").glob("subagents/workflows/wf_*/agent-*.jsonl"))
            if agents:
                sig += list(_ms(max(agents, key=lambda p: p.stat().st_mtime)))
    except OSError:
        pass
    return tuple(sig)


def _kill_run_procs() -> None:
    """Kill THIS run's orchestrator + subagents (scoped to the per-run settings file)
    so a hung session exits; the inner shell's `|| printf > SENTINEL` then fires and
    the relaunch loop tears down + starts a fresh session."""
    if _POD:
        _kill_pod_group()
        return
    if not _RUN_SETTINGS:
        subprocess.run(["tmux", "kill-session", "-t", SESS], check=False)
        return
    subprocess.run(["pkill", "-TERM", "-f", "--", _RUN_SETTINGS], check=False)
    time.sleep(3)
    subprocess.run(["pkill", "-KILL", "-f", "--", _RUN_SETTINGS], check=False)


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, check=False)


def _session_alive() -> bool:
    """Is the orchestrator session still running? Pod mode polls the process group
    PID; tmux mode asks the server. Used by the wait loop to detect a session that
    ended/crashed without writing the sentinel."""
    if _POD:
        return _POD_PROC is not None and _POD_PROC.poll() is None
    return _tmux("has-session", "-t", SESS).returncode == 0


def _start_lease_guard():
    """Pod mode: acquire + renew the single-writer Lease, self-fencing on loss.

    Delegates to lease.start_guard_or_exit (kept there to keep this module under the
    1000-line ceiling), passing our log + process-group killer. Returns the guard
    (stop() on clean exit) or None when leasing is disabled (AUTOSWE_LEASE_NAME unset);
    raises SystemExit(2) if the Lease cannot be acquired (fail closed)."""
    from .lease import start_guard_or_exit
    return start_guard_or_exit(_log, _kill_pod_group)


def _kill_pod_group() -> None:
    """SIGTERM then SIGKILL the orchestrator's process group (claude + every subagent
    it spawned). start_new_session=True at launch made _POD_PROC a group leader, so one
    killpg reaps the whole subtree - the pod-mode equivalent of `tmux kill-session`."""
    global _POD_PROC
    if _POD_PROC is None:
        return
    try:
        pgid = os.getpgid(_POD_PROC.pid)
    except ProcessLookupError:
        _POD_PROC = None
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            break
        try:
            _POD_PROC.wait(timeout=10)
            break
        except subprocess.TimeoutExpired:
            continue
    _POD_PROC = None


def _start_session_pod(rendered_prompt: Path, log_file: Path) -> None:
    """Pod mode: run the headless orchestrator as a process-group leader (no tmux).

    The child inherits this process's env (ctx.to_env() was applied to os.environ in
    _configure), runs the rendered prompt to completion, then the `|| printf > SENTINEL`
    fallback fires if it exits without the Workflow having written the sentinel.
    start_new_session=True groups claude + its subagents so _kill_pod_group reaps the
    whole subtree on SIGTERM / scale-down."""
    global _POD_PROC
    import shlex as _shlex
    launch = " ".join(_shlex.quote(x) for x in _LAUNCH)
    inner = (
        f"{launch} \"$(cat {_shlex.quote(str(rendered_prompt))})\" ; "
        f"test -f '{SENTINEL}' || printf '%s\\n' '{{\"exit\":\"claude_exited\"}}' > '{SENTINEL}'"
    )
    logf = log_file.open("ab")
    _POD_PROC = subprocess.Popen(  # noqa: S602 - inner is built from quoted, run-scoped paths
        ["bash", "-lc", inner],
        cwd=str(REPO),
        stdout=logf,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    _log(f"pod orchestrator launched (pid {_POD_PROC.pid}, pgid {os.getpgid(_POD_PROC.pid)}); "
         f"log {log_file.name}. Waiting for sentinel {SENTINEL.name} ...")


def _start_session(rendered_prompt: Path) -> None:
    log_dir = RUNTIME / "tmux"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"session-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.log"

    if _POD:
        (RUNTIME / "verdicts.jsonl").touch()
        _start_session_pod(rendered_prompt, log_file)
        return

    # A stale session can linger from a prior run; kill it defensively.
    if _tmux("has-session", "-t", SESS).returncode == 0:
        _log(f"killing stale tmux session '{SESS}' before creating fresh one")
        _tmux("kill-session", "-t", SESS)

    (RUNTIME / "verdicts.jsonl").touch()
    _log(f"creating tmux session '{SESS}' - operator: 'tmux attach -t {SESS}'")

    # Pane A: autosre claude INTERACTIVE (no --headless) so the live /workflows tree
    # renders here for `tmux attach -t autoswe` - the observability pillar. claude does
    # not self-exit on end_turn; the orchestrator touches SENTINEL when the Workflow
    # returns and run() polls for it, then _cleanup kills this session. The trailing
    # `|| echo ... > SENTINEL` is a fallback: if claude instead EXITS/crashes without
    # the orchestrator having written the sentinel, signal completion anyway so the
    # wrapper never waits the full MAX_RUN on a dead session.
    # Export the run env INLINE on the launch command so the orchestrator claude AND
    # every Workflow-spawned subagent Bash inherit AUTOSWE_RUN_CONFIG/RUNTIME/SDDC_OUT,
    # regardless of what env the (possibly pre-existing) tmux server was started with.
    # This is the load-bearing guarantee that child CLIs resolve THIS run, not legacy.
    import shlex as _shlex
    env_prefix = ""
    if _CTX is not None:
        env_prefix = "env " + " ".join(f"{k}={_shlex.quote(v)}" for k, v in _CTX.to_env().items()) + " "
    launch = " ".join(_shlex.quote(x) for x in _LAUNCH)
    inner = (
        f"{env_prefix}{launch} \"$(cat {_shlex.quote(str(rendered_prompt))})\" ; "
        f"test -f '{SENTINEL}' || printf '%s\\n' '{{\"exit\":\"claude_exited\"}}' > '{SENTINEL}'"
    )
    _tmux("new-session", "-d", "-s", SESS, "-x", "240", "-y", "60", "-c", str(REPO), inner)
    pane_a = _tmux("list-panes", "-t", SESS, "-F", "#{pane_id}").stdout.splitlines()[0].strip()
    _tmux("pipe-pane", "-t", pane_a, "-o", f"cat >> '{log_file}'")

    # 2-pane layout (dynamic-workflow model): the orchestrator pane IS the live
    # Workflow `/workflows` progress tree (the heartbeat - vertex/agent/timing/budget);
    # the right pane is durable product/state. The per-agent transcript is an on-demand
    # drill-down (`autoswe watch-agent`), not an always-on pane - the Workflow tree
    # already shows agent flow and the journey site is the durable educational record.
    # (Removed: the swarm-era transcript pane + teammate/leak monitoring - K=1 sequential
    # agents + the run-scoped reaper make swarm-health monitoring obsolete.)
    # Same explicit env as the orchestrator so the pane shows THIS run's state/output.
    prod_env = ("env " + " ".join(f"{k}={_shlex.quote(v)}" for k, v in _CTX.to_env().items()) + " ") if _CTX else ""
    prod_cmd = (
        f"exec {prod_env}python3 '{PRODUCT_PANE}' || (echo 'product-pane.py crashed'; sleep 600)" if PRODUCT_PANE.exists()
        else f"echo 'product-pane.py not executable at {PRODUCT_PANE}'; sleep 600"
    )
    pane_b = _tmux("split-window", "-h", "-t", pane_a, "-P", "-F", "#{pane_id}", prod_cmd).stdout.strip()

    # Bias the layout: the Workflow tree gets the bulk of the width.
    _tmux("select-layout", "-t", SESS, "main-vertical")
    _tmux("resize-pane", "-t", pane_a, "-x", "165")
    _tmux("select-pane", "-t", pane_a, "-T", "Workflow - rebuild-iteration-loop (live progress)")
    _tmux("select-pane", "-t", pane_b, "-T", "product / state   (drill into an agent: autoswe watch-agent)")
    _tmux("set-option", "-t", SESS, "pane-border-status", "top")
    _tmux("select-pane", "-t", pane_a)
    _log(f"panes: A(workflow)={pane_a} B(product)={pane_b}")


def _configure(config: str | None, legacy: bool) -> None:
    """Resolve the RunContext and set every run-scoped global before launch.

    A non-legacy run REQUIRES a config (env or --config): we never silently fall back
    to the live canonical run for a mutating loop. The launched env carries
    ctx.to_env() so every child CLI/agent resolves the same run.
    """
    global _CTX, _IS_LEGACY, _LAUNCH_SETTINGS, SESS, PROMPT_FILE, PRODUCT_PANE, _LAUNCH
    global REPO, RUNTIME, WORKFLOW_SCRIPT, PAUSE_HARD, SENTINEL  # noqa: PLW0603

    cfg = config or os.environ.get("AUTOSWE_RUN_CONFIG")
    if legacy:
        ctx = RunContext.legacy()
    elif cfg:
        ctx = RunContext.from_config(cfg)
    else:
        _log("FATAL: `autoswe run` needs --config <run-config.yaml> (or --legacy for the canonical run)")
        raise SystemExit(2)

    # A non-legacy run must launch from the FROZEN snapshot produced by `runs init`:
    #  (1) the config path IS <run_dir>/run-config.yaml (not a raw/foreign copy);
    #  (2) a manifest exists and its run_id/repo/sddc_out match this resolved ctx;
    #  (3) the rendered harness is not the live template checkout.
    # Any mismatch => refuse, so we never launch unrendered Qwen frontmatter or bind a
    # run to the wrong tree.
    if not legacy:
        import json as _json
        if ctx.config_path is None or ctx.config_path != ctx.config_snapshot.resolve():
            _log(f"FATAL: pass the FROZEN snapshot {ctx.config_snapshot} (written by `autoswe runs init`), "
                 f"not {ctx.config_path}")
            raise SystemExit(2)
        if ctx.autoswe_repo.resolve() == _template_repo().resolve():
            _log("FATAL: config 'repo' is the live template checkout - run `autoswe runs init` first")
            raise SystemExit(2)
        try:
            mf = _json.loads(ctx.manifest_path.read_text())
        except (OSError, ValueError):
            _log(f"FATAL: no/invalid manifest at {ctx.manifest_path}; re-run `autoswe runs init`")
            raise SystemExit(2)
        if (mf.get("run_id") != ctx.run_id or mf.get("harness") != str(ctx.autoswe_repo)
                or mf.get("sddc_out") != str(ctx.sddc_out)):
            _log("FATAL: manifest does not match this config (run_id/harness/sddc_out) - re-run `runs init`")
            raise SystemExit(2)
        # The snapshot must be byte-identical to what `runs init` recorded, its model mix
        # unchanged, and the rendered model-bearing harness files unchanged - so a post-init
        # edit (e.g. swapping the model) cannot launch something the manifest does not vouch
        # for. These fields are REQUIRED (a manifest missing them is stale/forged -> refuse).
        import hashlib
        from .runs import harness_model_hash
        if not all(k in mf for k in ("config_sha256", "model_mix", "harness_model_sha256")):
            _log("FATAL: manifest is missing integrity fields (config_sha256/model_mix/harness_model_sha256) "
                 "- re-run `autoswe runs init`")
            raise SystemExit(2)
        cur_sha = hashlib.sha256(ctx.config_snapshot.read_bytes()).hexdigest()
        if mf["config_sha256"] != cur_sha:
            _log("FATAL: frozen snapshot was edited after `runs init` (config_sha256 mismatch) - re-run `runs init`")
            raise SystemExit(2)
        if mf["model_mix"] != ctx.model_mix():
            _log("FATAL: config model mix differs from the manifest - re-run `runs init`")
            raise SystemExit(2)
        if mf["harness_model_sha256"] != harness_model_hash(ctx.autoswe_repo):
            _log("FATAL: rendered harness model files were edited after `runs init` "
                 "(harness_model_sha256 mismatch) - re-run `runs init`")
            raise SystemExit(2)
        # Every executed role MUST have a configured model; an unconfigured role would
        # leave the template's Qwen frontmatter in place -> a silent off-config model.
        from .runctx import ALL_ROLES
        missing = [r for r in ALL_ROLES if not _has_role(ctx, r)]
        if missing:
            _log(f"FATAL: config assigns no model for role(s) {missing} - set each explicitly "
                 "(codex roles judge/reviewer require explicit `models.<role>`; `models.all` covers only "
                 "the anthropic loop roles)")
            raise SystemExit(2)

    _CTX = ctx
    _IS_LEGACY = legacy
    os.environ.update(ctx.to_env())
    REPO = ctx.autoswe_repo
    RUNTIME = ctx.runtime
    WORKFLOW_SCRIPT = REPO / ".claude" / "workflows" / "rebuild-iteration-loop.js"
    PAUSE_HARD = RUNTIME / "PAUSE_HARD"
    SENTINEL = RUNTIME / ".workflow-done"  # run-scoped: never the live runtime's sentinel
    PROMPT_FILE = REPO / ".autoswe" / "scenarios" / "iter-prompt.md"
    PRODUCT_PANE = REPO / "deploy" / "product-pane.py"
    # Keyed on the LEGACY FLAG, not the run_id: a config run can never map to the live
    # `autoswe` tmux session (even if someone names it legacy-qwen-sddc - also rejected
    # as a reserved id in RunContext).
    SESS = "autoswe" if legacy else f"autoswe-{ctx.run_id}"

    # Orchestrator launch: legacy -> local Qwen via `autosre claude`; a config run with
    # anthropic roles -> real `claude` at the configured orchestration model (subagent
    # models come from the rendered frontmatter). Codex roles still shell to `codex exec`.
    orch_role = "stateio" if _has_role(ctx, "stateio") else ("planner" if _has_role(ctx, "planner") else None)
    if not legacy and orch_role and ctx.model_for(orch_role).provider == "anthropic":
        spec = ctx.model_for(orch_role)
        # Per-run --settings file = the deterministic reaper key for this direct launch.
        _LAUNCH_SETTINGS = str(ctx.runtime / "claude-settings.json")
        _LAUNCH = ["claude", "--model", spec.model, "--dangerously-skip-permissions",
                   "--settings", _LAUNCH_SETTINGS]
        if spec.effort:
            _LAUNCH += ["--effort", spec.effort]
        if _POD:
            _LAUNCH.append("--print")  # headless: no TTY in a pod
        else:
            _ensure_harness_trusted(ctx.autoswe_repo)  # interactive claude hangs on the trust dialog
    elif legacy:
        _LAUNCH = ["autosre", "claude"]
    else:
        _LAUNCH = ["autosre", "claude"]  # non-anthropic config (e.g. local Qwen by id)
    if _POD and _LAUNCH[:2] == ["autosre", "claude"]:
        _LAUNCH.append("--headless")  # non-interactive --print mode for unattended pod runs


def _template_repo() -> Path:
    """The live template checkout = where this running code lives (the operator invokes
    `autoswe run` from the installed dev tree). A config run's harness must differ."""
    return Path(__file__).resolve().parents[2]


def _ensure_harness_trusted(path: Path) -> None:
    """Pre-accept Claude Code's folder-trust dialog for the per-run harness dir.

    A fresh harness checkout is untrusted, and interactive `claude` BLOCKS on the
    'Do you trust this folder?' dialog before running anything (`--dangerously-skip-
    permissions` governs tool perms, not this pre-session gate). Without this the
    orchestrator hangs at the prompt and the liveness watchdog just relaunches into the
    same wall. We merge the single trust key into ~/.claude.json atomically (the same
    record claude writes when you click 'trust')."""
    import fcntl
    import json as _json
    cfg = HOME / ".claude.json"
    lockf = HOME / ".claude.json.autoswe-lock"
    try:
        lh = lockf.open("w")
    except OSError as e:
        # Can't take the lock -> can't safely pre-trust -> an interactive launch WOULD hang
        # on the trust dialog. Fail loudly rather than launch into a guaranteed hang.
        _log(f"FATAL: cannot open trust lock {lockf} ({e}); refusing to launch (would hang on "
             "the folder-trust dialog).")
        raise SystemExit(2) from e
    try:
        fcntl.flock(lh, fcntl.LOCK_EX)  # serialize our own concurrent launches
        try:
            d = _json.loads(cfg.read_text()) if cfg.exists() else {}
        except ValueError:
            # Invalid JSON -> we cannot pre-accept trust, so an interactive launch WOULD
            # hang on the dialog. Fail loudly rather than launch into a guaranteed hang.
            _log(f"FATAL: {cfg} is not valid JSON; cannot pre-trust the harness (launch would "
                 f"hang on the folder-trust dialog). Fix it and retry.")
            raise SystemExit(2)
        except OSError:
            d = {}
        entry = d.setdefault("projects", {}).setdefault(str(path), {})
        if entry.get("hasTrustDialogAccepted") and entry.get("hasCompletedProjectOnboarding"):
            return
        entry["hasTrustDialogAccepted"] = True
        entry["hasCompletedProjectOnboarding"] = True
        tmp = cfg.with_name(f".claude.json.autoswe-tmp.{os.getpid()}")  # unique temp
        tmp.write_text(_json.dumps(d))
        os.replace(tmp, cfg)
    finally:
        try:
            fcntl.flock(lh, fcntl.LOCK_UN)
            lh.close()
        except OSError:
            pass


def _has_role(ctx: RunContext, role: str) -> bool:
    try:
        ctx.model_for(role)
        return True
    except Exception:  # noqa: BLE001
        return False


@click.command()
@click.option("--config", "config", default=None, help="run-config.yaml (the frozen <run_dir>/run-config.yaml). Required unless --legacy.")
@click.option("--legacy", is_flag=True, help="Run the canonical single-tenant Qwen loop (no config).")
def run(config: str | None, legacy: bool) -> None:
    """Run the autoswe loop: mise+creds -> tmux(orchestrator -> Workflow) -> wait. Per-run isolated."""
    _apply_mise_env()
    _load_creds()
    _configure(config, legacy)
    _sanity()
    rendered = _prep()
    _block_on_pause_hard()

    # SIGTERM (systemd stop) must run cleanup before exit so the session tears down
    # and orphans are reaped within TimeoutStopSec. Convert it to SystemExit so the
    # try/finally below fires; SIGINT already raises KeyboardInterrupt.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(0)))

    # Pod mode: hold the single-writer Lease for the whole pod lifetime (across every
    # orchestrator relaunch below), self-fencing if we lose it. Acquired BEFORE the
    # relaunch loop so a second pod can never start writing the RWO PVC; fails closed.
    lease_guard = _start_lease_guard() if _POD else None

    global _RUN_SETTINGS
    overall_deadline = time.time() + MAX_RUN_SECONDS
    done_outcome = False  # a STOP_TERMINALS outcome -> exit DONE_EXIT_CODE (no restart)
    noprogress = 0        # consecutive relaunches that made zero durable progress (storm brake)
    launches = 0          # total orchestrator (re)launches this invocation (hard backstop)
    relaunch_cap = _max_relaunches()
    try:
        # Self-healing relaunch loop: one orchestrator session runs the Workflow for a
        # budget cycle (many iterations) then exits via SENTINEL; we relaunch a fresh
        # session for the next cycle until a TERMINAL exit (COMPLETE/PAUSE_HARD/...) or
        # MAX_RUN. A hung/idle orchestrator (e.g. it never invoked the Workflow tool) is
        # detected by the liveness watchdog, killed, and relaunched - so a single dud
        # never wedges the loop (previously it waited the full MAX_RUN). This makes the
        # manual `autoswe run` self-respawning too, not only systemd Restart=always.
        while time.time() < overall_deadline:
            if PAUSE_HARD.exists() or (RUNTIME / "PAUSE").exists():
                _log("PAUSE/PAUSE_HARD present - not launching (remove sentinel to proceed)")
                break
            if launches >= relaunch_cap:
                _log(f"HARD BACKSTOP: reached {launches} orchestrator (re)launches "
                     f"(AUTOSWE_MAX_RELAUNCHES={relaunch_cap}) - stopping (no runaway).")
                _write_pause_hard(f"relaunch hard cap ({launches})")
                done_outcome = True
                break
            # PERSISTENT cap (survives systemd/watchdog restart, which resets `launches`).
            # The legacy unit's watchdog can `systemctl --user restart autoswe` every 5 min,
            # spawning a fresh wrapper with launches=0; the on-disk ledger is the only thing
            # that bounds total heavy launches ACROSS restarts. Refuse + PAUSE_HARD when the
            # rolling-window count is at the cap, so a restart loop cannot storm the box.
            recent = _recent_launch_count()
            if recent >= relaunch_cap:
                _log(f"HARD BACKSTOP (persistent): {recent} launches within {_LAUNCH_WINDOW_S}s "
                     f"(cap {relaunch_cap}) across restarts - stopping (no runaway).")
                _write_pause_hard(f"persistent relaunch cap ({recent} in {_LAUNCH_WINDOW_S}s)")
                done_outcome = True
                break
            # LOAD GUARD: refuse to launch/relaunch a heavy orchestrator into an
            # already-overloaded machine (the runaway that hung the box).
            high, la, cap = _load_too_high()
            if high:
                _log(f"FATAL: system 1-min load {la:.0f} exceeds cap {cap:.0f} - refusing to launch. "
                     f"Free the box or raise AUTOSWE_MAX_LOADAVG.")
                _write_pause_hard(f"load guard: 1-min load {la:.0f} > cap {cap:.0f}")
                done_outcome = True
                break
            # Record the launch BEFORE spawning the heavy session, and fail CLOSED: if we
            # cannot durably account for this launch we must not start it (an unrecorded
            # heavy session is precisely the runaway we are bounding). A successful record
            # also means a mid-cycle restart still counts it against the persistent cap.
            try:
                _record_launch()
            except OSError as e:
                _log(f"FATAL: cannot record launch in ledger ({e}) - refusing to launch (fail closed).")
                _write_pause_hard(f"launch-ledger unwritable: {e}")
                done_outcome = True
                break
            SENTINEL.unlink(missing_ok=True)
            _start_session(rendered)
            launches += 1
            # Direct claude: we minted the --settings file ourselves (known key).
            # Legacy autosre: discover the wrapper-minted settings path from our subtree.
            _RUN_SETTINGS = _LAUNCH_SETTINGS or _discover_run_settings()
            _log(f"run settings (reaper key): {_RUN_SETTINGS or '(not found - reaper falls back to team-name)'}")
            if not _POD:
                _log(f"tmux session up (attach: tmux attach -t {SESS}). Waiting for the Workflow "
                     f"to finish (sentinel {SENTINEL.name})...")

            dur0 = _durable_fingerprint()  # durable markers BEFORE this cycle (storm brake)
            snap = _progress_snapshot()
            snap_t = time.time()
            while not SENTINEL.exists():
                if time.time() > overall_deadline:
                    # Write PAUSE_HARD BEFORE teardown: _cleanup() (kill tmux + reap) takes
                    # time, and the 5-min watchdog timer firing in that gap would otherwise
                    # `systemctl restart` into a fresh 3h budget with no sentinel present.
                    # Writing it here closes that race - the restart sees PAUSE_HARD and refuses.
                    _log(f"max run time ({MAX_RUN_SECONDS}s) reached - PAUSE_HARD then tearing down")
                    _write_pause_hard("max run time reached")
                    break
                if not _session_alive():
                    _log("orchestrator session ended - tearing down")
                    break
                cur = _progress_snapshot()
                if cur != snap:
                    snap, snap_t = cur, time.time()
                elif time.time() - snap_t > LIVENESS_TIMEOUT:
                    _log(f"orchestrator idle {LIVENESS_TIMEOUT}s (no sentinel/progress) - killing + relaunching")
                    _kill_run_procs()
                    break
                time.sleep(10)

            terminal = False
            if SENTINEL.exists():
                outcome = SENTINEL.read_text().strip()
                _log(f"workflow done: {outcome[:160]}")
                terminal = any(k in outcome for k in TERMINAL_EXITS)
                if any(k in outcome for k in STOP_TERMINALS):
                    done_outcome = True
            _cleanup()  # tear down this session (kill tmux + reap this run's procs)
            if time.time() > overall_deadline:
                # MAX_RUN reached: exit NON-restartable (done_outcome -> exit 10), so the
                # legacy systemd unit's Restart=always does NOT relaunch a fresh 3h run.
                # Also PAUSE_HARD: exit 10 stops Restart=always, but the watchdog timer can
                # still `systemctl restart` out-of-band; the sentinel makes that restart
                # refuse to launch instead of starting a fresh 3h budget.
                _log("max run time reached - stopping (exit 10 + PAUSE_HARD, no restart)")
                _write_pause_hard("max run time reached")
                done_outcome = True
                break
            if terminal or PAUSE_HARD.exists():
                _log("terminal exit / pause - stopping relaunch loop")
                break
            # STORM BRAKE (durable-progress based - the runaway fix). Count CONSECUTIVE
            # cycles that advanced NO durable marker (state iter / verdict / parity-flip /
            # output commit). This is immune to the `claude_exited` fallback sentinel that
            # defeated the old missing-sentinel check, and it also covers idle-kills, a
            # vanished tmux session, and CONTROL_ERROR - all of which leave durable markers
            # untouched. A doomed run must STOP, not respawn a heavy orchestrator for MAX_RUN.
            if _durable_fingerprint() == dur0:
                noprogress += 1
            else:
                noprogress = 0
            if noprogress >= MAX_NOPROGRESS_RELAUNCHES:
                _log(f"giving up: {noprogress} consecutive relaunches with no durable progress - "
                     "PAUSE_HARD (storm brake: a doomed run must not keep respawning an orchestrator)")
                _write_pause_hard(f"no-durable-progress relaunch cap ({noprogress})")
                done_outcome = True
                break
            _log(f"relaunching a fresh orchestrator session (no-durable-progress streak {noprogress})")
            time.sleep(2)
    finally:
        if lease_guard is not None:
            lease_guard.stop()  # stop renewing + release the Lease for a prompt takeover
        _cleanup()
    if done_outcome:
        # The run is genuinely finished (or unrecoverably broken). Exit with the
        # no-restart code so systemd lets the service go inactive instead of
        # respawning a fresh session every RestartSec to re-discover the same
        # terminal state. The operator restarts manually to begin a new epoch.
        _log(f"done outcome - exiting {DONE_EXIT_CODE} (systemd will not restart)")
        raise SystemExit(DONE_EXIT_CODE)
