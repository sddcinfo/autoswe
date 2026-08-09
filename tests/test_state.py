"""Regression tests for deterministic state.json mutation (autoswe state-merge/read).

These guard the bug that made the loop reset iter 44 -> 2: the Workflow used to
let a local-Qwen agent hand-edit state.json, which fabricated timestamps and
clobbered the monotonic iter. state-merge does read-merge-write in code, so iter
and epoch survive any mutation that doesn't set them explicitly.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from autoswe_cli.state import state_merge, state_read  # noqa: E402


def _seed(rt: Path, **kw) -> None:
    base = {"version": 1, "epoch": 1, "iter": 44, "status": "ITERATING",
            "current_vertex": "PLAN", "module": "internal/domain/node", "history": []}
    base.update(kw)
    (rt / "state.json").write_text(json.dumps(base))


def test_merge_preserves_iter_and_epoch(tmp_path: Path) -> None:
    _seed(tmp_path)
    r = CliRunner().invoke(state_merge, ["--runtime", str(tmp_path),
                                         "--mutation", '{"current_vertex":"SELECT_MODULE"}'])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert out["ok"] is True
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["iter"] == 44          # NOT reset
    assert state["epoch"] == 1          # preserved
    assert state["current_vertex"] == "SELECT_MODULE"
    assert "vertex_started_unix" in state  # stamped because current_vertex was set


def test_merge_appends_history_and_verdict(tmp_path: Path) -> None:
    _seed(tmp_path)
    r = CliRunner().invoke(state_merge, [
        "--runtime", str(tmp_path),
        "--mutation", '{"appendHistory":{"iter":44,"outcome":"REVERT"},"status":"ITERATING"}',
        "--verdict", '{"iter":44,"verdict":"REVERT","reason":"agent_crash"}',
    ])
    assert r.exit_code == 0, r.output
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["history"][-1]["outcome"] == "REVERT"
    assert "timestamp" in state["history"][-1]  # real ISO stamp, not model-authored
    assert "appendHistory" not in state          # consumed, not merged as a key
    verdicts = (tmp_path / "verdicts.jsonl").read_text().strip().splitlines()
    assert json.loads(verdicts[-1])["reason"] == "agent_crash"


def test_explicit_iter_set_is_honored(tmp_path: Path) -> None:
    _seed(tmp_path)
    r = CliRunner().invoke(state_merge, ["--runtime", str(tmp_path),
                                         "--mutation", '{"iter":45,"current_vertex":"PLAN"}'])
    assert r.exit_code == 0, r.output
    assert json.loads((tmp_path / "state.json").read_text())["iter"] == 45


def test_read_computes_age_and_sentinels(tmp_path: Path) -> None:
    _seed(tmp_path, vertex_started_unix=1)
    (tmp_path / "PAUSE").write_text("x")
    r = CliRunner().invoke(state_read, ["--runtime", str(tmp_path)])
    assert r.exit_code == 0, r.output
    out = json.loads(r.output)
    assert out["iter"] == 44
    assert out["pause"] is True
    assert out["pause_hard"] is False
    assert out["vertex_age_seconds"] > 0


def test_bad_mutation_json_errors(tmp_path: Path) -> None:
    _seed(tmp_path)
    r = CliRunner().invoke(state_merge, ["--runtime", str(tmp_path), "--mutation", "{not json}"])
    assert r.exit_code != 0
    # state untouched on failure
    assert json.loads((tmp_path / "state.json").read_text())["iter"] == 44


# ── vertex-result extractors (plan-status / write-status / judge-status) ─────
# These decouple "do the work" from "emit the structured result": heavy agents
# persist to disk (PLAN.md, a git commit, .judge-verdict.json) and a light agent
# reads it back here. The local model reliably does the former, not the latter.
from autoswe_cli.state import judge_status, plan_status, write_status  # noqa: E402


def test_plan_status_detects_written_and_empty(tmp_path: Path) -> None:
    # No PLAN.md -> not written.
    r = CliRunner().invoke(plan_status, ["--worktree", str(tmp_path)])
    assert json.loads(r.output)["plan_written"] is False
    # A stub under the size floor -> still not written (guards empty/placeholder files).
    (tmp_path / "PLAN.md").write_text("tiny")
    assert json.loads(CliRunner().invoke(plan_status, ["--worktree", str(tmp_path)]).output)["plan_written"] is False
    # A real plan -> written, with a summary drawn from the first content line.
    (tmp_path / "PLAN.md").write_text("# PLAN - internal/domain/cluster\n\nDo the thing in enough detail.\n")
    out = json.loads(CliRunner().invoke(plan_status, ["--worktree", str(tmp_path)]).output)
    assert out["plan_written"] is True
    assert "cluster" in out["summary"]


def test_write_status_on_dead_worktree_is_conservative(tmp_path: Path) -> None:
    # A non-git dir (e.g. an orphaned/removed worktree) must report not-committed,
    # never crash - a missing commit must never read as a successful write.
    out = json.loads(CliRunner().invoke(write_status, ["--worktree", str(tmp_path)]).output)
    assert out["committed"] is False
    assert out["head_sha"] == ""
    assert out["files_changed"] == []


def test_judge_status_missing_and_invalid_default_to_revert(tmp_path: Path) -> None:
    # Missing verdict file -> REVERT (a judge that recorded nothing must not accept).
    out = json.loads(CliRunner().invoke(judge_status, ["--worktree", str(tmp_path)]).output)
    assert out["verdict"] == "REVERT"
    assert out["reason"] == "no_verdict_file"
    # Unparseable -> REVERT.
    (tmp_path / ".judge-verdict.json").write_text("not json {")
    assert json.loads(CliRunner().invoke(judge_status, ["--worktree", str(tmp_path)]).output)["verdict"] == "REVERT"
    # Bad verdict word -> REVERT.
    (tmp_path / ".judge-verdict.json").write_text('{"verdict":"MAYBE"}')
    assert json.loads(CliRunner().invoke(judge_status, ["--worktree", str(tmp_path)]).output)["verdict"] == "REVERT"
    # Valid verdict (case-insensitive) -> honored, directives default to [].
    (tmp_path / ".judge-verdict.json").write_text('{"verdict":"accept","scores":{"static":"pass"}}')
    out = json.loads(CliRunner().invoke(judge_status, ["--worktree", str(tmp_path)]).output)
    assert out["verdict"] == "ACCEPT"
    assert out["directives"] == []
