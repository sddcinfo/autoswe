"""Incremental cache for source-glob results.

Cache key per source: (glob, sorted [(path, size, mtime_ns, inode) for each
matching file], parser_version). If any component differs, cache miss →
re-parse.
"""
from __future__ import annotations

import pickle
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CACHE_PATH = Path.home() / ".autoswe" / "rebuild" / "runtime" / "journey-synth-cache.pkl"
CACHE_VERSION = 1  # bump on cache structure changes


@dataclass
class FileSig:
    path: str
    size: int
    mtime_ns: int
    inode: int


@dataclass
class CacheEntry:
    """A cached parse result for one source-glob."""

    source_key: str  # canonical name e.g. "transcripts" or "wedges"
    file_sigs: list[FileSig] = field(default_factory=list)
    parser_version: int = 0
    payload: Any = None  # the cached parse result


@dataclass
class Cache:
    version: int = CACHE_VERSION
    entries: dict[str, CacheEntry] = field(default_factory=dict)


def load() -> Cache:
    if not CACHE_PATH.exists():
        return Cache()
    try:
        with CACHE_PATH.open("rb") as fh:
            c = pickle.load(fh)
        if not isinstance(c, Cache) or c.version != CACHE_VERSION:
            return Cache()
        return c
    except (OSError, pickle.PickleError, AttributeError, EOFError):
        return Cache()


def save(c: Cache) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_PATH.with_suffix(".pkl.tmp")
    try:
        with tmp.open("wb") as fh:
            pickle.dump(c, fh)
        tmp.replace(CACHE_PATH)
    except (OSError, pickle.PickleError):
        pass


def compute_sigs(paths: list[Path]) -> list[FileSig]:
    out: list[FileSig] = []
    for p in sorted(paths):
        try:
            st = p.stat()
        except OSError:
            continue
        out.append(FileSig(str(p), st.st_size, st.st_mtime_ns, st.st_ino))
    return out


def lookup_or_compute(
    cache: Cache,
    source_key: str,
    paths: list[Path],
    parser_version: int,
    compute_fn,
) -> Any:
    """Return cached payload if signatures match; else re-compute, store, return."""
    sigs = compute_sigs(paths)
    entry = cache.entries.get(source_key)
    if (
        entry is not None
        and entry.parser_version == parser_version
        and entry.file_sigs == sigs
    ):
        return entry.payload
    payload = compute_fn()
    cache.entries[source_key] = CacheEntry(
        source_key=source_key,
        file_sigs=sigs,
        parser_version=parser_version,
        payload=payload,
    )
    return payload
