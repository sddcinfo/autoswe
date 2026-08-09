"""Readers for each runtime data source.

One function per source. Each returns the appropriate dataclass(es). No
correlation logic here - that lives in iter_correlator.py. Errors on
missing/malformed files are tolerated (returns empty / None) since the
synthesizer must work mid-iter and against partial state.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterator

from journey_synth.models import (
    BypassAttempt,
    GitCommit,
    HistoryEntry,
    IterArtifacts,
    LivenessRestart,
    RuleRefinement,
    WedgeEvent,
)

# Default runtime root; tests can override.
RUNTIME = Path.home() / ".autoswe" / "rebuild" / "runtime"
SDDC = Path.home() / "sddc"
# Repo root with NO monorepo assumption: AUTOSWE_REPO_ROOT wins, else derived
# from this file's location (scripts/journey_synth/sources.py) rather than a
# hardcoded operator checkout path. Single canonical contract shared with
# autoswe_cli.paths.autoswe_repo_root().
AUTOSWE_REPO = Path(
    os.environ.get("AUTOSWE_REPO_ROOT", str(Path(__file__).resolve().parent.parent.parent))
).expanduser()


def _project_slug(p: Path) -> str:
    """Claude Code's flattened-cwd form for a project dir: the absolute path
    with leading slash dropped and every '/' and '.' replaced by '-'."""
    return "-" + str(p.resolve()).lstrip("/").replace("/", "-").replace(".", "-")


TRANSCRIPTS_DIR = (
    Path.home() / ".claude" / "projects" / _project_slug(AUTOSWE_REPO)
)


def _iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Yield parsed JSON objects from a JSONL file. Skips blank/bad lines."""
    if not path.exists():
        return
    try:
        text = path.read_text()
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def read_state(runtime: Path = RUNTIME) -> dict[str, Any]:
    p = runtime / "state.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def read_history(runtime: Path = RUNTIME) -> list[HistoryEntry]:
    """state.json.history → list of HistoryEntry."""
    state = read_state(runtime)
    out: list[HistoryEntry] = []
    for h in state.get("history", []):
        if not isinstance(h, dict):
            continue
        # History entries use either `outcome` (wedges, interruptions) or
        # `verdict` (judge-level decisions: ACCEPT, REVISE, REVERT). Prefer
        # `verdict` when present - that's the post-judge classification - and
        # fall back to `outcome` for non-judge entries. Without this, REVERT
        # iters whose entry only sets `verdict` showed up as UNKNOWN in the
        # rendered summary.
        outcome = h.get("verdict") or h.get("outcome")
        # Also normalize: REVISE_EXHAUSTED→REVERT (the state machine treats
        # REVISE × 3 as a hard REVERT but some entries leave the literal
        # "REVISE" in the verdict field with a revision_count==3 marker).
        if outcome == "REVISE" and int(h.get("revision_count", 0)) >= 3:
            outcome = "REVERT"
        out.append(
            HistoryEntry(
                iter_n=int(h.get("iter", 0)),
                module=h.get("module"),
                action=h.get("action"),
                outcome=outcome,
                timestamp=h.get("timestamp"),
                files=list(h.get("files", []) or h.get("files_produced", []) or []),
                vertex_at_interrupt=h.get("vertex_at_interrupt"),
                note=h.get("note") or h.get("reason"),
            )
        )
    return out


