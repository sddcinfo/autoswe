"""source-index CLI - the interface the planner/ACCEPT-writeback call.

Invoke via `python3 scripts/source-index.py` (the entry shim bootstraps
sys.path; no PYTHONPATH, no bash wrapper). Commands:
  lookup <go-module>     grounding for one module (the planner's call)
  scan [--full]          build-once: A deterministic + B/C summaries + D mapping
  scan-source [--full]   operator pre-step: scan + mapping audit + stats
  remap                  re-apply module->Python mapping after editing overrides
  audit                  mapping audit only, no rescan (parity-module coverage)
  target-reindex <mod>   deterministic Go symbol index after an ACCEPT
  freshness              content-hash staleness check
  stats                  coverage
"""
from __future__ import annotations

import argparse
import json
import sys

from . import db, scanner, summarize, modules, mapping, freshness, target


def _current_gen(con):
    return db.current_generation(con)


def cmd_scan(args) -> int:
    # Grounding model policy: the tier1/tier2 SUMMARIES (summarize/modules -> llm.py) use
    # the local model. A config run uses DETERMINISTIC-ONLY grounding (no model): it runs
    # the model-free AST scan + module mapping and SKIPS the summaries. This decouples a
    # config run from any model/endpoint entirely (the planner grounds on AST symbols +
    # go-doc). `--deterministic` forces it; AUTOSWE_RUN_CONFIG implies it.
    import os
    deterministic = bool(getattr(args, "deterministic", False)) or bool(os.environ.get("AUTOSWE_RUN_CONFIG"))
    db.init_db()
    con = db.connect()
    gen = _current_gen(con) + 1
    a = scanner.scan(con, scanner.SOURCE_ROOT, gen)
    if deterministic:
        b = c = {"skipped": "deterministic-only grounding (no model)"}
    else:
        b = summarize.summarize(con, gen, only_pending=not args.full)
        c = modules.synthesize(con, gen)
    d = mapping.build(con, gen)
    fh = freshness.check(con)
    db.advance_generation(con, gen, fh["manifest_hash"])
    print(json.dumps({"generation": gen, "deterministic": deterministic, "scan": a, "tier1": b, "tier2": c, "mapping": d}))
    con.close()
    return 0


def cmd_scan_source(args) -> int:
    """Operator build-once pre-step: full scan, then mapping audit, then stats.

    Best run while the loop is PAUSED (both compete for the single GPU at
    priority 10). Build-once: the Python source is the stable input to the
    rewrite; re-run only when `freshness` reports staleness.
    """
    from . import test_mapping

    rc = cmd_scan(args)
    print("\n=== mapping audit ===", file=sys.stderr)
    audit_rc = test_mapping.main()
    print("\n=== coverage ===", file=sys.stderr)
    cmd_stats(args)
    if audit_rc:
        print("review AMBIGUOUS/unresolved modules above; add overrides to "
              "acceptance/module-map.yaml and re-run.", file=sys.stderr)
    return rc or audit_rc


