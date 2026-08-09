#!/usr/bin/env python3
"""autoswe system-state reporter - the single reliable view, no blind spots.

Captures the WHOLE live state of the autoswe loop + its substrate in one shot,
each check defensive (a failure in one never blanks the rest), and flags
anomalies (OK / WARN / CRIT) so problems surface instead of hiding. Built after
a run of blind ad-hoc ssh probes kept missing things (unbounded-wait hang,
0-token vLLM stall, lingering subagents, 2-day-stale site).

Run ON GB10:
  python3 deploy/system_state.py            # human-readable report
  python3 deploy/system_state.py --json     # machine-readable
  python3 deploy/system_state.py --probe-tps  # add a controlled tps benchmark

Exit code: 0 if no CRIT, 1 if any CRIT finding.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

HOME = Path.home()
RUNTIME = HOME / ".autoswe" / "rebuild" / "runtime"
# Repo root with NO monorepo assumption: AUTOSWE_REPO_ROOT wins, else derive from
# this file's location (deploy/system_state.py → parents[1] is the repo root).
# This script runs as a bare `python3 deploy/system_state.py` with no package on
# sys.path, so it cannot import autoswe_cli.paths and must resolve independently.
REPO = Path(os.environ.get("AUTOSWE_REPO_ROOT", str(Path(__file__).resolve().parents[1]))).expanduser()
SDDC = HOME / "sddc"
# vLLM URL is overridable via the AUTOSWE_VLLM_URL env var so the monitor
# follows the autosre vLLM ClusterIP after the k3s migration. The host
# autoswe-monitor.service unit picks the value up from
# ~/.config/autoswe/cluster.env, which `sddc k3s deploy --stack autosre`
# refreshes on every deploy.
VLLM = os.environ.get("AUTOSWE_VLLM_URL", "http://127.0.0.1:8010")
MODEL = "Qwen/Qwen3.6-35B-A3B-FP8"

OK, WARN, CRIT = "OK", "WARN", "CRIT"


def _run(argv: list[str], timeout: int = 20) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except Exception as e:  # noqa: BLE001
        return f"__ERR__ {type(e).__name__}: {e}"


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _metrics() -> dict[str, float]:
    out: dict[str, float] = {}
    try:
        with urllib.request.urlopen(f"{VLLM}/metrics", timeout=5) as r:
            body = r.read().decode()
    except Exception:  # noqa: BLE001
        return out
    for key in ("num_requests_running", "num_requests_waiting",
                "generation_tokens_total", "prompt_tokens_total"):
        m = re.search(rf"^vllm:{key}\{{[^}}]*\}}\s+([0-9.eE+-]+)", body, re.M)
        if m:
            out[key] = float(m.group(1))
    return out


def check_loop() -> tuple[str, str, dict]:
    state = _read_json(RUNTIME / "state.json")
    hb = _read_json(RUNTIME / "state-heartbeat.json")
    age = None
    if hb.get("last_heartbeat_unix"):
        age = int(time.time() - float(hb["last_heartbeat_unix"]))
    paused = (RUNTIME / "PAUSE").exists() or (RUNTIME / "PAUSE_HARD").exists()
    data = {
        "iter": state.get("iter"), "module": state.get("module"),
        "vertex": state.get("current_vertex"), "status": state.get("status"),
        "heartbeat_age_s": age, "paused": paused,
    }
    sev = OK
    msg = f"iter {data['iter']} {data['module']} @ {data['vertex']} hb {age}s"
    if paused:
        msg += " (PAUSED)"
    elif age is None:
        sev, msg = WARN, "no heartbeat yet"
    elif age > 900:
        sev, msg = CRIT, f"heartbeat {age}s stale (>900) - orchestrator likely hung"
    elif age > 600:
        sev, msg = WARN, f"heartbeat {age}s stale (in a long wait or stalling)"
    return sev, msg, data


def check_subagents() -> tuple[str, str, dict]:
    ps = _run(["ps", "-eo", "etimes,comm,args"])
    rows = []
    for ln in ps.splitlines():
        if "agent-name" in ln and "grep" not in ln:
            m = re.search(r"agent-name (\S+).*?agent-type (\S+)", ln)
            et = re.match(r"\s*(\d+)", ln)
            secs = int(et.group(1)) if et else 0
            rows.append({"role": m.group(1) if m else "?",
                         "type": m.group(2) if m else "?", "age_s": secs})
    sev, notes = OK, []
    # phase budgets: planner ~10m, writer ~15m, judge ~12m
    budget = {"planner": 660, "writer": 960, "judge": 780, "plan-reviewer": 660, "retro": 420}
    for r in rows:
        b = budget.get(r["role"], 900)
        if r["age_s"] > b:
            sev = CRIT if r["age_s"] > b * 1.5 else WARN
            notes.append(f"{r['role']} running {r['age_s']}s (>{b} budget) - possibly stuck/lingering")
    msg = (", ".join(notes) if notes else
           (", ".join(f"{r['role']}:{r['age_s']}s" for r in rows) or "no subagents running"))
    return sev, msg, {"subagents": rows}


def check_vllm(probe_tps: bool) -> tuple[str, str, dict]:
    m1 = _metrics()
    if not m1:
        return CRIT, f"vLLM {VLLM} unreachable", {}
    g1 = m1.get("generation_tokens_total", 0.0)
    time.sleep(6)
    m2 = _metrics()
    g2 = m2.get("generation_tokens_total", g1)
    live_tps = round((g2 - g1) / 6.0, 1)
    running = m2.get("num_requests_running", 0.0)
    waiting = m2.get("num_requests_waiting", 0.0)
    data = {"running": running, "waiting": waiting, "live_tps": live_tps}
    sev, msg = OK, f"running={running:.0f} waiting={waiting:.0f} live_tps={live_tps}"
    if running >= 1 and live_tps == 0.0:
        sev, msg = CRIT, f"{running:.0f} request(s) running but 0 tokens/s for 6s - ENGINE STALL"
    elif running >= 2:
        sev, msg = WARN, f"{running:.0f} concurrent requests - contention drags per-stream tps (now {live_tps})"
    if probe_tps:
        data["probe_tps"] = _probe_tps()
        msg += f" probe_tps={data['probe_tps']}"
    return sev, msg, data


def _probe_tps() -> float:
    body = json.dumps({"model": MODEL, "prompt": "Count: 1, 2, 3,",
                       "max_tokens": 200, "min_tokens": 200, "temperature": 0}).encode()
    req = urllib.request.Request(f"{VLLM}/v1/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = json.loads(r.read().decode())
    except Exception:  # noqa: BLE001
        return -1.0
    n = resp.get("usage", {}).get("completion_tokens", 0)
    dt = time.time() - t0
    return round(n / dt, 1) if dt > 0 else 0.0


def check_gpu() -> tuple[str, str, dict]:
    out = _run(["nvidia-smi", "--query-gpu=utilization.gpu,clocks.sm,clocks.max.sm,"
                "power.draw,temperature.gpu,clocks_throttle_reasons.active",
                "--format=csv,noheader,nounits"])
    if out.startswith("__ERR__") or not out.strip():
        return WARN, "nvidia-smi unavailable", {}
    f = [x.strip() for x in out.splitlines()[0].split(",")]
    data = dict(zip(["util_pct", "sm_mhz", "sm_max_mhz", "power_w", "temp_c", "throttle"], f))
    sev, msg = OK, f"util {data.get('util_pct')}% sm {data.get('sm_mhz')}/{data.get('sm_max_mhz')}MHz {data.get('power_w')}W {data.get('temp_c')}C"
    if data.get("throttle") not in ("0x0000000000000000", "Not Active", "0", None):
        sev, msg = WARN, msg + f" THROTTLED({data.get('throttle')})"
    return sev, msg, data


def check_parity() -> tuple[str, str, dict]:
    """Structural 4-state count (green/red/manual/na), not a grep. The matrix
    has manual + n/a cells a line-grep miscounts; yaml.safe_load is authoritative.
    Falls back to the old grep if pyyaml is unavailable."""
    p = REPO / "acceptance" / "parity-matrix.yaml"
    try:
        txt = p.read_text()
    except OSError:
        return WARN, "parity-matrix unreadable", {}
    counts = {"green": 0, "red": 0, "manual": 0, "na": 0}
    try:
        import yaml
        doc = yaml.safe_load(txt) or {}
        dim_ids = [d.get("id") for d in (doc.get("dimensions") or []) if isinstance(d, dict)]
        for m in doc.get("modules") or []:
            cells = (m or {}).get("cells", {}) or {}
            for dim in dim_ids:
                c = cells.get(dim)
                s = (c if isinstance(c, str) else (c or {}).get("status", "")).strip().lower()
                if s == "green":
                    counts["green"] += 1
                elif s == "manual":
                    counts["manual"] += 1
                elif s in ("n/a", "na", ""):
                    counts["na"] += 1
                else:
                    counts["red"] += 1
    except Exception:  # noqa: BLE001 - pyyaml missing/parse error: degrade to grep
        counts["green"] = len(re.findall(r":\s*GREEN\s*$", txt, re.M))
        counts["red"] = len(re.findall(r":\s*RED\s*$", txt, re.M))
    msg = f"{counts['green']} green / {counts['manual']} manual / {counts['red']} red"
    return OK, msg, counts


def check_verdicts() -> tuple[str, str, dict]:
    rows = []
    try:
        for ln in (RUNTIME / "verdicts.jsonl").read_text().splitlines()[-5:]:
            try:
                v = json.loads(ln)
                rows.append({"iter": v.get("iter"), "outcome": v.get("action") or v.get("outcome"),
                             "reason": v.get("reason")})
            except json.JSONDecodeError:
                continue
    except OSError:
        pass
    last = rows[-1] if rows else None
    msg = " | ".join(f"i{r['iter']}:{r['outcome']}" + (f"({r['reason']})" if r['reason'] else "") for r in rows) or "none"
    return OK, msg, {"recent_verdicts": rows, "last": last}


def check_git() -> tuple[str, str, dict]:
    head = _run(["git", "-C", str(SDDC), "log", "--oneline", "-1"]).strip()
    n = _run(["git", "-C", str(SDDC), "rev-list", "--count", "HEAD"]).strip()
    return OK, f"dev HEAD {head[:60]} ({n} commits)", {"head": head}


def check_site() -> tuple[str, str, dict]:
    dist = REPO / "journey-web" / "dist" / "index.html"
    # Single source of truth is site-data.json now (stats.json is gone).
    site = _read_json(REPO / "journey-web" / "src" / "content" / "journey" / "site-data.json")
    state = _read_json(RUNTIME / "state.json")
    dist_age = int(time.time() - dist.stat().st_mtime) if dist.exists() else None
    sev, notes = OK, []
    if dist_age is None:
        sev, notes = WARN, ["dist not built"]
    elif dist_age > 3600:
        sev, notes = WARN, [f"dist {dist_age // 60}min old"]
    site_module = (site.get("current") or {}).get("module")
    if site_module != state.get("module") and state.get("module"):
        sev = WARN if sev == OK else sev
        notes.append(f"site-data module ({site_module}) != live ({state.get('module')})")
    msg = ", ".join(notes) if notes else f"dist {((dist_age or 0)//60)}min old, in sync"
    return sev, msg, {"dist_age_s": dist_age, "site_module": site_module}


def check_codex_review() -> tuple[str, str, dict]:
    ej = RUNTIME / "external-judge"
    mds = sorted(ej.glob("2*.md"), reverse=True) if ej.is_dir() else []
    if not mds:
        return WARN, "no codex meta-judge verdicts", {}
    latest = mds[0]
    age = int(time.time() - latest.stat().st_mtime)
    txt = latest.read_text()
    score = re.search(r"Health score:\s*(\d+)/10", txt)
    sev = OK if age < 3600 else WARN
    return sev, f"latest {age // 60}min ago, health {score.group(1) if score else '?'}/10", {"age_s": age}


CHECKS = [
    ("loop", lambda a: check_loop()),
    ("subagents", lambda a: check_subagents()),
    ("vllm", lambda a: check_vllm(a.probe_tps)),
    ("gpu", lambda a: check_gpu()),
    ("parity", lambda a: check_parity()),
    ("verdicts", lambda a: check_verdicts()),
    ("git", lambda a: check_git()),
    ("site", lambda a: check_site()),
    ("codex_review", lambda a: check_codex_review()),
]


LOG = RUNTIME / "system-state.jsonl"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="system_state")
    p.add_argument("--json", action="store_true")
    p.add_argument("--probe-tps", action="store_true", help="run a controlled tps benchmark (adds one request)")
    p.add_argument("--log", action="store_true", help="append a flat time-series record to system-state.jsonl (for the monitor timer)")
    args = p.parse_args(argv)

    results = {}
    worst = OK
    for name, fn in CHECKS:
        try:
            sev, msg, data = fn(args)
        except Exception as e:  # noqa: BLE001
            sev, msg, data = CRIT, f"check crashed: {type(e).__name__}: {e}", {}
        results[name] = {"severity": sev, "summary": msg, **data}
        if sev == CRIT or (sev == WARN and worst != CRIT):
            worst = sev

    if args.log:
        # Flat record = a time series of health AND performance (tps, GPU
        # power/clocks, contention, parity progress) so trends + regressions
        # are queryable, not just point-in-time. Append-only, never throws.
        v, g, lp, pa = results["vllm"], results["gpu"], results["loop"], results["parity"]
        rec = {
            "ts": int(time.time()), "worst": worst,
            "iter": lp.get("iter"), "vertex": lp.get("vertex"), "module": lp.get("module"),
            "heartbeat_age_s": lp.get("heartbeat_age_s"),
            "tps": v.get("live_tps"), "vllm_running": v.get("running"), "vllm_waiting": v.get("waiting"),
            "gpu_util": g.get("util_pct"), "gpu_power_w": g.get("power_w"),
            "gpu_sm_mhz": g.get("sm_mhz"), "gpu_temp_c": g.get("temp_c"),
            "green": pa.get("green"), "red": pa.get("red"),
            "crit": [n for n, r in results.items() if r["severity"] == CRIT],
            "warn": [n for n, r in results.items() if r["severity"] == WARN],
        }
        try:
            with LOG.open("a") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except OSError:
            pass

    if args.json:
        print(json.dumps({"worst": worst, "checks": results}, indent=2, default=str))
    else:
        print(f"=== autoswe system state - worst: {worst} ===")
        for name, r in results.items():
            print(f"[{r['severity']:>4}] {name:<13} {r['summary']}")
    return 1 if worst == CRIT else 0


if __name__ == "__main__":
    raise SystemExit(main())
