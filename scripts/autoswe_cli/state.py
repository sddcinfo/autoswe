"""Deterministic state.json read/merge - the loop's durable state machine.

The Workflow used to delegate state.json read-merge-write to a local-Qwen
`stateio` agent via a prose prompt ("re-serialize state.json applying this
mutation"). That is fundamentally unreliable: the model fabricated timestamps
and reset the monotonic `iter` field (observed: iter 44 -> 2). State is the one
thing that MUST be mutated in code, not authored by the model.

These two commands do read-merge-write in Python so the on-disk file is always
correct regardless of what the agent echoes back. The agent's only job becomes
"run this command and return its stdout JSON".

  state-read   -> the exact object the Workflow's readState() needs
  state-merge  -> apply a mutation (+ optional verdict line) atomically
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import click

from .paths import PARITY, REPO
from .paths import RUNTIME as _DEFAULT_RUNTIME


# Dependency layer order for module selection (domain first, cli last).
_LAYER_ORDER = ("internal/domain", "internal/port", "internal/adapter", "internal/app", "internal/cli", "cmd")


def _layer_rank(module_id: str) -> int:
    for i, prefix in enumerate(_LAYER_ORDER):
        if module_id.startswith(prefix):
            return i
    return len(_LAYER_ORDER)  # unknown layers sort last


@click.command("select-module")
@click.option("--parity", "parity_path", default=None, help="Parity matrix (default: repo acceptance/parity-matrix.yaml).")
def select_module(parity_path: str | None) -> None:
    """Deterministically pick the next module to work (the loop's SELECT step).

    Module choice is pure matrix logic - emit it in code, never let the local model
    choose (it fixates on the first module / re-picks already-GREEN ones, observed
    2026-06-08: stuck on internal/domain/node after its cells went GREEN). Returns
    the first module (in domain->...->cli dependency order) that still has a RED
    cell, with each RED cell's exact verify_evidence test name; or {complete:true}
    when no RED cell remains. Read-only.
    """
    from . import parity as _parity

    mp = Path(parity_path) if parity_path else PARITY
    reds = _parity.schedulable_red(mp)  # [(module, dimension), ...] in matrix order
    if not reds:
        click.echo(json.dumps({"complete": True}))
        return

    # First module in dependency order (stable: layer rank, then matrix order).
    modules_in_order: list[str] = []
    for m, _d in reds:
        if m not in modules_in_order:
            modules_in_order.append(m)
    target = min(modules_in_order, key=lambda m: (_layer_rank(m), modules_in_order.index(m)))
    slug = target.rstrip("/").split("/")[-1]

    # Exact test name per dimension comes from the gate's registry (single source).
    # Load verify_evidence.py by file path (deploy/ is not an importable package).
    reg = {}
    try:
        import importlib.util
        # The registry lives in the harness checkout's deploy/, NOT next to the
        # parity matrix (target bundles live under targets/<name>/, two levels away
        # from deploy/). Resolve from REPO so any target's matrix finds it.
        ve_path = REPO / "deploy" / "verify_evidence.py"
        spec = importlib.util.spec_from_file_location("_ve_registry", ve_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            reg = getattr(mod, "DIMENSION_REGISTRY", {})
    except Exception:  # noqa: BLE001
        reg = {}
    red_cells = []
    for m, d in reds:
        if m != target:
            continue
        prefix = (reg.get(d) or {}).get("prefix", "")
        red_cells.append({"dimension": d, "test_name": f"{prefix}_{slug}" if prefix else ""})

    click.echo(json.dumps({
        "complete": False, "module": target, "module_slug": slug, "red_cells": red_cells,
    }))


def _runtime(opt: str | None) -> Path:
    """Resolve the runtime root: --runtime > AUTOSWE_RUNTIME_ROOT > default."""
    return Path(opt or os.environ.get("AUTOSWE_RUNTIME_ROOT") or _DEFAULT_RUNTIME)


# ── deterministic vertex-result extractors ──────────────────────────────────
# The local model reliably DOES the work (writes PLAN.md, writes code, commits)
# but unreliably ends a long heavy turn with the forced StructuredOutput tool call
# (observed 2026-06-08: 25-turn plan + 49-turn write agents both ended with a prose
# summary, never the tool call -> agent() throws -> agent_crash). So the heavy
# agents now just persist their result to disk and end however they like; these
# commands let a SEPARATE light stateio agent read that disk state and emit the
# structured result deterministically - a fresh one-task agent reliably makes the
# tool call because it isn't context-switching out of a long coding session.


@click.command("plan-status")
@click.option("--worktree", required=True, help="Iteration worktree path (contains PLAN.md).")
def plan_status(worktree: str) -> None:
    """Report whether the writer produced a non-trivial PLAN.md (the PLAN gate)."""
    p = Path(worktree) / "PLAN.md"
    written = p.is_file() and p.stat().st_size > 40  # guard against an empty/stub file
    summary = ""
    if written:
        try:
            for line in p.read_text(errors="replace").splitlines():
                s = line.strip().lstrip("#").strip()
                if s:
                    summary = s[:160]
                    break
        except OSError:
            pass
    click.echo(json.dumps({"plan_written": bool(written), "summary": summary}))


def _wt_git(wt: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, timeout=60, check=False)


@click.command("write-status")
@click.option("--worktree", required=True, help="Iteration worktree path (a branch off --base).")
@click.option("--base", default="dev", help="Base branch the worktree was cut from (default: dev).")
def write_status(worktree: str, base: str) -> None:
    """Report whether the writer committed real work on top of the base branch (the WRITE gate).

    Read-only git inspection (rev-parse/rev-list/diff): committed iff HEAD carries at
    least one commit beyond <base> AND that commit changed at least one file. This is
    what the Workflow's WRITER_SCHEMA needs, derived from git rather than model prose.
    """
    wt = Path(worktree)
    head = _wt_git(wt, "rev-parse", "HEAD")
    head_sha = head.stdout.strip() if head.returncode == 0 else ""
    cnt = _wt_git(wt, "rev-list", "--count", f"{base}..HEAD")
    n = int(cnt.stdout.strip()) if (cnt.returncode == 0 and cnt.stdout.strip().isdigit()) else 0
    files: list[str] = []
    if n > 0:
        d = _wt_git(wt, "diff", "--name-only", f"{base}..HEAD")
        if d.returncode == 0:
            files = [f for f in d.stdout.splitlines() if f.strip()]
    committed = n > 0 and bool(files)
    click.echo(json.dumps({"committed": committed, "head_sha": head_sha, "files_changed": files[:50]}))


@click.command("judge-status")
@click.option("--worktree", required=True, help="Iteration worktree path (contains .judge-verdict.json).")
def judge_status(worktree: str) -> None:
    """Read the judge's verdict file (the JUDGE gate); default REVERT if absent/invalid.

    The judge verdict is genuine model judgment, not derivable from disk, so the heavy
    judge agent WRITES it to ${worktree}/.judge-verdict.json as its final action (a file
    write, which the model does reliably) instead of ending a long turn with a forced
    StructuredOutput call (which it does not). A missing or malformed file is treated as
    REVERT: a judge that could not record a verdict must never accept code by default.
    """
    p = Path(worktree) / ".judge-verdict.json"
    default = {"verdict": "REVERT", "scores": {}, "directives": [], "reason": "no_verdict_file"}
    if not p.is_file():
        click.echo(json.dumps(default))
        return
    try:
        d = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        click.echo(json.dumps({**default, "reason": "unparseable_verdict_file"}))
        return
    if not isinstance(d, dict):
        click.echo(json.dumps({**default, "reason": "verdict_file_not_object"}))
        return
    v = str(d.get("verdict", "")).upper()
    if v not in ("ACCEPT", "REVISE", "REVERT"):
        click.echo(json.dumps({**default, "reason": f"bad_verdict:{v[:20]}"}))
        return
    out: dict = {"verdict": v, "scores": d.get("scores") or {}, "directives": d.get("directives") or []}
    if isinstance(d.get("mutation_score"), (int, float)):
        out["mutation_score"] = d["mutation_score"]
    click.echo(json.dumps(out))


@click.command("verify-cells")
@click.option("--module", "module", required=True, help="Module id, e.g. internal/domain/cluster.")
@click.option("--sddc", "sddc", required=True, help="Worktree (or repo) to verify against.")
@click.option("--dims", "dims", required=True, help="Comma-separated RED dimensions to verify.")
@click.option("--runtime", default=None, help="Runtime root (sets RUNTIME_ROOT for verify_evidence).")
def verify_cells(module: str, sddc: str, dims: str, runtime: str | None) -> None:
    """Run verify_evidence per RED dimension; report all_pass + per-fail directives (the ACCEPT gate).

    This is the DETERMINISTIC flip criterion the loop gates ACCEPT on: a cell flips
    GREEN only when its exact named test EXISTS and emits a real PASS run event. The
    JUDGE was observed to ACCEPT on a generic `go test` pass without the module's
    named tests existing (cluster ACCEPT with TestConfigCompat_cluster absent -> no
    flip), so the loop verifies here in code rather than trusting the judge's verdict.
    Each FAIL becomes a directive that names the exact missing/failing test so the
    next write round can fix it. Read-only.
    """
    rt = _runtime(runtime)
    ve = REPO / "deploy" / "verify_evidence.py"
    env = {**os.environ, "RUNTIME_ROOT": str(rt)}
    results: list[dict] = []
    failures: list[dict] = []
    for d in [x.strip() for x in dims.split(",") if x.strip()]:
        p = subprocess.run(
            ["python3", str(ve), "--dimension", d, "--module", module, "--sddc", sddc],
            capture_output=True, text=True, env=env, timeout=900, check=False,
        )
        try:
            r = json.loads(p.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            r = {"result": "FAIL", "dimension": d, "test": "",
                 "reason": f"verify_evidence produced no JSON (rc={p.returncode}): {(p.stderr or p.stdout).strip()[:160]}"}
        results.append(r)
        if r.get("result") != "PASS":
            test = r.get("test", "")
            failures.append({
                "type": "verify_evidence_fail", "dimension": d, "file": "test/integration", "line": 0,
                "issue": r.get("reason", "verify_evidence did not PASS"),
                "suggestion": f"author {test or 'the named test'} so `go test -tags=integration` runs and PASSES it",
            })
    all_pass = bool(results) and all(r.get("result") == "PASS" for r in results)

    # Full-package backstop. verify_evidence runs only the NAMED per-cell tests; an
    # auxiliary unit test the writer added in the same package (e.g. a String()/labels
    # table that disagrees with the renamed enum, observed 2026-06-09 provision
    # TestStepName_String) can fail while every cell test passes. Without this the cell
    # gate waves the diff through to a merge, and only the post-merge bwrap sandbox
    # (full `go test ./...`) catches it, costing a wasteful merge + hard-reset of dev.
    # Run the module's whole package here so a self-inconsistent diff becomes a REVISE
    # directive PRE-merge. Strictly tightens the gate: it can only add a failure, never
    # clear one. Fails OPEN on infrastructure errors (no toolchain / timeout) since the
    # sandbox still backstops; fails CLOSED only on a genuine test/compile failure.
    if all_pass and module:
        pkg = f"./{module.strip('/')}/..."
        from .runctx import go_bin, go_env  # local import: keep cold-start cost off the happy path
        try:
            tp = subprocess.run(
                [go_bin(), "test", "-tags=integration", "-count=1", pkg],
                cwd=sddc, capture_output=True, text=True, timeout=600, check=False,
                env=go_env(),
            )
            if tp.returncode != 0:
                tail = (tp.stdout + tp.stderr).strip()
                # surface the FAIL lines first (most actionable for the writer)
                fails = "\n".join(ln for ln in tail.splitlines()
                                  if "FAIL" in ln or "--- FAIL" in ln or ".go:" in ln)[:600]
                all_pass = False
                failures.append({
                    "type": "package_test_fail", "dimension": "_full_package",
                    "file": pkg, "line": 0,
                    "issue": f"`go test -tags=integration {pkg}` fails (the bwrap sandbox "
                             f"rejects + hard-resets on this post-merge): {fails or tail[:600]}",
                    "suggestion": "make every test in the module package pass, not only the "
                                  "named parity-cell tests; an auxiliary unit test in the package "
                                  "is failing (often a table/labels array out of sync with renamed "
                                  "constants).",
                })
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            # fail open: cannot run the toolchain here; the sandbox is the backstop.
            failures.append({
                "type": "package_test_skipped", "dimension": "_full_package",
                "file": pkg, "line": 0,
                "issue": f"could not run full-package go test ({type(e).__name__}); relying on "
                         f"the post-merge sandbox to backstop", "suggestion": "",
            })

    click.echo(json.dumps({
        "all_pass": all_pass, "failures": failures,
        "passed": [r.get("dimension") for r in results if r.get("result") == "PASS"],
    }))


def _load(state_path: Path) -> dict:
    try:
        return json.loads(state_path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_write(path: Path, data: dict) -> None:
    """Write JSON via a temp file + rename so a crash can't leave a torn state.json."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


@click.command("state-read")
@click.option("--runtime", default=None, help="Runtime root (default: AUTOSWE_RUNTIME_ROOT or canonical).")
def state_read(runtime: str | None) -> None:
    """Emit the Workflow readState() object as JSON on stdout (deterministic)."""
    rt = _runtime(runtime)
    s = _load(rt / "state.json")
    started = s.get("vertex_started_unix")
    age = (time.time() - float(started)) if started else 0.0
    out = {
        "iter": int(s.get("iter", 0)),
        "status": str(s.get("status", "UNINITIALIZED")),
        "current_vertex": str(s.get("current_vertex", "SELECT_MODULE")),
        "module": str(s.get("module") or ""),
        "revision_count": int(s.get("revision_count", 0)),
        "vertex_age_seconds": round(age, 1),
        "pause": (rt / "PAUSE").exists(),
        "pause_hard": (rt / "PAUSE_HARD").exists(),
        "history_tail": s.get("history", [])[-8:],
    }
    click.echo(json.dumps(out))


@click.command("state-merge")
@click.option("--runtime", default=None, help="Runtime root (default: AUTOSWE_RUNTIME_ROOT or canonical).")
@click.option("--mutation", required=True, help="JSON object merged into state.json.")
@click.option("--verdict", default=None, help="JSON object appended as one line to verdicts.jsonl.")
def state_merge(runtime: str | None, mutation: str, verdict: str | None) -> None:
    """Apply a mutation to state.json in code (preserve iter/epoch/history; real timestamps).

    Mutation semantics:
      - `appendHistory`: <obj>  -> pushed onto history[] with an ISO `timestamp`.
      - if `current_vertex` is set -> `vertex_started_unix` is stamped to now.
      - all other top-level keys are merged (set) into the state object.
      - `iter`/`epoch` are preserved unless the mutation sets them explicitly.
    """
    rt = _runtime(runtime)
    try:
        mut = json.loads(mutation)
    except json.JSONDecodeError as e:
        raise click.ClickException(f"--mutation is not valid JSON: {e}") from e
    if not isinstance(mut, dict):
        raise click.ClickException("--mutation must be a JSON object")

    state = _load(rt / "state.json")
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    hist_entry = mut.pop("appendHistory", None)
    if isinstance(hist_entry, dict):
        entry = dict(hist_entry)
        entry.setdefault("timestamp", now_iso)
        state.setdefault("history", []).append(entry)

    if "current_vertex" in mut:
        state["vertex_started_unix"] = int(time.time())

    # iter integrity: the workflow derives iter from a model-RELAYED state-read echo,
    # which the local model sometimes FABRICATES (observed 2026-06-08: iter 104 -> 2,
    # clobbering journey docs + reusing worktrees). Make iter deterministic + monotonic
    # here in code, where the on-disk value is ground truth: `bumpIter` increments the
    # on-disk iter; any explicit `iter` can never DECREASE it (a fabricated-low value is
    # ignored). reset-epoch sets a fresh iter via _fresh_state, not through state-merge.
    cur_iter = int(state.get("iter", 0))
    if mut.pop("bumpIter", None):
        mut["iter"] = cur_iter + 1
    if "iter" in mut:
        try:
            mut["iter"] = max(int(mut["iter"]), cur_iter)
        except (TypeError, ValueError):
            mut["iter"] = cur_iter

    state.update(mut)  # epoch survives unless mut sets it; iter is guarded above
    _atomic_write(rt / "state.json", state)

    if verdict:
        try:
            json.loads(verdict)  # validate it's a single JSON object
        except json.JSONDecodeError as e:
            raise click.ClickException(f"--verdict is not valid JSON: {e}") from e
        vpath = rt / "verdicts.jsonl"
        vpath.parent.mkdir(parents=True, exist_ok=True)
        with vpath.open("a") as f:
            f.write(verdict.strip() + "\n")

    click.echo(json.dumps({"ok": True, "iter": int(state.get("iter", 0)),
                           "status": str(state.get("status", "UNINITIALIZED"))}))
