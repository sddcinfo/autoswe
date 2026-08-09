#!/usr/bin/env python3
"""External Codex meta-judge - a full review of the whole autoswe loop.

Fired by autoswe-meta-judge.timer. Assembles the COMPLETE recent state of the
system (state, verdicts, wedge events, restarts, rule-refinements, the sddc
git log + diff, every journey entry, every archived failed variant, and EVERY
transcript modified in the last 24h across all sddc project dirs) and hands it
to Codex gpt-5.6-sol for a structured verdict.

Replaces the old codex-meta-judge.sh (Python per the org rule). Coverage fixes
vs that script:
  * gathers transcripts from ALL related project dirs, not just the autoswe one
  * per-transcript cap so every transcript is represented (a recent-tail no
    longer crowds the rest out at the global cap) - a real "review all"
  * global cap raised 200KB -> 600KB (codex hard limit ~1MB; 900KB overflowed)

Output: ~/.autoswe/rebuild/runtime/external-judge/<ts>.md (verdict) + .input.txt.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from pathlib import Path

HOME = Path.home()
RUNTIME = HOME / ".autoswe" / "rebuild" / "runtime"
OUTDIR = RUNTIME / "external-judge"
SDDC = HOME / "sddc"
# Derive the repo root from this file's location (deploy/ is at the repo root)
# rather than hardcoding the operator's checkout path.
REPO = Path(__file__).resolve().parent.parent
JOURNEY = REPO / "docs" / "journey"


def _project_slug(p: Path) -> str:
    """Claude Code's flattened-cwd form for a project dir: the absolute path
    with leading slash dropped and every '/' and '.' replaced by '-'."""
    return "-" + str(p.resolve()).lstrip("/").replace("/", "-").replace(".", "-")


PROJECTS = HOME / ".claude" / "projects"
# Transcript roots, derived from the actual repo location (not a literal
# operator path). The primary is the autoswe checkout; any sibling project
# dirs that share the repo's parent are picked up too (the loop has historically
# also recorded transcripts under the sddcinfo monorepo + a rebuild-loop dir).
TRANSCRIPT_ROOTS = [PROJECTS / _project_slug(REPO)]
for _sib in (REPO.parent.parent, SDDC.parent / "sddc-rebuild-loop"):
    _d = PROJECTS / _project_slug(_sib)
    if _d != TRANSCRIPT_ROOTS[0]:
        TRANSCRIPT_ROOTS.append(_d)

PER_TX = 6000        # per-transcript stripped cap - guarantees breadth
GLOBAL_CAP = 600_000  # codex hard limit ~1MB; 900KB overflowed, leave headroom

PROMPT = """You are the EXTERNAL META-JUDGE for an autonomous Go-rewrite system called
autoswe. A local Qwen3.6 orchestrator dispatches subagents (planner, plan-reviewer,
writer, test-judge, retro) sequentially to rewrite Python sddcinfo into Go sddc.

You are observing from OUTSIDE the loop. The input below is the FULL state of the
system right now: every transcript modified in the last 24h, every verdict, every
wedge event, every restart, every commit, every journey entry, every archived
failed variant, the current parity matrix. NOT a sample - the complete record.

Read it ALL. Synthesize it. Then return ONLY this structured markdown:

# autoswe meta-judge verdict - <iso-timestamp>

## 1. Is the loop functioning?
One of: HEALTHY | DEGRADED | WEDGED | UNCLEAR. Justify in 1-2 sentences with
specific evidence (cite a transcript line, verdict, or wedge event).

## 2. Real progress?
What concrete Go code has been produced (file names, LOC, parity cells flipped)?
What's NOT done that should be by now? Be specific.

## 3. Patterns across iters
Look at all iters together. What's the recurring failure mode (if any)? What's
the recurring win pattern (if any)? Has the orchestrator's behavior improved or
degraded over time?

## 4. Single biggest problem
The ONE thing most worth fixing. Cite specific evidence from the input.

