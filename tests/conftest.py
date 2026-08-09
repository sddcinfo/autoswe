"""Pytest configuration for the autoswe repo.

The journey-server script lives at ``scripts/journey_server.py``; expose it
to test files via ``sys.path`` so we can ``import journey_server``.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
