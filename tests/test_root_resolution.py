"""Phase 1 (onboarding): autoswe must install + resolve its repo root with NO
monorepo-layout assumption, so it works from ``/data/repos/autoswe`` on a fresh
external appliance just as well as from a developer's monorepo checkout.

Covers:
- the canonical ``autoswe_repo_root()`` helper (env override + ``__file__`` derive),
- the console entrypoint (``autoswe --help`` exits 0 via the Click group ``cli``),
- the systemd unit templates (placeholder substitution; no hardcoded checkout path),
- a monorepo-free import smoke (import + ``--help`` with ``$HOME`` at a bare dir).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from click.testing import CliRunner

from autoswe_cli import paths, units
from autoswe_cli.cli import cli

_REPO = Path(__file__).resolve().parents[1]
_SCRIPTS = _REPO / "scripts"


def test_repo_root_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOSWE_REPO_ROOT", str(tmp_path))
    assert paths.autoswe_repo_root() == tmp_path


def test_repo_root_derived_from_file(monkeypatch):
    monkeypatch.delenv("AUTOSWE_REPO_ROOT", raising=False)
    # scripts/autoswe_cli/paths.py -> parents[2] is the repo root.
    assert paths.autoswe_repo_root() == _REPO


def test_repo_root_has_no_monorepo_literal():
    # Regression guard: the resolved root must never be a hardcoded checkout path.
    src = (_SCRIPTS / "autoswe_cli" / "paths.py").read_text()
    assert "sddcinfo/repos/autoswe" not in src


def test_entrypoint_help_exits_zero():
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert "install-units" in result.output


def test_render_unit_substitutes_placeholder():
    rendered = units.render_unit(
        "WorkingDirectory=@AUTOSWE_REPO_ROOT@\nExecStart=@AUTOSWE_REPO_ROOT@/x",
        Path("/data/repos/autoswe"),
    )
    assert units.PLACEHOLDER not in rendered
    assert rendered.count("/data/repos/autoswe") == 2


def test_unit_templates_carry_no_hardcoded_path():
    deploy = _REPO / "deploy"
    for unit in (*deploy.glob("*.service"), *deploy.glob("*.timer"), *deploy.glob("*.path")):
        text = unit.read_text()
        assert "sddcinfo/repos/autoswe" not in text, f"{unit.name} hardcodes the monorepo path"


def test_install_units_renders_into_dest(tmp_path):
    dest = tmp_path / "systemd-user"
    root = Path("/data/repos/autoswe")
    written = units.install_units(repo_root=_REPO, dest=dest)
    assert written, "no units installed"
    # Render with an arbitrary root and confirm the placeholder is gone everywhere.
    for tpl in (_REPO / "deploy").glob("*.service"):
        rendered = units.render_unit(tpl.read_text(), root)
        assert units.PLACEHOLDER not in rendered
    names = {p.name for p in written}
    assert "autoswe.service" in names
    for p in written:
        assert units.PLACEHOLDER not in p.read_text()


def test_import_is_monorepo_free(tmp_path):
    """Importing the package + running --help must not require the monorepo:
    point $HOME at a bare dir, drop AUTOSWE_REPO_ROOT, and import via a clean
    subprocess (the in-process import is already cached)."""
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["PYTHONPATH"] = str(_SCRIPTS)
    env.pop("AUTOSWE_REPO_ROOT", None)
    proc = subprocess.run(
        [sys.executable, "-c", "from autoswe_cli.cli import cli; cli.main(['--help'], standalone_mode=False)"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
