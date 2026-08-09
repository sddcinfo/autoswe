"""Tests for codex session correlation (external-judge call mapping).

The judge's codex-rubric wrapper hides calls from the transcript, so calls are
read from codex's native session logs and assigned to the iter whose time window
contains them. Covers the window assignment, the open-ended last-window cap, and
the path-boundary fix (`/x/sddc` must not match `/x/sddcinfo`).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from journey_synth import sources  # noqa: E402


@dataclass
class _It:
    n: int
    started_at: str


def _s(ts_unix, sid="x"):
    return {"session_id": sid, "ts_unix": ts_unix, "input_tokens": 10, "output_tokens": 5}


def test_assigns_sessions_to_iter_windows() -> None:
    iters = [_It(1, "2026-06-01T00:00:00Z"), _It(2, "2026-06-01T01:00:00Z")]
    base = 1780000000.0
    # iter1 window [base, base+3600); iter2 window [base+3600, +cap)
    sessions = [
        _s(base + 60),       # iter 1
        _s(base + 1800),     # iter 1
        _s(base + 3700),     # iter 2
    ]
    # rebuild windows around the same base by overriding started_at timestamps
    iters[0].started_at = _iso(base)
    iters[1].started_at = _iso(base + 3600)
    by = sources.correlate_codex_to_iters(sessions, iters)
    assert by[1]["calls"] == 2
    assert by[2]["calls"] == 1
    assert by[1]["tokens"] == 30  # 2 * (10+5)


def test_last_window_capped() -> None:
    base = 1780000000.0
    iters = [_It(1, _iso(base))]
    # a session 3h after the only iter started must be dropped (cap is 2h)
    by = sources.correlate_codex_to_iters([_s(base + 3 * 3600)], iters)
    assert by == {}
    # one within 1h is kept
    by2 = sources.correlate_codex_to_iters([_s(base + 1800)], iters)
    assert by2[1]["calls"] == 1


def test_session_before_first_iter_dropped() -> None:
    base = 1780000000.0
    iters = [_It(1, _iso(base))]
    by = sources.correlate_codex_to_iters([_s(base - 100)], iters)
    assert by == {}


def test_path_boundary_excludes_sibling_dirs(tmp_path: Path, monkeypatch) -> None:
    # /x/sddc must NOT match /x/sddcinfo. Build fixture session logs and point
    # the reader's prefixes at a fake "sddc" output dir.
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    fake_autoswe = tmp_path / "sddcinfo" / "repos" / "autoswe"
    fake_sddc = tmp_path / "sddc"
    sibling = tmp_path / "sddcinfo" / "repos" / "meetingscribe"
    for p in (fake_autoswe, fake_sddc, sibling):
        p.mkdir(parents=True)

    def _mk(name, cwd):
        meta = {"timestamp": "2026-06-01T00:00:00Z",
                "payload": {"id": name, "timestamp": "2026-06-01T00:00:00Z",
                            "cwd": str(cwd), "originator": "codex_exec"}}
        (sessions / f"{name}.jsonl").write_text(json.dumps(meta) + "\n")

    _mk("a", fake_autoswe)      # keep
    _mk("b", fake_sddc)         # keep
    _mk("c", sibling)           # DROP (sddcinfo sibling, not under sddc/)

    monkeypatch.setattr(sources, "CODEX_SESSIONS", sessions)
    monkeypatch.setattr(sources, "AUTOSWE_REPO", fake_autoswe)
    monkeypatch.setattr(sources, "SDDC", fake_sddc)
    monkeypatch.setattr(sources, "RUNTIME", tmp_path / "rt")

    got = {s["session_id"] for s in sources.read_codex_sessions(since=None)}
    assert got == {"a", "b"}, got


def _iso(ts_unix: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(ts_unix, tz=datetime.timezone.utc).isoformat()