def cmd_lookup(args) -> int:
    con = db.connect()
    gen = _current_gen(con)
    fh = freshness.check(con)  # content-hash authoritative
    out: dict = {"go_module": args.module, "generation": gen,
                 "freshness": {"stale": fh["stale"], "reason": fh["reason"]}}
    if fh["stale"]:
        out["freshness"]["changed_paths"] = fh.get("changed_paths")
        out["instruction"] = "index stale - run `python3 scripts/source-index.py scan` before trusting this."

    mrow = con.execute(
        "SELECT * FROM module_map WHERE go_module=? AND generation=?",
        (args.module, gen),
    ).fetchone()
    if not mrow:
        out["error"] = "module not in map; run scan"
        print(json.dumps(out, indent=2))
        con.close()
        return 0

    out["has_python_baseline"] = mrow["has_python_baseline"]
    out["mapping_source"] = mrow["source"]
    out["confidence"] = mrow["confidence"]
    if mrow["has_python_baseline"] == "ambiguous":
        out["candidates"] = json.loads(mrow["candidates_json"] or "[]")
        out["note"] = "ambiguous - pick from candidates + confirm before planning"
    paths = json.loads(mrow["python_paths_json"] or "[]")
    files = []
    for rel in paths:
        fr = con.execute(
            "SELECT path, tier1_json, summary_state, symbols_json FROM source_files "
            "WHERE path=? AND generation=?", (rel, gen)).fetchone()
        if fr:
            files.append({
                "path": fr["path"],
                "summary_state": fr["summary_state"],
                "tier1": json.loads(fr["tier1_json"]) if fr["tier1_json"] else None,
                "symbols": json.loads(fr["symbols_json"] or "[]"),
            })
    out["python_files"] = files

    # enclosing tier2 module summary (dir of the first python file)
    if paths:
        d = "/".join(paths[0].split("/")[:-1]) or "."
        mod = con.execute("SELECT tier2_json, summary_state FROM source_modules "
                          "WHERE dir=? AND generation=?", (d, gen)).fetchone()
        if mod and mod["tier2_json"]:
            out["module_context"] = json.loads(mod["tier2_json"])

    # dependent Go target symbols already shipped (+ index_state)
    tsyms = con.execute(
        "SELECT go_package, kind, name, signature, index_state FROM target_symbols "
        "ORDER BY go_package, name").fetchall()
    if tsyms:
        out["existing_go_symbols"] = [
            {"package": t["go_package"], "kind": t["kind"], "name": t["name"],
             "signature": t["signature"], "index_state": t["index_state"]}
            for t in tsyms
        ]
    print(json.dumps(out, indent=2))
    con.close()
    return 0


def cmd_remap(args) -> int:
    """Re-apply module->Python mapping at the current generation (no GPU, no
    rescan). Run after editing acceptance/module-map.yaml overrides; the source
    content is unchanged so freshness stays fresh.
    """
    con = db.connect()
    gen = _current_gen(con)
    print(json.dumps(mapping.build(con, gen)))
    con.close()
    return 0


def cmd_audit(args) -> int:
    """Mapping audit only (no rescan): every parity module must resolve to
    override / high-confidence rule / explicit no-baseline / flagged ambiguous.
    """
    from . import test_mapping

    return test_mapping.main()


def cmd_target_reindex(args) -> int:
    con = db.connect()
    print(json.dumps(target.reindex(con, args.module)))
    con.close()
    return 0


def cmd_freshness(args) -> int:
    con = db.connect()
    print(json.dumps(freshness.check(con), indent=2))
    con.close()
    return 0


def cmd_stats(args) -> int:
    con = db.connect()
    gen = _current_gen(con)
    def c(q, *a): return con.execute(q, a).fetchone()[0]
    out = {
        "generation": gen,
        "source_files": c("SELECT COUNT(*) FROM source_files"),
        "tier1_ok": c("SELECT COUNT(*) FROM source_files WHERE summary_state='ok'"),
        "tier1_failed": c("SELECT COUNT(*) FROM source_files WHERE summary_state='failed'"),
        "tier1_pending": c("SELECT COUNT(*) FROM source_files WHERE summary_state='pending'"),
        "modules_ok": c("SELECT COUNT(*) FROM source_modules WHERE summary_state='ok'"),
        "mapped": c("SELECT COUNT(*) FROM module_map"),
        "ambiguous": c("SELECT COUNT(*) FROM module_map WHERE has_python_baseline='ambiguous'"),
        "target_packages": c("SELECT COUNT(DISTINCT go_package) FROM target_symbols"),
        "target_stale": c("SELECT COUNT(DISTINCT go_package) FROM target_symbols WHERE index_state='stale'"),
    }
    print(json.dumps(out, indent=2))
    con.close()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="source-index")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--full", action="store_true")
    s.add_argument("--deterministic", action="store_true", help="model-free grounding (AST + mapping only)")
    s.set_defaults(fn=cmd_scan)
    ss = sub.add_parser("scan-source")
    ss.add_argument("--full", action="store_true")
    ss.set_defaults(fn=cmd_scan_source)
    lk = sub.add_parser("lookup")
    lk.add_argument("module")
    lk.set_defaults(fn=cmd_lookup)
    tr = sub.add_parser("target-reindex")
    tr.add_argument("module")
    tr.set_defaults(fn=cmd_target_reindex)
    sub.add_parser("remap").set_defaults(fn=cmd_remap)
    sub.add_parser("audit").set_defaults(fn=cmd_audit)
    sub.add_parser("freshness").set_defaults(fn=cmd_freshness)
    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
