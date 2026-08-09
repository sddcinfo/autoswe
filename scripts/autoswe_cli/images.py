"""``autoswe images`` - build / load / publish the autoswe container images.

Two images, both built with **rootless buildah** (daemonless - the box is
k3s/containerd-only and runs no docker daemon):

* ``autoswe-orchestrator`` - the autonomous-loop pod (full agent toolchain). Its
  Dockerfile COPYs both ``repos/auto-sre`` and ``repos/autoswe``, so its build
  CONTEXT is the monorepo root (the dir that contains ``repos/``). Dev-only -
  the appliance pulls it from ghcr.
* ``autoswe-journey-server`` - the tiny journey-site HTTP server. Context = the
  autoswe repo root (it only COPYs ``scripts/journey_server.py``).

``build`` tags them ``ghcr.io/sddcinfo/<name>:<tag>``; ``load`` imports them into
k3s containerd via a docker-archive + ``k3s ctr images import`` (offline deploy,
the chart's ``pullPolicy: Never`` finds them locally); ``push`` publishes to ghcr.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import click

from .runctx import autoswe_repo_root

REGISTRY = "ghcr.io/sddcinfo"

# The journey-server chart pins tag `dev` with pullPolicy: Never (local-only), so
# the build default matches what the chart resolves against containerd.
_DEFAULT_TAG = "dev"
_MIN_FREE_BYTES = 20 * 1024**3
_GHCR_USER = os.environ.get("GHCR_USER", "sddcinfo")


@dataclass(frozen=True)
class _Spec:
    dockerfile: str  # relative to the autoswe repo root
    context: str  # "monorepo" (dir containing repos/) or "autoswe" (repo root)


_IMAGES: dict[str, _Spec] = {
    "autoswe-orchestrator": _Spec("containers/orchestrator/Dockerfile", "monorepo"),
    "autoswe-journey-server": _Spec("containers/journey-server/Dockerfile", "autoswe"),
}


def _ensure_builder() -> None:
    if shutil.which("buildah") is None:
        raise click.ClickException(
            "buildah not found on PATH - the build path is daemonless rootless "
            "buildah (no docker on this k3s/containerd box). Install buildah."
        )


def _context_dir(spec: _Spec) -> Path:
    """Resolve a spec's build context. The orchestrator needs the monorepo root
    (parent-of-parent of the autoswe repo, i.e. the dir that holds ``repos/``);
    fail clearly if that layout is absent (e.g. an isolated autoswe checkout)."""
    root = autoswe_repo_root()
    if spec.context == "autoswe":
        return root
    monorepo = root.parent.parent
    if not (monorepo / "repos" / "auto-sre").is_dir():
        raise click.ClickException(
            f"orchestrator build needs the monorepo layout (repos/auto-sre under "
            f"{monorepo}); build it from the sddcinfo monorepo, not an isolated checkout"
        )
    return monorepo


def _ref(name: str, tag: str) -> str:
    return f"{REGISTRY}/{name}:{tag}"


def _selected(only: tuple[str, ...]) -> list[str]:
    if not only:
        return list(_IMAGES)
    unknown = [n for n in only if n not in _IMAGES]
    if unknown:
        raise click.ClickException(
            f"unknown image(s): {', '.join(unknown)}; known: {', '.join(_IMAGES)}"
        )
    return list(only)


def _archive_dir() -> Path:
    override = os.environ.get("AUTOSWE_IMAGE_ARCHIVE_DIR")
    if override:
        d = Path(override)
        d.mkdir(parents=True, exist_ok=True)
        return d
    data = Path("/data")
    if data.is_dir() and os.access(data, os.W_OK):
        d = data / "tmp"
        with contextlib.suppress(OSError):
            d.mkdir(parents=True, exist_ok=True)
            if os.access(d, os.W_OK):
                return d
    return Path(tempfile.gettempdir())


_SIZE_UNITS = {"B": 1, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12,
               "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3, "TIB": 1024**4}


def _parse_size(raw: object) -> int | None:
    """buildah's `size` is version-dependent: a raw byte int on some builds, a
    human string like '2.14 GB' on others (1.33). Handle both; None on anything
    unparseable so the caller falls back to the conservative _MIN_FREE_BYTES."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    if isinstance(raw, str):
        parts = raw.split()
        with contextlib.suppress(ValueError, KeyError, IndexError):
            if len(parts) == 2:
                return int(float(parts[0]) * _SIZE_UNITS[parts[1].upper()])
            return int(parts[0])  # a bare numeric string = bytes
    return None


