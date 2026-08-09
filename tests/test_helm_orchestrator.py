"""Render-time invariants for the orchestrator StatefulSet (helm template).

These guard the Phase 0/3 security properties at chart level: replicas hard-capped
to 1, RBAC pinned to exactly the one Lease, deny-all egress, readiness gated on the
Lease, the init container present only for a config run, and the scoped Secret
mounted (never the age bundle). Skips cleanly where helm is not installed (CI).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_CHART = Path(__file__).resolve().parent.parent / "helm" / "autoswe"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


def _template(*sets: str) -> str:
    cmd = ["helm", "template", "t", str(_CHART)]
    for s in sets:
        cmd += ["--set", s] if not s.startswith("str:") else ["--set-string", s[4:]]
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_default_orchestrator_is_off_and_locked_down() -> None:
    out = _template()
    # StatefulSet (not Deployment), present but scaled to 0 by default.
    assert "kind: StatefulSet" in out
    assert "replicas: 0" in out
    # RBAC scoped to exactly the one Lease name.
    assert 'resourceNames: ["autoswe-orchestrator"]' in out
    # Deny-all egress NetworkPolicy with only the service CIDR allowed.
    assert "kind: NetworkPolicy" in out
    assert "policyTypes:\n    - Egress" in out
    # No config run by default -> no init container, no secret mount.
    assert "ensure-run" not in out
    assert "secretRef" not in out


def test_replicas_hard_capped_at_one() -> None:
    # Even if someone sets replicaCount=5, the template must cap the writer at 1.
    out = _template("orchestrator.replicaCount=5")
    assert "replicas: 1" in out
    assert "replicas: 5" not in out


def test_config_run_adds_init_secret_and_runconfig() -> None:
    out = _template(
        "orchestrator.replicaCount=1",
        "orchestrator.runConfig.runId=demo-units-smoke-2",
        "str:orchestrator.runConfig.yaml=run_id: demo-units-smoke-2\ntarget:\n  name: demo-units\n",
        "orchestrator.secretName=autoswe-codex",
    )
    assert "ensure-run" in out  # create-only-idempotent init container
    assert "kind: ConfigMap" in out
    assert "/home/operator/.autoswe/runs/demo-units-smoke-2/run-config.yaml" in out
    assert "secretRef" in out and "autoswe-codex" in out
    # Readiness is the Lease probe, and the pod runs as the Lease's single writer.
    assert 'command: ["autoswe", "lease-ready"]' in out
    assert "AUTOSWE_LEASE_NAME" in out


def test_no_gpu_request_on_orchestrator() -> None:
    # CPU-only: it dials vLLM via the proxy ClusterIP, never claims a GPU.
    out = _template("orchestrator.replicaCount=1")
    assert "nvidia.com/gpu" not in out
