"""Tests for the journey_server script - Paths resolution + synth trigger."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import journey_server

if TYPE_CHECKING:
    from pathlib import Path


def _install_paths(repo: Path, trigger_dir: Path) -> None:
    journey_server.PATHS = journey_server.Paths(repo=repo, trigger_dir=trigger_dir)


class TestPaths:
    def test_resolves_journey_and_dist_from_repo(self, tmp_path: Path) -> None:
        repo = tmp_path / "autoswe"
        paths = journey_server.Paths(repo=repo, trigger_dir=tmp_path / "tdir")
        assert paths.journey == repo / "docs" / "journey"
        assert paths.dist == repo / "journey-web" / "dist"
        assert paths.trigger_file == tmp_path / "tdir" / "synth-trigger"


class TestSynthTrigger:
    def test_writes_trigger_atomically(self, tmp_path: Path) -> None:
        trigger_dir = tmp_path / "tdir"
        _install_paths(tmp_path / "autoswe", trigger_dir)
        # trigger_dir doesn't exist yet - the helper must create it.
        trigger_id = journey_server._write_synth_trigger()
        trigger_file = trigger_dir / "synth-trigger"

        assert trigger_file.is_file()
        content = trigger_file.read_text()
        assert content.startswith(trigger_id)

        # State updates land synchronously.
        assert journey_server._synth_state["last_trigger_id"] == trigger_id
        assert journey_server._synth_state["trigger_count"] >= 1
        last_at = journey_server._synth_state["last_trigger_at"]
        assert isinstance(last_at, float)
        assert last_at <= time.time() + 1

    def test_subsequent_trigger_overwrites_previous(self, tmp_path: Path) -> None:
        trigger_dir = tmp_path / "tdir"
        _install_paths(tmp_path / "autoswe", trigger_dir)
        first = journey_server._write_synth_trigger()
        second = journey_server._write_synth_trigger()
        assert first != second
        content = (trigger_dir / "synth-trigger").read_text()
        assert content.startswith(second)
        # Tmp scratch file from atomic-replace should not survive.
        leftovers = list(trigger_dir.glob(".synth-trigger.*.tmp"))
        assert leftovers == [], f"unexpected tmp files: {leftovers}"


class TestPublishMode:
    """Publish mode closes the unscanned raw debug surfaces (env or --public)."""

    def teardown_method(self) -> None:
        journey_server.PUBLISH_MODE = False

    def test_default_off(self, monkeypatch) -> None:
        monkeypatch.delenv("JOURNEY_PUBLISH", raising=False)
        journey_server.PUBLISH_MODE = False
        assert journey_server._publish_mode() is False

    def test_env_enables(self, monkeypatch) -> None:
        journey_server.PUBLISH_MODE = False
        for val in ("1", "true", "YES"):
            monkeypatch.setenv("JOURNEY_PUBLISH", val)
            assert journey_server._publish_mode() is True
        monkeypatch.setenv("JOURNEY_PUBLISH", "0")
        assert journey_server._publish_mode() is False

    def test_flag_enables(self, monkeypatch) -> None:
        monkeypatch.delenv("JOURNEY_PUBLISH", raising=False)
        journey_server.PUBLISH_MODE = True
        assert journey_server._publish_mode() is True


class TestSnapshots:
    def test_snapshots_path_under_repo(self, tmp_path: Path) -> None:
        repo = tmp_path / "autoswe"
        paths = journey_server.Paths(repo=repo, trigger_dir=tmp_path / "t")
        assert paths.snapshots == repo / "journey-web" / "snapshots"

    def test_resolve_under_serves_and_blocks_traversal(self, tmp_path: Path) -> None:
        base = tmp_path / "snap"
        (base / "epoch-1-x").mkdir(parents=True)
        (base / "epoch-1-x" / "index.html").write_text("<html>snap</html>")
        (base / "epoch-1-x" / "parity").mkdir()
        (base / "epoch-1-x" / "parity" / "index.html").write_text("grid")
        # secret OUTSIDE base must never resolve
        (tmp_path / "secret.txt").write_text("nope")

        # dir -> index.html, trailingSlash ignore (with and without slash)
        assert journey_server._resolve_under(base, "epoch-1-x/") is not None
        assert journey_server._resolve_under(base, "epoch-1-x/parity") is not None
        # path traversal is refused
        assert journey_server._resolve_under(base, "../secret.txt") is None
        assert journey_server._resolve_under(base, "epoch-1-x/../../secret.txt") is None
        # missing file -> None
        assert journey_server._resolve_under(base, "epoch-1-x/nope") is None


class TestListJourneyFiles:
    def test_returns_empty_when_journey_dir_missing(self, tmp_path: Path) -> None:
        _install_paths(tmp_path / "autoswe", tmp_path / "tdir")
        assert journey_server._list_journey_files() == []

    def test_lists_top_level_and_generated(self, tmp_path: Path) -> None:
        repo = tmp_path / "autoswe"
        journey = repo / "docs" / "journey"
        journey.mkdir(parents=True)
        (journey / "overview.md").write_text("ov")
        (journey / "generated").mkdir()
        (journey / "generated" / "iter-0001.md").write_text("a")
        (journey / "generated" / "iter-0002.md").write_text("b")
        _install_paths(repo, tmp_path / "tdir")

        files = journey_server._list_journey_files()
        names = [f.name for f in files]
        # Top-level first, then generated/ ordered by numeric suffix.
        assert names == ["overview.md", "iter-0001.md", "iter-0002.md"]