def _image_size_bytes(ref: str) -> int | None:
    r = subprocess.run(["buildah", "images", "--json", ref], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    with contextlib.suppress(json.JSONDecodeError, KeyError, IndexError, TypeError):
        entry = json.loads(r.stdout)[0]
        return _parse_size(entry.get("size"))
    return None


def _preflight_space(archive_dir: Path, ref: str) -> None:
    size = _image_size_bytes(ref)
    need = int(size * 1.5) + 2 * 1024**3 if size else _MIN_FREE_BYTES
    free = shutil.disk_usage(archive_dir).free
    if free < need:
        raise click.ClickException(
            f"insufficient space in {archive_dir} for {ref}: "
            f"need ~{need // 1024**3} GiB, have {free // 1024**3} GiB "
            "(set AUTOSWE_IMAGE_ARCHIVE_DIR to a roomier path)"
        )


def _load_one(ref: str, name: str, tag: str) -> None:
    archive_dir = _archive_dir()
    _preflight_space(archive_dir, ref)
    archive = archive_dir / f"{name}-{tag}.tar"
    try:
        push = subprocess.run(["buildah", "push", ref, f"docker-archive:{archive}:{ref}"])
        if push.returncode != 0:
            raise click.ClickException(f"buildah push to archive failed for {ref} (built it yet?)")
        imp = subprocess.run(["sudo", "k3s", "ctr", "images", "import", str(archive)])
        if imp.returncode != 0:
            raise click.ClickException(f"k3s ctr images import failed for {ref}")
    finally:
        with contextlib.suppress(OSError):
            archive.unlink()


def _buildah_login_if_token() -> None:
    token = (os.environ.get("GH_TOKEN") or "").strip()
    if not token:
        return
    r = subprocess.run(
        ["buildah", "login", "ghcr.io", "-u", _GHCR_USER, "--password-stdin"],
        input=token,
        text=True,
        capture_output=True,
    )
    if r.returncode != 0:
        raise click.ClickException(f"buildah login ghcr.io failed: {r.stderr.strip()[:200]}")


@click.group()
def images() -> None:
    """Build / load / publish the autoswe container images (rootless buildah)."""


@images.command()
@click.option("--tag", default=_DEFAULT_TAG, help="Image tag (default: dev).")
@click.option("--image", "only", multiple=True, help="Build only these (default: all).")
def build(tag: str, only: tuple[str, ...]) -> None:
    """Build the autoswe images as ghcr.io/sddcinfo/<name>:<tag> with buildah."""
    names = _selected(only)
    _ensure_builder()
    root = autoswe_repo_root()
    for name in names:
        spec = _IMAGES[name]
        dockerfile = root / spec.dockerfile
        context = _context_dir(spec)
        ref = _ref(name, tag)
        click.echo(f"==> building {ref}  (-f {dockerfile}, context: {context})")
        r = subprocess.run(
            ["buildah", "bud", "--isolation", "chroot", "-f", str(dockerfile), "-t", ref, str(context)]
        )
        if r.returncode != 0:
            raise click.ClickException(f"buildah build failed for {ref}")
    click.secho(f"built {len(names)} image(s) at tag {tag}", fg="green")


@images.command()
@click.option("--tag", default=_DEFAULT_TAG, help="Image tag (default: dev).")
@click.option("--image", "only", multiple=True, help="Load only these (default: all).")
def load(tag: str, only: tuple[str, ...]) -> None:
    """Load built images into k3s containerd (offline deploy)."""
    _ensure_builder()
    for name in _selected(only):
        ref = _ref(name, tag)
        click.echo(f"==> loading {ref} into k3s containerd")
        _load_one(ref, name, tag)
    click.secho("loaded into k3s containerd", fg="green")


@images.command()
@click.option("--tag", default=_DEFAULT_TAG, help="Image tag (default: dev).")
@click.option("--image", "only", multiple=True, help="Push only these (default: all).")
def push(tag: str, only: tuple[str, ...]) -> None:
    """Publish images to ghcr.io/sddcinfo with buildah (auth via GH_TOKEN)."""
    if tag == "latest":
        raise click.ClickException("refusing to push the moving tag 'latest' - pass --tag <version>")
    _ensure_builder()
    names = _selected(only)
    _buildah_login_if_token()
    for name in names:
        ref = _ref(name, tag)
        click.echo(f"==> pushing {ref}")
        r = subprocess.run(["buildah", "push", ref])
        if r.returncode != 0:
            raise click.ClickException(f"buildah push failed for {ref} (logged in to ghcr.io?)")
    click.secho(f"published {len(names)} image(s) to {REGISTRY}", fg="green")
