"""Content-hash freshness gate.

Rule: nothing may declare the index fresh without a content-hash comparison.
The stat manifest is a performance hint that can only short-circuit to STALE
(definitely changed). A stat MATCH never concludes fresh - control always
falls through to per-file content sha256 vs source_files.sha256.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from .scanner import SOURCE_ROOT, iter_py_files


def _content_manifest_hash(root: Path) -> tuple[str, dict[str, str]]:
    """sha256 over sorted (relpath, content_sha256). Returns (hash, per-file)."""
    per_file: dict[str, str] = {}
    for p in iter_py_files(root):
        rel = str(p.relative_to(root))
        per_file[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    agg = hashlib.sha256()
    for rel in sorted(per_file):
        agg.update(rel.encode())
        agg.update(per_file[rel].encode())
    return agg.hexdigest(), per_file


def check(con: sqlite3.Connection, root: Path = SOURCE_ROOT) -> dict:
    """Authoritative freshness via content hashing. Returns
    {stale: bool, reason, changed_paths}."""
    indexed = {
        r["path"]: r["sha256"]
        for r in con.execute("SELECT path, sha256 FROM source_files")
    }
    cur_hash, cur = _content_manifest_hash(root)

    added = sorted(set(cur) - set(indexed))
    removed = sorted(set(indexed) - set(cur))
    changed = sorted(p for p in (set(cur) & set(indexed)) if cur[p] != indexed[p])

    if added or removed or changed:
        return {
            "stale": True,
            "reason": "source content changed since last scan",
            "changed_paths": {"added": added, "removed": removed, "modified": changed},
            "manifest_hash": cur_hash,
        }
    return {"stale": False, "reason": "content hashes match", "manifest_hash": cur_hash}
