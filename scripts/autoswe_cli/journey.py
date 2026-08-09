"""`autoswe journey-synth` - replaces scripts/synthesize-journey.sh.

The old shell wrapper just set ``PYTHONPATH=scripts`` and exec'd
``python3 -m journey_synth.cli "$@"``. Here we ensure ``scripts/`` is importable
(defensive for the systemd-invoked case) and call ``journey_synth.cli.main(argv)``
in-process so passthrough flags (e.g. ``synthesize --rebuild-site``) flow straight through.
"""
from __future__ import annotations

import sys

import click

from .paths import REPO


@click.command(
    "journey-synth",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    add_help_option=False,  # let --help pass through to journey_synth.cli (fidelity with the old wrapper)
)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def journey_synth(args: tuple[str, ...]) -> None:
    """Run the journey synthesizer (passthrough to journey_synth.cli)."""
    scripts_dir = str(REPO / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from journey_synth.cli import main  # noqa: PLC0415  (deferred - needs sys.path fixup first)

    raise SystemExit(main(list(args)))
