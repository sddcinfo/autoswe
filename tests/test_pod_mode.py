"""Tests for the AUTOSWE_POD process-group runner (loop.py pod mode).

Pod mode replaces the tmux session with a headless process-group subprocess so
autoswe can run as a k3s Deployment. These cover the two runtime-critical paths:
liveness detection (PID poll) and SIGTERM/scale-down subtree teardown.
"""

from __future__ import annotations

import os
import subprocess
import time

import pytest

from autoswe_cli import loop


class _StubProc:
    """Minimal Popen stand-in: poll() returns the given code (None = alive)."""

    def __init__(self, code: int | None) -> None:
        self._code = code

    def poll(self) -> int | None:
        return self._code


def test_session_alive_pod_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop, "_POD", True)
    monkeypatch.setattr(loop, "_POD_PROC", _StubProc(None))
    assert loop._session_alive() is True
    monkeypatch.setattr(loop, "_POD_PROC", _StubProc(0))  # exited
    assert loop._session_alive() is False
    monkeypatch.setattr(loop, "_POD_PROC", None)  # never launched
    assert loop._session_alive() is False


def test_kill_pod_group_reaps_whole_subtree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop, "_POD", True)
    # Group leader (bash) with a backgrounded child, so we prove the entire group
    # dies, not just the launched process - the tmux-kill-session equivalent.
    proc = subprocess.Popen(  # noqa: S603,S607
        ["bash", "-c", "sleep 300 & sleep 300"], start_new_session=True
    )
    pgid = os.getpgid(proc.pid)
    monkeypatch.setattr(loop, "_POD_PROC", proc)

    loop._kill_pod_group()

    # Whole process group must be gone (killpg(pgid, 0) raises once empty).
    deadline = time.time() + 5
    alive = True
    while time.time() < deadline:
        try:
            os.killpg(pgid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert alive is False, "process group survived _kill_pod_group"
    assert loop._POD_PROC is None  # cleared so a re-kill is a no-op


def test_kill_pod_group_noop_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop, "_POD", True)
    monkeypatch.setattr(loop, "_POD_PROC", None)
    loop._kill_pod_group()  # must not raise


def test_kill_run_procs_uses_group_in_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    # In pod mode the liveness-kill path must reap the group, not pkill by settings.
    monkeypatch.setattr(loop, "_POD", True)
    called = {"group": False}
    monkeypatch.setattr(loop, "_kill_pod_group", lambda: called.__setitem__("group", True))
    loop._kill_run_procs()
    assert called["group"] is True


def test_load_creds_is_noop_in_pod_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    # The pod must never decrypt the age bundle: _load_creds bails before it ever
    # looks for the private key, so an accidental key mount can't widen the surface.
    monkeypatch.setattr(loop, "_POD", True)
    probed = {"shutil_which": False, "subprocess_run": False}
    monkeypatch.setattr(
        loop.shutil, "which", lambda *_a, **_k: probed.__setitem__("shutil_which", True) or "x"
    )
    monkeypatch.setattr(
        loop.subprocess, "run", lambda *_a, **_k: probed.__setitem__("subprocess_run", True)
    )
    loop._load_creds()  # must return immediately
    assert probed == {"shutil_which": False, "subprocess_run": False}


def test_start_lease_guard_disabled_without_name(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no AUTOSWE_LEASE_NAME the guard is off (dev/test) and run() proceeds.
    monkeypatch.delenv("AUTOSWE_LEASE_NAME", raising=False)
    assert loop._start_lease_guard() is None


def test_start_lease_guard_fails_closed_when_unacquirable(monkeypatch: pytest.MonkeyPatch) -> None:
    # Lease requested but no in-cluster SA token (acquire path explodes) -> the pod must
    # refuse to start a second potential writer rather than run leaseless. Fail closed.
    monkeypatch.setenv("AUTOSWE_LEASE_NAME", "autoswe-orchestrator")
    monkeypatch.setattr(loop, "_POD", True)
    with pytest.raises(SystemExit) as ei:
        loop._start_lease_guard()
    assert ei.value.code == 2


def test_load_creds_runs_in_host_mode(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # Host mode (not pod) proceeds past the gate; with no key/bundle present it
    # returns at the existence check, but it must at least get there.
    monkeypatch.setattr(loop, "_POD", False)
    monkeypatch.setattr(loop, "HOME", tmp_path)  # no age-key.txt / .credentials.env.age here
    reached = {"past_gate": False}
    real_exists = loop.Path.exists

    def tracking_exists(self):
        reached["past_gate"] = True
        return real_exists(self)

    monkeypatch.setattr(loop.Path, "exists", tracking_exists)
    loop._load_creds()
    assert reached["past_gate"] is True
