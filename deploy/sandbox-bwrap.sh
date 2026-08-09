#!/usr/bin/env bash
# COMPAT SHIM (V0 cutover → remove in V5). The bwrap sandbox logic now lives in
# scripts/autoswe_cli/sandbox.py; this delegates so any not-yet-migrated caller
# (or a hard-coded path) keeps working. RUNTIME_ROOT / TURN_ID env passthrough is
# preserved by exec. Usage unchanged: sandbox-bwrap.sh <mode> <worktree>
exec python3 "$(dirname "$0")/../scripts/autoswe.py" sandbox "$@"
