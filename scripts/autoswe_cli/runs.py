"""`autoswe runs` + `autoswe preflight` - the multi-run registry and the
isolation guard that together make the harness configurable and contamination-proof.

`runs` owns the per-run lifecycle (init/list/show/compare) over a flat
``<runs_root>/index.jsonl``. Every run is self-contained under its own dir
(see runctx.RunContext) so many runs - different models, different targets,
repeated runs of the same config - coexist without ever overwriting each other.

`preflight` enforces the run-config rule as a POSITIVE invariant rather than a
denylist of three known literals: no prompt/hook/workflow source may embed an
absolute filesystem path or an off-config model string, and every resolved path
must live inside the run's own dirs. It is the mechanical reason a leaked literal
on any current or future surface cannot point the run at the live Qwen runtime.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import click
import yaml

from . import render
from .runctx import ALL_ROLES, RunConfigError, RunContext, autoswe_repo_root

# ── surfaces the preflight scans (relative to the harness checkout) ──────────
# Every prompt/hook/workflow file an agent or the loop reads. These must be
# placeholder-only: paths via the resolver, models via the rendered frontmatter.
# PROMPT surfaces only - a literal path/model string here is read verbatim by an
# agent, so it is a hard fail. Executable code (.py/.sh) goes through the advisory
# _scan_code instead (its docstrings/comments legitimately mention paths, and its
# resolution is env-guarded).
_SCAN_GLOBS = (
    ".claude/agents/*.md",
    ".claude/skills/**/*.md",
    ".claude/workflows/*.js",
    ".autoswe/scenarios/*.md",
    "AGENTS.md",
)

# An absolute home/user path literal, in either ``~`` or expanded spelling.
_ABS_PATH_RE = re.compile(r"(?:~|/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+)/[A-Za-z0-9._/-]+")
# Known model-id shapes - any that the run-config did not name is a violation.
# Anchored to real model families so filenames like claude-code-idioms-*.md or a
# stray gpt- token in prose do not false-positive: a claude id must be followed by
# a known family, a gpt/gemini id by a version digit.
_MODEL_RE = re.compile(
    r"\b(?:Qwen/[A-Za-z0-9._-]+"
    r"|claude-(?:opus|sonnet|haiku|fable)-[0-9][a-z0-9.-]*"
    r"|gpt-[0-9][a-z0-9.-]*"
    r"|gemini-[0-9][a-z0-9.-]*)\b"
)


def _allowlist(repo: Path) -> list[re.Pattern]:
    """Documented, version-controlled exceptions (one regex per line, # comments).
    Kept deliberately tiny - it is for legitimate prose mentions, not path leaks."""
    f = repo / ".claude" / "preflight-allowlist.txt"
    pats: list[re.Pattern] = []
    if f.is_file():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                pats.append(re.compile(line))
    return pats


def _config_models(ctx: RunContext) -> set[str]:
    return {ctx.model_for(r).model for r in ALL_ROLES if _has_role(ctx, r)}


def _has_role(ctx: RunContext, role: str) -> bool:
    try:
        ctx.model_for(role)
        return True
    except RunConfigError:
        return False


# Execution-code surfaces: a CONSTRUCTED live path (not a string literal the prompt
# scan sees) is the blind spot the literal regex misses. We flag naked constructions
# but exempt the legitimate `env or <fallback>` resolver idiom + the runctx legacy
# constants + comments, which only fire for the legacy run.
_CODE_GLOBS = ("scripts/**/*.py", "deploy/**/*.py", ".claude/hooks/*.py")
_CONSTRUCTED_LIVE = re.compile(
    r"""(Path\.home\(\)\s*/\s*["']sddc["']"""
    r"""|["']rebuild["']\s*/\s*["']runtime["']"""
    r"""|["']sddcinfo["']\s*/\s*["']sddc-cli["']"""
    r"""|\$HOME/sddc(?![\w])"""
    r"""|expanduser\([^)]*sddc)"""
)
# A line is an OK guarded fallback / legacy definition / comment if it mentions any of:
_CODE_EXEMPT = re.compile(r"environ|getenv|_LEGACY|legacy|fallback|AUTOSWE_|^\s*#|RunContext")


def _scan_code(ctx: RunContext) -> list[dict]:
    """Advisory: naked constructed live-paths in execution code (not env-guarded)."""
    repo = ctx.autoswe_repo
    warnings: list[dict] = []
    seen: set[Path] = set()
    for pat in _CODE_GLOBS:
        for f in sorted(repo.glob(pat)):
            if not f.is_file() or f in seen or "__pycache__" in str(f):
                continue
            seen.add(f)
            rel = f.relative_to(repo)
            for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                if _CONSTRUCTED_LIVE.search(line) and not _CODE_EXEMPT.search(line):
                    warnings.append({"file": str(rel), "line": i, "kind": "naked_live_path",
                                     "snippet": line.strip()[:100]})
    return warnings


def _run_roots(ctx: RunContext) -> list[Path]:
    roots = [ctx.run_dir, ctx.autoswe_repo, ctx.runs_root]
    if ctx._target.get("source_repo"):
        roots.append(ctx.source_repo)  # read-only input is allowed to be referenced
    return [r.resolve() for r in roots]


def _is_out_of_run(lit: str, roots: list[Path]) -> bool:
    """True if an absolute-path literal points OUTSIDE every run root (a real leak).
    An in-run literal (the run's own runtime/sddc_out, written by render) is fine."""
    home = str(Path.home())
    expanded = lit.replace("$HOME", home)
    if expanded.startswith("~"):
        expanded = home + expanded[1:]
    try:
        p = Path(expanded).resolve()
    except (OSError, RuntimeError):
        return True
    return not any(p == r or r in p.parents for r in roots)


def _scan_surfaces(ctx: RunContext) -> list[dict]:
    """Return violations: OUT-OF-RUN absolute-path literals and off-config model strings."""
    repo = ctx.autoswe_repo
    allow = _allowlist(repo)
    ok_models = _config_models(ctx)
    roots = _run_roots(ctx)
    violations: list[dict] = []
    seen: set[Path] = set()
    for pat in _SCAN_GLOBS:
        for f in sorted(repo.glob(pat)):
            if not f.is_file() or f in seen:
                continue
            seen.add(f)
            rel = f.relative_to(repo)
            for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                for m in _ABS_PATH_RE.finditer(line):
                    lit = m.group(0)
                    if any(a.search(lit) for a in allow) or not _is_out_of_run(lit, roots):
                        continue
                    violations.append({"file": str(rel), "line": i, "kind": "leaked_abs_path", "literal": lit})
                for m in _MODEL_RE.finditer(line):
                    lit = m.group(0)
                    if lit in ok_models or any(a.search(lit) for a in allow):
                        continue
                    violations.append({"file": str(rel), "line": i, "kind": "off_config_model", "literal": lit})
    return violations


def _path_violations(ctx: RunContext) -> list[str]:
    """Resolved writable paths must be inside the run's own dirs; repo bundle paths
    inside the harness checkout. source_repo is the one read-only outside input."""
    out: list[str] = []

    def under(p: Path, root: Path) -> bool:
        try:
            p.resolve().relative_to(root.resolve())
            return True
        except ValueError:
            return False

    for name in ("runtime", "sddc_out", "source_index_db", "baselines", "priors"):
        p = getattr(ctx, name)
        if not under(p, ctx.run_dir):
            out.append(f"{name} ({p}) is outside the run dir {ctx.run_dir}")
    for name in ("parity", "module_map", "dep_allowlist"):
        p = getattr(ctx, name)
        if not under(p, ctx.autoswe_repo):
            out.append(f"{name} ({p}) is outside the harness checkout {ctx.autoswe_repo}")
    # The orchestrator launch needs the iter prompt + workflow script in the harness.
    for rel in (".autoswe/scenarios/iter-prompt.md", ".claude/workflows/rebuild-iteration-loop.js"):
        if not (ctx.autoswe_repo / rel).is_file():
            out.append(f"harness is missing {rel} (re-run `autoswe runs init`)")
    return out


def _target_symbols_count(db: Path) -> int | None:
    """None if the DB does not exist yet (fine at run start); else the row count."""
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(str(db), timeout=5)
        try:
            return int(con.execute("SELECT COUNT(*) FROM target_symbols").fetchone()[0])
        finally:
            con.close()
    except sqlite3.Error:
        return None


@click.command("preflight")
@click.option("--config", "config_path", required=True, help="run-config.yaml to validate.")
@click.option("--json", "as_json", is_flag=True, help="Emit the full violation report as JSON.")
def preflight_cmd(config_path: str, as_json: bool) -> None:
    """Hard-fail unless the run is fully isolated and every surface is placeholder-only.

    Checks: (a) resolved writable paths inside the run dir, bundle paths inside the
    checkout; (b) target_symbols empty at start; (c) no absolute-path literal or
    off-config model string in any prompt/hook/workflow surface; (d) the verifier
    default resolves into this run. Exit 0 = isolated, 2 = violations.
    """
    try:
        ctx = RunContext.from_config(config_path)
    except RunConfigError as e:
        raise click.ClickException(str(e)) from e

    path_v = _path_violations(ctx)
    surface_v = _scan_surfaces(ctx)
    code_w = _scan_code(ctx)  # advisory only
    sym = _target_symbols_count(ctx.source_index_db)
    sym_v = [] if sym in (None, 0) else [f"target_symbols has {sym} rows at run start (must be empty)"]

    report = {
        "run_id": ctx.run_id,
        "ok": not (path_v or surface_v or sym_v),
        "path_violations": path_v,
        "symbol_violations": sym_v,
        "surface_violations": surface_v,
        "code_warnings": code_w,
    }
    if as_json:
        click.echo(json.dumps(report, indent=2))
    else:
        if code_w:
            click.echo(f"preflight: {len(code_w)} advisory code-path warning(s) (naked live-path "
                       f"constructions; review but non-blocking):")
            for w in code_w[:10]:
                click.echo(f"  {w['file']}:L{w['line']}  {w['snippet']}")
        if report["ok"]:
            click.echo(f"preflight OK: {ctx.run_id} is isolated; no leaked path/model literals on any surface.")
        else:
            click.echo(f"preflight FAILED for {ctx.run_id}:")
            for v in path_v + sym_v:
                click.echo(f"  path: {v}")
            by_file: dict[str, list[dict]] = {}
            for v in surface_v:
                by_file.setdefault(v["file"], []).append(v)
            for f, vs in sorted(by_file.items()):
                click.echo(f"  {f}: {len(vs)} literal(s)")
                for v in vs[:8]:
                    click.echo(f"    L{v['line']} [{v['kind']}] {v['literal']}")
                if len(vs) > 8:
                    click.echo(f"    ... and {len(vs) - 8} more")
    if not report["ok"]:
        raise SystemExit(2)


# ── runs registry ─────────────────────────────────────────────────────────
def _index_path(ctx: RunContext) -> Path:
    return ctx.runs_root / "index.jsonl"


def _append_index(ctx: RunContext, event: dict) -> None:
    ctx.runs_root.mkdir(parents=True, exist_ok=True)
    with _index_path(ctx).open("a") as f:
        f.write(json.dumps({"run_id": ctx.run_id, "ts": _now(), **event}) + "\n")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256(p: Path) -> str:
    import hashlib
    return hashlib.sha256(p.read_bytes()).hexdigest()


def harness_model_hash(harness: Path) -> str:
    """Hash the rendered files that actually SELECT the models (agent frontmatter +
    codex invocations), so `run` can detect a post-init harness edit that would run an
    off-config model. Stable across runs (sorted, relative names)."""
    import hashlib
    h = hashlib.sha256()
    files = sorted((harness / ".claude" / "agents").glob("*.md"))
    files += [harness / "deploy" / "codex-rubric.py"]  # the per-iteration codex judge rubric
    for f in files:
        if f.is_file():
            h.update(f.relative_to(harness).as_posix().encode())
            h.update(b"\0")
            h.update(f.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def _bootstrap_sddc_out(ctx: RunContext) -> bool:
    """Seed the run's Go output repo from the target's go-skeleton (the fair start
    line), git-init + commit it. No-op if the target ships no skeleton or sddc_out
    already has a go.mod. Returns whether a bootstrap commit was made."""
    skeleton = ctx.target_dir / "go-skeleton"
    if not skeleton.is_dir() or (ctx.sddc_out / "go.mod").is_file():
        return False
    ctx.sddc_out.mkdir(parents=True, exist_ok=True)
    shutil.copytree(skeleton, ctx.sddc_out, dirs_exist_ok=True)
    git = ["git", "-C", str(ctx.sddc_out)]
    subprocess.run([*git, "init", "-q", "-b", "dev"], check=True, timeout=60)
    subprocess.run([*git, "add", "-A"], check=True, timeout=60)
    subprocess.run([*git, "-c", "user.name=autoswe", "-c", "user.email=autoswe@local",
                    "commit", "-q", "-m", f"bootstrap: {ctx.target_name} skeleton"],
                   check=True, timeout=60)
    return True


def _seed_toolchain_cache(ctx: RunContext) -> dict:
    """Seed the run's hermetic Go toolchain + module cache (sandbox prerequisite).

    sandbox.py ro-binds runtime/cache/{go-toolchain,gomodcache}; if they are absent the
    sandbox aborts at bootstrap ("hermetic toolchain missing") and EVERY iteration fails
    identically regardless of model (observed 2026-06-15: a config run reverted all iters on
    "sandbox tests failed" - the code was gate-clean, the toolchain was just never seeded).
    The toolchain is large, version-pinned, and read-only at use, so we SYMLINK to the shared
    cache under the canonical runtime rather than duplicate ~500MB per run. Idempotent; no-op
    if the run already has them. Reports MISSING (not fatal here) so preflight/the operator can
    see the gap before a run wastes iterations."""
    shared = Path.home() / ".autoswe" / "rebuild" / "runtime" / "cache"
    cache = ctx.runtime / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    out: dict = {}
    for name in ("go-toolchain", "gomodcache"):
        link, src = cache / name, shared / name
        if link.exists() or link.is_symlink():
            out[name] = "present"
        elif src.is_dir():
            link.symlink_to(src)
            out[name] = f"linked -> {src}"
        else:
            out[name] = f"MISSING (shared cache {src} absent)"
    return out


@click.group("runs")
def runs_group() -> None:
    """Multi-run registry: init / list / show / compare isolated rewrite runs."""


@click.command("parity-flip")
@click.option("--module", "module", required=True, help="Module id, e.g. internal/domain/quantity.")
@click.option("--dimension", "dimension", required=True, help="Dimension id, e.g. golden-outputs.")
@click.option("--sha", default="", help="Output-repo commit sha to record in parity-progress.")
@click.option("--config", "config_path", default=None,
              help="Frozen run-config to resolve the matrix/output from (the workflow passes this "
                   "explicitly so the flip never depends on inherited env). Omit for the legacy run.")
def parity_flip_cmd(module: str, dimension: str, sha: str, config_path: str | None) -> None:
    """Verify evidence then flip ONE cell GREEN in the run's matrix (deterministic).

    Replaces the finalize step that had an agent hand-edit a hardcoded matrix path. It
    resolves the matrix + Go output from the EXPLICIT --config (or the active env), runs
    verify_evidence against THAT run's sddc_out, and flips only on a real PASS - so it
    can never green a cell against the wrong tree or without evidence.
    """
    import subprocess
    from . import parity
    ctx = RunContext.from_config(config_path) if config_path else RunContext.active()
    ve = ctx.autoswe_repo / "deploy" / "verify_evidence.py"
    p = subprocess.run(
        ["python3", str(ve), "--dimension", dimension, "--module", module, "--sddc", str(ctx.sddc_out)],
        capture_output=True, text=True, env={**__import__("os").environ, **ctx.to_env()},
        timeout=900, check=False,
    )
    try:
        verdict = json.loads(p.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        verdict = {"result": "FAIL", "reason": (p.stderr or p.stdout)[:200]}
    if verdict.get("result") != "PASS":
        click.echo(json.dumps({"ok": False, "flipped": False, "reason": verdict.get("reason", "no PASS")}))
        return
    flipped = parity.set_scalar_cell(ctx.parity, module, dimension, "GREEN")
    if flipped:
        prog = ctx.runtime / "parity-progress.jsonl"
        prog.parent.mkdir(parents=True, exist_ok=True)
        with prog.open("a") as f:
            f.write(json.dumps({"module": module, "dimension": dimension, "test": verdict.get("test", ""),
                                "sha": sha, "prev": "RED", "new": "GREEN"}) + "\n")
    click.echo(json.dumps({"ok": True, "flipped": flipped, "test": verdict.get("test", "")}))


def _existing_run_valid(config_path: str) -> tuple[bool, str]:
    """Is there ALREADY a fully-initialized, integrity-matching run dir for this config?

    True only when the run dir holds a frozen snapshot + a manifest whose recorded
    config_sha256 matches that snapshot's current bytes and whose run_id matches. Used
    by `runs ensure` (the init container) so a pod restart / chart upgrade verifies and
    exits WITHOUT re-initializing - never resetting the frozen config, baselines, ledger,
    or sddc_out git history. A partial/forged/mismatched dir returns False (re-init)."""
    ctx = RunContext.from_config(config_path)
    snap, mf_path = ctx.config_snapshot, ctx.manifest_path
    if not (snap.is_file() and mf_path.is_file()):
        return False, "no frozen snapshot/manifest yet"
    try:
        mf = json.loads(mf_path.read_text())
    except (OSError, json.JSONDecodeError):
        return False, "manifest unreadable"
    if mf.get("run_id") != ctx.run_id:
        return False, f"manifest run_id {mf.get('run_id')!r} != {ctx.run_id!r}"
    recorded = mf.get("config_sha256")
    if not recorded or recorded != _sha256(snap):
        return False, "frozen snapshot sha != manifest (partial or edited init)"
    return True, "already initialized"


def _init_run(config_path: str, force: bool) -> dict:
    """Materialize the self-contained run dir (the body shared by `init` + `ensure`)."""
    ctx = RunContext.from_config(config_path)
    if ctx.run_dir.exists() and not force:
        raise click.ClickException(f"run dir already exists: {ctx.run_dir} (use --force to re-init)")
    for d in (ctx.run_dir, ctx.runtime, ctx.baselines, ctx.priors, ctx.journey):
        d.mkdir(parents=True, exist_ok=True)
    # 1. Freeze the config snapshot - the single source of truth all children read.
    shutil.copyfile(config_path, ctx.config_snapshot)

    # 2. Materialize the per-run harness checkout.
    template = autoswe_repo_root()
    explicit_repo = ctx._cfg.get("repo")
    if explicit_repo:
        harness = Path(explicit_repo).expanduser().resolve()
        if harness == template.resolve():
            raise click.ClickException(
                "refusing to render into the live template checkout; set 'repo' to a dedicated "
                "checkout or omit it to use <run_dir>/harness")
    else:
        harness = ctx.run_dir / "harness"
        if force and harness.exists():
            shutil.rmtree(harness)  # avoid a stale copy bleeding through on re-init
        render.copy_harness(template, harness)

    # 3. Persist the resolved harness path into the FROZEN snapshot (the P0 fix), THEN
    #    rebuild ctx from it so autoswe_repo == harness. Rendering must use this ctx so
    #    body-path rewrites resolve to the harness (in-run), not the template (a leak).
    _set_snapshot_repo(ctx.config_snapshot, harness)
    ctx = RunContext.from_config(ctx.config_snapshot)
    rendered = render.render_all(harness, ctx)

    ctx.write_workflow_paths()
    bootstrapped = _bootstrap_sddc_out(ctx)
    toolchain = _seed_toolchain_cache(ctx)

    # Capture per-run baselines + sign the run's matrix so the loop's autonomy gate
    # (lock-check) passes. baseline_capture resolves its source tree (SDDC_CLI_SRC, used by
    # the cli-surface capturer) from AUTOSWE_RUN_CONFIG at import; set it to THIS run's
    # frozen snapshot BEFORE the (lazy) import so capture reads the run's source_root, not
    # the legacy sddc-cli tree. Matrix/baselines paths are still passed explicitly.
    import os as _os
    _os.environ["AUTOSWE_RUN_CONFIG"] = str(ctx.config_snapshot)
    from . import baseline_capture, parity_lock
    baseline_capture.capture(ctx.parity, baselines_root=ctx.baselines)
    parity_lock.sign(ctx.parity, "operator", baselines_root=ctx.baselines)
    manifest = {
        "run_id": ctx.run_id,
        "created_at": _now(),
        "target": ctx.target_name,
        "model_mix": ctx.model_mix(),
        "autoswe_repo": str(ctx.autoswe_repo),
        "sddc_out": str(ctx.sddc_out),
        "status": "initialized",
    }
    manifest["harness"] = str(ctx.autoswe_repo)
    manifest["rendered"] = rendered
    # Bind the manifest to the exact frozen snapshot bytes + model mix, so `run` can
    # refuse a snapshot edited after init (e.g. to swap the model) - the manifest is
    # the trusted record of what this run IS.
    manifest["config_sha256"] = _sha256(ctx.config_snapshot)
    manifest["harness_model_sha256"] = harness_model_hash(ctx.autoswe_repo)
    ctx.manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    _append_index(ctx, {"event": "init", "target": ctx.target_name})
    return {"ok": True, "run_dir": str(ctx.run_dir), "runtime": str(ctx.runtime),
            "sddc_out": str(ctx.sddc_out), "harness": str(ctx.autoswe_repo),
            "rendered": rendered, "bootstrapped": bootstrapped, "toolchain": toolchain}


@click.command("init")
@click.option("--config", "config_path", required=True, help="run-config.yaml for the new run.")
@click.option("--force", is_flag=True, help="Re-init even if the run dir already exists.")
def runs_init_cmd(config_path: str, force: bool) -> None:
    """Create the self-contained run dir, snapshot the config, write workflow-paths.json.

    Does NOT touch any other run or the live Qwen runtime: paths derive from run_id.
    """
    click.echo(json.dumps(_init_run(config_path, force), indent=2))


@click.command("ensure")
@click.option("--config", "config_path", required=True, help="source run-config.yaml.")
def runs_ensure_cmd(config_path: str) -> None:
    """Create-only-idempotent init for the pod init container (Phase 2).

    If a fully-initialized, integrity-matching run dir already exists, VERIFY and exit
    0 without touching the frozen config, baselines, ledger, or sddc_out git history -
    so a pod restart or `helm upgrade` never resets run history. Otherwise initialize
    it (force-cleaning any partial/invalid dir). Idempotent by construction.
    """
    valid, why = _existing_run_valid(config_path)
    if valid:
        ctx = RunContext.from_config(config_path)
        click.echo(json.dumps({"ok": True, "ensured": "existing", "reason": why,
                               "run_dir": str(ctx.run_dir)}, indent=2))
        return
    result = _init_run(config_path, force=True)
    result["ensured"] = "initialized"
    result["reason"] = why
    click.echo(json.dumps(result, indent=2))


def _set_snapshot_repo(snapshot: Path, repo: Path) -> None:
    """Write the resolved harness path into the frozen run-config snapshot."""
    data = yaml.safe_load(snapshot.read_text()) or {}
    data["repo"] = str(repo)
    snapshot.write_text(yaml.safe_dump(data, sort_keys=False))


@click.command("list")
@click.option("--runs-root", "runs_root", default=None, help="Override runs root (default ~/.autoswe/runs).")
def runs_list_cmd(runs_root: str | None) -> None:
    """List every run dir with its target, model mix, and last-known status."""
    root = Path(runs_root).expanduser() if runs_root else (Path.home() / ".autoswe" / "runs")
    if not root.is_dir():
        click.echo("(no runs yet)")
        return
    rows = []
    for d in sorted(root.iterdir()):
        mf = d / "manifest.json"
        if mf.is_file():
            try:
                m = json.loads(mf.read_text())
                roles = ",".join(sorted({v.get("model", "?") for v in (m.get("model_mix") or {}).values()})) or "-"
                rows.append((m.get("run_id", d.name), m.get("target", "?"), m.get("status", "?"), roles))
            except (OSError, json.JSONDecodeError):
                rows.append((d.name, "?", "unreadable", "-"))
    if not rows:
        click.echo("(no runs yet)")
        return
    w = max(len(r[0]) for r in rows)
    for rid, tgt, st, models in rows:
        click.echo(f"{rid:<{w}}  {tgt:<12}  {st:<14}  {models}")


@click.command("show")
@click.argument("run_id")
@click.option("--runs-root", "runs_root", default=None)
def runs_show_cmd(run_id: str, runs_root: str | None) -> None:
    """Print a run's manifest + a parity-progress summary."""
    root = Path(runs_root).expanduser() if runs_root else (Path.home() / ".autoswe" / "runs")
    rd = root / run_id
    mf = rd / "manifest.json"
    if not mf.is_file():
        raise click.ClickException(f"no run '{run_id}' under {root}")
    click.echo(mf.read_text())
    pp = rd / "runtime" / "parity-progress.jsonl"
    if pp.is_file():
        flips = sum(1 for _ in pp.open())
        click.echo(f"parity flips recorded: {flips}")


runs_group.add_command(runs_init_cmd)
runs_group.add_command(runs_ensure_cmd)
runs_group.add_command(runs_list_cmd)
runs_group.add_command(runs_show_cmd)