## 5. Single concrete recommendation
What's the one thing the operator should consider doing next? (No code; just
direction.) Why this and not something else?

## 6. Health score: N/10
0 = fully wedged dead. 10 = converging cleanly toward the goal (parity-matrix
all-green). Justify in 1 sentence.

Be brutally honest. If the system is broken, say so. If iters are theatrical
(lots of tool calls, no real output), say so. Under 600 words total. Cite
evidence from the input."""


def _run(argv: list[str], cwd: Path | None = None) -> str:
    try:
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=120)
        return r.stdout
    except Exception as e:  # noqa: BLE001 - best-effort section, never abort the review
        return f"(command failed: {type(e).__name__})"


def _cat(p: Path, missing: str = "(none)") -> str:
    try:
        return p.read_text()
    except OSError:
        return missing


def strip_transcript(path: Path, sid: str) -> str:
    """Reduce a transcript JSONL to semantic content: assistant text, tool_use
    (name + 400-char preview), and tool_result (600-char, error-flagged)."""
    out: list[str] = []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    for line in lines:
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        m = e.get("message", {})
        role = m.get("role")
        prefix = f"[{sid[:8]}"
        if e.get("teamName"):
            prefix += f" team={e['teamName']}"
        if e.get("agentName"):
            prefix += f" agent={e['agentName']}"
        prefix += "]"
        if role == "assistant":
            for c in m.get("content", []):
                if c.get("type") == "text":
                    t = (c.get("text") or "").strip()
                    if t:
                        out.append(f"{prefix} TEXT: {t}")
                elif c.get("type") == "tool_use":
                    inp = c.get("input", {})
                    preview = inp.get("command") or inp.get("file_path") or inp.get("prompt") or str(inp)
                    out.append(f"{prefix} TOOL: {c.get('name')}({str(preview)[:400]})")
        elif role == "user":
            for c in m.get("content", []):
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    cn = c.get("content", "")
                    if isinstance(cn, list):
                        cn = " ".join(x.get("text", "") for x in cn if isinstance(x, dict))
                    short = str(cn)[:600].replace("\n", " / ")
                    err = " [ERR]" if c.get("is_error") else ""
                    out.append(f"{prefix}   -> {err}{short}")
    return "\n".join(out)


def gather() -> str:
    parts: list[str] = []
    a = parts.append
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    a(f"# AUTOSWE FULL META-JUDGE INPUT @ {ts}\n")

    a("## state.json (current)")
    a(_cat(RUNTIME / "state.json", "(missing)"))
    a("\n## state-heartbeat.json")
    hb_raw = _cat(RUNTIME / "state-heartbeat.json", "(missing)")
    a(hb_raw)
    try:
        hb = json.loads(hb_raw).get("last_heartbeat_unix", 0)
        if hb:
            a(f"Heartbeat age: {int(dt.datetime.now().timestamp()) - int(hb)}s")
    except (json.JSONDecodeError, ValueError, TypeError):
        pass

    for name, fn in [
        ("verdicts.jsonl (FULL)", "verdicts.jsonl"),
        ("wedge-events.jsonl (FULL)", "wedge-events.jsonl"),
        ("wedge-lessons.jsonl (FULL)", "wedge-lessons.jsonl"),
        ("liveness-restarts.jsonl (FULL)", "liveness-restarts.jsonl"),
        ("rule-refinements.jsonl (FULL - what retro is proposing)", "rule-refinements.jsonl"),
        ("planned-followups.jsonl (FULL - what scope_down queued)", "planned-followups.jsonl"),
    ]:
        a(f"\n## {name}")
        a(_cat(RUNTIME / fn))

    a("\n## ~/sddc git log (FULL since bootstrap)")
    a(_run(["git", "-C", str(SDDC), "log", "--oneline"]) or "(no git)")

    bootstrap = ""
    for ln in _run(["git", "-C", str(SDDC), "log", "--oneline", "--all"]).splitlines():
        if "fix(bootstrap)" in ln or "bootstrap:" in ln:
            bootstrap = ln.split()[0]
    if bootstrap:
        a("\n## ~/sddc diff stat against bootstrap")
        a(_run(["git", "-C", str(SDDC), "diff", "--stat", bootstrap]))
        a("\n## ~/sddc full diff against bootstrap (truncated to 50KB)")
        a(_run(["git", "-C", str(SDDC), "diff", bootstrap])[:51200])

    a("\n## ~/sddc current internal/ tree")
    a(_run(["find", str(SDDC / "internal"), "-type", "f", "-name", "*.go"]))

    a("\n## docs/journey/ entries (FULL)")
    for f in sorted(JOURNEY.glob("*.md")):
        a(f"\n### {f.name}")
        a(_cat(f))

    a("\n## runtime/archive/ (failed/REVERTed variants)")
    arch = RUNTIME / "archive"
    if arch.is_dir():
        for f in sorted(arch.rglob("*")):
            if f.suffix in (".json", ".md"):
                a(f"\n### {f}")
                a(_cat(f)[:4000])
    else:
        a("(none)")

    a("\n## ALL transcripts modified in the last 24h (stripped; per-transcript "
      f"capped to {PER_TX}B so EVERY transcript is represented)")
    cutoff = dt.datetime.now().timestamp() - 86400
    seen: list[tuple[float, Path]] = []
    for root in TRANSCRIPT_ROOTS:
        if not root.is_dir():
            continue
        for p in root.rglob("*.jsonl"):
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if mt >= cutoff:
                seen.append((mt, p))
    for mt, p in sorted(seen):
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        a(f"\n### TRANSCRIPT {p.name} size={size} bytes (capped to {PER_TX}B stripped)")
        a(strip_transcript(p, p.stem)[:PER_TX])

    a("\n## acceptance/parity-matrix.yaml (FULL - done criteria)")
    a(_cat(REPO / "acceptance" / "parity-matrix.yaml", "(missing)"))

    a("\n## Most recent 10 lines of journalctl --user -u autoswe")
    a(_run(["journalctl", "--user", "-u", "autoswe", "-n", "10", "--no-pager"]))

    return "\n".join(parts)


def extract_codex(raw: str) -> str:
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
    return "\n".join(out).strip()


def main() -> int:
    os.environ["PATH"] = (
        f"{HOME}/.local/share/mise/shims:{HOME}/.local/bin:" + os.environ.get("PATH", "")
    )
    OUTDIR.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    outfile = OUTDIR / f"{ts}.md"
    inputfile = OUTDIR / f"{ts}.input.txt"

    text = gather()
    if len(text.encode()) > GLOBAL_CAP:
        note = (f"[NOTE: input tail-truncated to {GLOBAL_CAP} bytes; oldest "
                "transcripts dropped. Per-transcript cap keeps most represented.]\n")
        text = note + text.encode()[-GLOBAL_CAP:].decode(errors="replace")
    inputfile.write_text(text)
    input_size = len(text.encode())
    print(f"input collected: {input_size} bytes")

    try:
        r = subprocess.run(
            ["codex", "exec", "--skip-git-repo-check",
             "-c", "model_reasoning_effort=xhigh", PROMPT],
            input=text, capture_output=True, text=True, timeout=900,
        )
        raw = r.stdout + r.stderr
    except Exception as e:  # noqa: BLE001
        raw = f"(codex invocation failed: {type(e).__name__}: {e})"

    extracted = extract_codex(raw)
    body = extracted if extracted else "(codex extraction failed; raw tail follows)\n" + raw[-15000:]
    outfile.write_text(f"# autoswe META-JUDGE @ {ts}\ninput size: {input_size} bytes\n\n{body}\n")

    print(f"=== META-JUDGE @ {ts} ===")
    print(f"input: {input_size} bytes; output: {outfile.stat().st_size} bytes")
    print(f"=== full verdict: {outfile} ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
