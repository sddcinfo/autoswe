"""Render the single canonical data contract the Astro site consumes.

This replaces the old stats.json + every /api/journey/*.md aggregate fetch with
ONE structured JSON (``site-data.json``) that the static build imports directly.
Every timestamp carries both ``*Iso`` (machine) and ``*Display`` (pre-formatted
human string) so the front-end never formats a date. The dict returned here is
strict-redacted in cli.py before it is written.
"""
from __future__ import annotations

from typing import Any

from journey_synth.dates import human, human_duration

SCHEMA_VERSION = 1


def _toks(t) -> int:
    return t.total if t is not None else 0


def _codex_tokens(calls) -> int:
    return sum((c.prompt_tokens or 0) + (c.completion_tokens or 0) for c in calls)


def _slug(epoch: int, n: int) -> str:
    return f"epoch-{epoch}-iter-{n:04d}"


def _codex_for(it, codex_by_iter) -> tuple[int, int]:
    """(calls, tokens) for an iter. Prefer the codex SESSION-log correlation
    (authoritative; the judge's codex-rubric wrapper hides calls from the
    transcript), falling back to whatever the transcript extractor found."""
    cb = (codex_by_iter or {}).get(it.n)
    if cb:
        return cb.get("calls", 0), cb.get("tokens", 0)
    return len(it.codex_calls), _codex_tokens(it.codex_calls)


def _iter_row(it, epoch: int, codex_by_iter=None) -> dict[str, Any]:
    files = 0
    if it.artifacts and it.artifacts.source_files:
        files = len(it.artifacts.source_files)
    cc, ct = _codex_for(it, codex_by_iter)
    return {
        "iter": it.n,
        "epoch": epoch,
        "slug": _slug(epoch, it.n),
        "module": it.module,
        "outcome": it.outcome,
        "startedAtIso": it.started_at or "",
        "startedAtDisplay": human(it.started_at),
        "endedAtIso": it.ended_at or "",
        "endedAtDisplay": human(it.ended_at),
        "wallDisplay": human_duration(it.wall_seconds),
        "qwenTokens": _toks(it.qwen_tokens),
        "codexCalls": cc,
        "codexTokens": ct,
        "wedges": len(it.wedges),
        "revisionCount": it.revision_count,
        "files": files,
    }


