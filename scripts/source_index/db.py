"""sqlite storage for the source index.

WAL + busy_timeout on every connection. Write transactions are short and never
wrap a model call (B/C do model calls outside transactions, then upsert each
completed batch/module in its own short transaction tagged with the NEXT
generation). meta.generation advances only after all rows for that generation
are committed, so readers always see a complete generation.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

# Per-run DB so target_symbols are derived only from THIS run's Go output, never a
# shared store. The active run names it via the resolver (AUTOSWE_SOURCE_INDEX_DB);
# only the legacy single-tenant run falls back to the canonical path.
DB_PATH = Path(os.environ.get("AUTOSWE_SOURCE_INDEX_DB") or (Path.home() / ".autoswe" / "rebuild" / "source-index.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generation INTEGER NOT NULL DEFAULT 0,
    manifest_hash TEXT,
    scanned_at TEXT
);
INSERT OR IGNORE INTO meta (id, generation) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS source_files (
    path TEXT PRIMARY KEY,
    sha256 TEXT,
    language TEXT,
    line_count INTEGER,
    size INTEGER,
    symbols_json TEXT,            -- deterministic ast symbols
    imports_json TEXT,            -- deterministic ast imports
    -- promoted tier1 fields (for fast lookup / mapping):
    tier1_purpose TEXT,
    tier1_summary TEXT,
    suggested_go_module TEXT,
    -- full enriched tier1 result (rewrite-specific fields):
    tier1_json TEXT,
    summary_model TEXT,
    summary_state TEXT DEFAULT 'pending',   -- ok | pending | failed
    generation INTEGER,
    scanned_at TEXT
);

CREATE TABLE IF NOT EXISTS source_modules (
    dir TEXT PRIMARY KEY,
    hexagonal_role TEXT,
    purpose TEXT,
    summary TEXT,
    tier2_json TEXT,             -- full enriched tier2 result
    file_count INTEGER,
    summary_model TEXT,
    summary_state TEXT DEFAULT 'pending',
    generation INTEGER,
    scanned_at TEXT
);

CREATE TABLE IF NOT EXISTS module_map (
    go_module TEXT PRIMARY KEY,
    has_python_baseline TEXT,    -- 'true' | 'false' | 'ambiguous'
    python_paths_json TEXT,
    confidence REAL,
    candidates_json TEXT,
    source TEXT,                 -- rule | fuzzy | override
    note TEXT,
    generation INTEGER
);

CREATE TABLE IF NOT EXISTS target_symbols (
    go_package TEXT,
    kind TEXT,                   -- type | func | interface | const | var
    name TEXT,
    signature TEXT,
    file TEXT,
    index_state TEXT DEFAULT 'ok',   -- ok | stale | missing
    indexed_at TEXT,
    PRIMARY KEY (go_package, kind, name)
);

CREATE TABLE IF NOT EXISTS scan_errors (
    path TEXT,
    phase TEXT,
    error TEXT,
    ts TEXT
);

CREATE INDEX IF NOT EXISTS idx_files_gen ON source_files(generation);
CREATE INDEX IF NOT EXISTS idx_files_suggested ON source_files(suggested_go_module);
CREATE INDEX IF NOT EXISTS idx_target_pkg ON target_symbols(go_package);
"""


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def init_db(db_path: Path = DB_PATH) -> None:
    con = connect(db_path)
    try:
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()


def current_generation(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT generation FROM meta WHERE id = 1").fetchone()
    return int(row["generation"]) if row else 0


def advance_generation(con: sqlite3.Connection, new_gen: int, manifest_hash: str) -> None:
    """Final tiny transaction: publish the new generation. Call ONLY after all
    rows for new_gen are committed."""
    import time
    con.execute(
        "UPDATE meta SET generation = ?, manifest_hash = ?, scanned_at = ? WHERE id = 1",
        (new_gen, manifest_hash, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
    )
    con.commit()
