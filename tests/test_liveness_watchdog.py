"""Tests for the phase-aware liveness watchdog decision (deploy/liveness-watchdog.py)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_WD_PATH = Path(__file__).resolve().parents[1] / "deploy" / "liveness-watchdog.py"
_spec = importlib.util.spec_from_file_location("liveness_watchdog", _WD_PATH)
wd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wd)  # type: ignore[union-attr]

NOW = 1_000_000.0


def _state(vertex: str, started_ago: float | None) -> dict:
    s: dict = {"current_vertex": vertex, "iter": 5}
    if started_ago is not None:
        s["vertex_started_unix"] = NOW - started_ago
    return s


def test_vertex_within_budget_no_restart() -> None:
    # JUDGE budget 1200s; 1100s in → fine.
    restart, _ = wd._should_restart(_state("JUDGE", 1100), {}, NOW)
    assert restart is False


def test_vertex_over_budget_restarts() -> None:
    # PLAN budget 600s; 700s in → wedged.
    restart, reason = wd._should_restart(_state("PLAN", 700), {}, NOW)
    assert restart is True and "PLAN" in reason


def test_accept_over_budget_restarts() -> None:
    restart, _ = wd._should_restart(_state("ACCEPT", 1000), {}, NOW)  # budget 900
    assert restart is True


def test_judge_long_but_within_budget_not_killed() -> None:
    # The whole point: a long judge with no tool calls must NOT be restarted
    # before its 1200s budget even though a heartbeat would look stale.
    restart, _ = wd._should_restart(
        _state("JUDGE", 800), {"last_heartbeat_unix": NOW - 800}, NOW
    )
    assert restart is False


def test_unknown_vertex_uses_default_budget() -> None:
    restart, _ = wd._should_restart(_state("WEIRD", 1300), {}, NOW)  # default 1200
    assert restart is True
    restart2, _ = wd._should_restart(_state("WEIRD", 1100), {}, NOW)
    assert restart2 is False


def test_fallback_heartbeat_stale_restarts() -> None:
    # No vertex_started_unix (prose loop) → heartbeat staleness governs.
    restart, reason = wd._should_restart(
        {"current_vertex": "PLAN"}, {"last_heartbeat_unix": NOW - 1000}, NOW
    )
    assert restart is True and "heartbeat" in reason


def test_fallback_heartbeat_fresh_no_restart() -> None:
    restart, _ = wd._should_restart(
        {"current_vertex": "PLAN"}, {"last_heartbeat_unix": NOW - 100}, NOW
    )
    assert restart is False


def test_no_signals_no_restart() -> None:
    assert wd._should_restart({}, {}, NOW)[0] is False


# ── self-bounding restart cap (storm backstop, independent of PAUSE_HARD) ──────────────

def test_recent_restart_count_absent_log_is_zero(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(wd, "RESTARTS_LOG", tmp_path / "liveness-restarts.jsonl")
    assert wd._recent_restart_count(NOW) == 0


def test_recent_restart_count_windows(tmp_path: Path, monkeypatch) -> None:
    log = tmp_path / "liveness-restarts.jsonl"
    monkeypatch.setattr(wd, "RESTARTS_LOG", log)
    fresh = NOW - 10
    stale = NOW - wd.RESTART_WINDOW_S - 10  # outside the rolling window
    log.write_text(json.dumps({"ts": fresh}) + "\n" + json.dumps({"ts": stale}) + "\n")
    assert wd._recent_restart_count(NOW) == 1


def test_recent_restart_count_fail_closed_on_corruption(tmp_path: Path, monkeypatch) -> None:
    # A corrupt-but-readable restart log must fail closed (huge), never under-count, so the
    # cap still fires and the watchdog refuses to keep restarting into a storm.
    log = tmp_path / "liveness-restarts.jsonl"
    monkeypatch.setattr(wd, "RESTARTS_LOG", log)
    log.write_text(json.dumps({"ts": NOW}) + "\nnot json\n")
    assert wd._recent_restart_count(NOW) >= (1 << 20)
    log.write_text(json.dumps({"no_ts": True}) + "\n")  # missing ts is corruption too
    assert wd._recent_restart_count(NOW) >= (1 << 20)


def test_recent_restart_count_fail_closed_on_schema_invalid_ts(tmp_path: Path, monkeypatch) -> None:
    # A `ts` that parses but is not a finite real number (false->0.0, NaN) must fail closed,
    # not silently under-count - same sneaky path as the wrapper ledger.
    log = tmp_path / "liveness-restarts.jsonl"
    monkeypatch.setattr(wd, "RESTARTS_LOG", log)
    for bad in ('{"ts": false}', '{"ts": NaN}', '{"ts": Infinity}', '{"ts": "123"}', '{"ts": null}'):
        log.write_text(bad + "\n")
        assert wd._recent_restart_count(NOW) >= (1 << 20), bad
