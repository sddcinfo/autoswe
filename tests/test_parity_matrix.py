"""Tests for the structural parity-matrix reader (4-state, not a grep).

The matrix has FOUR cell states - green, red, manual, na - and a line-grep
miscounts manual/na cells. read_parity_matrix must classify each cell from the
parsed YAML, whether the cell is a bare string or a {status, reason} mapping.
"""

from __future__ import annotations

import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from autoswe_cli import parity  # noqa: E402
from journey_synth import sources  # noqa: E402

_FLIP_MATRIX = """\
version: 1
modules:
  - id: internal/domain/quantity
    description: demo
    cells:
      golden-outputs: RED
"""

FIXTURE = """\
version: 1
target_repo: github.com/example/x
dimensions:
  - id: cli-surface
    description: CLI parity
  - id: config-compat
    description: config parity
  - id: api-contract
    description: api parity
modules:
  - id: internal/domain/node
    description: value types
    cells:
      cli-surface: {status: "n/a", reason: no cli}
      config-compat: GREEN
      api-contract: {status: "n/a"}
  - id: internal/adapters/redfish
    description: bmc adapter
    cells:
      cli-surface: manual
      config-compat: GREEN
      api-contract: RED
"""


def _write(tmp_path: Path, body: str) -> Path:
    repo = tmp_path / "repo"
    (repo / "acceptance").mkdir(parents=True)
    (repo / "acceptance" / "parity-matrix.yaml").write_text(body)
    return repo


def test_cell_status_normalization() -> None:
    assert sources._cell_status("GREEN") == "green"
    assert sources._cell_status("manual") == "manual"
    assert sources._cell_status("n/a") == "na"
    assert sources._cell_status({"status": "n/a"}) == "na"
    assert sources._cell_status({"status": "GREEN"}) == "green"
    assert sources._cell_status("RED") == "red"
    assert sources._cell_status(None) == "na"
    # anything unknown buckets to red (work remaining), never silently green
    assert sources._cell_status("weird") == "red"


def test_four_state_counts(tmp_path: Path) -> None:
    repo = _write(tmp_path, FIXTURE)
    m = sources.read_parity_matrix(repo)
    assert len(m["dimensions"]) == 3
    assert len(m["modules"]) == 2
    c = m["counts"]
    # node: na, green, na  | redfish: manual, green, red
    assert c == {"green": 2, "red": 1, "manual": 1, "na": 2, "total": 6}
    # per-cell status preserved for the grid
    node = next(x for x in m["modules"] if x["id"] == "internal/domain/node")
    assert node["cells"] == {"cli-surface": "na", "config-compat": "green", "api-contract": "na"}


def test_set_scalar_cell_idempotent(tmp_path: Path) -> None:
    # The storm-brake depends on this: parity-flip appends a parity-progress line only on a
    # True return, and the durable-progress fingerprint counts those lines. A GREEN->GREEN
    # re-flip must return False so a doomed/looping run cannot spuriously "advance" forever.
    mp = tmp_path / "parity-matrix.yaml"
    mp.write_text(_FLIP_MATRIX)
    # RED -> GREEN is a real change.
    assert parity.set_scalar_cell(mp, "internal/domain/quantity", "golden-outputs", "GREEN") is True
    assert "golden-outputs: GREEN" in mp.read_text()
    # GREEN -> GREEN is a no-op: no change reported, file content stable.
    before = mp.read_text()
    assert parity.set_scalar_cell(mp, "internal/domain/quantity", "golden-outputs", "GREEN") is False
    assert mp.read_text() == before
    # A different value is still a real change.
    assert parity.set_scalar_cell(mp, "internal/domain/quantity", "golden-outputs", "RED") is True


def test_missing_matrix_is_empty(tmp_path: Path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    m = sources.read_parity_matrix(repo)
    assert m["modules"] == []
    assert m["counts"] == {}
