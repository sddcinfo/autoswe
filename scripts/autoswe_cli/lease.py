"""Kubernetes Lease single-writer fencing for the autoswe orchestrator pod.

The orchestrator writes one RWO run-state PVC. A PVC file lock is not reliable
across a crash, a node loss, a forced pod deletion, or a rolling replacement, so
exclusivity is enforced by a ``coordination.k8s.io`` **Lease** that is an ACTIVE
runtime guard, not a one-shot startup check:

  * ``acquire`` takes the Lease at startup (taking over a stale/expired holder),
    or FAILS CLOSED if a live holder still owns it - so a second pod can never
    start writing the PVC.
  * a background renew loop renews on a deadline SHORTER than the lease duration;
    on a renewal failure OR an observed holder-identity change it invokes the
    self-fence callback (kill the autoswe process tree + exit), so a writer that
    loses API connectivity or is force-deleted stops writing BEFORE the
    replacement pod takes the expired Lease.
  * each successful renew bumps a heartbeat file's mtime; ``autoswe lease-ready``
    (the pod readinessProbe) is green only while that heartbeat is fresh, so
    readiness tracks "actually holding the Lease", not merely "process alive".

No kubernetes client dependency: the Lease REST calls go through an injectable
``Transport`` so the orchestration is unit-tested without a live cluster; the
in-cluster transport is a thin urllib wrapper over the ServiceAccount token.
"""
from __future__ import annotations

import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import click

# (status_code, parsed_json_or_none). A transport never raises for an HTTP status;
# it raises only on a transport-level failure (connection refused, TLS, timeout),
# which the guard treats as "cannot confirm the Lease" -> fail closed / self-fence.
Transport = Callable[[str, str, dict | None], "tuple[int, dict | None]"]

_SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_HEARTBEAT = Path(os.environ.get("AUTOSWE_LEASE_HEARTBEAT", "/tmp/autoswe-lease.heartbeat"))  # noqa: S108

# Defaults (overridable via env for tests / tuning). The renew deadline is well
# under the lease duration so several renews can fail transiently before the
# holder is considered lost, but a force-deleted holder still expires within
# leaseDurationSeconds so the replacement can take over promptly.
_LEASE_DURATION_S = int(os.environ.get("AUTOSWE_LEASE_DURATION_S", "30"))
_RENEW_PERIOD_S = int(os.environ.get("AUTOSWE_LEASE_RENEW_PERIOD_S", "8"))
# After this long with no successful renew, self-fence (must be < lease duration so
# we stop writing before anyone else can acquire the expired Lease).
_RENEW_DEADLINE_S = int(os.environ.get("AUTOSWE_LEASE_RENEW_DEADLINE_S", "20"))


class LeaseError(RuntimeError):
    """The Lease could not be acquired or was lost (a held-by-another or API error)."""


def _now() -> float:
    return time.time()


