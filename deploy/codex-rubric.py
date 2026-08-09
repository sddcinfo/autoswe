#!/usr/bin/env python3
"""Run one Codex rubric prompt non-interactively and print the codex response.

The per-iter test-judge MUST call this instead of invoking `codex exec`
directly. Running codex without a closed stdin makes it block on "Reading
additional input from stdin" until the orchestrator's 10-minute judge wait
expires (the judge_timeout REVERT seen on 2026-05-22). This passes the prompt
as an argument and closes stdin, so codex returns immediately. Flags mirror
the working deploy/codex-meta-judge.sh invocation.

Usage: python3 deploy/codex-rubric.py <prompt-file>   # prints codex output
"""
from __future__ import annotations

import pathlib
import subprocess
import sys

TIMEOUT_S = 420  # comfortably under the orchestrator's 600s judge wait


def _extract_codex_section(raw: str) -> str:
    """codex exec prints sections delimited by bare 'codex' / 'tokens used'
    marker lines. Return the LAST 'codex' section; fall back to the whole
    output if the markers are absent."""
    out: list[str] = []
    in_codex = False
    for ln in raw.splitlines():
        s = ln.strip()
        if s == "codex":
            in_codex, out = True, []
            continue
        if s == "tokens used":
            if in_codex:
                return "\n".join(out).strip()
            in_codex = False
            continue
        if in_codex:
            out.append(ln)
    return "\n".join(out).strip() if out else raw.strip()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("usage: codex-rubric.py <prompt-file>", file=sys.stderr)
        return 2
    prompt = pathlib.Path(argv[0]).read_text()
    try:
        proc = subprocess.run(
            ["codex", "exec", "--skip-git-repo-check",
             "--model", "gpt-5.6-sol", "-c", "model_reasoning_effort=xhigh", prompt],
            input="", text=True, capture_output=True, timeout=TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        print('{"error": "codex timed out"}', file=sys.stderr)
        return 1
    except FileNotFoundError:
        print('{"error": "codex CLI not found on PATH"}', file=sys.stderr)
        return 1
    if proc.returncode != 0 and not proc.stdout.strip():
        sys.stderr.write(proc.stderr)
        return proc.returncode
    sys.stdout.write(_extract_codex_section(proc.stdout))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