def read_wedges(runtime: Path = RUNTIME) -> list[WedgeEvent]:
    """wedge-events.jsonl + paired lessons from wedge-lessons.jsonl."""
    events = list(_iter_jsonl(runtime / "wedge-events.jsonl"))
    lessons_by_ts: dict[float, dict[str, Any]] = {}
    for L in _iter_jsonl(runtime / "wedge-lessons.jsonl"):
        ts = L.get("ts")
        if isinstance(ts, (int, float)):
            lessons_by_ts[float(ts)] = L
    out: list[WedgeEvent] = []
    for e in events:
        ts = float(e.get("ts", 0))
        # Pair lesson by closest ts (within 1s) since they're written in the same hook fire
        lesson_doc = lessons_by_ts.get(ts) or next(
            (v for k, v in lessons_by_ts.items() if abs(k - ts) < 1.0),
            None,
        )
        out.append(
            WedgeEvent(
                ts=ts,
                tool=e.get("tool", ""),
                input_hash=e.get("input_hash", ""),
                occurrences=int(e.get("occurrences", 0)),
                window_seconds=float(e.get("window_seconds", 0)),
                lesson=(lesson_doc or {}).get("lesson"),
                input_sample=(lesson_doc or {}).get("input_sample"),
            )
        )
    return out


def read_restarts(runtime: Path = RUNTIME) -> list[LivenessRestart]:
    out: list[LivenessRestart] = []
    for L in _iter_jsonl(runtime / "liveness-restarts.jsonl"):
        out.append(
            LivenessRestart(
                ts=float(L.get("ts", 0)),
                heartbeat_age_seconds=int(L.get("heartbeat_age_seconds", 0)),
                iter_n=L.get("iter"),
                status_at_restart=L.get("status", ""),
                reason=L.get("reason", ""),
            )
        )
    return out


def read_rule_refinements(runtime: Path = RUNTIME) -> list[RuleRefinement]:
    out: list[RuleRefinement] = []
    for L in _iter_jsonl(runtime / "rule-refinements.jsonl"):
        out.append(
            RuleRefinement(
                proposed_at=L.get("proposed_at", ""),
                iter_n=int(L.get("iter", 0)),
                target=L.get("target", ""),
                kind=L.get("kind", ""),
                title=L.get("title", ""),
                proposed_change=L.get("proposed_change"),
                rationale=L.get("rationale"),
                evidence_iters=list(L.get("evidence_iters", []) or []),
                self_assessment_confidence=L.get("self_assessment_confidence"),
            )
        )
    return out


def read_bypass_attempts(runtime: Path = RUNTIME) -> list[BypassAttempt]:
    out: list[BypassAttempt] = []
    for L in _iter_jsonl(runtime / "orchestrator-bypass-attempts.jsonl"):
        out.append(
            BypassAttempt(
                ts=float(L.get("ts", 0)),
                tool=L.get("tool", ""),
                reason=L.get("reason", ""),
                input_excerpt=L.get("input_excerpt", ""),
            )
        )
    return out


def read_iter_artifacts(iter_n: int, runtime: Path = RUNTIME) -> IterArtifacts | None:
    """Look in both runtime/worktrees/iter-N/ (current) and runtime/archive/iter-N/
    (archived REVERT)."""
    for parent in [runtime / "worktrees", runtime / "archive"]:
        d = parent / f"iter-{iter_n}"
        if not d.is_dir():
            continue
        plan_md = (d / "PLAN.md").read_text() if (d / "PLAN.md").exists() else None
        pr_json: dict[str, Any] | None = None
        if (d / "PLAN_REVIEW.json").exists():
            try:
                pr_json = json.loads((d / "PLAN_REVIEW.json").read_text())
            except (OSError, json.JSONDecodeError):
                pr_json = None
        j_json: dict[str, Any] | None = None
        if (d / "JUDGE.json").exists():
            try:
                j_json = json.loads((d / "JUDGE.json").read_text())
            except (OSError, json.JSONDecodeError):
                j_json = None
        flags = [
            f.name for f in d.glob(".*-done") if f.is_file()
        ]
        source_files = [
            str(p.relative_to(d))
            for p in d.rglob("*.go")
            if ".git" not in p.parts
        ]
        return IterArtifacts(
            iter_n=iter_n,
            plan_md=plan_md,
            plan_review_json=pr_json,
            judge_json=j_json,
            flag_files=sorted(flags),
            source_files=sorted(source_files),
        )
    return None


