"""Codex post-process for journey docs.

prose-hygiene: allow  (this file's rewrite prompt necessarily names the AI-speak
cliches it strips, so the prose-hygiene gate must skip it.)


The deterministic Python renderers produce factually correct markdown but
with AI-speak phrasing and gratuitous emdashes that the operator does not
want. Per the 2026-05-21 direction, run the rendered output through codex
gpt-5.6-sol with a narrow rewrite prompt to strip those patterns while
preserving structure + factual content.

Caching: SHA256 of input markdown keys a JSON cache so re-runs of the
synthesizer on unchanged input return the same cleaned text without
re-paying for codex.

Failure mode: any error or timeout returns the raw input - never blocks
the synth from writing output. The synth must remain operational without
codex.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

_CACHE_PATH = Path.home() / ".autoswe/rebuild/runtime/journey-codex-cache.json"
# 90s was too tight for lessons.md (~22KB at last measurement); 240s gives
# headroom for the file growing as more wedge-lessons and rule-refinements
# accumulate. On timeout we fall through to raw markdown, so this isn't
# a hard cap on the synth's overall latency.
_CODEX_TIMEOUT_S = 240

_PROMPT_TEMPLATE = """Rewrite this markdown to remove AI-speak phrasing and emdashes.

Rules:
1. Replace every emdash character with a comma, semicolon, or new sentence. No emdashes allowed in output.
2. Strip hedging phrasing: "appears to", "seems to", "is intended to", "may be", "looks like", "in order to". Rewrite the sentence directly.
3. Strip AI cliches: "leverages", "utilizes", "navigates", "delves into", "let me", "I'll now", "in the realm of", "it is worth noting".
4. Preserve every fact, number, file path, code block, table cell, link, and HTML comment exactly as-is. Including the AUTOSWE-SYNTHESIZED header comment at the top.
5. Preserve section headings and the markdown structure verbatim.
6. Output only the rewritten markdown. No preamble. No commentary about what you changed. No backtick fence around the output.

Input markdown follows below the line.
---
"""


def _load_cache() -> dict[str, str]:
    if not _CACHE_PATH.exists():
        return {}
    try:
        data = json.loads(_CACHE_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_cache(cache: dict[str, str]) -> None:
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(json.dumps(cache))
    except OSError:
        pass


def _looks_corrupted(original: str, cleaned: str) -> bool:
    """Heuristic guards: codex sometimes ignores the prompt and prepends
    commentary, or omits sections, or wraps in a backtick fence."""
    if not cleaned.strip():
        return True
    if len(cleaned) > len(original) * 2:
        return True
    if len(cleaned) < len(original) * 0.4:
        return True
    if cleaned.lstrip().startswith("```"):
        return True
    # The renderer-authored output starts with `<!-- AUTOSWE-SYNTHESIZED v1`.
    # If the cleaned version dropped the header comment, codex stripped
    # something it was told to preserve.
    if original.startswith("<!--") and not cleaned.lstrip().startswith("<!--"):
        return True
    return False


def clean_markdown(md: str, *, label: str = "doc") -> str:
    """Rewrite markdown via codex to strip AI-speak and emdashes.

    Returns the cleaned markdown on success. Returns the unmodified input
    on any failure (codex unavailable, timeout, looks-corrupted output,
    or env override). Caches by SHA256 of input.

    Set BMAT_JOURNEY_NO_CODEX=1 to skip cleanup entirely (useful for
    testing the renderer pipeline without codex in the loop).
    """
    if os.environ.get("BMAT_JOURNEY_NO_CODEX"):
        return md
    if not md.strip():
        return md

    h = hashlib.sha256(md.encode("utf-8")).hexdigest()
    cache = _load_cache()
    if h in cache:
        return cache[h]

    try:
        prompt = _PROMPT_TEMPLATE + md
        result = subprocess.run(
            [
                "codex",
                "exec",
                "--skip-git-repo-check",
                "-c",
                'model_reasoning_effort="low"',
                prompt,
            ],
            capture_output=True,
            text=True,
            timeout=_CODEX_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"codex_cleanup[{label}]: skipped ({type(e).__name__})", file=sys.stderr)
        return md

    if result.returncode != 0:
        print(
            f"codex_cleanup[{label}]: codex exit {result.returncode}, keeping raw",
            file=sys.stderr,
        )
        return md

    cleaned = result.stdout.strip()
    if _looks_corrupted(md, cleaned):
        print(
            f"codex_cleanup[{label}]: output failed sanity check, keeping raw",
            file=sys.stderr,
        )
        return md

    cache[h] = cleaned
    _save_cache(cache)
    return cleaned
