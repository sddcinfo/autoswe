"""Parity-matrix model - the shared read/classify/edit layer for the parity matrix.

Cells are one of four states (Codex P1.1 cell-state model):
  - GREEN   : proven (evidence recorded)
  - RED     : autonomously schedulable (the loop may pick it)
  - n/a     : inapplicable dimension for this module - `{status: "n/a", reason?}`
  - manual  : cannot be self-proven offline (live/expensive, or validator not yet
              built) - `{status: "manual", reason?}`. The selector, lock-check and
              completion all treat `n/a` + `manual` as NON-schedulable + non-blocking.

Reads use pyyaml (anchors like `&full_cells` resolve fine). WRITES use targeted
regex line-edits (mirroring .claude/hooks/cell_flip_gate.py) so YAML anchors and
comments survive - never a full round-trip rewrite.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

# Dimensions that can never be proven by the autonomous loop offline → default `manual`
# when a reset would otherwise schedule them. cli-surface is manual until its validator
# exists (it needs the Go cli cobra tree, the last module). api-contract + migration-safety
# are live/staging-only.
DEFAULT_MANUAL_DIMENSIONS = ("cli-surface", "api-contract", "migration-safety")

GREEN, RED, NA, MANUAL = "GREEN", "RED", "n/a", "manual"

_MODULE_RE = re.compile(r"^\s*-\s*id:\s*(internal/\S+|cmd/\S+|pkg/\S+)\s*$")
# A scalar cell: ` dimension: GREEN` / ` dimension: RED`
_SCALAR_CELL_RE = re.compile(r"^(\s*)([a-z0-9-]+):\s*(GREEN|RED|TODO[^\s]*)\s*$")


def classify(cell: object) -> str:
    """Normalize a parsed cell value to one of GREEN/RED/n/a/manual."""
    if isinstance(cell, str):
        s = cell.strip()
        if s == GREEN:
            return GREEN
        if s == RED:
            return RED
        return s  # TODO/unknown scalar - surfaced by validation
    if isinstance(cell, dict):
        return str(cell.get("status", "")).strip() or "?"
    return "?"


def load_modules(matrix_path: Path) -> list[dict]:
    """Return the matrix `modules` list (anchors resolved). Empty on parse failure."""
    try:
        doc = yaml.safe_load(matrix_path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    return doc.get("modules", []) or []


def iter_cells(matrix_path: Path):
    """Yield (module_id, dimension, state) for every cell."""
    for mod in load_modules(matrix_path):
        mid = mod.get("id", "?")
        for dim, val in (mod.get("cells") or {}).items():
            yield mid, dim, classify(val)


def schedulable_red(matrix_path: Path) -> list[tuple[str, str]]:
    """RED cells the loop may autonomously attack (excludes n/a + manual)."""
    return [(m, d) for m, d, st in iter_cells(matrix_path) if st == RED]


def counts(matrix_path: Path) -> dict[str, int]:
    c = {GREEN: 0, RED: 0, NA: 0, MANUAL: 0, "other": 0}
    for _m, _d, st in iter_cells(matrix_path):
        c[st if st in c else "other"] = c.get(st, 0) + 1
    return c


def read_lock(matrix_path: Path) -> dict:
    try:
        doc = yaml.safe_load(matrix_path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return doc.get("lock", {}) or {}


def is_locked(matrix_path: Path) -> bool:
    lk = read_lock(matrix_path)
    return bool(lk.get("signed_by") and lk.get("signed_at") and lk.get("baseline_sha256"))


# ── targeted line-edit writers (preserve anchors/comments) ──────────────────

def write_lock(matrix_path: Path, signed_by: str, signed_at: str, baseline_sha256: str) -> None:
    """Set the three `lock:` fields in place (line-edit, not YAML rewrite)."""
    repl = {
        "signed_by": signed_by,
        "signed_at": signed_at,
        "baseline_sha256": baseline_sha256,
    }
    out, in_lock = [], False
    for line in matrix_path.read_text().splitlines(keepends=True):
        stripped = line.strip()
        if re.match(r"^lock:\s*$", stripped):
            in_lock = True
            out.append(line)
            continue
        if in_lock:
            m = re.match(r"^(\s*)(signed_by|signed_at|baseline_sha256):\s*.*$", line)
            if m:
                out.append(f'{m.group(1)}{m.group(2)}: "{repl[m.group(2)]}"\n')
                continue
            # leave the lock block on a non-field, non-indented line
            if stripped and not line.startswith((" ", "\t")):
                in_lock = False
        out.append(line)
    matrix_path.write_text("".join(out))


def set_scalar_cell(matrix_path: Path, module_id: str, dimension: str, new_value: str) -> bool:
    """Set a SCALAR cell (GREEN/RED/TODO) to new_value (e.g. RED, or
    '{status: "manual"}'). Returns True if a cell value actually changed; False on a
    no-op (current value already equals new_value), so callers that append a
    parity-progress line on a True return stay idempotent (a GREEN->GREEN re-flip must
    not advance the durable progress fingerprint). Only touches scalar cells -
    `{status: n/a}` mapping cells are preserved by not matching."""
    lines = matrix_path.read_text().splitlines(keepends=True)
    cur: str | None = None
    changed = False
    for i, line in enumerate(lines):
        mm = _MODULE_RE.match(line)
        if mm:
            cur = mm.group(1)
            continue
        cm = _SCALAR_CELL_RE.match(line)
        if cm and cur == module_id and cm.group(2) == dimension:
            if cm.group(3) == new_value:
                continue  # no-op: value already set, do not report a change
            lines[i] = f"{cm.group(1)}{dimension}: {new_value}\n"
            changed = True
    if changed:
        matrix_path.write_text("".join(lines))
    return changed
