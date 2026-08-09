#!/usr/bin/env python3
"""verify_evidence - deterministic parity-cell evidence validator.

A parity-matrix cell flips GREEN only when the dimension's intended test for
that module actually RAN and PASSED. This proves run+pass via `go test -json`
events, not exit code - `go test -run <name>` exits 0 even when no test
matched, which is how the 2026-05-22 false-COMPLETE happened.

No shell, no command strings from the matrix. The dimension→test mapping is
a fixed registry in THIS file; the caller passes only (dimension, module).
The argv is constructed here from the registry, so a tampered matrix cannot
inject a command.

Usage:
  verify_evidence.py --dimension <dim-id> --module <module-id> [--sddc PATH]
Exit 0 = PASS, 2 = FAIL. Always prints a structured JSON verdict to stdout.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# The Go output tree to verify against. The active run names it via the resolver
# (AUTOSWE_SDDC_OUT); only the legacy single-tenant run falls back to ~/sddc. An
# explicit --sddc always wins. This is why an arg-less finalize call can never flip
# cells against the wrong tree.
DEFAULT_SDDC = Path(os.environ.get("AUTOSWE_SDDC_OUT") or (Path.home() / "sddc"))


def _resolve_go_bin() -> str:
    """Prefer the run's exported AUTOSWE_GO_BIN (semver-correct, set by RunContext);
    else pick the newest install by SEMANTIC version (a lexicographic glob wrongly
    picks 'latest'/'1.9' over '1.26.4'); else bare 'go'. deploy/ is not importable,
    so this mirrors runctx.go_bin() rather than importing it."""
    env = os.environ.get("AUTOSWE_GO_BIN")
    if env and Path(env).exists():
        return env

    def vkey(p: Path) -> tuple:
        name = p.parent.parent.name
        parts = name.split(".")
        if all(x.isdigit() for x in parts) and len(parts) >= 2:
            return (1, tuple(int(x) for x in parts))
        return (0, ())

    installs = list((Path.home() / ".local/share/mise/installs/go").glob("*/bin/go"))
    return str(max(installs, key=vkey)) if installs else "go"


GO_BIN = _resolve_go_bin()


def _go_env() -> dict:
    """Env for the go subprocess with GOROOT pinned to GO_BIN's OWN install.

    A stale GOROOT in the ambient environment (e.g. left pointing at the previous
    toolchain after a `mise use -g go@...` bump) makes the picked go tool compile
    against another version's stdlib: `compile: version "go1.26.3" does not match go
    tool version "go1.26.4"` -> every test reports a build failure and the gate FAILs
    a correct port. Deriving GOROOT from the chosen binary makes the gate immune to it.
    """
    env = dict(os.environ)
    if GO_BIN != "go":
        env["GOROOT"] = str(Path(GO_BIN).resolve().parents[1])
    else:
        env.pop("GOROOT", None)
    return env

# Fixed dimension registry. Each dimension maps to a go-test naming template
# and the package(s) the test lives in. `<module>` is replaced by the module
# slug (last path segment). `tags` (optional) is passed to `go test -tags`.
# Integration-package dimensions run with `-tags integration`: a SUPERSET that
# compiles both `//go:build integration` tests and untagged tests, so the gate
# works whether or not the writer tags its parity tests (standard Go puts
# integration tests behind that tag). Operator-authored 2026-06-08; agents may
# NOT edit this file (harness_guard) - that is grading your own work.
# Dimensions with no automated validator (cli-surface) return FAIL honestly.
DIMENSION_REGISTRY: dict[str, dict] = {
    "config-compat":     {"prefix": "TestConfigCompat",   "package": "./test/integration/...", "tags": "integration"},
    "api-contract":      {"prefix": "TestProvisioningAPI", "package": "./test/integration/...", "tags": "integration"},
    "state-transitions": {"prefix": "TestStateGraph",      "package": "./test/integration/...", "tags": "integration"},
    "idempotency":       {"prefix": "TestIdempotent",      "package": "./test/integration/...", "tags": "integration"},
    "failure-handling":  {"prefix": "TestErrorParity",     "package": "./test/integration/...", "tags": "integration"},
    "migration-safety":  {"prefix": "TestMigration",       "package": "./test/integration/...",
                          "tags": "integration,staging"},
    "golden-outputs":    {"prefix": "TestGolden",          "package": "./test/golden/..."},
    # cli-surface intentionally absent: no automated evidence validator yet.
}

