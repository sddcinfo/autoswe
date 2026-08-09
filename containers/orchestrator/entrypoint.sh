#!/usr/bin/env bash
# Pod entrypoint for the autoswe orchestrator (AUTOSWE_POD mode).
#
# The run dir is initialized by the init container (autoswe runs init) onto the
# shared run-state PVC, so by the time this runs the frozen
# <run_dir>/run-config.yaml already exists. We just resolve it and exec the loop,
# which in pod mode launches `autosre claude --headless` as a process-group leader
# and self-heals per the relaunch loop. PID 1 = the loop, so k8s SIGTERM on
# scale-down reaches our handler (which kills the orchestrator process group).
set -euo pipefail

mise_activate() { eval "$(mise activate bash 2>/dev/null)" || true; }
mise_activate

# AUTOSWE_RUN_CONFIG points at the frozen snapshot the init container wrote into
# the PVC. If it is unset we fall back to the canonical local-Qwen --legacy loop
# (proxy-only, no cloud secrets), which is the default k3s workload.
if [[ -n "${AUTOSWE_RUN_CONFIG:-}" ]]; then
    exec autoswe run --config "${AUTOSWE_RUN_CONFIG}"
fi
exec autoswe run --legacy
