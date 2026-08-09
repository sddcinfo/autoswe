"""Phase A - deterministic Python source scanner (no model).

Walks the Python source tree, extracts per-file metadata + symbols + imports
via the stdlib `ast` module. Exact, free, no GPU. Populates source_files with
everything except the tier1_* columns (left summary_state='pending').
"""
from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
import time
from pathlib import Path

from autoswe_cli.runctx import RunContext

SOURCE_ROOT = RunContext.active_or_legacy().source_root  # run-scoped Python source tree


def iter_py_files(root: Path):
    for p in sorted(root.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        yield p


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def extract_symbols(src: str) -> tuple[list[dict], list[str]]:
    """Return (symbols, imports) via ast. Symbols: classes (with bases +
    methods), top-level functions, dataclass detection, top-level constants."""
    symbols: list[dict] = []
    imports: list[str] = []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return symbols, imports

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.Import):
                imports.extend(a.name for a in node.names)
            else:
                mod = node.module or ""
                imports.extend(f"{mod}.{a.name}" if mod else a.name for a in node.names)
        elif isinstance(node, ast.ClassDef):
            bases = [ast.unparse(b) for b in node.bases] if hasattr(ast, "unparse") else []
            decorators = [ast.unparse(d) for d in node.decorator_list] if hasattr(ast, "unparse") else []
            methods = [
                n.name for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            symbols.append({
                "kind": "class",
                "name": node.name,
                "bases": bases,
                "is_dataclass": any("dataclass" in d for d in decorators),
                "methods": methods,
            })
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.args]
            symbols.append({"kind": "func", "name": node.name, "args": args})
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id.isupper():
                    symbols.append({"kind": "const", "name": t.id})
    return symbols, imports


def scan(con: sqlite3.Connection, source_root: Path, new_gen: int) -> dict:
    """Phase A: upsert deterministic file metadata at generation new_gen.

    Preserves existing tier1 results when a file's sha256 is unchanged (so a
    re-scan does not needlessly re-summarize). Files whose content changed get
    summary_state reset to 'pending'.
    """
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    seen: list[str] = []
    n_new = n_changed = n_same = 0

    # Existing sha256 + tier1 to decide preserve-vs-pending
    existing = {
        r["path"]: (r["sha256"], r["summary_state"])
        for r in con.execute("SELECT path, sha256, summary_state FROM source_files")
    }

    for path in iter_py_files(source_root):
        rel = str(path.relative_to(source_root))
        seen.append(rel)
        src = path.read_text(errors="replace")
        sha = _sha256(path)
        symbols, imports = extract_symbols(src)
        line_count = src.count("\n") + 1
        size = path.stat().st_size

        prev = existing.get(rel)
        if prev and prev[0] == sha and prev[1] == "ok":
            # unchanged + already summarized: just bump generation, keep tier1
            con.execute(
                "UPDATE source_files SET symbols_json=?, imports_json=?, "
                "line_count=?, size=?, generation=?, scanned_at=? WHERE path=?",
                (json.dumps(symbols), json.dumps(imports), line_count, size,
                 new_gen, now, rel),
            )
            n_same += 1
        else:
            state = "pending"
            con.execute(
                "INSERT INTO source_files (path, sha256, language, line_count, "
                "size, symbols_json, imports_json, summary_state, generation, "
                "scanned_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET sha256=excluded.sha256, "
                "language=excluded.language, line_count=excluded.line_count, "
                "size=excluded.size, symbols_json=excluded.symbols_json, "
                "imports_json=excluded.imports_json, summary_state=excluded.summary_state, "
                "generation=excluded.generation, scanned_at=excluded.scanned_at",
                (rel, sha, "python", line_count, size, json.dumps(symbols),
                 json.dumps(imports), state, new_gen, now),
            )
            if prev:
                n_changed += 1
            else:
                n_new += 1
    con.commit()

    placeholders = ",".join("?" * len(seen)) if seen else "''"
    removed = con.execute(
        f"DELETE FROM source_files WHERE path NOT IN ({placeholders})", seen
    ).rowcount
    con.commit()

    return {"new": n_new, "changed": n_changed, "unchanged": n_same,
            "removed": removed, "total": len(seen)}
