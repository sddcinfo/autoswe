"""baseline-capture - frozen Python ground truth for parity dimensions.

Captures cheap/offline artifacts under ``$RUNTIME/baselines/<go-module>/<dimension>/``
as canonical JSON, plus a ``manifest.json`` recording artifacts AND deliberate skips.
Driven by the parity matrix modules. Live/expensive dimensions and not-yet-implemented
capturers record an explicit ``{skipped: reason}`` so the lock gate knows they were
deliberately omitted (not forgotten) - see parity_lock.validate check 6.

What's real today: ``cli-surface`` (in-process walk of the sddc Click tree). The
golden-bearing dims (``config-compat`` round-trips, ``state-transitions`` tables,
``golden-outputs``) are honest skip-markers for now - those cells are still provable
by the writer's go-tests via verify_evidence; a captured golden is an aid, not a
requirement. Enriching them is the documented next step.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .runctx import RunContext

# Run-scoped: baselines live under THIS run's runtime; the Click app to walk for
# cli-surface comes from the target's Python source root.
_ctx = RunContext.active_or_legacy()
RUNTIME = _ctx.runtime
BASELINES = _ctx.baselines
SDDC_CLI_SRC = _ctx.source_root


class Skip(Exception):
    """Raised by a capturer when an artifact is deliberately not captured."""


def canonical_json(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


# ── capturers: return a JSON-able artifact, or raise Skip(reason) ───────────

def capture_cli_surface(module_id: str) -> object:
    """In-process walk of the sddc Click command tree → the --help surface.
    Module-agnostic (the whole CLI); recorded once, referenced by cli-surface cells."""
    import sys

    src_parent = str(SDDC_CLI_SRC.parent)
    if src_parent not in sys.path:
        sys.path.insert(0, src_parent)
    try:
        import click  # noqa: PLC0415
        from sddc.cli import cli as sddc_cli  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        raise Skip(f"sddc Click tree not importable: {type(e).__name__}: {e}") from e

    def walk(cmd: "click.Command", path: str) -> dict:
        node: dict = {
            "help": (cmd.help or "").strip().splitlines()[0] if cmd.help else "",
            "params": sorted(
                p.name for p in cmd.params if isinstance(p, click.Parameter) and p.name
            ),
        }
        if isinstance(cmd, click.Group):
            node["subcommands"] = {
                name: walk(cmd.get_command(None, name), f"{path} {name}".strip())
                for name in sorted(cmd.list_commands(None))
                if cmd.get_command(None, name) is not None
            }
        return node

    return {"root": walk(sddc_cli, "sddc")}


def capture_config_compat(module_id: str) -> object:
    raise Skip("config round-trip golden needs a per-module Python loader + fixture (TODO); "
               "the writer's go-test proves config-compat directly meanwhile")


def capture_state_transitions(module_id: str) -> object:
    raise Skip("state-transition table extraction (AST of the mapped Python state machine) "
               "not yet implemented; proven by the writer's TestStateGraph_* meanwhile")


def capture_golden_outputs(module_id: str) -> object:
    raise Skip("golden command-output capture needs per-command deterministic fixtures (TODO)")


# Dimensions baseline-capture is responsible for seeding. A RED cell in one of these
# dims must have an artifact OR a recorded skip before the matrix can be locked.
# (failure-handling / idempotency are NOT here - they are test-proven without a golden.)
DIMENSION_CAPTURERS = {
    "cli-surface": capture_cli_surface,
    "config-compat": capture_config_compat,
    "state-transitions": capture_state_transitions,
    "golden-outputs": capture_golden_outputs,
}


def capture(matrix_path: Path, baselines_root: Path = BASELINES) -> dict:
    """Capture/refresh baselines for every (module × offline-dim) in the matrix.
    Returns the manifest dict (also written to baselines_root/manifest.json)."""
    from . import parity  # noqa: PLC0415

    baselines_root.mkdir(parents=True, exist_ok=True)
    modules: dict[str, dict] = {}
    for mod in parity.load_modules(matrix_path):
        mid = mod.get("id", "?")
        cells = mod.get("cells") or {}
        artifacts: dict[str, str] = {}
        skips: dict[str, str] = {}
        for dim, capturer in DIMENSION_CAPTURERS.items():
            if dim not in cells:
                continue
            try:
                art = capturer(mid)
            except Skip as s:
                skips[dim] = str(s)
                continue
            out_dir = baselines_root / mid / dim
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "golden.json").write_text(canonical_json(art))
            artifacts[dim] = f"{mid}/{dim}/golden.json"
        modules[mid] = {"artifacts": artifacts, "skips": skips}

    manifest = {
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_root": str(SDDC_CLI_SRC),
        "modules": modules,
    }
    (baselines_root / "manifest.json").write_text(canonical_json(manifest))
    return manifest
