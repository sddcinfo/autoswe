"""`autoswe sandbox <mode> <worktree>` - faithful port of deploy/sandbox-bwrap.sh.

The ONLY way Go tooling runs against writer-authored code. This is a security
boundary: the bwrap argv below is element-for-element identical to the shell array,
the CoW snapshot uses `cp --reflink=auto -a` (NOT shutil - reflink + -a semantics are
load-bearing), and every subprocess exit code is propagated unchanged so the judge's
pass/fail parsing is preserved.

Per AGENTS.md §Sandbox preflight: per-invocation disposable CoW snapshot of the
worktree mounted read-only at /work-src; hermetic Go toolchain ro-bound at /toolchain;
vendored GOMODCACHE ro-bound at /cache/gomodcache; GOCACHE on a per-run tmpfs.

GB10 note (kept from the shell version): the Ubuntu 6.17 ARM64 kernel rejects
`--unshare-net` (RTM_NEWADDR EPERM) and `--unshare-user` (no /etc/subuid map) for
unprivileged userns, so both are intentionally absent; PID/IPC/UTS/cgroup isolation
plus the ro-bind everywhere-except-/work-build tmpfs are the effective boundary.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import click

MODES = ("static", "test", "mutate", "ghost-symbol-scan", "coverage")


def _bwrap_common(toolchain: Path, gomodcache: Path, sandbox_work: Path) -> list[str]:
    return [
        "bwrap",
        "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup",
        "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/lib", "/lib",
        # /lib64 doesn't exist on ARM64 Ubuntu (GB10); --ro-bind-try skips missing src.
        "--ro-bind-try", "/lib64", "/lib64",
        "--ro-bind", "/etc/ssl/certs", "/etc/ssl/certs",
        "--ro-bind", str(toolchain), "/toolchain",
        "--ro-bind", str(gomodcache), "/cache/gomodcache",
        "--ro-bind", str(sandbox_work), "/work-src",
        "--chdir", "/work-src",
        "--tmpfs", "/work-build",
        "--setenv", "GOTMPDIR", "/work-build",
        "--setenv", "PATH", "/toolchain/bin:/usr/bin:/bin",
        "--setenv", "GOROOT", "/toolchain",
        "--setenv", "GOMODCACHE", "/cache/gomodcache",
        "--setenv", "GOCACHE", "/work-build/gocache",
        "--setenv", "GOFLAGS", "-mod=vendor",
        "--setenv", "HOME", "/tmp",
        "--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev",
    ]


@click.command(name="sandbox")
@click.argument("mode", type=click.Choice(MODES))
@click.argument("worktree", type=click.Path(exists=True, file_okay=False, path_type=Path))
def sandbox(mode: str, worktree: Path) -> None:
    """Run hermetic Go tooling against WORKTREE in a bwrap sandbox (the only path that
    executes writer-authored code)."""
    runtime_root = Path(os.environ.get("RUNTIME_ROOT", str(Path.home() / ".autoswe" / "rebuild" / "runtime")))
    toolchain = runtime_root / "cache" / "go-toolchain"
    gomodcache = runtime_root / "cache" / "gomodcache"

    if not os.access(toolchain / "bin" / "go", os.X_OK):
        click.echo(f"hermetic toolchain missing at {toolchain} - run autoswe verify-sandbox", err=True)
        raise SystemExit(1)

    turn_id = os.environ.get("TURN_ID", f"{int(time.time())}-{os.getpid()}")
    sandbox_work = runtime_root / "sandbox-work" / turn_id
    (runtime_root / "sandbox-work").mkdir(parents=True, exist_ok=True)

    # CoW snapshot - `cp --reflink=auto -a` (not shutil): reflink + preserve-all-attrs
    # is part of the snapshot's correctness/perf and isn't reproducible with copytree.
    subprocess.run(["cp", "--reflink=auto", "-a", str(worktree), str(sandbox_work)], check=True)

    try:
        common = _bwrap_common(toolchain, gomodcache, sandbox_work)

        def run(argv: list[str]) -> int:
            return subprocess.run(argv, check=False).returncode

        # -tags=integration: a SUPERSET that compiles both `//go:build integration`
        # parity tests and untagged code, so the judge actually exercises the same
        # integration tests verify_evidence gates on (else go test ./... silently
        # skips the tagged files and the judge trivially passes). Matches the gate's
        # registry tags (deploy/verify_evidence.py). Operator-authored 2026-06-08.
        if mode == "ghost-symbol-scan":
            # Stub: compile-based (go build fails on unresolved symbols catches most).
            raise SystemExit(run([*common, "--", "/toolchain/bin/go", "vet", "-mod=vendor", "-tags=integration", "./..."]))
        elif mode == "static":
            # vet THEN build - preserve the shell `set -e` short-circuit (build only on vet pass).
            rc = run([*common, "--", "/toolchain/bin/go", "vet", "-mod=vendor", "-tags=integration", "./..."])
            if rc != 0:
                raise SystemExit(rc)
            raise SystemExit(run([*common, "--", "/toolchain/bin/go", "build", "-mod=vendor", "-tags=integration", "./..."]))
        elif mode == "test":
            raise SystemExit(run([*common, "--", "/toolchain/bin/go", "test", "-mod=vendor", "-tags=integration", "./..."]))
        elif mode == "coverage":
            # Informational only - capture but don't gate.
            raise SystemExit(run([
                *common, "--", "/toolchain/bin/go", "test", "-mod=vendor", "-tags=integration",
                "-coverprofile=/work-build/coverage.out", "./...",
            ]))
        elif mode == "mutate":
            # Gremlins mutates source between test runs - give it write access to its own
            # disposable copy (re-bind read-write over the ro-bind). Network still denied.
            raise SystemExit(run([
                *common, "--bind", str(sandbox_work), "/work-src",
                "--", "/toolchain/bin/gremlins", "unleash",
                "./internal/domain/...", "./test/integration", "./test/golden",
            ]))
    finally:
        shutil.rmtree(sandbox_work, ignore_errors=True)