def _timeline(iters, wedges, restarts, commits, epoch: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for it in iters:
        if it.started_at:
            rows.append({"iso": it.started_at, "kind": "iter-start",
                         "description": f"iter {it.n} started" + (f" - {it.module}" if it.module else "")})
        if it.ended_at and it.outcome:
            rows.append({"iso": it.ended_at, "kind": "iter-end",
                         "description": f"iter {it.n} {it.outcome}" + (f" - {it.module}" if it.module else "")})
    for c in commits:
        if c.ts_iso:
            rows.append({"iso": c.ts_iso, "kind": "commit",
                         "description": f"{c.sha} {c.subject}"})
    # wedges/restarts use unix ts -> iso via dates
    from journey_synth.dates import iso_from_unix
    for w in wedges:
        rows.append({"iso": iso_from_unix(w.ts), "kind": "wedge",
                     "description": f"self-caught loop on {w.tool} (x{w.occurrences})"})
    for r in restarts:
        rows.append({"iso": iso_from_unix(r.ts), "kind": "restart",
                     "description": f"watchdog restart (heartbeat {r.heartbeat_age_seconds}s stale)"})
    rows = [r for r in rows if r["iso"]]
    rows.sort(key=lambda r: r["iso"])
    for r in rows:
        r["display"] = human(r["iso"])
    return rows


def _cost(iters, codex_by_iter=None) -> dict[str, Any]:
    per = []
    cum_qwen = cum_codex = cum_codex_tok = 0
    for it in iters:
        q = _toks(it.qwen_tokens)
        cc, ct = _codex_for(it, codex_by_iter)
        cum_qwen += q
        cum_codex += cc
        cum_codex_tok += ct
        per.append({
            "iter": it.n, "module": it.module, "outcome": it.outcome,
            "qwenTokens": q, "codexCalls": cc, "codexTokens": ct,
            "wallDisplay": human_duration(it.wall_seconds),
            "complete": bool(it.has_complete_transcripts and it.has_complete_codex_usage),
        })
    return {
        "perIter": per,
        "cumulative": {
            "qwenTokens": cum_qwen,
            "codexCalls": cum_codex,
            "codexTokens": cum_codex_tok,
        },
        # No USD figure: local model is free + deterministic; codex is
        # subscription-billed, not per-token. Stated, never invented.
        "note": "Local-model tokens are free and on-device. The external judge is "
                "subscription-billed, not per-token, so no dollar figure is claimed.",
    }


def _lessons(wedges, refinements, bypass, meta_judge) -> dict[str, Any]:
    return {
        "wedgeLessons": [
            {"tool": w.tool, "occurrences": w.occurrences, "lesson": w.lesson}
            for w in wedges if w.lesson
        ],
        "ruleRefinements": [
            {"iter": r.iter_n, "target": r.target, "kind": r.kind, "title": r.title,
             "rationale": r.rationale}
            for r in refinements
        ],
        "bypassAttempts": [
            {"tool": b.tool, "reason": b.reason, "excerpt": b.input_excerpt}
            for b in bypass[-20:]
        ],
        "metaJudge": meta_judge,
    }


def render(
    *,
    iters,
    state,
    wedges,
    restarts,
    refinements,
    bypass,
    commits,
    parity,
    system_state,
    meta_judge,
    generated_iso,
    codex_by_iter=None,
) -> dict[str, Any]:
    st = state if isinstance(state, dict) else {}
    epoch = int(st.get("epoch", 1) or 1)
    nonbootstrap = [c for c in commits if "bootstrap" not in (c.subject or "").lower()]
    codex_calls_total = sum(v.get("calls", 0) for v in (codex_by_iter or {}).values()) \
        or sum(len(i.codex_calls) for i in iters)
    codex_tokens_total = sum(v.get("tokens", 0) for v in (codex_by_iter or {}).values()) \
        or sum(_codex_tokens(i.codex_calls) for i in iters)

    counts = parity.get("counts", {}) if parity else {}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "snapshot": {
            "epoch": epoch,
            "generatedAtIso": generated_iso,
            "generatedAtDisplay": human(generated_iso),
        },
        "current": {
            "iter": st.get("iter"),
            "module": st.get("module"),
            "vertex": st.get("current_vertex"),
            "status": st.get("status"),
        },
        "totals": {
            "itersAttempted": len(iters),
            "itersAccepted": sum(1 for i in iters if i.outcome == "ACCEPT"),
            "itersReverted": sum(1 for i in iters if i.outcome in ("REVERT", "REVISE_EXHAUSTED")),
            "itersWedged": sum(1 for i in iters if i.outcome == "WEDGED_NO_VERDICT"),
            "itersInProgress": sum(1 for i in iters if i.outcome == "IN_PROGRESS"),
            "qwenTokensTotal": sum(_toks(i.qwen_tokens) for i in iters),
            "codexCallsTotal": codex_calls_total,
            "codexTokensTotal": codex_tokens_total,
            "wedgesTotal": len(wedges),
            "bypassAttemptsDenied": len(bypass),
            "livenessRestarts": len(restarts),
            "commitsLanded": len(nonbootstrap),
        },
        "parity": {
            **(parity or {}),
            "greenCount": counts.get("green", 0),
            "redCount": counts.get("red", 0),
            "manualCount": counts.get("manual", 0),
            "naCount": counts.get("na", 0),
            "totalCount": counts.get("total", 0),
        },
        "iters": [_iter_row(it, epoch, codex_by_iter) for it in iters],
        "timeline": _timeline(iters, wedges, restarts, commits, epoch),
        "cost": _cost(iters, codex_by_iter),
        "lessons": _lessons(wedges, refinements, bypass, meta_judge),
        "systemState": {
            "series": system_state,
            "latest": system_state[-1] if system_state else None,
        },
        "commits": [
            {
                "sha": c.sha, "subject": c.subject,
                "filesChanged": len(c.files_changed),
                "insertions": c.insertions, "deletions": c.deletions,
                "iso": c.ts_iso or "", "display": human(c.ts_iso),
            }
            for c in commits
        ],
    }
