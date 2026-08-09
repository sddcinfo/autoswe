"""generated/iter-N.md - per-iter detail document."""
from __future__ import annotations

import json

from journey_synth.models import Iter


def render(it: Iter) -> str:
    lines: list[str] = []
    lines.append(f"# iter-{it.n} - `{it.module or '?'}` - **{it.outcome or 'IN_PROGRESS'}**\n")
    if it.started_at:
        lines.append(f"_Started: {it.started_at}_")
    if it.wall_seconds is not None:
        lines.append(f"_Wall time: {int(it.wall_seconds)}s_")
    lines.append(f"_Qwen tokens: {it.qwen_tokens.total:,}_")
    lines.append(f"_Codex calls: {len(it.codex_calls)}_\n")

    # PLAN
    if it.artifacts and it.artifacts.plan_md:
        lines.append("## PLAN.md (planner output)\n")
        lines.append("```markdown")
        # Limit very long PLAN content - keep first ~80 lines
        plan_lines = it.artifacts.plan_md.splitlines()
        if len(plan_lines) > 80:
            lines.append("\n".join(plan_lines[:80]))
            lines.append(f"... (truncated, {len(plan_lines) - 80} more lines)")
        else:
            lines.append(it.artifacts.plan_md)
        lines.append("```\n")

    # PLAN_REVIEW
    if it.artifacts and it.artifacts.plan_review_json:
        pr = it.artifacts.plan_review_json
        lines.append("## Plan review verdict\n")
        lines.append(f"**Verdict:** `{pr.get('verdict', '?')}`")
        if pr.get("summary"):
            lines.append(f"**Summary:** {pr['summary']}")
        findings = pr.get("findings") or []
        if findings:
            lines.append("\n**Findings:**\n")
            for f in findings:
                lines.append(
                    f"- *{f.get('checklist_item', '?')}* "
                    f"[{f.get('severity', '?')}]: {f.get('what', '')} - "
                    f"_suggestion:_ {f.get('suggestion', '')}"
                )
        split = pr.get("split_into") or []
        if split:
            lines.append("\n**Split into:**\n")
            for s in split:
                lines.append(
                    f"- deliverable {s.get('deliverable_id', '?')}: "
                    f"{s.get('scope', '')} (cells: {s.get('parity_cells', [])})"
                )
        lines.append("")

    # Files writer produced
    if it.artifacts and it.artifacts.source_files:
        lines.append("## Files writer produced\n")
        for f in it.artifacts.source_files:
            lines.append(f"- `{f}`")
        lines.append("")

    # JUDGE
    if it.artifacts and it.artifacts.judge_json:
        j = it.artifacts.judge_json
        lines.append("## Judge verdict\n")
        lines.append(f"**Outcome:** `{j.get('outcome', '?')}`")
        scores = j.get("scores") or {}
        if scores:
            lines.append(f"**Scores:** {json.dumps(scores)}")
        if "mutation_score" in j:
            lines.append(f"**Mutation score:** {j['mutation_score']}")
        directives = j.get("directives") or []
        if directives:
            lines.append("\n**Directives:**")
            for d in directives:
                lines.append(f"```json\n{json.dumps(d, indent=2)}\n```")
        lines.append("")

    # Commit (if ACCEPT)
    if it.commit:
        lines.append("## Final commit\n")
        lines.append(f"- sha: `{it.commit.sha}`")
        lines.append(f"- subject: `{it.commit.subject}`")
        lines.append(
            f"- files changed: {len(it.commit.files_changed)} "
            f"({it.commit.insertions} insertions, {it.commit.deletions} deletions)"
        )
        for f in it.commit.files_changed:
            lines.append(f"  - `{f}`")
        lines.append("")

    # Wedges during this iter
    if it.wedges:
        lines.append("## Wedges during this iter\n")
        for w in it.wedges:
            lines.append(f"- `{w.tool}` × {w.occurrences} (hash: {w.input_hash[:8]})")
            if w.lesson:
                lines.append(f"  - lesson: {w.lesson[:200]}")
        lines.append("")

    # Restarts
    if it.restarts:
        lines.append("## Watchdog restarts during this iter\n")
        for r in it.restarts:
            lines.append(f"- {r.reason} (heartbeat {r.heartbeat_age_seconds}s stale)")
        lines.append("")

    # Codex calls
    if it.codex_calls:
        lines.append("## Codex calls\n")
        for c in it.codex_calls:
            lines.append(
                f"- {c.model} (reasoning: {c.reasoning_effort}) by `{c.agent}` "
                f"- {c.completion_tokens:,} tokens"
            )
        lines.append("")

    # Rule refinements proposed during retro
    if it.rule_refinements:
        lines.append("## Rule refinements proposed (retro)\n")
        for rr in it.rule_refinements:
            lines.append(f"- **{rr.title}** ({rr.kind}) targeting `{rr.target}`")
            if rr.rationale:
                lines.append(f"  - rationale: {rr.rationale[:200]}")
        lines.append("")

    # Completeness flags
    flags = []
    if not it.has_complete_transcripts:
        flags.append("Note: no transcripts found for this iter")
    if not it.has_complete_codex_usage:
        flags.append("Note: codex usage incomplete (subscription accounting best-effort)")
    if flags:
        lines.append("## Data completeness\n")
        for f in flags:
            lines.append(f"- {f}")
        lines.append("")

    lines.append("---\n_Synthesized from runtime artifacts; complements operator/retro narrative at `../iter-{n}.md` (if present)._\n".format(n=it.n))
    return "\n".join(lines) + "\n"
