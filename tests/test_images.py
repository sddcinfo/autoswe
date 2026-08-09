"""Tests for ``autoswe images`` (build / load / push, rootless buildah)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from autoswe_cli.cli import cli
from autoswe_cli.images import _parse_size, _ref


class TestParseSize:
    def test_human_string_from_buildah_1_33(self) -> None:
        # buildah 1.33 reports size as a human string, not a byte int (the bug the
        # first real `images load` hit: int('2.14 GB') raised).
        assert _parse_size("2.14 GB") == 2_140_000_000
        assert _parse_size("512 MB") == 512_000_000
        assert _parse_size("1.5 GiB") == int(1.5 * 1024**3)

    def test_int_bytes_passthrough(self) -> None:
        assert _parse_size(1024) == 1024

    def test_unparseable_returns_none(self) -> None:
        # None -> caller falls back to the conservative floor, never crashes.
        assert _parse_size("lots") is None
        assert _parse_size(None) is None
        assert _parse_size(True) is None


class TestImagesGroup:
    def test_registered(self) -> None:
        result = CliRunner().invoke(cli, ["images", "--help"])
        assert result.exit_code == 0
        assert "build" in result.output and "load" in result.output and "push" in result.output

    def test_build_issues_buildah_bud_per_image(self, tmp_path) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0)

        # journey-server only, so we do not need the monorepo layout.
        with (
            patch("autoswe_cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch("autoswe_cli.images.autoswe_repo_root", return_value=tmp_path),
            patch("autoswe_cli.images.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["images", "build", "--tag", "dev", "--image", "autoswe-journey-server"]
            )
        assert result.exit_code == 0, result.output
        builds = [c for c in calls if c[:2] == ["buildah", "bud"]]
        assert len(builds) == 1
        c = builds[0]
        assert "--isolation" in c and "chroot" in c and "-f" in c and "-t" in c
        assert _ref("autoswe-journey-server", "dev") in c
        assert not any(x and x[0] == "docker" for x in calls)

    def test_build_fails_without_buildah(self) -> None:
        with patch("autoswe_cli.images.shutil.which", return_value=None):
            result = CliRunner().invoke(cli, ["images", "build", "--image", "autoswe-journey-server"])
        assert result.exit_code != 0
        assert "buildah" in result.output

    def test_orchestrator_needs_monorepo_layout(self, tmp_path) -> None:
        # tmp_path has no repos/auto-sre, so the orchestrator context must fail clearly.
        with (
            patch("autoswe_cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch("autoswe_cli.images.autoswe_repo_root", return_value=tmp_path / "repos" / "autoswe"),
        ):
            result = CliRunner().invoke(
                cli, ["images", "build", "--image", "autoswe-orchestrator"]
            )
        assert result.exit_code != 0
        assert "monorepo layout" in result.output

    def test_load_pushes_archive_then_ctr_import_and_cleans_up(self, tmp_path) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            if argv[:3] == ["buildah", "images", "--json"]:
                return MagicMock(returncode=0, stdout='[{"size": 1024}]')
            return MagicMock(returncode=0, stdout="")

        with (
            patch("autoswe_cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch("autoswe_cli.images._archive_dir", return_value=tmp_path),
            patch("autoswe_cli.images.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["images", "load", "--tag", "dev", "--image", "autoswe-journey-server"]
            )
        assert result.exit_code == 0, result.output
        ref = _ref("autoswe-journey-server", "dev")
        assert any(c[:3] == ["buildah", "push", ref] and "docker-archive:" in c[3] for c in calls)
        assert any(c[:4] == ["sudo", "k3s", "ctr", "images"] for c in calls)
        assert list(tmp_path.glob("*.tar")) == []

    def test_load_cleans_up_archive_on_failed_import(self, tmp_path) -> None:
        def rec(argv, **_k):
            if argv[:3] == ["buildah", "images", "--json"]:
                return MagicMock(returncode=0, stdout='[{"size": 1024}]')
            if argv[:4] == ["sudo", "k3s", "ctr", "images"]:
                return MagicMock(returncode=1, stdout="")
            return MagicMock(returncode=0, stdout="")

        with (
            patch("autoswe_cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch("autoswe_cli.images._archive_dir", return_value=tmp_path),
            patch("autoswe_cli.images.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["images", "load", "--tag", "dev", "--image", "autoswe-journey-server"]
            )
        assert result.exit_code != 0
        assert list(tmp_path.glob("*.tar")) == []

    def test_push_refuses_latest(self) -> None:
        with patch("autoswe_cli.images.shutil.which", return_value="/usr/bin/buildah"):
            result = CliRunner().invoke(cli, ["images", "push", "--tag", "latest"])
        assert result.exit_code != 0
        assert "latest" in result.output

    def test_push_calls_buildah_push(self) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout="")

        with (
            patch("autoswe_cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch.dict("autoswe_cli.images.os.environ", {"GH_TOKEN": ""}, clear=False),
            patch("autoswe_cli.images.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["images", "push", "--tag", "dev", "--image", "autoswe-journey-server"]
            )
        assert result.exit_code == 0, result.output
        assert ["buildah", "push", _ref("autoswe-journey-server", "dev")] in calls
        assert not any(c and c[0] == "docker" for c in calls)

    def test_unknown_image_errors(self) -> None:
        result = CliRunner().invoke(cli, ["images", "build", "--image", "nope"])
        assert result.exit_code != 0
        assert "unknown image" in result.output
