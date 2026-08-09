"""Audit: every parity-matrix module must resolve to override / high-confidence
rule / explicit no-baseline / flagged-ambiguous. No module silently gets a
low-confidence guess presented as fact.

Run: python3 -m source_index.test_mapping  (exits non-zero if any module is
unresolved, i.e. neither confident nor explicitly ambiguous/no-baseline).
"""
from __future__ import annotations

import sys

from . import db, mapping


def main() -> int:
    con = db.connect()
    gen = db.current_generation(con)
    modules = mapping._parity_modules()
    rows = {r["go_module"]: r for r in con.execute(
        "SELECT * FROM module_map WHERE generation=?", (gen,))}

    problems = []
    ambiguous = []
    for m in modules:
        r = rows.get(m)
        if r is None:
            problems.append(f"{m}: NOT MAPPED (run scan)")
            continue
        hpb = r["has_python_baseline"]
        conf = r["confidence"]
        if hpb == "ambiguous":
            ambiguous.append(f"{m}: ambiguous (conf={conf}) - add override in acceptance/module-map.yaml")
        elif hpb == "true" and conf < 0.75 and r["source"] != "override":
            problems.append(f"{m}: low-confidence ({conf}) presented as mapped - should be ambiguous")
        # override / rule / explicit-false / confident-fuzzy are all OK

    print(f"modules={len(modules)} mapped={len(rows)} ambiguous={len(ambiguous)} problems={len(problems)}")
    for a in ambiguous:
        print("  AMBIGUOUS:", a)
    for p in problems:
        print("  PROBLEM:", p)
    con.close()
    # Ambiguous is acceptable (the planner gets candidates); only hard problems fail.
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
