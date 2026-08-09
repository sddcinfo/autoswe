"""Privacy/redaction gate. Every rendered output passes through here.

Three modes:
  - default: redact known patterns (paths, hostnames, IPs, secrets)
  - strict (--public): redact AND fail-closed if any secret pattern is
    still detected post-redaction in the output

Returns (redacted_text, privacy_level, leaks). privacy_level is `"raw"`
if no redaction patterns matched (no sensitive content seen), `"redacted"`
if any pattern was substituted. `leaks` is a list of strings describing
any patterns that BYPASSED the substitution (for strict mode failure).
"""
from __future__ import annotations

import getpass
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

# Operator/host identity is resolved at runtime so redaction is generic - it
# scrubs whoever is actually running the loop, never a hardcoded developer.
_OPERATOR = getpass.getuser()
_HOME = str(Path.home())
_HOST = socket.gethostname()

# Substitution patterns: (regex, replacement). Order matters - more
# specific patterns first.
SUBS: list[tuple[re.Pattern[str], str]] = [
    # Hostnames & internal IPs
    (re.compile(rf"\b{re.escape(_HOST)}\b"), "<host>"),
    (re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), "<private-ip>"),
    (re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "<internal-ip>"),
    # Operator paths (current user, resolved dynamically)
    (re.compile(rf"{re.escape(_HOME)}\b"), "~"),
    (re.compile(rf"\b{re.escape(_OPERATOR)}\b"), "<operator>"),
    # Codex session ids (long uuids)
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    # JWT-ish - MUST come BEFORE credential pattern so jwt isn't gobbled by `token:`
    (re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
     "<redacted:jwt>"),
    # Generic credential-looking key=value. Negative lookahead avoids
    # re-substituting already-redacted markers (e.g. `token: <redacted:jwt>`).
    (re.compile(r"(?i)\b(api[_-]?key|api[_-]?secret|password|token|bearer)\s*[:=]\s*(?!<redacted:)\S+"),
     r"\1=<redacted:credential>"),
    # GitHub PAT
    (re.compile(r"\bghp_[A-Za-z0-9]{36,}\b"), "<redacted:github-pat>"),
    # AWS access key
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<redacted:aws-key>"),
    # --- publish deny-class: machine/operator specifics the site must not carry.
    # Generated content (runtime data, commit subjects, transcripts) can mention
    # these even though the hand-written .astro narrative was genericized. Order:
    # runtime paths before the bare hardware tokens.
    (re.compile(r"~?/?\.autoswe/[^\s\"')]*"), "<runtime>"),
    (re.compile(r"~?/?\.claude/[^\s\"')]*"), "<transcripts>"),
    (re.compile(r"/data/autoswe[^\s\"')]*"), "<runtime>"),
    (re.compile(r"\bpromaxgb10[\w-]*", re.IGNORECASE), "<host>"),
    (re.compile(r"\bgrace\s*blackwell\b", re.IGNORECASE), "<device>"),
    (re.compile(r"\b(GB10|DGX(?:\s+Spark)?)\b"), "<device>"),
    (re.compile(r"\b(Tokyo|Japan)\b"), "<location>"),
    (re.compile(r"\$\s?4[,.]?0{3}\b"), "<redacted:cost>"),
    (re.compile(r"\bbmat\.co\.jp\b", re.IGNORECASE), "<domain>"),
    (re.compile(r"\bbmatjapan\b", re.IGNORECASE), "<org>"),
    # The Go rewrite target repo is not a public repo; genericize references to it
    # in generated content (commit subjects, PLAN excerpts) without touching the
    # public sibling slugs sddcinfo/sddc-cli etc (negative lookahead on -/word).
    (re.compile(r"\bsddcinfo/sddc(?![\w-])"), "the Go target repo"),
]

# Post-substitution leak-detection: if any of these match the ALREADY-redacted
# text, strict mode fails closed.
LEAK_DETECTORS: list[tuple[str, re.Pattern[str]]] = [
    ("private-ip-bare", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
    ("operator-home", re.compile(rf"{re.escape(_HOME)}\b")),
    ("operator-name", re.compile(rf"\b{re.escape(_OPERATOR)}\b")),
    ("uuid", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("github-pat", re.compile(r"\bghp_[A-Za-z0-9]{36,}\b")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    # publish deny-class strict catches
    ("hardware", re.compile(r"\b(GB10|DGX|grace\s*blackwell)\b", re.IGNORECASE)),
    ("location", re.compile(r"\b(Tokyo|Japan)\b")),
    ("company-domain", re.compile(r"\bbmat\.co\.jp\b", re.IGNORECASE)),
    ("legacy-org", re.compile(r"\bbmatjapan\b", re.IGNORECASE)),
    ("runtime-path", re.compile(r"\.autoswe/|\.claude/|/data/autoswe")),
    ("operator-hostname", re.compile(r"\bpromaxgb10", re.IGNORECASE)),
]


@dataclass
class RedactionResult:
    text: str
    privacy_level: str  # "raw" | "redacted"
    leaks: list[str]  # detector names that still matched (strict-mode failures)


def redact(text: str) -> RedactionResult:
    """Apply all substitutions, then run leak detectors over the result."""
    out = text
    any_substituted = False
    for pat, repl in SUBS:
        new = pat.sub(repl, out)
        if new != out:
            any_substituted = True
            out = new
    leaks: list[str] = []
    for name, pat in LEAK_DETECTORS:
        if pat.search(out):
            leaks.append(name)
    return RedactionResult(
        text=out,
        privacy_level="redacted" if any_substituted else "raw",
        leaks=leaks,
    )


def redact_obj(obj):
    """Recursively redact every string VALUE in a JSON-able structure.

    Returns ``(redacted_obj, leaks)``. Unlike ``write_with_redaction`` this
    injects no header and stays valid JSON, so it is the path for
    ``site-data.json`` and for content-collection frontmatter values. Dict KEYS
    are left untouched (they are schema field names, never sensitive).
    """
    leaks: list[str] = []

    def _walk(o):
        if isinstance(o, str):
            res = redact(o)
            leaks.extend(res.leaks)
            return res.text
        if isinstance(o, dict):
            return {k: _walk(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [_walk(v) for v in o]
        return o

    return _walk(obj), leaks


def header(privacy_level: str, generated_iso: str) -> str:
    """Privacy header that goes on the first line of every output."""
    return (
        f"<!-- AUTOSWE-SYNTHESIZED v1 - "
        f"privacy: {privacy_level} - generated: {generated_iso} -->\n"
    )


def write_with_redaction(
    out_path,
    raw_text: str,
    generated_iso: str,
    strict_public: bool = False,
) -> Tuple[bool, list[str]]:
    """Redact + header + write. Returns (succeeded, leaks).
    If strict_public and leaks detected, write nothing and return (False, leaks).
    """
    from pathlib import Path
    res = redact(raw_text)
    if strict_public and res.leaks:
        return False, res.leaks
    full = header(res.privacy_level, generated_iso) + res.text
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(full)
    return True, res.leaks


HEADER_MARKER = "<!-- AUTOSWE-SYNTHESIZED v1"


def is_synthesizer_file(path) -> bool:
    """True if the file starts with the synthesizer privacy header."""
    from pathlib import Path
    p = Path(path)
    if not p.is_file():
        return False
    try:
        with p.open() as fh:
            first = fh.readline(200)
        return HEADER_MARKER in first
    except OSError:
        return False
