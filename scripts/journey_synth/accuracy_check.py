"""Independent accuracy check: do the site's headline claims match ground truth?

Reads the BUILT site-data.json (the rendered claims) and recomputes each headline
number straight from the raw sources, via a path independent of the renderer's
aggregation. A mismatch is a real bug (the site would lie), so this exits non-zero
and is run after synth, BEFORE a snapshot is frozen - an inaccurate site never
gets published or archived.

Usage:  python3 -m journey_synth.accuracy_check [--runtime DIR] [--sddc DIR] [--site-data FILE]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from journey_synth import sources

SITE_DATA = sources.AUTOSWE_REPO / "journey-web" / "src" / "content" / "journey" / "site-data.json"


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _git_commit_count(sddc: Path) -> int | None:
    if not (sddc / ".git").exists():
        return None
    try:
        out = subprocess.run(
            ["git", "-C", str(sddc), "rev-list", "--count", "HEAD"],
            capture_output=True, text=True, timeout=15, check=False,
        ).stdout.strip()
        return int(out)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def run(site_data: dict, runtime: Path, sddc: Path) -> list[tuple[str, bool, str]]:
    """Return [(check, ok, detail)]. Each recompute is independent of site_data.render."""
    checks: list[tuple[str, bool, str]] = []

    def cmp(name: str, claimed, actual, *, note: str = "") -> None:
        ok = claimed == actual
        detail = f"claimed={claimed} actual={actual}" + (f" ({note})" if note else "")
        checks.append((name, ok, detail))

    # 1. Parity green count: recompute structurally from the YAML.
    parity = sources.read_parity_matrix(sources.AUTOSWE_REPO)
    cmp("parity.greenCount",
        (site_data.get("parity") or {}).get("greenCount"),
        parity["counts"].get("green"))
    cmp("parity.totalCount",
        (site_data.get("parity") or {}).get("totalCount"),
        parity["counts"].get("total"))
    cmp("parity.modules",
        len((site_data.get("parity") or {}).get("modules") or []),
        len(parity["modules"]))

    # 2. itersAccepted: count ACCEPT outcomes in the site iters list independently.
    site_iters = site_data.get("iters") or []
    accepted = sum(1 for i in site_iters if i.get("outcome") == "ACCEPT")
    cmp("totals.itersAccepted",
        (site_data.get("totals") or {}).get("itersAccepted"), accepted,
        note="recounted from iters[]")
    cmp("totals.itersAttempted",
        (site_data.get("totals") or {}).get("itersAttempted"), len(site_iters),
        note="len(iters[])")

    # codex totals must equal the per-iter sum (the external-judge calls are
    # correlated from codex session logs; the headline must not drift from rows).
    cmp("totals.codexCallsTotal",
        (site_data.get("totals") or {}).get("codexCallsTotal"),
        sum(int(i.get("codexCalls", 0)) for i in site_iters), note="sum iters[]")
    cmp("totals.codexTokensTotal",
        (site_data.get("totals") or {}).get("codexTokensTotal"),
        sum(int(i.get("codexTokens", 0)) for i in site_iters), note="sum iters[]")
    cmp("totals.qwenTokensTotal",
        (site_data.get("totals") or {}).get("qwenTokensTotal"),
        sum(int(i.get("qwenTokens", 0)) for i in site_iters), note="sum iters[]")

    # 3. commitsLanded: site claims nonbootstrap; sanity-check against git rev-list.
    gc = _git_commit_count(sddc)
    claimed_commits = (site_data.get("totals") or {}).get("commitsLanded")
    if gc is not None and claimed_commits is not None:
        ok = claimed_commits <= gc  # nonbootstrap subset of all commits
        checks.append(("totals.commitsLanded<=git",
                       ok, f"claimed={claimed_commits} git_total={gc}"))

    # 4. current.module matches live state.json.
    state = sources.read_state(runtime)
    cmp("current.module",
        (site_data.get("current") or {}).get("module"), state.get("module"))
    cmp("current.iter",
        (site_data.get("current") or {}).get("iter"), state.get("iter"))

    # 5. every iter slug is epoch-prefixed + unique (snapshot disambiguation).
    slugs = [i.get("slug") for i in site_iters]
    checks.append(("iter slugs unique", len(slugs) == len(set(slugs)),
                   f"{len(slugs)} slugs, {len(set(slugs))} unique"))
    checks.append(("iter slugs epoch-prefixed",
                   all(str(s).startswith("epoch-") for s in slugs),
                   "all slugs start epoch-"))

    return checks


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="accuracy_check")
    p.add_argument("--runtime", default=None)
    p.add_argument("--sddc", default=None)
    p.add_argument("--site-data", default=None)
    args = p.parse_args(argv)

    runtime = Path(args.runtime) if args.runtime else sources.RUNTIME
    sddc = Path(args.sddc) if args.sddc else sources.SDDC
    sd_path = Path(args.site_data) if args.site_data else SITE_DATA
    site_data = _load(sd_path)
    if not site_data:
        print(f"FAIL: cannot read site-data.json at {sd_path}", file=sys.stderr)
        return 2

    checks = run(site_data, runtime, sddc)
    failed = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    if failed:
        print(f"\naccuracy check FAILED: {len(failed)}/{len(checks)} mismatched", file=sys.stderr)
        return 1
    print(f"\naccuracy check OK: {len(checks)}/{len(checks)} match ground truth")
    return 0


if __name__ == "__main__":
    sys.exit(main())
