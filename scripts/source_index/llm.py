"""Local Qwen3.6 vLLM client for the source index - priority-10, P1-safe.

All summarization goes through here. Requests carry priority=10 (the deferable
lane the :8010 vLLM honors via --scheduling-policy=priority; real-time
translate/ASR/TTS at -10/-20 preempt). Plus a metrics-based defer so we never
pile onto a busy GPU, and a hard concurrency of 1 (callers are serial).
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

VLLM_URL = "http://127.0.0.1:8010/v1/chat/completions"
MODELS_URL = "http://127.0.0.1:8010/v1/models"
METRICS_URL = "http://127.0.0.1:8010/metrics"
PRIORITY = 10  # deferable lane; real-time work preempts
MAX_NUM_SEQS = 4  # vLLM --max-num-seqs on :8010
DEFER_SLEEP_S = 5
DEFER_MAX_WAIT_S = 600


def _model_id() -> str:
    try:
        with urllib.request.urlopen(MODELS_URL, timeout=5) as r:
            data = json.loads(r.read())
        return data["data"][0]["id"]
    except Exception:  # noqa: BLE001
        return "Qwen/Qwen3.6-35B-A3B-FP8"


def _metric(name: str) -> float | None:
    try:
        with urllib.request.urlopen(METRICS_URL, timeout=3) as r:
            for line in r.read().decode().splitlines():
                if line.startswith(name + "{"):
                    return float(line.rsplit(" ", 1)[1])
    except Exception:  # noqa: BLE001
        return None
    return None


def wait_until_idle() -> None:
    """Defer until the GPU has slack: no waiting requests and running count
    below the seq cap. Bounded; if it never clears we proceed anyway (we are
    priority-10 so the scheduler still preempts us)."""
    waited = 0
    while waited < DEFER_MAX_WAIT_S:
        running = _metric("vllm:num_requests_running") or 0
        waiting = _metric("vllm:num_requests_waiting") or 0
        if waiting == 0 and running < MAX_NUM_SEQS:
            return
        time.sleep(DEFER_SLEEP_S)
        waited += DEFER_SLEEP_S


def chat(prompt: str, *, max_tokens: int = 8000, temperature: float = 0.1,
         timeout: int = 300) -> str:
    """One serial priority-10 completion. Defers first if the GPU is busy.

    Thinking is DISABLED (enable_thinking=false): this is mechanical metadata
    extraction, not reasoning - disabling it is ~4.5x faster and avoids the
    reasoning tokens eating the budget and truncating the JSON answer (the
    2026-05-22 content=None failure). Returns "" (never None) so callers can
    parse safely; finish_reason=length surfaces as an empty/short parse → retry.
    """
    wait_until_idle()
    body = {
        "model": _model_id(),
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "priority": PRIORITY,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    req = urllib.request.Request(
        VLLM_URL, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.loads(r.read())
    msg = resp["choices"][0]["message"]
    return msg.get("content") or ""
