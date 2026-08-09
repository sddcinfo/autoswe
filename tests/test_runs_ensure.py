"""Tests for `autoswe runs ensure` - the create-only-idempotent init container path.

The guarantee (Phase 2): a pod restart or `helm upgrade` re-runs `runs ensure`, which
must VERIFY an already-initialized run and exit WITHOUT re-initializing (never resetting
the frozen config / baselines / ledger / sddc_out). Only an absent/partial/tampered run
dir triggers a real init.
"""

from __future__ import annotations

import hashlib
import json
import textwrap

import yaml
from click.testing import CliRunner

from autoswe_cli import runs
from autoswe_cli.runs import _existing_run_valid, runs_ensure_cmd


def _write_config(tmp_path) -> str:
    cfg = tmp_path / "src-config.yaml"
    cfg.write_text(textwrap.dedent(f"""
        run_id: ensure-test
        runs_root: {tmp_path / "runs"}
        repo: {tmp_path / "harness"}
        target:
          name: demo
          source_repo: {tmp_path / "src"}
        models:
          all: claude-sonnet-5/high
          judge: {{provider: codex, model: gpt-5.6-sol, reasoning: xhigh}}
          reviewer: {{provider: codex, model: gpt-5.6-sol, reasoning: xhigh}}
    """).strip() + "\n")
    return str(cfg)


def _fake_initialized(tmp_path, *, sha_matches: bool = True) -> None:
    """Materialize a minimal valid (or sha-tampered) initialized run dir."""
    run_dir = tmp_path / "runs" / "ensure-test"
    run_dir.mkdir(parents=True)
    snap = run_dir / "run-config.yaml"
    snap.write_text(yaml.safe_dump({"run_id": "ensure-test"}))
    recorded = hashlib.sha256(snap.read_bytes()).hexdigest()
    if not sha_matches:
        recorded = "0" * 64
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "ensure-test", "config_sha256": recorded}))


def test_existing_run_valid_false_when_absent(tmp_path) -> None:
    ok, why = _existing_run_valid(_write_config(tmp_path))
    assert ok is False and "no frozen snapshot" in why


def test_existing_run_valid_true_when_matching(tmp_path) -> None:
    cfg = _write_config(tmp_path)
    _fake_initialized(tmp_path)
    ok, why = _existing_run_valid(cfg)
    assert ok is True and why == "already initialized"


def test_existing_run_valid_false_on_sha_tamper(tmp_path) -> None:
    cfg = _write_config(tmp_path)
    _fake_initialized(tmp_path, sha_matches=False)
    ok, why = _existing_run_valid(cfg)
    assert ok is False and "sha" in why


def test_ensure_skips_init_when_already_initialized(tmp_path, monkeypatch) -> None:
    cfg = _write_config(tmp_path)
    _fake_initialized(tmp_path)

    def boom(*_a, **_k):
        raise AssertionError("ensure must NOT re-init an already-initialized run")

    monkeypatch.setattr(runs, "_init_run", boom)
    result = CliRunner().invoke(runs_ensure_cmd, ["--config", cfg])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ensured"] == "existing"


def test_ensure_initializes_when_absent(tmp_path, monkeypatch) -> None:
    cfg = _write_config(tmp_path)
    called = {"force": None}

    def fake_init(config_path, force):
        called["force"] = force
        return {"ok": True, "run_dir": "x"}

    monkeypatch.setattr(runs, "_init_run", fake_init)
    result = CliRunner().invoke(runs_ensure_cmd, ["--config", cfg])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ensured"] == "initialized"
    assert called["force"] is True  # force-cleans any partial dir


def test_ensure_reinitializes_on_tamper(tmp_path, monkeypatch) -> None:
    cfg = _write_config(tmp_path)
    _fake_initialized(tmp_path, sha_matches=False)
    monkeypatch.setattr(runs, "_init_run", lambda *_a, **_k: {"ok": True})
    result = CliRunner().invoke(runs_ensure_cmd, ["--config", cfg])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ensured"] == "initialized"
