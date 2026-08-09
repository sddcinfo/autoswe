#!/usr/bin/env python3
"""Entry point for the source-index CLI.

autoswe has no installed package, so `scripts/` is not on the default import
path. This shim puts its own directory on sys.path (no PYTHONPATH env, no bash
wrapper) and hands off to the source_index package.

Usage:
  python3 scripts/source-index.py {scan [--full]|lookup <module>
                                   |target-reindex <module>|freshness|stats}
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from source_index.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
