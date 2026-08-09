"""Parity-matrix lock gate - `enable-autonomous` (sign) + `lock-check` (verify).

The loop must refuse to iterate unless the matrix is locked AND still consistent
with the captured baselines + matrix content. The lock hash covers BOTH the baselines
tree and the matrix-minus-lock, so a post-lock edit to either is detected.

rich-free on purpose so the backstop `lock_gate.py` PreToolUse hook can import
`check()` cheaply.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import parity
from .runctx import RunContext

# Run-scoped baselines (the lock hash covers this run's baselines + its matrix).
_ctx = RunContext.active_or_legacy()
RUNTIME = _ctx.runtime
BASELINES = _ctx.baselines


def _sha256_tree(root: Path) -> str:
    """Deterministic hash of a directory: sorted relpath + content bytes."""
    h = hashlib.sha256()
    if not root.exists():
        return h.hexdigest()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(root)).encode())
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def _matrix_without_lock(matrix_path: Path) -> str:
    """Normalized matrix text for the lock hash: the `lock:` block's field VALUES are
    blanked AND schedulable cell statuses RED/GREEN are collapsed to a single token.

    The lock guards the BASELINES (frozen ground truth) and the matrix STRUCTURE -
    which cells are schedulable vs n/a/manual, plus dimensions/modules. It must NOT
    guard the RED<->GREEN progress value, because flipping cells RED->GREEN is the
    loop's whole job and would otherwise invalidate the lock on every iteration
    (observed 2026-06-08: a legit flip -> next run exits UNLOCKED). Cell-status
    integrity is policed separately by the cell_flip_gate hook, which reverts any
    flip not backed by a verify_evidence PASS. A structural edit (RED/GREEN ->
    n/a/manual to dodge a cell, or an added/removed dimension) still changes the
    hash and is detected.
    """
    out, in_lock = [], False
    for line in matrix_path.read_text().splitlines(keepends=True):
        if re.match(r"^lock:\s*$", line.strip()):
            in_lock = True
            out.append(line)
            continue
        if in_lock:
            m = re.match(r"^(\s*)(signed_by|signed_at|baseline_sha256):\s*.*$", line)
            if m:
                out.append(f"{m.group(1)}{m.group(2)}: \"\"\n")
                continue
            if line.strip() and not line.startswith((" ", "\t")):
                in_lock = False
        # Collapse a scalar cell status (`  <dim>: RED` / `: GREEN`) to a stable
        # token so RED<->GREEN progress does not change the hash. Inline-map cells
        # ({status: "n/a"|"manual"}) are left intact (structural).
        cell = re.match(r"^(\s+\S+:\s*)(RED|GREEN)\s*$", line)
        if not in_lock and cell:
            out.append(f"{cell.group(1)}SCHEDULABLE\n")
            continue
        out.append(line)
    return "".join(out)


def compute_baseline_sha256(matrix_path: Path, baselines_root: Path = BASELINES) -> str:
    h = hashlib.sha256()
    h.update(_sha256_tree(baselines_root).encode())
    h.update(b"\0")
    h.update(_matrix_without_lock(matrix_path).encode())
    return h.hexdigest()


def _baseline_manifest(baselines_root: Path) -> dict:
    mf = baselines_root / "manifest.json"
    try:
        return json.loads(mf.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def validate(matrix_path: Path, baselines_root: Path = BASELINES) -> list[str]:
    """Return a list of blocking problems ([] = ready to lock)."""
    errs: list[str] = []
    modules = parity.load_modules(matrix_path)
    if not modules:
        errs.append("parity matrix empty or unparseable")
        return errs

    # 1-3: every cell is a known state; no TODO/unknown scalars.
    for mid, dim, st in parity.iter_cells(matrix_path):
        if st not in (parity.GREEN, parity.RED, parity.NA, parity.MANUAL):
            errs.append(f"{mid}:{dim} has unknown/TODO state {st!r} (resolve before lock)")

    # 4-5: source-index fresh + mappings resolved (best-effort - skip if index absent).
    try:
        from source_index import cli as si_cli  # noqa: PLC0415

        si_cli  # presence check; freshness/ambiguity surfaced via stats below
    except Exception:  # noqa: BLE001
        errs.append("source-index unavailable - run a scan before locking")

    # 6: baselines captured for every offline-capturable RED cell.
    manifest = _baseline_manifest(baselines_root)
    if not manifest:
        errs.append("baselines/manifest.json missing - run `autoswe baseline-capture`")
    else:
        from .baseline_capture import DIMENSION_CAPTURERS  # noqa: PLC0415

        captured = manifest.get("modules", {})
        for mid, dim, st in parity.iter_cells(matrix_path):
            if st == parity.RED and dim in DIMENSION_CAPTURERS:
                entry = captured.get(mid, {})
                # an explicit skip-marker counts as deliberately-omitted (not forgotten)
                if dim not in entry.get("artifacts", {}) and dim not in entry.get("skips", {}):
                    errs.append(f"{mid}:{dim} is RED + offline-capturable but has no baseline/skip")
    return errs


def sign(matrix_path: Path, signed_by: str, baselines_root: Path = BASELINES) -> dict:
    errs = validate(matrix_path, baselines_root)
    if errs:
        raise ValueError("cannot lock - " + "; ".join(errs))
    sha = compute_baseline_sha256(matrix_path, baselines_root)
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    parity.write_lock(matrix_path, signed_by=signed_by, signed_at=at, baseline_sha256=sha)
    return {"signed_by": signed_by, "signed_at": at, "baseline_sha256": sha}


def check(matrix_path: Path, baselines_root: Path = BASELINES) -> tuple[bool, str]:
    """Cheap read-only verifier used by the loop + the lock_gate hook."""
    lock = parity.read_lock(matrix_path)
    if not (lock.get("signed_by") and lock.get("signed_at") and lock.get("baseline_sha256")):
        return False, "parity matrix is not locked (run `autoswe enable-autonomous`)"
    expect = compute_baseline_sha256(matrix_path, baselines_root)
    if lock["baseline_sha256"] != expect:
        return False, "lock stale - matrix or baselines changed since signing (re-run enable-autonomous)"
    return True, "locked + consistent"
