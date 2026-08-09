#!/usr/bin/env python3
"""autoswe - operator CLI shim (the ~/.local/bin/autoswe symlink target).

There is no pip packaging in this repo, so this file inserts ``scripts/`` onto
``sys.path`` (making both the ``autoswe_cli`` package and ``journey_synth`` importable)
and delegates to the Click group. All behavior lives in ``scripts/autoswe_cli/``.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from autoswe_cli.cli import cli  # noqa: E402

if __name__ == "__main__":
    cli()
