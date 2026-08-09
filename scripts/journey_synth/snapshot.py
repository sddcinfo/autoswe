"""Per-epoch site snapshots: freeze a self-contained copy of the site, kept forever.

Iteration numbers are reused across epochs (a reset starts iter 1 again), so a
snapshot is keyed by EPOCH. Each snapshot is an immutable, self-contained build
under journey-web/snapshots/<id>/ served at /snapshots/<id>/. Because a site built
for base=/ emits root-absolute URLs, a snapshot is a DEDICATED rebuild with
JOURNEY_BASE=/snapshots/<id>/ (not a copy of the live dist), so opening it never
escapes to the live routes.

Snapshot dirs, once written, are never rewritten. Auto-freeze fires when the epoch
increments; a manual `snapshot` can freeze the current state any time under a
timestamped id.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from journey_synth import sources

JOURNEY_WEB = sources.AUTOSWE_REPO / "journey-web"
SNAP_DIR = JOURNEY_WEB / "snapshots"
SNAP_INDEX = SNAP_DIR / "index.json"
LAST_EPOCH_FILE = SNAP_DIR / ".last-epoch"
SITE_DATA = JOURNEY_WEB / "src" / "content" / "journey" / "site-data.json"


def _read_index() -> list[dict]:
    try:
        return json.loads(SNAP_INDEX.read_text())
    except (OSError, json.JSONDecodeError):
        return []


def _site_summary() -> dict:
    try:
        d = json.loads(SITE_DATA.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return {
        "epoch": (d.get("snapshot") or {}).get("epoch"),
        "generatedDisplay": (d.get("snapshot") or {}).get("generatedAtDisplay"),
        "iterCount": len(d.get("iters") or []),
        "greenCount": (d.get("parity") or {}).get("greenCount"),
        "totalCount": (d.get("parity") or {}).get("totalCount"),
    }


def _build_into(out_dir: Path, base: str) -> int:
    """Dedicated Astro build with a snapshot base + outDir. npm on PATH via mise."""
    env = dict(os.environ)
    env["PATH"] = f"{Path.home()}/.local/share/mise/shims:" + env.get("PATH", "")
    env["JOURNEY_BASE"] = base
    env["JOURNEY_OUTDIR"] = str(out_dir)
    try:
        r = subprocess.run(["npm", "run", "build"], cwd=JOURNEY_WEB, env=env,
                           capture_output=True, text=True, timeout=600)
    except Exception as e:  # noqa: BLE001
        print(f"snapshot build error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if r.returncode != 0:
        print(f"snapshot build failed:\n{r.stderr[-1500:]}", file=sys.stderr)
        return 1
    # Leak-scan the snapshot output too (it ships).
    try:
        s = subprocess.run(["npm", "run", "scan", "--", str(out_dir)],
                           cwd=JOURNEY_WEB, env=env, capture_output=True, text=True, timeout=120)
        if s.returncode != 0:
            print(f"snapshot leak-scan failed:\n{(s.stdout + s.stderr)[-1500:]}", file=sys.stderr)
            return 1
    except Exception as e:  # noqa: BLE001
        print(f"snapshot leak-scan error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


def freeze(snapshot_id: str) -> int:
    """Build a self-contained snapshot under snapshots/<id>/ and index it.

    Refuses to overwrite an existing snapshot dir (immutability)."""
    dest = SNAP_DIR / snapshot_id
    if dest.exists():
        print(f"snapshot {snapshot_id} already exists - not overwriting", file=sys.stderr)
        return 0
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    base = f"/snapshots/{snapshot_id}/"
    with tempfile.TemporaryDirectory(prefix="journey-snap-") as tmp:
        tmp_out = Path(tmp) / "dist"
        if _build_into(tmp_out, base) != 0:
            return 1
        shutil.copytree(tmp_out, dest)
    entry = {"id": snapshot_id, **_site_summary()}
    idx = [e for e in _read_index() if e.get("id") != snapshot_id]
    idx.append(entry)
    idx.sort(key=lambda e: e.get("id", ""))
    SNAP_INDEX.write_text(json.dumps(idx, indent=2) + "\n")
    print(f"froze snapshot {snapshot_id}: epoch {entry.get('epoch')} "
          f"{entry.get('iterCount')} iters {entry.get('greenCount')} green")
    return 0


def maybe_freeze_on_epoch_change(current_epoch: int, stamp_id: str) -> int:
    """Auto-freeze: if the epoch advanced past the last snapshotted one, freeze the
    CURRENT state under the new epoch id. No-op if the epoch hasn't changed. The
    caller passes a deterministic stamp_id (dates are unavailable in some contexts).
    """
    try:
        last = int(LAST_EPOCH_FILE.read_text().strip())
    except (OSError, ValueError):
        last = 0
    if current_epoch <= last:
        return 0
    rc = freeze(stamp_id)
    if rc == 0:
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        LAST_EPOCH_FILE.write_text(str(current_epoch))
    return rc
