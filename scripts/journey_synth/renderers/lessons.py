"""lessons.md - cumulative wedge patterns + rule refinements + bypass attempts."""
from __future__ import annotations

from collections import defaultdict

from journey_synth.models import (
    BypassAttempt,
    Iter,
    RuleRefinement,
    WedgeEvent,
)


def render(
    iters: list[Iter],
    all_wedges: list[WedgeEvent],
    all_refinements: list[RuleRefinement],
    bypass_attempts: list[BypassAttempt],
    external_judge_verdicts: list[tuple[str, str]],
) -> str:
    lines: list[str] = ["# autoswe - cumulative lessons\n"]

    # Wedge anti-patterns: group by (tool, input_hash) to deduplicate
    grouped: dict[tuple[str, str], list[WedgeEvent]] = defaultdict(list)
    for w in all_wedges:
        grouped[(w.tool, w.input_hash[:8])].append(w)
    lines.append(f"## Wedge anti-patterns ({len(grouped)} distinct)\n")
    if not grouped:
        lines.append("_None recorded._\n")
    for (tool, hsh), events in sorted(
        grouped.items(), key=lambda kv: -len(kv[1])
    ):
        first = events[0]
        lines.append(f"### {tool} (hash {hsh}) - fired {len(events)}× total\n")
        if first.lesson:
            lines.append(f"_Lesson:_ {first.lesson}\n")
        if first.input_sample:
            sample = str(first.input_sample)[:300]
            lines.append(f"_Sample input:_ `{sample}`\n")

    # Rule refinements
    lines.append("\n## Rule refinements proposed (retro)\n")
    if not all_refinements:
        lines.append("_None proposed yet._\n")
    by_kind: dict[str, list[RuleRefinement]] = defaultdict(list)
    for rr in all_refinements:
        by_kind[rr.kind].append(rr)
    for kind, items in sorted(by_kind.items()):
        lines.append(f"\n### {kind} ({len(items)})\n")
        for rr in items:
            iters_str = ",".join(str(n) for n in rr.evidence_iters) or str(rr.iter_n)
            conf = f" (confidence {rr.self_assessment_confidence}/3)" if rr.self_assessment_confidence is not None else ""
            lines.append(f"- **{rr.title}** → `{rr.target}`{conf} (iters: {iters_str})")
            if rr.rationale:
                lines.append(f"  - rationale: {rr.rationale[:250]}")

    # Orchestrator bypass attempts (from the new guard)
    lines.append("\n## Orchestrator bypass attempts (denied by guard)\n")
    if not bypass_attempts:
        lines.append("_None._\n")
    else:
        lines.append(f"_{len(bypass_attempts)} attempts denied:_\n")
        for ba in bypass_attempts[-20:]:  # last 20
            lines.append(f"- `{ba.tool}`: {ba.reason[:200]}")

    # External codex meta-judge verdict summary (last 3)
    lines.append("\n## External codex meta-judge - recent verdicts\n")
    if not external_judge_verdicts:
        lines.append("_No external-judge runs._\n")
    else:
        for ts_stem, content in external_judge_verdicts[-3:]:
            lines.append(f"\n### {ts_stem}\n")
            lines.append("```")
            preview_lines = content.splitlines()
            start = 0
            for idx, ln in enumerate(preview_lines):
                if ln.startswith("# autoswe meta-judge") or ln.startswith("## 1."):
                    start = idx
                    break
            preview = "\n".join(preview_lines[start:start + 40])
            lines.append(preview)
            lines.append("```")

    return "\n".join(lines) + "\n"
