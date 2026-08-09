#!/usr/bin/env python3
"""Product pane: what the loop is actually producing + how it's progressing.

Refreshes every 10s. Shows:
  - Recent ~/sddc commits (the Go output the loop is producing)
  - iter history from state.json (latest 5)
  - parity-matrix green-cell count + total
  - wedge count since the autoswe.service started (not since machine boot)

This is the answer to "is the loop actually shipping useful code?" - the
metrics/disk/proxy pane was noise; this is signal.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

# Run-scoped: the product pane shows THIS run's state + output (it is launched inside
# the config run's tmux), never the live Qwen run's. Env is exported on the launch.
RUNTIME = Path(os.environ.get("AUTOSWE_RUNTIME_ROOT") or (Path.home() / ".autoswe" / "rebuild" / "runtime"))
STATE = RUNTIME / "state.json"
HEARTBEAT = RUNTIME / "state-heartbeat.json"
WEDGE_EVENTS = RUNTIME / "wedge-events.jsonl"
SDDC = Path(os.environ.get("AUTOSWE_SDDC_OUT") or (Path.home() / "sddc"))
# Repo root with NO monorepo assumption: AUTOSWE_REPO_ROOT wins, else derive from
# this file's location (deploy/product-pane.py → parents[1] is the repo root). This
# bare script has no package on sys.path, so it resolves independently.
_REPO = Path(os.environ.get("AUTOSWE_REPO_ROOT", str(Path(__file__).resolve().parents[1]))).expanduser()
# The run's target matrix (set by RunContext.to_env()); legacy falls back to acceptance/.
PARITY = Path(os.environ["AUTOSWE_PARITY"]) if os.environ.get("AUTOSWE_PARITY") else (_REPO / "acceptance" / "parity-matrix.yaml")
# Only the legacy autonomous run has the `autoswe` systemd unit; a config run must not
# query it (display would be misleading + it is a foreign unit).
# Legacy iff no config is active. A config run always carries AUTOSWE_RUN_CONFIG (set by
# the launch env), so this cleanly distinguishes it from the canonical Qwen run.
_IS_LEGACY = not os.environ.get("AUTOSWE_RUN_CONFIG")

REFRESH_SECONDS = 10
DIVIDER = "─" * 60


def _sh(cmd: list[str], cwd: Path | None = None) -> str:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, check=False,
            cwd=str(cwd) if cwd else None, timeout=5,
        )
        return out.stdout.rstrip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _unit_start_unix() -> float:
    """When did autoswe.service start? Used to scope 'wedges since restart'."""
    if not _IS_LEGACY:
        return 0.0  # config run: no per-run unit; do not query the foreign `autoswe` unit
    s = _sh([
        "systemctl", "--user", "show", "autoswe",
        "-p", "ActiveEnterTimestamp", "--value",
    ])
    if not s or s == "n/a":
        return 0.0
    # systemd prints timestamps like Wed 2026-05-20 09:24:14 JST
    try:
        return time.mktime(time.strptime(" ".join(s.split()[1:3]), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, IndexError):
        return 0.0


def _sddc_commits() -> list[str]:
    if not (SDDC / ".git").exists():
        return ["(no ~/sddc git repo yet)"]
    out = _sh(
        ["git", "log", "--oneline", "--decorate=short", "-8", "--format=%h %s (%cr)"],
        cwd=SDDC,
    )
    return out.splitlines() if out else ["(no commits yet)"]


def _iter_history() -> tuple[dict, list[dict]]:
    if not STATE.exists():
        return {}, []
    try:
        d = json.loads(STATE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}, []
    return d, d.get("history", [])[-6:]


def _parity_progress() -> tuple[int, int]:
    """(green cells, total cells) via structural parse, not a line-grep. Falls
    back to a green-line count if pyyaml is unavailable."""
    if not PARITY.exists():
        return 0, 0
    try:
        text = PARITY.read_text()
    except OSError:
        return 0, 0
    try:
        import yaml
        doc = yaml.safe_load(text) or {}
        dim_ids = [d.get("id") for d in (doc.get("dimensions") or []) if isinstance(d, dict)]
        green = total = 0
        for m in doc.get("modules") or []:
            cells = (m or {}).get("cells", {}) or {}
            for dim in dim_ids:
                c = cells.get(dim)
                s = (c if isinstance(c, str) else (c or {}).get("status", "")).strip().lower()
                total += 1
                if s == "green":
                    green += 1
        return green, total
    except Exception:  # noqa: BLE001
        green = sum(1 for line in text.splitlines() if "status: green" in line.lower())
        total = sum(1 for line in text.splitlines() if line.strip().startswith("- name:"))
        return green, total


def _wedges_since(unix: float) -> int:
    if not WEDGE_EVENTS.exists() or unix <= 0:
        return 0
    count = 0
    try:
        for raw in WEDGE_EVENTS.read_text().splitlines():
            if not raw.strip():
                continue
            try:
                e = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if e.get("ts", 0) >= unix:
                count += 1
    except OSError:
        pass
    return count


def _heartbeat_age() -> str:
    if not HEARTBEAT.exists():
        return "(no heartbeat yet)"
    try:
        hb = json.loads(HEARTBEAT.read_text()).get("last_heartbeat_unix", 0)
    except (OSError, json.JSONDecodeError):
        return "(unreadable)"
    if not hb:
        return "(no heartbeat yet)"
    age = int(time.time() - hb)
    return f"{age}s ago" if age < 600 else f"{age // 60}m ago (STALE!)"


def _proxy_log_path() -> Path:
    """Where the anthropic proxy writes its per-request JSONL (local-model traffic).
    Mirrors autosre.metrics._resolve_proxy_log_path without importing autosre."""
    env = os.environ.get("AUTOSRE_PROXY_LOG_PATH")
    if env:
        return Path(env)
    k3s = Path("/data/autosre/proxy-requests.jsonl")
    return k3s if k3s.exists() else Path.home() / ".local" / "share" / "autosre" / "proxy-requests.jsonl"


def _read_jsonl_tail(path: Path, n: int) -> list[dict]:
    if not path.exists():
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if not size:
                return []
            f.seek(max(0, size - n * 2048))
            data = f.read().decode("utf-8", errors="replace")
        out: list[dict] = []
        for line in data.strip().splitlines()[-n:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out
    except (OSError, ValueError):
        return []


_VLLM_METRICS_URL: str | None = None


def _vllm_metrics_url() -> str:
    """Resolve the vLLM /metrics URL once (k3s ClusterIP is reachable from host)."""
    global _VLLM_METRICS_URL
    if _VLLM_METRICS_URL is not None:
        return _VLLM_METRICS_URL
    ip = _sh(["kubectl", "get", "svc", "autosre-vllm-local", "-n", "autosre",
              "-o", "jsonpath={.spec.clusterIP}"])
    _VLLM_METRICS_URL = f"http://{ip}:8010/metrics" if ip else ""
    return _VLLM_METRICS_URL


def _prom(lines: list[str], prefix: str, label: str | None = None) -> float | None:
    """First Prometheus value for `prefix` (with a name boundary), optionally
    requiring `label` in the line. Returns None if absent/unparseable."""
    for line in lines:
        if line.startswith("#"):
            continue
        if not (line.startswith(prefix + "{") or line.startswith(prefix + " ")):
            continue
        if label and label not in line:
            continue
        try:
            return float(line.rsplit(None, 1)[-1])
        except (ValueError, IndexError):
            return None
    return None


def _humanize(n: float) -> str:
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}k"
    return str(int(n))


def _vllm_stats() -> dict[str, float | None]:
    """Useful vLLM engine signals from one /metrics scrape (mirrors autosre watch)."""
    url = _vllm_metrics_url()
    if not url:
        return {}
    out = _sh(["curl", "-s", "--max-time", "3", url])
    if not out:
        return {}
    lines = out.splitlines()
    q = _prom(lines, "vllm:prefix_cache_queries_total") or 0.0
    h = _prom(lines, "vllm:prefix_cache_hits_total") or 0.0
    kv = _prom(lines, "vllm:kv_cache_usage_perc")
    return {
        "running": _prom(lines, "vllm:num_requests_running"),
        "waiting": _prom(lines, "vllm:num_requests_waiting"),
        "kv_pct": (kv * 100 if kv is not None and kv <= 1.0 else kv),
        "preempt": _prom(lines, "vllm:num_preemptions_total"),
        "cache_pct": (100 * h / q if q > 0 else None),
        "cache_h": h, "cache_q": q,
    }


def _nv_stats() -> dict[str, float | None]:
    """GB10 host snapshot from nv-monitor (:9100) - unified-memory pressure, GPU
    thermal/power, CPU/load that vLLM's /metrics can't see."""
    out = _sh(["curl", "-s", "--max-time", "2", "http://localhost:9100/metrics"])
    if not out:
        return {}
    lines = out.splitlines()
    gb = 1 / (1024 ** 3)

    def scaled(prefix: str, scale: float, label: str | None = None) -> float | None:
        v = _prom(lines, prefix, label)
        return v * scale if v is not None else None

    return {
        "gpu_util": _prom(lines, "nv_gpu_utilization_percent"),
        "gpu_temp": _prom(lines, "nv_gpu_temperature_celsius"),
        "gpu_pow": _prom(lines, "nv_gpu_power_watts"),
        "gpu_clk": _prom(lines, "nv_gpu_clock_mhz", 'type="graphics"'),
        "cpu_util": _prom(lines, "nv_cpu_usage_percent", 'cpu="overall"'),
        "load1": _prom(lines, "nv_load_average", 'interval="1m"'),
        "ram_used": scaled("nv_memory_used_bytes", gb),
        "ram_total": scaled("nv_memory_total_bytes", gb),
        "swap_used": scaled("nv_swap_used_bytes", gb),
    }


def _fmt(v: float | None, spec: str = ".0f", dash: str = "?") -> str:
    return format(v, spec) if v is not None else dash


def _engine_lines() -> list[str]:
    s = _vllm_stats()
    if not s:
        return ["  (vllm /metrics unavailable)"]
    cache = (f"{s['cache_pct']:.1f}% hit  ({_humanize(s['cache_h'])}/{_humanize(s['cache_q'])})"
             if s.get("cache_pct") is not None else "n/a")
    return [
        f"  reqs: {_fmt(s['running'])} running / {_fmt(s['waiting'])} waiting"
        f"    kv: {_fmt(s['kv_pct'])}%    preempt: {_fmt(s['preempt'])}",
        f"  prefix cache: {cache}",
    ]


def _host_lines() -> list[str]:
    s = _nv_stats()
    if not s:
        return ["  (nv-monitor :9100 not running)"]
    swap = s.get("swap_used")
    swap_warn = "  \033[31m<-- SWAPPING\033[0m" if swap and swap > 0.1 else ""
    return [
        f"  gpu: {_fmt(s['gpu_util'])}% util · {_fmt(s['gpu_temp'])}°C · "
        f"{_fmt(s['gpu_pow'])}W · {_fmt(s['gpu_clk'])}MHz",
        f"  cpu: {_fmt(s['cpu_util'])}% util · load {_fmt(s['load1'], '.1f')}"
        f"    mem: {_fmt(s['ram_used'], '.0f')}/{_fmt(s['ram_total'], '.0f')}GB unified"
        f"  swap: {_fmt(swap, '.1f')}GB{swap_warn}",
    ]


def _throughput() -> list[str]:
    """Global token throughput for the local Qwen backend, from the proxy log.

    'realized' = output tokens emitted within a wall-clock window / window seconds
    (the true aggregate the loop is getting). 'decode' = mean per-stream tps (the
    model's raw generation speed). /workflows can't show this, so it lives here."""
    entries = _read_jsonl_tail(_proxy_log_path(), 200)
    if not entries:
        return ["  (no proxy traffic logged yet)"]
    now = time.time()

    def win(sec: float) -> tuple[int, int]:
        rs = [e for e in entries if 0 <= now - float(e.get("ts", 0)) <= sec]
        return len(rs), sum(int(e.get("output_tokens", 0)) for e in rs)

    n60, t60 = win(60)
    n300, t300 = win(300)
    speeds = [float(e.get("tps", 0)) for e in entries[-30:] if float(e.get("tps", 0)) > 0]
    mean_tps = sum(speeds) / len(speeds) if speeds else 0.0
    last = entries[-1]
    return [
        f"  realized:  {t60 / 60:6.1f} tok/s   (last 60s: {n60} reqs, {t60} tok)",
        f"             {t300 / 300:6.1f} tok/s   (last  5m: {n300} reqs, {t300} tok)",
        f"  decode:    {mean_tps:6.1f} tok/s   (mean per-stream, last {len(speeds)} reqs)",
        f"  last req:  {int(last.get('output_tokens', 0))} out @ {last.get('tps', 0)} tok/s "
        f"({last.get('source', '?')}, {int(last.get('input_tokens', 0))} in)",
    ]


def render() -> str:
    state, history = _iter_history()
    commits = _sddc_commits()
    green, total = _parity_progress()
    unit_started = _unit_start_unix()
    wedges = _wedges_since(unit_started)
    hb_age = _heartbeat_age()

    iter_n = state.get("iter", "?")
    status = state.get("status", "?")
    module = state.get("module", "?")
    vertex = state.get("current_vertex", "?")

    lines = [
        f"\033[1;36m== current ==\033[0m  iter {iter_n}  {status}  {module}  @ {vertex}",
        f"               heartbeat: {hb_age}    wedges since restart: {wedges}",
        "",
        f"\033[1;36m== parity ==\033[0m  {green}/{total} cells green",
        "",
        "\033[1;36m== throughput (local Qwen) ==\033[0m",
        *_throughput(),
        "",
        "\033[1;36m== vLLM engine ==\033[0m",
        *_engine_lines(),
        "",
        "\033[1;36m== GB10 host ==\033[0m",
        *_host_lines(),
        "",
        "\033[1;36m== ~/sddc commits ==\033[0m  (the Go output)",
    ]
    lines.extend(f"  {c}" for c in commits)
    lines.append("")
    lines.append(f"\033[1;36m== iter history (last {len(history)}) ==\033[0m")
    for h in history:
        files = h.get("files", [])
        outcome = h.get("outcome", "?")
        color = "\033[32m" if outcome == "ACCEPT" else "\033[33m" if outcome == "INTERRUPTED" else "\033[31m"
        lines.append(
            f"  iter {h.get('iter')}: {h.get('module')} -> "
            f"{color}{outcome}\033[0m [{len(files)} files]"
        )

    # External Codex meta-judge: read the most recent verdict, show last 12 lines
    meta_dir = RUNTIME / "external-judge"
    if meta_dir.exists():
        latest = sorted(meta_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        if latest:
            f = latest[0]
            try:
                age_min = int((time.time() - f.stat().st_mtime) / 60)
                content = f.read_text()
                tail = "\n".join(content.splitlines()[-14:])
                lines.append("")
                lines.append(
                    f"\033[1;36m== external codex meta-judge ({age_min}m ago) ==\033[0m"
                )
                for ln in tail.splitlines():
                    lines.append(f"  {ln}")
            except OSError:
                pass

    return "\n".join(lines)


def main() -> int:
    while True:
        os.system("clear")
        print(render())
        sys.stdout.flush()
        time.sleep(REFRESH_SECONDS)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
