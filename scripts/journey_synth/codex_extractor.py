"""Extract codex call metadata from Bash tool_results inside a transcript.

Codex emits sections like:

    Reading prompt from stdin...
    OpenAI Codex v0.131.0
    --------
    workdir: ~/autoswe
    model: gpt-5.6-sol
    provider: openai
    approval: never
    sandbox: read-only
    reasoning effort: high
    reasoning summaries: none
    session id: 019e43b...
    --------
    user
    <prompt content>

    codex
    <response>
    tokens used
    20448

We walk through TranscriptEvent items, find `assistant-tool-use` for Bash
that's followed by a `user-tool-result` containing a codex header, and
build a CodexCall from the metadata + tokens.
"""
from __future__ import annotations

import re
from typing import Iterable

from journey_synth.models import CodexCall, TranscriptEvent

CODEX_HEADER_RE = re.compile(
    r"OpenAI Codex v[\d.]+.*?model:\s*(?P<model>[\w.\-]+).*?"
    r"reasoning effort:\s*(?P<reasoning>\w+).*?"
    r"session id:\s*(?P<sid>[0-9a-f-]+)",
    re.DOTALL,
)
WORKDIR_RE = re.compile(r"workdir:\s*(\S+)")
TOKENS_USED_RE = re.compile(r"tokens used\s*\n?\s*([\d,]+)")


def extract_codex_calls(events: Iterable[TranscriptEvent]) -> list[CodexCall]:
    """Pair Bash tool_use → tool_result; if result contains codex header,
    extract a CodexCall."""
    out: list[CodexCall] = []
    pending_bash_agent: str | None = None
    for e in events:
        if e.role == "assistant-tool-use" and e.tool_name == "Bash":
            pending_bash_agent = e.agent_name
            continue
        if e.role == "user-tool-result" and pending_bash_agent is not None:
            text = e.tool_result_preview or ""
            m = CODEX_HEADER_RE.search(text)
            if m:
                tokens_m = TOKENS_USED_RE.search(text)
                tokens_total = (
                    int(tokens_m.group(1).replace(",", "")) if tokens_m else 0
                )
                workdir_m = WORKDIR_RE.search(text)
                # codex doesn't separate prompt/completion tokens in stdout -
                # all we get is total. Attribute as completion to keep input=0
                # consistent (input tokens go into the upstream Qwen orchestrator's
                # context, not here).
                out.append(
                    CodexCall(
                        session_id=m.group("sid"),
                        model=m.group("model"),
                        reasoning_effort=m.group("reasoning"),
                        prompt_tokens=0,
                        completion_tokens=tokens_total,
                        workdir=workdir_m.group(1) if workdir_m else None,
                        agent=pending_bash_agent,
                    )
                )
            pending_bash_agent = None
    return out
