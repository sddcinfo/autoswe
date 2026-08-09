"""autoswe_cli - the operator CLI for the autonomous Go-rewrite loop.

There is no pip packaging in this repo: ``~/.local/bin/autoswe`` is a symlink to
``scripts/autoswe.py``, which inserts ``scripts/`` onto ``sys.path`` and delegates
here. Any standalone entry into this package (or anything importing ``journey_synth``)
must do the same ``sys.path`` insertion - ``scripts/`` is not importable by default.
"""
from __future__ import annotations

__version__ = "0.4.0"
