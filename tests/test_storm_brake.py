"""Storm-brake regression tests: the load-runaway fixes that bound orchestrator launches.

The 2026-06-15 incident: a doomed config run + an unbounded relaunch loop respawned a heavy
orchestrator every ~360s, driving system load to 216 and hanging the GB10. The in-process caps
(launches/noprogress) reset on a systemd/watchdog RESTART, so they could not bound a restart
loop. The persistent on-disk launch ledger is the cross-restart bound: it counts launches in a
rolling window regardless of how many wrapper processes have come and gone.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from autoswe_cli import loop  # noqa: E402


def test_recent_launch_count_persists_and_windows(tmp_path: Path, monkeypatch) -> None:
    # Point the ledger at a throwaway runtime (simulating a fresh wrapper process).
    monkeypatch.setattr(loop, "RUNTIME", tmp_path)

    # Fresh runtime: nothing recorded.
    assert loop._recent_launch_count() == 0

    # Two launches land in the window and are counted - even though, across a real restart,
    # the in-process `launches` counter would have been reset to 0.
    loop._record_launch()
    loop._record_launch()
    assert loop._recent_launch_count() == 2

    # An entry older than the rolling window is excluded (the cap is a RATE, not a total).
    stale_ts = 1.0  # epoch second 1 - far outside any sane window
    with loop._launch_ledger().open("a") as f:
        f.write(json.dumps({"ts": stale_ts}) + "\n")
    assert loop._recent_launch_count() == 2


def test_recent_launch_count_fail_closed_when_unreadable(tmp_path: Path, monkeypatch) -> None:
    # A present-but-unreadable ledger must NOT silently reset the bound to 0 (that would
    # re-open the runaway). Simulate by making the ledger path a directory so read_text()
    # raises: the count must come back huge so the pre-launch cap refuses.
    monkeypatch.setattr(loop, "RUNTIME", tmp_path)
    loop._launch_ledger().mkdir()  # exists() True, read_text() raises IsADirectoryError
    assert loop._recent_launch_count() >= (1 << 20)


def test_recent_launch_count_fail_closed_on_corruption(tmp_path: Path, monkeypatch) -> None:
    # A corrupt-but-readable ledger must FAIL CLOSED, not silently under-count. Under-counting
    # is the silent reset-to-0 path that re-opens the runaway, so any malformed non-blank line
    # makes the count come back huge (>= cap), refusing further launches.
    monkeypatch.setattr(loop, "RUNTIME", tmp_path)
    loop._record_launch()
    with loop._launch_ledger().open("a") as f:
        f.write("not json\n")  # tamper/partial-write line
    assert loop._recent_launch_count() >= (1 << 20)

    # A missing-`ts` line is corruption too (the format is fixed), so it also fails closed.
    loop._launch_ledger().write_text(json.dumps({"no_ts": True}) + "\n")
    assert loop._recent_launch_count() >= (1 << 20)

    # Blank lines are not corruption (a trailing newline is normal) - they are skipped.
    loop._launch_ledger().write_text(json.dumps({"ts": time.time()}) + "\n\n")
    assert loop._recent_launch_count() == 1


def test_recent_launch_count_fail_closed_on_schema_invalid_ts(tmp_path: Path, monkeypatch) -> None:
    # A `ts` that PARSES but is not a finite real number must fail closed, not silently skip.
    # These are the sneaky under-count paths: float(False)==0.0 (looks stale) and NaN (NaN>=cutoff
    # is False). Both would otherwise reset the bound below the cap and re-open the runaway.
    monkeypatch.setattr(loop, "RUNTIME", tmp_path)
    for bad in ('{"ts": false}', '{"ts": NaN}', '{"ts": Infinity}', '{"ts": "123"}', '{"ts": null}'):
        loop._launch_ledger().write_text(bad + "\n")
        assert loop._recent_launch_count() >= (1 << 20), bad


def test_parse_ts_accepts_valid_rejects_invalid() -> None:
    assert loop._parse_ts('{"ts": 1700000000}') == 1700000000.0
    assert loop._parse_ts('{"ts": 1700000000.5}') == 1700000000.5
    for bad in ('{"ts": false}', '{"ts": true}', '{"ts": NaN}', '{"ts": Infinity}',
                '{"ts": -Infinity}', '{"ts": "x"}', '{"ts": null}', '{"ts": [1]}',
                '{"no_ts": 1}', 'not json', ''):
        assert loop._parse_ts(bad) is None, bad
