#!/usr/bin/env bash
# COMPAT SHIM (V0 cutover → remove in V5). journey_synth is now invoked via the
# Click CLI (scripts/autoswe_cli/journey.py); this delegates so old callers keep working.
exec python3 "$(dirname "$0")/autoswe.py" journey-synth "$@"
