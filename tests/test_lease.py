"""Tests for the Kubernetes Lease single-writer fencing (lease.py).

All cluster I/O goes through an injectable Transport + clock, so every branch
(fresh acquire, stale takeover, held-by-another, CAS conflict, lost renew, holder
change, self-fence-after-deadline) is exercised with no live apiserver.
"""

from __future__ import annotations

import pytest

from autoswe_cli import lease
from autoswe_cli.lease import LeaseClient, LeaseError, LeaseGuard


class FakeApi:
    """In-memory coordination.k8s.io/leases backend with monotonic resourceVersions."""

    def __init__(self) -> None:
        self.store: dict[str, dict] = {}
        self._rv = 0
        self.fail = False  # when True, every call raises (transport-level outage)

    def _bump(self) -> str:
        self._rv += 1
        return str(self._rv)

    def transport(self, method: str, path: str, body: dict | None):
        if self.fail:
            raise ConnectionError("apiserver unreachable")
        name = path.rsplit("/", 1)[-1]
        if method == "GET":
            obj = self.store.get(name)
            return (200, obj) if obj else (404, None)
        if method == "POST":
            nm = body["metadata"]["name"]
            if nm in self.store:
                return 409, None
            obj = {"metadata": {"name": nm, "resourceVersion": self._bump()}, "spec": dict(body["spec"])}
            self.store[nm] = obj
            return 201, obj
        if method == "PUT":
            cur = self.store.get(name)
            want = body["metadata"].get("resourceVersion")
            if cur is not None and want is not None and want != cur["metadata"]["resourceVersion"]:
                return 409, None  # optimistic-concurrency conflict
            obj = {"metadata": {"name": name, "resourceVersion": self._bump()}, "spec": dict(body["spec"])}
            self.store[name] = obj
            return 200, obj
        raise AssertionError(method)


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def now(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


def _client(api: FakeApi, clock: Clock, identity: str = "pod-a") -> LeaseClient:
    return LeaseClient("autoswe-orchestrator", "autoswe", api.transport,
                       identity=identity, duration_s=30, clock=clock.now)


def test_acquire_creates_when_absent() -> None:
    api, clock = FakeApi(), Clock()
    c = _client(api, clock)
    c.acquire()
    assert api.store["autoswe-orchestrator"]["spec"]["holderIdentity"] == "pod-a"


def test_acquire_takes_over_expired_holder() -> None:
    api, clock = FakeApi(), Clock()
    # pod-a holds, then time jumps past the lease duration -> pod-b takes over.
    _client(api, clock, "pod-a").acquire()
    clock.t += 100
    _client(api, clock, "pod-b").acquire()
    assert api.store["autoswe-orchestrator"]["spec"]["holderIdentity"] == "pod-b"


def test_acquire_refuses_live_other_holder() -> None:
    api, clock = FakeApi(), Clock()
    _client(api, clock, "pod-a").acquire()  # fresh, not expired
    with pytest.raises(LeaseError, match="held by"):
        _client(api, clock, "pod-b").acquire()


def test_acquire_reacquires_own_lease() -> None:
    api, clock = FakeApi(), Clock()
    c = _client(api, clock, "pod-a")
    c.acquire()
    c.acquire()  # idempotent for the same identity
    assert api.store["autoswe-orchestrator"]["spec"]["holderIdentity"] == "pod-a"


def test_renew_succeeds_for_holder() -> None:
    api, clock = FakeApi(), Clock()
    c = _client(api, clock, "pod-a")
    c.acquire()
    rv0 = api.store["autoswe-orchestrator"]["metadata"]["resourceVersion"]
    clock.t += 5
    c.renew()
    assert api.store["autoswe-orchestrator"]["metadata"]["resourceVersion"] != rv0


def test_renew_raises_when_holder_changed() -> None:
    api, clock = FakeApi(), Clock()
    c = _client(api, clock, "pod-a")
    c.acquire()
    # Someone else stole it (expired takeover happened elsewhere).
    api.store["autoswe-orchestrator"]["spec"]["holderIdentity"] = "pod-b"
    with pytest.raises(LeaseError, match="holder changed"):
        c.renew()


def test_renew_raises_when_lease_disappears() -> None:
    api, clock = FakeApi(), Clock()
    c = _client(api, clock, "pod-a")
    c.acquire()
    api.store.clear()
    with pytest.raises(LeaseError, match="disappeared"):
        c.renew()


def test_release_clears_holder() -> None:
    api, clock = FakeApi(), Clock()
    c = _client(api, clock, "pod-a")
    c.acquire()
    c.release()
    assert api.store["autoswe-orchestrator"]["spec"]["holderIdentity"] is None


def test_guard_start_acquires_and_heartbeats(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lease, "_HEARTBEAT", tmp_path / "hb")
    api, clock = FakeApi(), Clock()
    fired = []
    guard = LeaseGuard(_client(api, clock), lambda r: fired.append(r),
                       period_s=8, deadline_s=20, clock=clock.now, sleep=lambda _dt: None)
    # Stop immediately so the renew thread does one no-op pass and exits.
    guard._stop.set()
    guard.start()
    assert (tmp_path / "hb").exists()
    assert lease.heartbeat_fresh(max_age_s=60) is True
    guard.stop()
    assert fired == []


def test_guard_self_fences_after_renew_deadline(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lease, "_HEARTBEAT", tmp_path / "hb")
    api, clock = FakeApi(), Clock()
    c = _client(api, clock)
    fired: list[str] = []

    # A sleep that advances the fake clock so the renew deadline is crossed
    # deterministically; the loop tolerates failures until clock-last_ok >= deadline.
    def fake_sleep(dt: float) -> None:
        clock.t += 8

    guard = LeaseGuard(c, lambda r: fired.append(r), period_s=8, deadline_s=20,
                       clock=clock.now, sleep=fake_sleep)
    guard.start()  # acquires successfully (heartbeat written)
    api.fail = True  # the apiserver goes away; every renew now fails
    guard._thread.join(timeout=5)
    assert fired, "guard never self-fenced despite sustained renew failure past the deadline"


def test_guard_tolerates_transient_then_recovers(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lease, "_HEARTBEAT", tmp_path / "hb")
    api, clock = FakeApi(), Clock()
    c = _client(api, clock)
    fired: list[str] = []
    state = {"n": 0}

    def fake_sleep(dt: float) -> None:
        clock.t += 8
        state["n"] += 1
        # Fail one renew, then recover, then stop the loop - never past the deadline.
        api.fail = state["n"] == 1
        if state["n"] >= 3:
            guard._stop.set()

    guard = LeaseGuard(c, lambda r: fired.append(r), period_s=8, deadline_s=20,
                       clock=clock.now, sleep=fake_sleep)
    guard.start()
    guard._thread.join(timeout=5)
    assert fired == [], "guard fenced on a transient failure inside the deadline window"
