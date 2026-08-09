"""Render + install the systemd --user units from the ``deploy/`` templates.

The shipped unit files use the ``@AUTOSWE_REPO_ROOT@`` placeholder instead of a
hardcoded ``~/sddcinfo/repos/autoswe`` so the same templates install correctly
wherever the repo lives (a monorepo checkout, ``/data/repos/autoswe`` on the
appliance, ...). ``install-units`` substitutes the resolved root and writes the
rendered copies into ``~/.config/systemd/user/``: wired but never enabled or
started (the loop stays idle until an operator runs ``autoswe start``).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import click

from .core import console
from .paths import autoswe_repo_root

PLACEHOLDER = "@AUTOSWE_REPO_ROOT@"
_UNIT_GLOBS = ("*.service", "*.timer", "*.path")


def render_unit(text: str, repo_root: Path) -> str:
    """Substitute the repo-root placeholder in a unit template."""
    return text.replace(PLACEHOLDER, str(repo_root))


def _unit_templates(repo_root: Path) -> list[Path]:
    deploy = repo_root / "deploy"
    out: list[Path] = []
    for pattern in _UNIT_GLOBS:
        out.extend(sorted(deploy.glob(pattern)))
    return out


def install_units(repo_root: Path | None = None, dest: Path | None = None) -> list[Path]:
    """Render every ``deploy/`` unit template and write it to the user systemd dir.

    Returns the list of written paths. Does NOT enable or start anything.
    """
    root = (repo_root or autoswe_repo_root()).resolve()
    target = dest or (Path.home() / ".config" / "systemd" / "user")
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for tpl in _unit_templates(root):
        out = target / tpl.name
        out.write_text(render_unit(tpl.read_text(), root))
        written.append(out)
    return written


@click.command("install-units")
@click.option(
    "--dest",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Target systemd dir (default: ~/.config/systemd/user).",
)
def install_units_cmd(dest: Path | None) -> None:
    """Render + install the systemd --user units (idle: not enabled/started)."""
    root = autoswe_repo_root().resolve()
    written = install_units(root, dest)
    for p in written:
        console.print(f"[green]installed[/] {p.name}")
    # Reload so systemd sees the rendered units; tolerate a non-running user bus
    # (e.g. inside a build/test sandbox) without failing the install.
    if dest is None:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    console.print(
        f"[bold green]{len(written)} unit(s) installed from {root}[/] "
        "(idle: run `autoswe start` to enable the loop)."
    )
