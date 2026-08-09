"""Dataclasses for journey_synth.

Every reader in `sources.py` returns one of these. Every renderer consumes
some subset. Keeps the surface area between layers explicit.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class TokenUsage:
    """Per-turn or aggregated token counts."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    @property
    def total(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_creation_input_tokens
            + self.cache_read_input_tokens
        )

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_creation_input_tokens + other.cache_creation_input_tokens,
            self.cache_read_input_tokens + other.cache_read_input_tokens,
        )


@dataclass
class CodexCall:
    """A single `codex exec` invocation found in a Bash tool_result."""

    session_id: str
    model: str
    reasoning_effort: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    workdir: str | None = None
    iter_n: int | None = None  # populated by iter_correlator
    agent: str | None = None  # which subagent made the call (e.g. judge)


@dataclass
class TranscriptEvent:
    """A single semantically-meaningful event in a transcript JSONL."""

    transcript_id: str
    ts_iso: str | None
    role: Literal["assistant-text", "assistant-tool-use", "user-tool-result"]
    agent_name: str | None  # main has None; subagents have "planner", "writer", etc.
    team_name: str | None  # "sddc-iter-2-..." or None
    model: str | None
    tool_name: str | None = None  # for tool_use / tool_result
    tool_input_preview: str | None = None  # truncated
    tool_result_preview: str | None = None  # truncated
    is_error: bool = False
    text: str | None = None  # for assistant-text
    tokens: TokenUsage | None = None  # only on assistant messages with usage


@dataclass
class WedgeEvent:
    """A loop_detector retry-loop trigger."""

    ts: float
    tool: str
    input_hash: str
    occurrences: int
    window_seconds: float
    lesson: str | None = None  # from wedge-lessons.jsonl, paired by ts
    input_sample: dict[str, Any] | None = None


@dataclass
class LivenessRestart:
    """A watchdog-driven autoswe.service restart."""

    ts: float
    heartbeat_age_seconds: int
    iter_n: int | None
    status_at_restart: str
    reason: str


@dataclass
class RuleRefinement:
    """A retro-proposed rule change."""

    proposed_at: str
    iter_n: int
    target: str
    kind: str
    title: str
    proposed_change: str | None
    rationale: str | None
    evidence_iters: list[int] = field(default_factory=list)
    self_assessment_confidence: int | None = None


@dataclass
class IterArtifacts:
    """Files in a per-iter worktree (or archive) directory."""

    iter_n: int
    plan_md: str | None  # PLAN.md content
    plan_review_json: dict[str, Any] | None  # PLAN_REVIEW.json parsed
    judge_json: dict[str, Any] | None  # JUDGE.json parsed
    flag_files: list[str] = field(default_factory=list)  # which .<role>-done exist
    source_files: list[str] = field(default_factory=list)  # all *.go in worktree


@dataclass
class GitCommit:
    """One commit in ~/sddc."""

    sha: str
    subject: str
    files_changed: list[str] = field(default_factory=list)
    insertions: int = 0
    deletions: int = 0
    ts_iso: str | None = None
    iter_n: int | None = None  # populated if subject mentions iter or via correlation


@dataclass
class HistoryEntry:
    """One row from state.json's history array."""

    iter_n: int
    module: str | None
    action: str | None
    outcome: str | None
    timestamp: str | None
    files: list[str] = field(default_factory=list)
    vertex_at_interrupt: str | None = None
    note: str | None = None


@dataclass
class Iter:
    """One iteration's full picture, assembled by iter_correlator from
    everything above. The primary unit of renderer consumption."""

    n: int
    module: str | None
    outcome: str | None  # ACCEPT | REVISE_EXHAUSTED | REVERT | INTERRUPTED | WEDGED_NO_VERDICT | IN_PROGRESS
    started_at: str | None
    ended_at: str | None
    wall_seconds: float | None
    history: HistoryEntry | None  # the state.json entry
    artifacts: IterArtifacts | None  # PLAN.md, JUDGE.json, etc.
    commit: GitCommit | None  # the cherry-picked commit if ACCEPT
    transcripts: list[str] = field(default_factory=list)  # transcript IDs for this iter
    qwen_tokens: TokenUsage = field(default_factory=TokenUsage)
    codex_calls: list[CodexCall] = field(default_factory=list)
    wedges: list[WedgeEvent] = field(default_factory=list)
    restarts: list[LivenessRestart] = field(default_factory=list)
    rule_refinements: list[RuleRefinement] = field(default_factory=list)
    revision_count: int = 0  # how many writer/judge revise cycles
    # Per-source completeness flags (deterministic vs incomplete cost columns)
    has_complete_transcripts: bool = True
    has_complete_codex_usage: bool = True


@dataclass
class BypassAttempt:
    """One denied attempt logged by orchestrator_authoring_guard.py."""

    ts: float
    tool: str
    reason: str
    input_excerpt: str
