"""SUMMARY.md - top-level table of all iters."""
from __future__ import annotations

from journey_synth.models import Iter


def render(iters: list[Iter], state: dict, parity_status: dict | None = None) -> str:
    """Returns the markdown body (no privacy header - caller adds via redactor)."""
    lines: list[str] = []
    lines.append("# autoswe - rebuild journey SUMMARY\n")
    lines.append(f"_Total iters attempted: {len(iters)}_\n")

    # Outcome breakdown
    by_outcome: dict[str, int] = {}
    for i in iters:
        by_outcome[i.outcome or "UNKNOWN"] = by_outcome.get(i.outcome or "UNKNOWN", 0) + 1
    if by_outcome:
        outcome_str = " | ".join(f"{k}: {v}" for k, v in sorted(by_outcome.items()))
        lines.append(f"_Outcomes:_ {outcome_str}\n")

    total_qwen = sum((i.qwen_tokens.total for i in iters), 0)
    total_codex_calls = sum(len(i.codex_calls) for i in iters)
    total_codex_tokens = sum(c.completion_tokens for i in iters for c in i.codex_calls)
    total_wedges = sum(len(i.wedges) for i in iters)
    lines.append(
        f"_Cumulative: Qwen tokens {total_qwen:,} · Codex calls {total_codex_calls} "
        f"(~{total_codex_tokens:,} tokens) · Wedges {total_wedges}_\n\n"
    )

    if state:
        lines.append("## Current state\n")
        lines.append(f"- iter: `{state.get('iter')}`")
        lines.append(f"- status: `{state.get('status')}`")
        lines.append(f"- module: `{state.get('module')}`")
        lines.append(f"- vertex: `{state.get('current_vertex')}`\n")

    lines.append("\n## Per-iter table\n")
    lines.append(
        "| iter | module | outcome | files | Qwen tokens | Codex calls | Codex tokens | wedges | detail |"
    )
    lines.append(
        "|-----:|--------|---------|------:|------------:|------------:|-------------:|-------:|--------|"
    )
    for i in sorted(iters, key=lambda x: x.n):
        n_files = len(i.artifacts.source_files) if i.artifacts else 0
        codex_tok = sum(c.completion_tokens for c in i.codex_calls)
        link = f"[detail](generated/iter-{i.n}.md)"
        lines.append(
            f"| {i.n} | `{i.module or '?'}` | **{i.outcome or 'UNKNOWN'}** | "
            f"{n_files} | {i.qwen_tokens.total:,} | {len(i.codex_calls)} | "
            f"{codex_tok:,} | {len(i.wedges)} | {link} |"
        )

    lines.append("\n## Notes\n")
    lines.append(
        "- See `cost.md` for confidence-labeled accounting (deterministic token counts vs "
        "best-effort subscription-window usage). No $ figures are claimed.\n"
        "- See `lessons.md` for cumulative anti-patterns + applied rule refinements.\n"
        "- Per-iter detail lives at `generated/iter-N.md` (synthesizer); operator/retro "
        "narrative lives at `iter-N.md` (separate path).\n"
    )

    return "\n".join(lines) + "\n"
