"""cost.md - separated accounting axes (tokens deterministic; subscription
best-effort; USD never claimed)."""
from __future__ import annotations

from journey_synth.models import Iter


def render(iters: list[Iter]) -> str:
    lines: list[str] = []
    lines.append("# autoswe - cost accounting\n")
    lines.append(
        "_All figures separate three axes: deterministic token counts (from "
        "transcripts), best-effort subscription-window usage (from "
        "`codex-usage.jsonl`), and token-rate USD (never claimed; Qwen is "
        "local-only, Codex is subscription-billed not per-token)._\n"
    )

    # Per-iter table
    lines.append("\n## Per-iter accounting\n")
    lines.append(
        "| iter | module | outcome | Qwen tokens (in/out/cache_create/cache_read) | Codex calls | Codex tokens (best-effort) | wall (s) | confidence |"
    )
    lines.append(
        "|-----:|--------|---------|---------------------------------------------|------------:|---------------------------:|---------:|------------|"
    )
    total_qwen = 0
    total_codex_tokens = 0
    total_codex_calls = 0
    total_wall = 0.0
    accept_count = 0
    for i in sorted(iters, key=lambda x: x.n):
        q = i.qwen_tokens
        qwen_str = f"{q.input_tokens:,}/{q.output_tokens:,}/{q.cache_creation_input_tokens:,}/{q.cache_read_input_tokens:,}"
        cc = sum(c.completion_tokens for c in i.codex_calls)
        confidence = "complete" if i.has_complete_transcripts and i.has_complete_codex_usage else "incomplete"
        wall = f"{int(i.wall_seconds)}" if i.wall_seconds else "-"
        lines.append(
            f"| {i.n} | `{i.module or '?'}` | {i.outcome or '?'} | {qwen_str} | "
            f"{len(i.codex_calls)} | {cc:,} | {wall} | {confidence} |"
        )
        total_qwen += q.total
        total_codex_tokens += cc
        total_codex_calls += len(i.codex_calls)
        if i.wall_seconds:
            total_wall += i.wall_seconds
        if i.outcome == "ACCEPT":
            accept_count += 1

    # Cumulative
    lines.append("\n## Cumulative (deterministic columns only)\n")
    lines.append(f"- Qwen tokens total: **{total_qwen:,}**")
    lines.append(f"- Codex calls total: **{total_codex_calls}**")
    lines.append(f"- Codex tokens total (best-effort from stdout): **{total_codex_tokens:,}**")
    lines.append(f"- Wall time total: **{int(total_wall)}s** ({total_wall/60:.1f}min)")
    lines.append(f"- ACCEPT iters: **{accept_count}**")
    if accept_count > 0:
        lines.append(
            f"- Wall-time / ACCEPT-iter: **{int(total_wall/accept_count)}s**"
        )
        lines.append(
            f"- Qwen tokens / ACCEPT-iter: **{total_qwen // accept_count:,}**"
        )

    # USD note
    lines.append("\n## USD figures\n")
    lines.append(
        "- **Qwen3.6** (local vLLM on GB10): `$0` (no per-token API charges; "
        "GPU/electricity costs are out-of-scope for this accounting)\n"
        "- **Codex GPT-5.5**: `$N/A` (subscription plan billing; not per-token). "
        "5h-window usage tracking lives in `~/.autoswe/rebuild/runtime/codex-usage.jsonl` "
        "(when populated) and is flagged as best-effort.\n"
        "- No `$/iter` or `$/ACCEPT-iter` is claimed - those would require "
        "per-token billed APIs in the loop, which there are none today.\n"
    )

    return "\n".join(lines) + "\n"
