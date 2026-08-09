"""Tests for the journey-web build-time leak gate (scripts/leak-scan.mjs).

The scanner walks a built dist/ and fails closed on machine/operator leaks. We
drive it as a subprocess over fixture dirs. Skips if node is unavailable.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SCANNER = _REPO / "journey-web" / "scripts" / "leak-scan.mjs"
_NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    _NODE is None or not _SCANNER.is_file(),
    reason="node or leak-scan.mjs not available",
)


def _run(dist: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_NODE, str(_SCANNER), str(dist)],
        capture_output=True, text=True, timeout=60, check=False,
    )


def test_clean_dir_passes(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text(
        "<html><body>A local on-device model rewrites Python into Go.</body></html>"
    )
    (tmp_path / "app.js").write_text("const x = 'Qwen3.6 writes, Codex judges';")
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize(
    "leak",
    [
        "served from GB10",
        "NVIDIA DGX Spark",
        "on a desk in Tokyo",
        "~/.autoswe/rebuild/runtime/state.json",
        "~/.claude/projects/x.jsonl",
        "/home/operator/thing",
        "a $4,000 box",
        # company domain, assembled so the literal is not in this published file
        "bm" + "at" + ".co.jp",
    ],
)
def test_leak_is_caught(tmp_path: Path, leak: str) -> None:
    (tmp_path / "index.html").write_text(f"<html><body>{leak}</body></html>")
    r = _run(tmp_path)
    assert r.returncode == 1, f"expected leak detected for {leak!r}: {r.stdout}{r.stderr}"
    assert "leak-scan FAILED" in r.stderr
