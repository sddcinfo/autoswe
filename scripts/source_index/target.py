"""Phase F - deterministic Go target symbol index (no model).

After each ACCEPT, extract exported symbols (types, funcs, interfaces, consts)
+ signatures from the new/changed Go package via `go doc`. Exact, cheap, no
GPU. Part of the ACCEPT-writeback contract: retry once on transient failure,
record index_state=stale on persistent failure (surfaced by lookup) so a later
planner reads the package directly instead of silently missing its symbols.
"""
from __future__ import annotations

import re
import sqlite3
import subprocess
import time

from autoswe_cli.runctx import RunContext, go_bin

# Run-scoped: the Go output tree to index + a semver-correct go toolchain.
SDDC = RunContext.active_or_legacy().sddc_out
GO_BIN = go_bin()


def _go_doc(pkg_rel: str) -> tuple[bool, str]:
    try:
        p = subprocess.run(
            [GO_BIN, "doc", "-all", "-C", str(SDDC), "./" + pkg_rel],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if p.returncode != 0:
            return False, (p.stderr or p.stdout)
        return True, p.stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"{type(e).__name__}: {e}"


# crude but effective go doc parsing: lines like "type X struct", "func Foo(...)",
# "type I interface", "const C", "var V"
_DECL_RE = re.compile(r"^(type|func|const|var)\s+([A-Z]\w*)(.*)$")


def _parse_symbols(doc: str, pkg: str) -> list[dict]:
    out: list[dict] = []
    for line in doc.splitlines():
        m = _DECL_RE.match(line)
        if not m:
            continue
        kw, name, rest = m.group(1), m.group(2), m.group(3).strip()
        kind = kw
        if kw == "type" and "interface" in rest:
            kind = "interface"
        out.append({"kind": kind, "name": name, "signature": line.strip()})
    return out


def reindex(con: sqlite3.Connection, go_module: str) -> dict:
    """Reindex one Go package (the module path under ~/sddc, e.g.
    internal/adapters/ipmi). ACCEPT-writeback contract: retry once, mark stale
    on persistent failure."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    pkg_rel = go_module
    ok, doc = _go_doc(pkg_rel)
    if not ok:
        ok, doc = _go_doc(pkg_rel)  # retry once
    if not ok:
        con.execute(
            "INSERT INTO target_symbols (go_package, kind, name, signature, file, "
            "index_state, indexed_at) VALUES (?,?,?,?,?, 'stale', ?) "
            "ON CONFLICT(go_package, kind, name) DO UPDATE SET index_state='stale', "
            "indexed_at=excluded.indexed_at",
            (go_module, "_pkg", "_status", "", "", now),
        )
        con.execute("INSERT INTO scan_errors (path, phase, error, ts) VALUES (?,?,?,?)",
                    (go_module, "target", doc[:500], now))
        con.commit()
        return {"go_module": go_module, "state": "stale", "symbols": 0}

    syms = _parse_symbols(doc, go_module)
    # clear prior rows for this package, then upsert fresh
    con.execute("DELETE FROM target_symbols WHERE go_package=?", (go_module,))
    for s in syms:
        con.execute(
            "INSERT INTO target_symbols (go_package, kind, name, signature, file, "
            "index_state, indexed_at) VALUES (?,?,?,?,?, 'ok', ?)",
            (go_module, s["kind"], s["name"], s["signature"], "", now),
        )
    con.commit()
    return {"go_module": go_module, "state": "ok", "symbols": len(syms)}
