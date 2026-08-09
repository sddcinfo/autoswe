#!/usr/bin/env bash
# COMPAT SHIM (V0 cutover → remove in V5). The loop wrapper logic now lives in
# scripts/autoswe_cli/loop.py; this delegates so the old ExecStart path keeps working.
exec python3 "$(dirname "$0")/../scripts/autoswe.py" run "$@"
