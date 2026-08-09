"""RunContext.to_env() must export the plan-review-local routing vars so the
Claude Code plan-review-loop plugin reviews every plan against the local qwen
vLLM (fresh context, focused scope) for the duration of an autoswe run, with no
interactive backend prompt. AUTOSWE_RUN_ID is the plugin's autoswe-mode signal;
the CLAUDE_PLAN_REVIEW_LOCAL_* vars configure the local provider it then uses.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SCRIPTS = _REPO / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from autoswe_cli.runctx import RunContext  # noqa: E402


def _ctx(tmp_path: Path) -> RunContext:
    return RunContext(
        {
            "run_id": "env-test",
            "runs_root": str(tmp_path),
            "target": {"name": "demo"},
        }
    )


def test_to_env_signals_autoswe_mode(tmp_path):
    env = _ctx(tmp_path).to_env()
    assert env["AUTOSWE_RUN_ID"] == "env-test"
    assert env["AUTOSWE_RUN_ID"].strip()


def test_to_env_local_url_default(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOSWE_VLLM_URL", raising=False)
    env = _ctx(tmp_path).to_env()
    assert env["CLAUDE_PLAN_REVIEW_LOCAL_URL"] == "http://10.96.0.30:8010"


def test_to_env_local_url_honors_override(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOSWE_VLLM_URL", "http://127.0.0.1:9999")
    env = _ctx(tmp_path).to_env()
    assert env["CLAUDE_PLAN_REVIEW_LOCAL_URL"] == "http://127.0.0.1:9999"


def test_to_env_focused_scope(tmp_path):
    env = _ctx(tmp_path).to_env()
    assert env["CLAUDE_PLAN_REVIEW_LOCAL_MAX_TOKENS"] == "3072"
    assert env["CLAUDE_PLAN_REVIEW_LOCAL_FOCUSED"] == "1"
