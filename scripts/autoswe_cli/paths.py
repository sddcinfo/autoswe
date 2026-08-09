"""Central path + constant definitions for the autoswe operator CLI.

Single source of truth so the TUI, ops commands, the loop wrapper, and the sandbox
all agree on where runtime state lives. Mirrors the layout documented in AGENTS.md
(`~/.autoswe/rebuild/runtime/`).
"""
from __future__ import annotations

from pathlib import Path

from . import runctx
from .runctx import autoswe_repo_root  # noqa: F401  re-export: canonical repo-root helper

# These module constants are the back-compat surface many modules import
# (`from .paths import PARITY, RUNTIME, REPO`). They resolve through the ACTIVE run
# (AUTOSWE_RUN_CONFIG) so a config run's children get run-scoped values, while the
# legacy run (no config) gets the historical canonical paths unchanged. Each CLI
# call is a fresh process whose env is already set, so import-time resolution is
# correct and stable for that process.
#
# A malformed/missing AUTOSWE_RUN_CONFIG must NOT crash every CLI command at import
# (even `--help`): fall back to legacy() for these display constants. The actual
# mutating commands rebuild via from_config() and surface the real error there.
_CTX = runctx.RunContext.active_or_legacy()

HOME = Path.home()
RUNTIME = _CTX.runtime
REPO = _CTX.autoswe_repo
SDDC = _CTX.sddc_out
PARITY = _CTX.parity

PAUSE = RUNTIME / "PAUSE"
PAUSE_HARD = RUNTIME / "PAUSE_HARD"
STATE = RUNTIME / "state.json"
VERDICTS = RUNTIME / "verdicts.jsonl"
RULES_QUEUE = RUNTIME / "rule-refinements.jsonl"

# Per-run tmux session so a config run never collides with / kills the live one.
TMUX_SESSION = "autoswe" if _CTX.run_id == "legacy-qwen-sddc" else f"autoswe-{_CTX.run_id}"

# The Workflow script the loop invokes (the v4 cutover entry point).
WORKFLOW_SCRIPT = REPO / ".claude" / "workflows" / "rebuild-iteration-loop.js"


def proxy_base() -> str:
    """k3s-aware Anthropic-proxy base URL. Under k3s the proxy is a ClusterIP pod,
    not localhost - read autosre's k3s.yaml (kept fresh by autosre's live resolver);
    fall back to localhost for host/compose mode."""
    cfg = HOME / ".config" / "autosre" / "k3s.yaml"
    try:
        txt = cfg.read_text()
        if "managed_by: k3s" in txt:
            for line in txt.splitlines():
                if line.startswith("proxy_url:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "http://127.0.0.1:8011"