_SLUG_RE = re.compile(r"^[a-z0-9_]+$")
_PKG_RE = re.compile(r"^\./[a-z0-9_./]+\.\.\.$|^\./[a-z0-9_./]+$")


def _module_slug(module_id: str) -> str:
    return module_id.rstrip("/").split("/")[-1]


def verify(dimension: str, module_id: str, sddc: Path) -> dict:
    """Return a structured verdict dict. result is PASS or FAIL."""
    reg = DIMENSION_REGISTRY.get(dimension)
    if reg is None:
        return {
            "result": "FAIL", "dimension": dimension, "module": module_id,
            "reason": f"no automated evidence validator for dimension '{dimension}'",
        }

    slug = _module_slug(module_id)
    if not _SLUG_RE.match(slug):
        return {
            "result": "FAIL", "dimension": dimension, "module": module_id,
            "reason": f"module slug '{slug}' outside allowed pattern; refusing to run",
        }

    test_name = f"{reg['prefix']}_{slug}"
    package = reg["package"]
    if not _PKG_RE.match(package):
        return {
            "result": "FAIL", "dimension": dimension, "module": module_id,
            "reason": f"package '{package}' outside allowlist; refusing to run",
        }

    # Allowlisted argv. List form, no shell. Nothing here comes from the
    # parity matrix - only the fixed registry + the validated slug.
    argv = [GO_BIN, "test", "-json", "-run", f"^{test_name}$"]
    if reg.get("tags"):
        argv.append(f"-tags={reg['tags']}")
    argv.append(package)

    try:
        proc = subprocess.run(
            argv, cwd=str(sddc), capture_output=True, text=True, timeout=300, check=False,
            env=_go_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return {
            "result": "FAIL", "dimension": dimension, "module": module_id,
            "test": test_name, "reason": f"go test invocation failed: {type(e).__name__}",
        }

    saw_run = False
    saw_pass = False
    saw_fail = False
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("Test") != test_name:
            # A package-level fail (Test absent) still counts as a failure.
            if ev.get("Action") == "fail" and not ev.get("Test"):
                saw_fail = True
            continue
        action = ev.get("Action")
        if action == "run":
            saw_run = True
        elif action == "pass":
            saw_pass = True
        elif action == "fail":
            saw_fail = True

    if saw_fail:
        return {"result": "FAIL", "dimension": dimension, "module": module_id,
                "test": test_name, "reason": "test reported fail"}
    if not saw_run:
        return {"result": "FAIL", "dimension": dimension, "module": module_id,
                "test": test_name,
                "reason": "no run event - test does not exist (exit code alone is not evidence)"}
    if not saw_pass:
        return {"result": "FAIL", "dimension": dimension, "module": module_id,
                "test": test_name, "reason": "test ran but did not pass"}
    return {"result": "PASS", "dimension": dimension, "module": module_id,
            "test": test_name, "reason": "run+pass events confirmed"}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dimension", required=True)
    p.add_argument("--module", required=True)
    p.add_argument("--sddc", default=str(DEFAULT_SDDC))
    args = p.parse_args(argv)

    verdict = verify(args.dimension, args.module, Path(args.sddc).expanduser())
    print(json.dumps(verdict))
    return 0 if verdict["result"] == "PASS" else 2


if __name__ == "__main__":
    sys.exit(main())