def _micro(ts: float) -> str:
    """RFC3339 microseconds UTC, the format the apiserver stores for Lease times."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int((ts % 1) * 1e6):06d}Z"


def _parse_micro(s: str) -> float | None:
    if not s:
        return None
    try:
        base, _, frac = s.rstrip("Z").partition(".")
        t = time.strptime(base, "%Y-%m-%dT%H:%M:%S")
        secs = float(__import__("calendar").timegm(t))
        if frac:
            secs += float("0." + frac)
        return secs
    except (ValueError, TypeError):
        return None


# ── in-cluster transport ──────────────────────────────────────────────────────
def in_cluster_transport() -> Transport:
    """A Transport bound to the pod's ServiceAccount + the apiserver.

    Reads the SA token + CA + namespace from the mounted projected volume; talks to
    ``https://kubernetes.default.svc``. Returns (status, json|None); raises only on a
    transport-level failure so the guard fails closed when the API is unreachable.
    """
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
    port = os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS", os.environ.get("KUBERNETES_SERVICE_PORT", "443"))
    token = (_SA_DIR / "token").read_text().strip()
    ctx = ssl.create_default_context(cafile=str(_SA_DIR / "ca.crt"))

    def transport(method: str, path: str, body: dict | None) -> tuple[int, dict | None]:
        url = f"https://{host}:{port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 - fixed https apiserver
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:  # noqa: S310
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            with __import__("contextlib").suppress(ValueError):
                return e.code, (json.loads(raw) if raw else None)
            return e.code, None

    return transport


def pod_namespace() -> str:
    env = os.environ.get("POD_NAMESPACE")
    if env:
        return env
    with __import__("contextlib").suppress(OSError):
        return (_SA_DIR / "namespace").read_text().strip()
    return "autoswe"


def _identity() -> str:
    """This pod instance's holder identity: pod name + a per-process suffix so two
    incarnations with the same pod name (a recreated StatefulSet pod) never collide."""
    pod = os.environ.get("POD_NAME") or os.environ.get("HOSTNAME") or "autoswe"
    return f"{pod}-{uuid.uuid4().hex[:8]}"


# ── Lease client ──────────────────────────────────────────────────────────────
@dataclass
class _LeaseState:
    resource_version: str
    holder: str | None
    renew_time: float | None
    duration: int


class LeaseClient:
    """Acquire/renew/release one Lease via an injectable Transport.

    The class is pure orchestration over (status, json) tuples so tests drive every
    branch (fresh acquire, stale takeover, held-by-another, lost renew, holder
    change) with a fake transport and a controllable clock.
    """

    def __init__(
        self,
        name: str,
        namespace: str,
        transport: Transport,
        *,
        identity: str | None = None,
        duration_s: int = _LEASE_DURATION_S,
        clock: Callable[[], float] = _now,
    ) -> None:
        self.name = name
        self.namespace = namespace
        self._t = transport
        self.identity = identity or _identity()
        self.duration = duration_s
        self._clock = clock
        self._base = (
            f"/apis/coordination.k8s.io/v1/namespaces/{namespace}/leases"
        )

    def _spec(self, acquire_ts: float | None = None) -> dict:
        now = self._clock()
        spec = {
            "holderIdentity": self.identity,
            "leaseDurationSeconds": self.duration,
            "renewTime": _micro(now),
        }
        if acquire_ts is not None:
            spec["acquireTime"] = _micro(acquire_ts)
        return spec

    def _get(self) -> _LeaseState | None:
        status, body = self._t("GET", f"{self._base}/{self.name}", None)
        if status == 404:
            return None
        if status >= 400 or not isinstance(body, dict):
            raise LeaseError(f"GET lease {self.name} -> HTTP {status}")
        spec = body.get("spec") or {}
        return _LeaseState(
            resource_version=(body.get("metadata") or {}).get("resourceVersion", ""),
            holder=spec.get("holderIdentity"),
            renew_time=_parse_micro(spec.get("renewTime", "")),
            duration=int(spec.get("leaseDurationSeconds") or self.duration),
        )

    def _create(self) -> bool:
        now = self._clock()
        body = {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": {"name": self.name, "namespace": self.namespace},
            "spec": self._spec(acquire_ts=now),
        }
        status, _ = self._t("POST", self._base, body)
        if status in (200, 201):
            return True
        if status == 409:
            return False  # someone created it first; caller re-reads
        raise LeaseError(f"create lease {self.name} -> HTTP {status}")

    def _put(self, resource_version: str, *, acquire: bool) -> bool:
        now = self._clock()
        body = {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": {
                "name": self.name,
                "namespace": self.namespace,
                "resourceVersion": resource_version,
            },
            "spec": self._spec(acquire_ts=now if acquire else None),
        }
        status, _ = self._t("PUT", f"{self._base}/{self.name}", body)
        if status in (200, 201):
            return True
        if status == 409:
            return False  # lost the optimistic-concurrency race; caller re-reads
        raise LeaseError(f"update lease {self.name} -> HTTP {status}")

    def _expired(self, st: _LeaseState) -> bool:
        if st.renew_time is None:
            return True
        return (st.renew_time + st.duration) < self._clock()

    def acquire(self, *, attempts: int = 3) -> None:
        """Take the Lease, or raise LeaseError if a LIVE holder still owns it.

        Fresh acquire (create), stale takeover (CAS PUT over an expired/own holder),
        and the create/CAS race (re-read on 409) are all handled; a non-expired Lease
        held by a DIFFERENT identity is a hard failure (fail closed)."""
        last = "unknown"
        for _ in range(max(1, attempts)):
            st = self._get()
            if st is None:
                if self._create():
                    return
                last = "create raced"
                continue
            if st.holder and st.holder != self.identity and not self._expired(st):
                raise LeaseError(
                    f"lease {self.name} held by {st.holder!r} (renew "
                    f"{st.renew_time}, dur {st.duration}s); refusing to start a second writer"
                )
            # expired, or already ours: take/renew it via optimistic-concurrency PUT.
            if self._put(st.resource_version, acquire=st.holder != self.identity):
                return
            last = "CAS conflict"
        raise LeaseError(f"could not acquire lease {self.name} after retries ({last})")

    def renew(self) -> None:
        """Renew our hold. Raises LeaseError if the Lease vanished, the holder changed
        out from under us, or the CAS update kept losing - the caller self-fences."""
        st = self._get()
        if st is None:
            raise LeaseError(f"lease {self.name} disappeared")
        if st.holder != self.identity:
            raise LeaseError(f"lease {self.name} holder changed to {st.holder!r} - fenced")
        if not self._put(st.resource_version, acquire=False):
            # one CAS retry: re-read, re-confirm ownership, retry once.
            st2 = self._get()
            if st2 is None or st2.holder != self.identity or not self._put(st2.resource_version, acquire=False):
                raise LeaseError(f"lease {self.name} renew lost (holder now {st2.holder if st2 else None!r})")

    def release(self) -> None:
        """Best-effort release on clean shutdown (clears holderIdentity) so a
        replacement takes over immediately instead of waiting for expiry."""
        with __import__("contextlib").suppress(Exception):
            st = self._get()
            if st is None or st.holder != self.identity:
                return
            body = {
                "apiVersion": "coordination.k8s.io/v1",
                "kind": "Lease",
                "metadata": {"name": self.name, "namespace": self.namespace,
                             "resourceVersion": st.resource_version},
                "spec": {"holderIdentity": None, "leaseDurationSeconds": self.duration},
            }
            self._t("PUT", f"{self._base}/{self.name}", body)


def _touch_heartbeat() -> None:
    with __import__("contextlib").suppress(OSError):
        _HEARTBEAT.parent.mkdir(parents=True, exist_ok=True)
        _HEARTBEAT.write_text(str(_now()))


def heartbeat_fresh(max_age_s: int | None = None) -> bool:
    """True if the lease heartbeat file was touched within the deadline window.

    Used by `autoswe lease-ready` (the readinessProbe): readiness is green only
    while the renew loop is actively renewing the Lease."""
    deadline = max_age_s if max_age_s is not None else _RENEW_DEADLINE_S
    try:
        return (_now() - _HEARTBEAT.stat().st_mtime) <= deadline
    except OSError:
        return False


class LeaseGuard:
    """Acquire the Lease, then renew it from a daemon thread, self-fencing on loss.

    ``on_fence`` is the kill-the-process-tree-and-exit callback (loop.py passes one
    that SIGTERM/SIGKILLs the orchestrator group then hard-exits). It is invoked
    exactly once, from the renew thread, the moment the hold is lost."""

    def __init__(
        self,
        client: LeaseClient,
        on_fence: Callable[[str], None],
        *,
        period_s: int = _RENEW_PERIOD_S,
        deadline_s: int = _RENEW_DEADLINE_S,
        clock: Callable[[], float] = _now,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._c = client
        self._on_fence = on_fence
        self._period = period_s
        self._deadline = deadline_s
        self._clock = clock
        self._sleep = sleep
        self._stop = threading.Event()
        self._fenced = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Acquire (fail closed) then launch the renew thread."""
        self._c.acquire()
        _touch_heartbeat()
        self._thread = threading.Thread(target=self._renew_loop, name="lease-renew", daemon=True)
        self._thread.start()

    def _renew_loop(self) -> None:
        last_ok = self._clock()
        while not self._stop.is_set():
            self._sleep(self._period)
            if self._stop.is_set():
                return
            try:
                self._c.renew()
                last_ok = self._clock()
                _touch_heartbeat()
            except LeaseError as e:
                # Transient renew failures are tolerated until the deadline; once the
                # hold cannot be confirmed for deadline_s we are no longer the safe
                # writer and must stop before the replacement acquires the Lease.
                if (self._clock() - last_ok) >= self._deadline:
                    self._fire_fence(str(e))
                    return
            except Exception as e:  # noqa: BLE001 - any unexpected error = cannot confirm hold
                if (self._clock() - last_ok) >= self._deadline:
                    self._fire_fence(f"renew error: {e}")
                    return

    def _fire_fence(self, reason: str) -> None:
        if self._fenced.is_set():
            return
        self._fenced.set()
        self._on_fence(reason)

    def stop(self) -> None:
        """Stop renewing and release the Lease (clean shutdown path)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._c.release()


def start_guard_or_exit(log: Callable[[str], None], kill_group: Callable[[], None]) -> LeaseGuard | None:
    """Pod-mode entry point: acquire the single-writer Lease (fail closed) and renew
    it in the background, self-fencing (kill_group + os._exit(13)) on loss.

    ``log`` + ``kill_group`` are injected from loop.py (its logger + process-group
    killer) so this carries no import cycle. Returns the guard (caller stop()s it on
    clean exit) or None when leasing is disabled (AUTOSWE_LEASE_NAME unset); raises
    SystemExit(2) if the Lease cannot be acquired (a second writer must never start)."""
    name = os.environ.get("AUTOSWE_LEASE_NAME")
    if not name:
        log("AUTOSWE_LEASE_NAME unset - running WITHOUT single-writer lease (dev/test only)")
        return None

    def _fence(reason: str) -> None:
        # Invoked from the renew thread the moment the hold can no longer be confirmed.
        # Kill the orchestrator group (no more PVC writes), then hard-exit so the
        # StatefulSet recreates the pod; os._exit (not SystemExit) because a raised
        # exception in a daemon thread would not terminate the process.
        log(f"LEASE LOST ({reason}) - self-fencing: killing orchestrator process group + exiting 13")
        try:
            kill_group()
        finally:
            os._exit(13)

    try:
        client = LeaseClient(name, pod_namespace(), in_cluster_transport())
        guard = LeaseGuard(client, _fence)
        guard.start()
    except Exception as e:  # noqa: BLE001 - any acquire failure must fail closed
        log(f"FATAL: cannot acquire single-writer lease {name!r}: {e} - refusing to start (fail closed)")
        raise SystemExit(2) from e
    log(f"single-writer lease {name!r} acquired (identity {client.identity})")
    return guard


@click.command("lease-ready")
def lease_ready_cmd() -> None:
    """Readiness probe: exit 0 only while the single-writer Lease is actively held.

    The orchestrator's renew thread touches a heartbeat file on every successful Lease
    renew; this exits 0 if that heartbeat is fresh, non-zero otherwise. The StatefulSet
    readinessProbe runs it so the pod is Ready only while it genuinely holds the Lease
    (not merely 'process alive')."""
    raise SystemExit(0 if heartbeat_fresh() else 1)
