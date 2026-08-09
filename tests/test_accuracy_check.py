"""Tests for the independent accuracy check.

The check recomputes the site's headline numbers from raw sources and flags any
mismatch. We exercise the source-independent checks (iter recount, slug
discipline) with synthetic site-data, plus a corruption case.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from journey_synth import accuracy_check  # noqa: E402


def _by_name(checks):
    return {name: (ok, detail) for name, ok, detail in checks}


def _site_data(iters, accepted, total_attempted):
    return {
        "parity": {"greenCount": 0, "totalCount": 0, "modules": []},
        "totals": {"itersAccepted": accepted, "itersAttempted": total_attempted},
        "current": {"module": None, "iter": None},
        "iters": iters,
    }


def test_consistent_iters_pass(tmp_path: Path) -> None:
    iters = [
        {"slug": "epoch-1-iter-0001", "outcome": "ACCEPT"},
        {"slug": "epoch-1-iter-0002", "outcome": "REVERT"},
        {"slug": "epoch-1-iter-0003", "outcome": "ACCEPT"},
    ]
    sd = _site_data(iters, accepted=2, total_attempted=3)
    checks = _by_name(accuracy_check.run(sd, tmp_path, tmp_path / "nosddc"))
    assert checks["totals.itersAccepted"][0] is True
    assert checks["totals.itersAttempted"][0] is True
    assert checks["iter slugs unique"][0] is True
    assert checks["iter slugs epoch-prefixed"][0] is True


def test_wrong_accepted_count_flagged(tmp_path: Path) -> None:
    iters = [
        {"slug": "epoch-1-iter-0001", "outcome": "ACCEPT"},
        {"slug": "epoch-1-iter-0002", "outcome": "REVERT"},
    ]
    sd = _site_data(iters, accepted=99, total_attempted=2)  # lie
    checks = _by_name(accuracy_check.run(sd, tmp_path, tmp_path / "nosddc"))
    assert checks["totals.itersAccepted"][0] is False


def test_duplicate_or_unprefixed_slugs_flagged(tmp_path: Path) -> None:
    iters = [
        {"slug": "epoch-1-iter-0001", "outcome": "ACCEPT"},
        {"slug": "epoch-1-iter-0001", "outcome": "ACCEPT"},  # dup
        {"slug": "iter-3", "outcome": "ACCEPT"},  # not epoch-prefixed
    ]
    sd = _site_data(iters, accepted=3, total_attempted=3)
    checks = _by_name(accuracy_check.run(sd, tmp_path, tmp_path / "nosddc"))
    assert checks["iter slugs unique"][0] is False
    assert checks["iter slugs epoch-prefixed"][0] is False