def read_sddc_commits(sddc: Path = SDDC) -> list[GitCommit]:
    """Walk ~/sddc git log + git show --stat for each commit."""
    if not (sddc / ".git").exists():
        return []
    try:
        log = subprocess.run(
            ["git", "-C", str(sddc), "log", "--reverse", "--format=%H|%s|%cI"],
            capture_output=True, text=True, check=False, timeout=15,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    out: list[GitCommit] = []
    for line in log.strip().splitlines():
        parts = line.split("|", 2)
        if len(parts) < 3:
            continue
        sha, subject, ts_iso = parts
        commit = GitCommit(sha=sha[:10], subject=subject, ts_iso=ts_iso)
        # Stat
        try:
            stat = subprocess.run(
                ["git", "-C", str(sddc), "show", "--stat", "--format=", sha],
                capture_output=True, text=True, check=False, timeout=10,
            ).stdout
            for sl in stat.strip().splitlines():
                sl = sl.strip()
                if " | " in sl:
                    commit.files_changed.append(sl.split(" | ")[0].strip())
                elif "insertion" in sl or "deletion" in sl:
                    for tok in sl.split(","):
                        tok = tok.strip()
                        if "insertion" in tok:
                            commit.insertions = int(tok.split()[0])
                        elif "deletion" in tok:
                            commit.deletions = int(tok.split()[0])
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
        out.append(commit)
    return out


def list_transcript_paths(td: Path = TRANSCRIPTS_DIR, since: float | None = None) -> list[Path]:
    """Transcript JSONL paths, sorted by mtime ascending (oldest first).

    `since` (unix ts) scopes to the CURRENT run: transcripts last modified
    before it belong to an abandoned pre-reset run and would pollute the iter
    universe (correlate derives iter numbers from sddc-iter-<N> team names, and
    iter numbers are reused after a reset). Pass state.json started_at so the
    journey/site shows only the live run, not dead iters 7..43 from before."""
    if not td.is_dir():
        return []
    paths = sorted(td.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if since is not None:
        paths = [p for p in paths if p.stat().st_mtime >= since]
    return paths


def _cell_status(cell: Any) -> str:
    """Normalize a parity cell (str or {status,reason}) to one of
    green/red/manual/na. Anything not green/manual/na buckets to red (= work
    remaining)."""
    raw = cell if isinstance(cell, str) else (cell or {}).get("status", "")
    s = str(raw).strip().lower()
    if s == "green":
        return "green"
    if s == "manual":
        return "manual"
    if s in ("n/a", "na", "none", ""):
        return "na"
    return "red"


def read_parity_matrix(repo: Path = AUTOSWE_REPO) -> dict[str, Any]:
    """Structurally parse acceptance/parity-matrix.yaml (NOT a grep) into
    dimensions + modules + per-cell status + counts. The matrix has FOUR cell
    states: green (auto-verified), red (work remaining), manual (operator-only
    dimensions a test gate can't judge), na (not applicable)."""
    import yaml  # local import: only the synth path needs it

    p = repo / "acceptance" / "parity-matrix.yaml"
    try:
        doc = yaml.safe_load(p.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {"dimensions": [], "modules": [], "counts": {}, "target_repo": None}

    dims = [
        {"id": d.get("id", ""), "description": d.get("description", "")}
        for d in (doc.get("dimensions") or [])
        if isinstance(d, dict)
    ]
    dim_ids = [d["id"] for d in dims]
    counts = {"green": 0, "red": 0, "manual": 0, "na": 0, "total": 0}
    modules: list[dict[str, Any]] = []
    for m in doc.get("modules") or []:
        if not isinstance(m, dict):
            continue
        cells_in = m.get("cells", {}) or {}
        cells: dict[str, str] = {}
        for dim in dim_ids:
            st = _cell_status(cells_in.get(dim))
            cells[dim] = st
            counts[st] = counts.get(st, 0) + 1
            counts["total"] += 1
        modules.append({
            "id": m.get("id", ""),
            "description": m.get("description", ""),
            "cells": cells,
        })
    return {
        "dimensions": dims,
        "modules": modules,
        "counts": counts,
        "target_repo": doc.get("target_repo"),
    }


def read_verdicts(runtime: Path = RUNTIME) -> list[dict[str, Any]]:
    """verdicts.jsonl -> ordered list of {iter, module, verdict, reason, sha}."""
    out: list[dict[str, Any]] = []
    for v in _iter_jsonl(runtime / "verdicts.jsonl"):
        out.append({
            "iter": v.get("iter"),
            "module": v.get("module"),
            "verdict": v.get("verdict") or v.get("action") or v.get("outcome"),
            "reason": v.get("reason"),
            "sha": (v.get("sha") or "")[:10] or None,
        })
    return out


def read_system_state_series(runtime: Path = RUNTIME, max_points: int = 120) -> list[dict[str, Any]]:
    """system-state.jsonl (written by the monitor timer) -> downsampled GPU/TPS
    time series. Keeps the most recent ``max_points`` records. Empty if the
    monitor hasn't logged yet."""
    from journey_synth.dates import human_from_unix, iso_from_unix

    records = list(_iter_jsonl(runtime / "system-state.jsonl"))
    if len(records) > max_points:
        step = len(records) / max_points
        records = [records[int(i * step)] for i in range(max_points)]
    out: list[dict[str, Any]] = []
    for r in records:
        ts = r.get("ts")
        out.append({
            "iso": iso_from_unix(ts),
            "display": human_from_unix(ts),
            "tps": r.get("tps"),
            "gpuUtil": r.get("gpu_util"),
            "gpuPowerW": r.get("gpu_power_w"),
            "gpuTempC": r.get("gpu_temp_c"),
            "green": r.get("green"),
            "red": r.get("red"),
        })
    return out


def read_meta_judge_health(runtime: Path = RUNTIME, limit: int = 12) -> list[dict[str, Any]]:
    """external-judge/*.md -> [{tsIso, display, score, summary}] (latest last).

    Health line format: ``Health score: N/10``. Timestamp from the file mtime
    (the filename stem is also a timestamp but mtime is reliable)."""
    import re as _re

    from journey_synth.dates import human_from_unix, iso_from_unix

    d = runtime / "external-judge"
    if not d.is_dir():
        return []
    files = sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime)[-limit:]
    out: list[dict[str, Any]] = []
    for f in files:
        try:
            txt = f.read_text(errors="replace")
        except OSError:
            continue
        m = _re.search(r"Health score:\s*(\d+)\s*/\s*10", txt)
        if not m:
            continue
        mtime = f.stat().st_mtime
        out.append({
            "tsIso": iso_from_unix(mtime),
            "display": human_from_unix(mtime),
            "score": int(m.group(1)),
        })
    return out


def _find_key(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


CODEX_SESSIONS = Path.home() / ".codex" / "sessions"


def read_codex_sessions(since: float | None = None) -> list[dict[str, Any]]:
    """Read Codex's NATIVE session logs (~/.codex/sessions) - the authoritative
    record of every `codex exec` call + its token usage. The autoswe judge wraps
    codex (codex-rubric.py strips the header before returning to the orchestrator),
    so the transcript-grep extractor is blind to those calls; the session logs are
    the only place the tokens survive.

    Filtered to codex_exec sessions whose cwd is under the project (autoswe repo /
    sddc / a per-iter worktree). Caller further narrows to the judge by correlating
    each session's timestamp to an iter window (excludes ad-hoc/other-repo codex
    use). Returns [{session_id, ts_iso, ts_unix, cwd, input_tokens, output_tokens,
    model}].
    """
    from journey_synth.dates import _parse

    if not CODEX_SESSIONS.is_dir():
        return []
    prefixes = (str(AUTOSWE_REPO), str(SDDC), str(RUNTIME / "worktrees"))
    out: list[dict[str, Any]] = []
    for f in CODEX_SESSIONS.rglob("*.jsonl"):
        try:
            if since is not None and f.stat().st_mtime < since - 86400:
                continue  # one day of slack vs mtime
        except OSError:
            continue
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        if not lines:
            continue
        try:
            meta = json.loads(lines[0])
        except json.JSONDecodeError:
            continue
        pl = meta.get("payload", {}) if isinstance(meta, dict) else {}
        if pl.get("originator") != "codex_exec":
            continue
        cwd = pl.get("cwd", "")
        # Path-boundary match: `/home/x/sddc` must NOT match `/home/x/sddcinfo`.
        if not any(cwd == p or cwd.startswith(p + "/") for p in prefixes):
            continue
        ts_iso = pl.get("timestamp") or meta.get("timestamp")
        dt = _parse(ts_iso)
        intok = outtok = 0
        for ln in reversed(lines):
            if "total_token_usage" not in ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            ttu = _find_key(obj, "total_token_usage")
            if isinstance(ttu, dict):
                intok = int(ttu.get("input_tokens", 0) or 0)
                outtok = int(ttu.get("output_tokens", 0) or 0)
                break
        out.append({
            "session_id": pl.get("id", ""),
            "ts_iso": ts_iso,
            "ts_unix": dt.timestamp() if dt else None,
            "cwd": cwd,
            "input_tokens": intok,
            "output_tokens": outtok,
            "model": pl.get("model") or "gpt-5.6-sol",
        })
    return out


def correlate_codex_to_iters(sessions: list[dict[str, Any]], iters) -> dict[int, dict[str, int]]:
    """Assign each codex session to the iter whose time window contains it.

    Windows are [iter.started_at, next_iter.started_at) over iters sorted by start.
    A session outside every window (ad-hoc codex use between/after iters) is
    dropped, so the per-iter + total counts reflect only judge activity during
    active iterations. Returns {iter_n: {"calls": N, "tokens": T}}.
    """
    from journey_synth.dates import _parse

    starts = []
    for it in iters:
        dt = _parse(it.started_at)
        if dt:
            starts.append((dt.timestamp(), it.n))
    starts.sort()
    if not starts:
        return {}
    # Cap the final (open-ended) window so codex run AFTER the loop finished (e.g.
    # operator/other codex use once the run is COMPLETE) is not absorbed into the
    # last iter. Individual iters are minutes; 2h is a safe ceiling.
    LAST_WINDOW_CAP_S = 2 * 3600
    by_iter: dict[int, dict[str, int]] = {}
    for s in sessions:
        ts = s.get("ts_unix")
        if ts is None:
            continue
        # find the last window whose start <= ts
        assigned = None
        for i, (st, n) in enumerate(starts):
            nxt = starts[i + 1][0] if i + 1 < len(starts) else st + LAST_WINDOW_CAP_S
            if st <= ts < nxt:
                assigned = n
                break
        if assigned is None:
            continue
        d = by_iter.setdefault(assigned, {"calls": 0, "tokens": 0})
        d["calls"] += 1
        d["tokens"] += s["input_tokens"] + s["output_tokens"]
    return by_iter


def read_external_judge_verdicts(runtime: Path = RUNTIME) -> list[tuple[str, str]]:
    """codex meta-judge outputs. Returns [(timestamp_str, content), ...]."""
    d = runtime / "external-judge"
    if not d.is_dir():
        return []
    out: list[tuple[str, str]] = []
    for f in sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime):
        try:
            # External-judge files may contain raw codex output with non-UTF-8 bytes
            out.append((f.stem, f.read_text(errors="replace")))
        except OSError:
            continue
    return out
