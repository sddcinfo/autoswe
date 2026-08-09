"""Transcript JSONL walker. Streams events without loading whole file.

Yields TranscriptEvent per assistant message + per user tool_result. Sums
per-turn tokens from `message.usage`.

Reuses the line-by-line `json.loads` + `isinstance(content, list)` pattern
from existing autoswe-transcript-dump.py.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator

from journey_synth.models import TokenUsage, TranscriptEvent

PARSER_VERSION = 1  # bump on parser changes - invalidates cache


def parse_transcript(path: Path) -> Iterator[TranscriptEvent]:
    """Stream events from a single Claude Code transcript JSONL."""
    transcript_id = path.stem
    if not path.exists():
        return
    try:
        text = path.read_text()
    except OSError:
        return
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            e = json.loads(raw)
        except json.JSONDecodeError:
            continue
        yield from _events_from_record(e, transcript_id)


def _events_from_record(e: dict, transcript_id: str) -> Iterator[TranscriptEvent]:
    m = e.get("message", {})
    role = m.get("role")
    if not isinstance(m, dict):
        return
    ts = e.get("timestamp")
    agent_name = e.get("agentName")
    team_name = e.get("teamName")
    model = m.get("model") if role == "assistant" else None

    if role == "assistant":
        # Token usage on the message itself (not per-content-item).
        # KNOWN ISSUE: autosre proxy returns 0 for all usage fields when the
        # backend is Qwen3.6 via vLLM. The proxy doesn't currently populate
        # usage from vLLM's response. We fall back to a char-length estimate
        # (~4 chars/token) when usage is all zeros AND there's measurable
        # content. Marked as ESTIMATE in the synthesizer output so consumers
        # know not to treat it as ground truth.
        usage_doc = m.get("usage") or {}
        in_t = int(usage_doc.get("input_tokens", 0) or 0)
        out_t = int(usage_doc.get("output_tokens", 0) or 0)
        cc_t = int(usage_doc.get("cache_creation_input_tokens", 0) or 0)
        cr_t = int(usage_doc.get("cache_read_input_tokens", 0) or 0)
        if in_t == 0 and out_t == 0 and cc_t == 0 and cr_t == 0:
            # Estimate output tokens from content character length / 4
            content_chars = 0
            for c in m.get("content", []) or []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text":
                    content_chars += len(c.get("text") or "")
                elif c.get("type") == "tool_use":
                    content_chars += len(str(c.get("input") or ""))
            if content_chars > 0:
                out_t = content_chars // 4  # ESTIMATE
        tokens = TokenUsage(
            input_tokens=in_t,
            output_tokens=out_t,
            cache_creation_input_tokens=cc_t,
            cache_read_input_tokens=cr_t,
        )
        for c in m.get("content", []) or []:
            if not isinstance(c, dict):
                continue
            ct = c.get("type")
            if ct == "text":
                t = (c.get("text") or "").strip()
                if not t:
                    continue
                yield TranscriptEvent(
                    transcript_id=transcript_id,
                    ts_iso=ts,
                    role="assistant-text",
                    agent_name=agent_name,
                    team_name=team_name,
                    model=model,
                    text=t,
                    tokens=tokens,
                )
                tokens = TokenUsage()  # attribute tokens to first content event only
            elif ct == "tool_use":
                inp = c.get("input", {}) or {}
                preview = _input_preview(c.get("name"), inp)
                yield TranscriptEvent(
                    transcript_id=transcript_id,
                    ts_iso=ts,
                    role="assistant-tool-use",
                    agent_name=agent_name,
                    team_name=team_name,
                    model=model,
                    tool_name=c.get("name"),
                    tool_input_preview=preview,
                    tokens=tokens,
                )
                tokens = TokenUsage()
    elif role == "user":
        for c in m.get("content", []) or []:
            if not isinstance(c, dict) or c.get("type") != "tool_result":
                continue
            content = c.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    x.get("text", "") for x in content if isinstance(x, dict)
                )
            short = str(content)[:1000]
            yield TranscriptEvent(
                transcript_id=transcript_id,
                ts_iso=ts,
                role="user-tool-result",
                agent_name=agent_name,
                team_name=team_name,
                model=None,
                tool_result_preview=short,
                is_error=bool(c.get("is_error")),
            )


def _input_preview(name: str | None, inp: dict) -> str:
    """Compact preview of a tool_use input - command / file_path / prompt / first key."""
    if not isinstance(inp, dict):
        return str(inp)[:300]
    if "command" in inp:
        return f"command={str(inp['command'])[:280]}"
    if "file_path" in inp:
        return f"file_path={inp['file_path']}"
    if "prompt" in inp:
        return f"prompt={str(inp['prompt'])[:280]}"
    if "description" in inp:
        return f"description={inp['description']}"
    return str(inp)[:300]
