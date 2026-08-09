"""Maps events (transcripts, codex calls, wedges, restarts, refinements)
to specific iters. The orchestrator's state.json history is authoritative
for iter boundaries; everything else is correlated to it.

Correlation strategies, in priority:
  1. `team_name` on a transcript event matches `sddc-iter-<N>-*` → iter N
  2. Wedge/restart `ts` falls within an iter's timestamp range → that iter
  3. Codex call inside a subagent transcript inherits the subagent's iter
  4. Git commit subject matches a recorded module/iter → that iter
  5. Else: unassigned (shown in a separate "uncorrelated" section)
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Iterable

from journey_synth.codex_extractor import extract_codex_calls
from journey_synth.models import (
    CodexCall,
    GitCommit,
    HistoryEntry,
    Iter,
    LivenessRestart,
    RuleRefinement,
    TokenUsage,
    WedgeEvent,
)
from journey_synth.parser import parse_transcript

TEAM_NAME_RE = re.compile(r"sddc[-_]iter[-_](\d+)")


def _iso_to_epoch(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _team_to_iter(team_name: str | None) -> int | None:
    if not team_name:
        return None
    m = TEAM_NAME_RE.search(team_name)
    return int(m.group(1)) if m else None


def correlate(
    history: list[HistoryEntry],
    transcripts: list[Path],
    wedges: list[WedgeEvent],
    restarts: list[LivenessRestart],
    refinements: list[RuleRefinement],
    commits: list[GitCommit],
    artifacts_reader,  # callable: int -> IterArtifacts | None
    runmap_path: "Path | None" = None,  # iter-runmap.jsonl (Workflow timestamp-window source)
) -> list[Iter]:
    """Build the full Iter list. artifacts_reader lets sources.py inject
    its read_iter_artifacts without circular imports.

    Workflow correlation (Observability pillar 3): subagents spawned by the Workflow
    carry no `team_name`, and Workflow history entries have no per-entry timestamp, so
    the AUTHORITATIVE iter↔event mapping is the timestamp window from iter-runmap.jsonl
    ({iter, epoch, started_unix, ...} written at each iter open). team_name remains a
    best-effort fast-path for any legacy/team-tagged transcripts."""

    # Determine iter universe - union of history iter numbers + any team_name
    # found in transcripts (handles in-flight iter not yet in history).
    iter_ns: set[int] = {h.iter_n for h in history}
    transcript_iters_seen: dict[int, set[str]] = defaultdict(set)
    qwen_tokens_by_iter: dict[int, TokenUsage] = defaultdict(TokenUsage)
    codex_calls_by_iter: dict[int, list[CodexCall]] = defaultdict(list)

    # Pre-build a per-iter time window from history (best-effort, legacy)
    iter_windows: dict[int, tuple[float | None, float | None]] = {}
    sorted_hist = sorted(history, key=lambda h: h.iter_n)
    for i, h in enumerate(sorted_hist):
        start = _iso_to_epoch(h.timestamp)
        end = None
        if i + 1 < len(sorted_hist):
            end = _iso_to_epoch(sorted_hist[i + 1].timestamp)
        iter_windows[h.iter_n] = (start, end)

    # AUTHORITATIVE windows from iter-runmap.jsonl (Workflow). Each entry's started_unix
    # opens that iter's window; the next iter's started_unix (by iter number) closes it.
    # Overrides history windows where present + adds in-flight iters not yet in history.
    if runmap_path is None:
        from pathlib import Path as _P
        runmap_path = _P.home() / ".autoswe" / "rebuild" / "runtime" / "iter-runmap.jsonl"
    runmap: list[tuple[int, float]] = []
    try:
        for _line in runmap_path.read_text().splitlines():
            _line = _line.strip()
            if not _line:
                continue
            _d = json.loads(_line)
            if isinstance(_d.get("iter"), int) and _d.get("started_unix") is not None:
                runmap.append((_d["iter"], float(_d["started_unix"])))
    except (OSError, ValueError, json.JSONDecodeError):
        runmap = []
    runmap.sort(key=lambda t: t[1])
    for _i, (_iter_n, _start) in enumerate(runmap):
        _end = runmap[_i + 1][1] if _i + 1 < len(runmap) else None
        iter_windows[_iter_n] = (_start, _end)
        iter_ns.add(_iter_n)

    # Walk transcripts. Attribute tokens + codex calls per EVENT (not per
    # transcript) so orchestrator transcripts spanning multiple iters get
    # accounted to the correct iter window each. Strategy per event:
    # 1. team_name on the event (subagent attribution) → exact iter match
    # 2. event ts falls within an iter's history-window → that iter
    # 3. else: drop the event from per-iter accounting (still counted
    # in transcript_iters_seen for the FIRST iter we can find)
    def _event_iter(ev) -> int | None:
        n = _team_to_iter(ev.team_name)
        if n is not None:
            return n
        ts = _iso_to_epoch(ev.ts_iso)
        if ts is None:
            return None
        for nn, (start, end) in iter_windows.items():
            if start and ts >= start and (end is None or ts < end):
                return nn
        # No window matched - fall through to "last seen iter" if any
        return None

    for tp in transcripts:
        events = list(parse_transcript(tp))
        if not events:
            continue
        # First pass: find any team_name → primary iter (for transcript listing)
        primary_iter: int | None = None
        for ev in events:
            n = _team_to_iter(ev.team_name)
            if n is not None:
                primary_iter = n
                break
        # Fallback: first event's ts window
        if primary_iter is None:
            first_ts = _iso_to_epoch(events[0].ts_iso) or 0
            for n, (start, end) in iter_windows.items():
                if start and first_ts >= start and (end is None or first_ts < end):
                    primary_iter = n
                    break
        if primary_iter is not None:
            iter_ns.add(primary_iter)
            transcript_iters_seen[primary_iter].add(tp.stem)

        # Per-event token + codex attribution
        last_iter = primary_iter  # carry forward if event's own iter resolves to None
        for ev in events:
            ev_iter = _event_iter(ev) or last_iter
            if ev_iter is None:
                continue
            last_iter = ev_iter
            iter_ns.add(ev_iter)
            if ev.tokens:
                qwen_tokens_by_iter[ev_iter] = qwen_tokens_by_iter[ev_iter] + ev.tokens

        # Extract codex calls (still per-transcript - codex header/footer
        # spans multiple events so transcript-level extraction is fine)
        for cc in extract_codex_calls(events):
            # Attribute to primary iter if we have one; else use last_iter
            cc.iter_n = primary_iter or last_iter
            if cc.iter_n is not None:
                codex_calls_by_iter[cc.iter_n].append(cc)

    wedges_by_iter: dict[int, list[WedgeEvent]] = defaultdict(list)
    for w in wedges:
        for n, (start, end) in iter_windows.items():
            if start and w.ts >= start and (end is None or w.ts < end):
                wedges_by_iter[n].append(w)
                break

    restarts_by_iter: dict[int, list[LivenessRestart]] = defaultdict(list)
    for r in restarts:
        for n, (start, end) in iter_windows.items():
            if start and r.ts >= start and (end is None or r.ts < end):
                restarts_by_iter[n].append(r)
                break

    # Rule refinements have explicit iter_n
    refinements_by_iter: dict[int, list[RuleRefinement]] = defaultdict(list)
    for rr in refinements:
        if rr.iter_n:
            refinements_by_iter[rr.iter_n].append(rr)

    # Commits: subject often has module - match against history entries' modules
    commits_by_iter: dict[int, GitCommit] = {}
    used_commits: set[str] = set()
    for h in history:
        if h.outcome != "ACCEPT":
            continue
        for c in commits:
            if h.module and h.module.split("/")[-1] in c.subject.lower():
                if h.iter_n not in commits_by_iter:
                    commits_by_iter[h.iter_n] = c
                    used_commits.add(c.sha)

    # Git-fallback inference for iters MISSING from state.json history.
    # The orchestrator's ACCEPT path doesn't always write a history entry
    # (observed for iter-10 on 2026-05-21 - separate Step E bug), but git
    # commits on the ~/sddc dev branch persist as ground truth. Fill the
    # iter-N gap when an unattributed commit's timestamp falls between
    # adjacent history iters and its subject names a module.
    history_by_n = {h.iter_n: h for h in history}
    inferred_iters: dict[int, tuple[str, GitCommit]] = {}  # iter_n -> (module, commit)
    if iter_ns:
        full_range = range(min(iter_ns), max(iter_ns) + 1)
        sorted_history_iters = sorted(history_by_n.keys())
        for n in full_range:
            if n in iter_ns:
                continue
            # Find window: previous + next history iter timestamps
            prev_ts: float | None = None
            next_ts: float | None = None
            for hn in sorted_history_iters:
                if hn < n:
                    prev_ts = _iso_to_epoch(history_by_n[hn].timestamp) or prev_ts
                elif hn > n and next_ts is None:
                    next_ts = _iso_to_epoch(history_by_n[hn].timestamp)
                    break
            # Look for unattributed commits whose ts lands in this window AND
            # whose subject names a known module (heuristic: "feat(<name>):"
            # or any path segment from prior iters' modules).
            known_module_tokens = {
                h.module.split("/")[-1].lower()
                for h in history
                if h.module
            }
            for c in commits:
                if c.sha in used_commits:
                    continue
                c_ts = _iso_to_epoch(c.ts_iso)
                if prev_ts and c_ts and c_ts < prev_ts:
                    continue
                if next_ts and c_ts and c_ts > next_ts:
                    continue
                subj = c.subject.lower()
                matched_module = None
                for tok in known_module_tokens:
                    if tok and tok in subj:
                        for h in history:
                            if h.module and h.module.endswith(f"/{tok}"):
                                matched_module = h.module
                                break
                        if matched_module:
                            break
                if matched_module:
                    inferred_iters[n] = (matched_module, c)
                    used_commits.add(c.sha)
                    iter_ns.add(n)
                    commits_by_iter[n] = c
                    break

    # Build Iter objects
    out: list[Iter] = []
    for n in sorted(iter_ns):
        h = history_by_n.get(n)
        windows = iter_windows.get(n, (None, None))
        wall = None
        if windows[0] and windows[1]:
            wall = windows[1] - windows[0]
        if h:
            module = h.module
            outcome = h.outcome or "IN_PROGRESS"
            started = h.timestamp
        elif n in inferred_iters:
            module, _ = inferred_iters[n]
            # A commit landed on dev for this iter, so the outcome is ACCEPT. Use the
            # plain enum value (models.py lists the valid set) so the iter is counted in
            # itersAccepted; the module mapping, not the accept, is what was inferred.
            outcome = "ACCEPT"
            started = inferred_iters[n][1].ts_iso
        else:
            module = None
            outcome = "IN_PROGRESS"
            started = None
        out.append(
            Iter(
                n=n,
                module=module,
                outcome=outcome,
                started_at=started,
                ended_at=None,  # could compute from history[next].timestamp
                wall_seconds=wall,
                history=h,
                artifacts=artifacts_reader(n),
                commit=commits_by_iter.get(n),
                transcripts=sorted(transcript_iters_seen.get(n, set())),
                qwen_tokens=qwen_tokens_by_iter[n],
                codex_calls=codex_calls_by_iter[n],
                wedges=wedges_by_iter[n],
                restarts=restarts_by_iter[n],
                rule_refinements=refinements_by_iter[n],
                revision_count=_count_revisions(transcript_iters_seen.get(n, set())),
                has_complete_transcripts=bool(transcript_iters_seen.get(n)),
                has_complete_codex_usage=True,  # populated when we wire codex-usage.jsonl
            )
        )
    return out


def _count_revisions(transcript_ids: Iterable[str]) -> int:
    """Approximate: count distinct writer-N agent-name suffixes seen."""
    # Conservative - we don't have agent_name here without re-parsing
    # transcripts. Leaves the renderer to compute precisely if needed.
    return 0  # filled in by per_iter renderer from parsed events
