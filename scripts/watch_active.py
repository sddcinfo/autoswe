#!/usr/bin/env python3
"""watch_active - tail whichever Claude Code transcript is currently active.

The autoswe orchestrator and its subagents each write to their own JSONL
transcript under ~/.claude/projects/<flattened-cwd>/. The "active" one is
just the most recently modified. This script polls every 2s, switches to
whichever file has the newest mtime, and pretty-prints each new turn as it
streams in.

Pretty-print rules (terse, scannable for live ops monitoring):
  - assistant turn with tool_use: "@<agent> ▶ <Tool>(<arg-preview>)"
  - assistant turn with text content: "@<agent> ◌ <first 120 chars>"
  - tool_result attachment: "  ↳ <first 80 chars>" (indented under the call)
  - other event types: skipped

Use:
  python3 ~/sddcinfo/repos/autoswe/scripts/watch_active.py
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"
# Match any project dir matching the autoswe project (flattened-cwd form)
PROJECT_GLOB = "*sddcinfo*autoswe*"
EXCLUDE_FILES = ("autosre-trust.jsonl",)  # noise
POLL_INTERVAL_S = 2.0
SWITCH_THRESHOLD_S = 5.0  # only switch if a different file has been newer for this long
MAX_LINE_LEN_PREVIEW = 120


def _candidate_files() -> list[Path]:
    files: list[Path] = []
    for proj in PROJECTS.glob(PROJECT_GLOB):
        if proj.is_dir():
            files.extend(
                f for f in proj.glob("*.jsonl") if f.name not in EXCLUDE_FILES
            )
    return files


def _newest(files: list[Path]) -> Path | None:
    if not files:
        return None
    return max(files, key=lambda f: f.stat().st_mtime)


def _agent_name(rec: dict, default: str = "main") -> str:
    """Best-effort guess at which agent wrote this turn."""
    # Subagent transcripts live under .../subagents/agent-<id>.jsonl,
    # but the records also carry parentUuid/sessionId. Use sessionId prefix.
    sid = rec.get("sessionId", "")
    return sid[:6] if sid else default


def _format_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_LINE_LEN_PREVIEW:
        return text[: MAX_LINE_LEN_PREVIEW - 1] + "…"
    return text


def _ts(rec: dict) -> str:
    """Extract a compact HH:MM:SS from the record's timestamp field."""
    raw = rec.get("timestamp", "")
    if isinstance(raw, str) and len(raw) >= 19:
        # ISO 8601 "2026-05-19T13:27:14.756Z" → "13:27:14"
        return raw[11:19]
    return "--:--:--"


def _format_record(rec: dict, agent: str) -> str | None:
    rec_type = rec.get("type", "")
    ts = _ts(rec)
    if rec_type == "assistant":
        msg = rec.get("message", {}) or {}
        content = msg.get("content") or []
        out = []
        for block in content:
            btype = block.get("type", "")
            if btype == "tool_use":
                tool = block.get("name", "?")
                inp = block.get("input", {}) or {}
                preview_keys = ("command", "file_path", "path", "prompt", "pattern", "description")
                arg_preview = ""
                for k in preview_keys:
                    if k in inp:
                        arg_preview = f"{k}={_format_text(str(inp[k]))[:80]}"
                        break
                out.append(f"{ts} @{agent} ▶ {tool}({arg_preview})")
            elif btype == "text":
                txt = block.get("text", "")
                if txt.strip():
                    out.append(f"{ts} @{agent} ◌ {_format_text(txt)}")
        return "\n".join(out) if out else None
    if rec_type == "attachment":
        attach = rec.get("attachment", {}) or {}
        if attach.get("type") == "tool_result":
            content = attach.get("content", "")
            if isinstance(content, str) and content.strip():
                return f"{ts}   ↳ {_format_text(content)[:100]}"
    if rec_type == "user":
        msg = rec.get("message", {}) or {}
        content = msg.get("content") or []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    txt = block.get("content", "")
                    if isinstance(txt, str) and txt.strip():
                        return f"{ts}   ↳ {_format_text(txt)[:100]}"
    return None


def main() -> int:
    current: Path | None = None
    pos = 0
    last_switch_t = 0.0
    print(f"watch_active - polling {PROJECTS / PROJECT_GLOB} every {POLL_INTERVAL_S}s")

    while True:
        try:
            files = _candidate_files()
            newest = _newest(files)
            now = time.time()

            # Switch to a newer file only if its mtime is genuinely fresher than current's
            if newest is not None and newest != current:
                newest_mtime = newest.stat().st_mtime
                if current is None:
                    current = newest
                    pos = 0
                    last_switch_t = now
                    print(f"\n--- tailing {current.name} ({_agent_name({'sessionId': current.stem})}) ---")
                else:
                    try:
                        curr_mtime = current.stat().st_mtime
                    except OSError:
                        curr_mtime = 0
                    if newest_mtime - curr_mtime > SWITCH_THRESHOLD_S and now - last_switch_t > SWITCH_THRESHOLD_S:
                        current = newest
                        pos = 0
                        last_switch_t = now
                        print(f"\n--- switched to {current.name} ({_agent_name({'sessionId': current.stem})}) ---")

            if current and current.exists():
                size = current.stat().st_size
                if size > pos:
                    with current.open("rb") as fh:
                        fh.seek(pos)
                        chunk = fh.read(size - pos).decode("utf-8", errors="replace")
                        pos = size
                    for line in chunk.splitlines():
                        if not line.strip():
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        agent = _agent_name(rec)
                        formatted = _format_record(rec, agent)
                        if formatted:
                            print(formatted, flush=True)
                elif size < pos:
                    # File was truncated/rotated
                    pos = 0
        except KeyboardInterrupt:
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"watch_active error: {e}", file=sys.stderr, flush=True)

        time.sleep(POLL_INTERVAL_S)


if __name__ == "__main__":
    sys.exit(main())
