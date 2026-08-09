"""journey_synth.cli - argparse entry point.

Invoke via `scripts/synthesize-journey.sh` (NOT bare `python3 -m journey_synth.cli`
from the repo root). The wrapper sets PYTHONPATH=scripts.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from journey_synth import sources
from journey_synth.cache import Cache, lookup_or_compute, load, save
from journey_synth.codex_cleanup import clean_markdown
from journey_synth.iter_correlator import correlate
from journey_synth.parser import PARSER_VERSION
from journey_synth.redactor import (
    is_synthesizer_file,
    redact,
    redact_obj,
    write_with_redaction,
)
from journey_synth.renderers import (
    cost as cost_r,
    lessons as lessons_r,
    per_iter as per_iter_r,
    site_data as site_data_r,
    summary as summary_r,
    timeline as timeline_r,
)

# Narrative-heavy docs go through codex cleanup; mostly-tabular docs do not
# (codex sometimes damages table alignment).
_CLEANUP_NARRATIVE_DOCS = {"SUMMARY.md", "lessons.md"}

# Repo-rooted via the shared, monorepo-free contract in sources (AUTOSWE_REPO_ROOT
# env, else this file's location), never a hardcoded operator checkout path.
OUT_DIR = sources.AUTOSWE_REPO / "docs" / "journey"
JOURNEY_WEB = sources.AUTOSWE_REPO / "journey-web"
# Single-source static inputs the Astro build consumes (Content Collections).
CONTENT_DIR = JOURNEY_WEB / "src" / "content"
SITE_DATA = CONTENT_DIR / "journey" / "site-data.json"
ITERS_DIR = CONTENT_DIR / "iters"


def _run_start_unix(state: dict) -> float | None:
    """Unix ts of the current run's start (state.json started_at), to scope
    transcripts to the live run. None -> no filtering (unparseable/missing)."""
    s = state.get("started_at") if isinstance(state, dict) else None
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _write_site_content(
    iters, state, wedges, restarts, refinements, bypass, commits,
    parity, system_state, meta_judge, iso, strict_public, codex_by_iter=None,
) -> tuple[bool, list[str]]:
    """Emit the SINGLE source of truth the Astro static build consumes: one
    ``site-data.json`` (all metrics) + one redacted markdown file per iter under
    ``src/content/iters/`` (a Content Collection). Replaces stats.json + the
    runtime /api/journey fetch. Every string value is strict-redacted; in
    --public mode any residual leak fails closed (writes nothing, returns False).
    """
    import yaml

    data = site_data_r.render(
        iters=iters, state=state, wedges=wedges, restarts=restarts,
        refinements=refinements, bypass=bypass, commits=commits,
        parity=parity, system_state=system_state, meta_judge=meta_judge,
        generated_iso=iso, codex_by_iter=codex_by_iter,
    )
    red_data, data_leaks = redact_obj(data)
    epoch = int((state or {}).get("epoch", 1) or 1)

    # Per-iter content collection: clear THIS epoch's files then rewrite, so a
    # dropped iter never lingers. (Other epochs' files are left for snapshots.)
    ITERS_DIR.mkdir(parents=True, exist_ok=True)
    for stale in ITERS_DIR.glob(f"epoch-{epoch}-iter-*.md"):
        stale.unlink()

    all_leaks = list(data_leaks)
    for it in iters:
        row = site_data_r._iter_row(it, epoch, codex_by_iter)
        red_row, row_leaks = redact_obj(row)
        body_res = redact(per_iter_r.render(it))
        all_leaks.extend(row_leaks)
        all_leaks.extend(body_res.leaks)
        red_row["privacy"] = "redacted" if body_res.privacy_level == "redacted" else "raw"
        red_row["generatedIso"] = iso
        fm = yaml.safe_dump(red_row, sort_keys=False, allow_unicode=True)
        content = f"---\n{fm}---\n\n{body_res.text}\n"
        (ITERS_DIR / f"{red_row['slug']}.md").write_text(content)

    if strict_public and all_leaks:
        print(f"FAIL: site-data/content leaks in --public mode: {sorted(set(all_leaks))}",
              file=sys.stderr)
        return False, all_leaks

    SITE_DATA.parent.mkdir(parents=True, exist_ok=True)
    SITE_DATA.write_text(json.dumps(red_data, indent=2) + "\n")
    print(f"wrote site-data.json: iter {data['current']['iter']} "
          f"module {data['current']['module']} "
          f"GREEN {data['parity'].get('greenCount')}/{data['parity'].get('totalCount')} "
          f"+ {len(iters)} iter pages")
    return True, all_leaks


def _rebuild_site() -> int:
    """Rebuild the Astro static site so the baked stats + journey pages refresh.
    npm is on PATH via mise. Installs deps first if node_modules is absent - a
    fresh/cleaned checkout has none, which makes `astro build` fail rc=127
    (`astro: not found`)."""
    env = dict(os.environ)
    env["PATH"] = f"{Path.home()}/.local/share/mise/shims:" + env.get("PATH", "")

    def _npm(args: list[str], timeout: int) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(["npm", *args], cwd=JOURNEY_WEB, env=env,
                                  capture_output=True, text=True, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            print(f"npm {' '.join(args)} failed: {type(e).__name__}: {e}", file=sys.stderr)
            return None

    if not (JOURNEY_WEB / "node_modules").is_dir():
        inst = "ci" if (JOURNEY_WEB / "package-lock.json").exists() else "install"
        ri = _npm([inst], 900)
        if ri is None or ri.returncode != 0:
            tail = ri.stderr[-2000:] if ri else ""
            print(f"npm {inst} failed:\n{tail}", file=sys.stderr)
            return 1

    r = _npm(["run", "build"], 600)
    if r is None or r.returncode != 0:
        tail = r.stderr[-2000:] if r else ""
        print(f"site rebuild failed:\n{tail}", file=sys.stderr)
        return 1

    # Build-time leak gate over the rendered dist/ (fail-closed): the published
    # bytes are what actually ship, so this is the final publishability backstop.
    scan = _npm(["run", "scan"], 120)
    if scan is None or scan.returncode != 0:
        tail = ((scan.stdout or "") + (scan.stderr or ""))[-2000:] if scan else ""
        print(f"site rebuild blocked: leak scan failed:\n{tail}", file=sys.stderr)
        return 1
    print("site rebuilt + leak-scanned -> journey-web/dist")
    return 0


def cmd_synthesize(args: argparse.Namespace) -> int:
    """Run the full synthesis. Writes 5 documents to docs/journey/."""
    runtime = Path(args.runtime) if args.runtime else sources.RUNTIME
    sddc = Path(args.sddc) if args.sddc else sources.SDDC
    transcripts_dir = (
        Path(args.transcripts_dir) if args.transcripts_dir else sources.TRANSCRIPTS_DIR
    )
    out_dir = Path(args.out_dir) if args.out_dir else OUT_DIR

    cache = Cache() if args.full else load()
    iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # Load all sources (with cache layer). Read state first so transcripts can
    # be scoped to the CURRENT run (drop the abandoned pre-reset run's iters).
    state = sources.read_state(runtime)
    run_start = _run_start_unix(state)
    transcripts = sources.list_transcript_paths(transcripts_dir, since=run_start)
    history = lookup_or_compute(
        cache, "history", [runtime / "state.json"], PARSER_VERSION,
        lambda: sources.read_history(runtime),
    )
    wedges = lookup_or_compute(
        cache, "wedges",
        [runtime / "wedge-events.jsonl", runtime / "wedge-lessons.jsonl"],
        PARSER_VERSION, lambda: sources.read_wedges(runtime),
    )
    restarts = lookup_or_compute(
        cache, "restarts", [runtime / "liveness-restarts.jsonl"],
        PARSER_VERSION, lambda: sources.read_restarts(runtime),
    )
    refinements = lookup_or_compute(
        cache, "refinements", [runtime / "rule-refinements.jsonl"],
        PARSER_VERSION, lambda: sources.read_rule_refinements(runtime),
    )
    bypass = lookup_or_compute(
        cache, "bypass", [runtime / "orchestrator-bypass-attempts.jsonl"],
        PARSER_VERSION, lambda: sources.read_bypass_attempts(runtime),
    )
    commits = lookup_or_compute(
        cache, "commits", [sddc / ".git" / "HEAD"], PARSER_VERSION,
        lambda: sources.read_sddc_commits(sddc),
    )
    external_judge = sources.read_external_judge_verdicts(runtime)

    # Correlate everything to iters (this re-walks transcripts)
    iters = correlate(
        history=history,
        transcripts=transcripts,
        wedges=wedges,
        restarts=restarts,
        refinements=refinements,
        commits=commits,
        artifacts_reader=lambda n: sources.read_iter_artifacts(n, runtime),
    )

    save(cache)

    # Render + write
    leaks_total: list[tuple[str, list[str]]] = []
    def _write(name: str, body: str) -> None:
        path = out_dir / name
        # Codex post-process for narrative-heavy docs (SUMMARY, lessons).
        # The deterministic renderer produces correct facts; codex strips
        # AI-speak phrasing and emdashes. Falls through to raw body on any
        # failure. Skipped via BMAT_JOURNEY_NO_CODEX=1 in the environment.
        if args.codex_cleanup and name in _CLEANUP_NARRATIVE_DOCS:
            body = clean_markdown(body, label=name)
        ok, leaks = write_with_redaction(path, body, iso, strict_public=args.public)
        if leaks:
            leaks_total.append((str(path), leaks))
        if not ok:
            print(f"FAIL: {path} blocked in --public mode: {leaks}", file=sys.stderr)

    if args.iter is not None:
        # Just one iter
        target = next((i for i in iters if i.n == args.iter), None)
        if target is None:
            print(f"no iter {args.iter}", file=sys.stderr)
            return 1
        _write(f"generated/iter-{target.n}.md", per_iter_r.render(target))
    elif args.summary_only:
        _write("SUMMARY.md", summary_r.render(iters, state))
    else:
        _write("SUMMARY.md", summary_r.render(iters, state))
        for it in iters:
            _write(f"generated/iter-{it.n}.md", per_iter_r.render(it))
        _write("lessons.md", lessons_r.render(iters, wedges, refinements, bypass, external_judge))
        _write("cost.md", cost_r.render(iters))
        _write("timeline.md", timeline_r.render(iters, wedges, restarts, commits))

    if args.public and leaks_total:
        print(f"FAIL: --public strict mode detected leaks in {len(leaks_total)} outputs", file=sys.stderr)
        return 2

    # Build the SINGLE canonical data contract + per-iter content collection the
    # static site consumes (replaces stats.json + the /api fetch). Structural
    # parity (4 states), GPU/TPS series, meta-judge health all flow in here.
    parity = sources.read_parity_matrix(sources.AUTOSWE_REPO)
    system_state = sources.read_system_state_series(runtime)
    meta_judge = sources.read_meta_judge_health(runtime)
    # External judge (Codex) calls: read codex's native session logs and assign
    # each to the iter whose time window contains it (the transcript extractor is
    # blind to the codex-rubric wrapper, which is why the count was 0).
    codex_sessions = sources.read_codex_sessions(run_start)
    codex_by_iter = sources.correlate_codex_to_iters(codex_sessions, iters)
    ok, site_leaks = _write_site_content(
        iters, state, wedges, restarts, refinements, bypass, commits,
        parity, system_state, meta_judge, iso, strict_public=args.public,
        codex_by_iter=codex_by_iter,
    )
    if args.public and not ok:
        return 2

    # Normalize dashes/emoji in the generated content. It embeds model-authored
    # prose (PLAN.md excerpts, judge feedback) that can carry em-dashes/emoji the
    # repo bans; the committed content must pass the prose gate. Deterministic
    # (dashes/emoji only), best-effort.
    try:
        fixer = sources.AUTOSWE_REPO / "tools" / "check_prose_hygiene.py"
        if fixer.exists():
            subprocess.run([sys.executable, str(fixer), "--fix", str(CONTENT_DIR)],
                           capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass

    # Independent accuracy gate: recompute every headline from raw sources and
    # confirm the written site-data.json matches. A mismatch means the site
    # would lie, so block the rebuild (and any snapshot) on it.
    from journey_synth import accuracy_check
    site_data = accuracy_check._load(SITE_DATA)
    acc = accuracy_check.run(site_data, runtime, sddc)
    acc_failed = [c for c in acc if not c[1]]
    if acc_failed:
        for name, _ok, detail in acc_failed:
            print(f"ACCURACY FAIL: {name}: {detail}", file=sys.stderr)
        return 4

    # Rebuild the Astro site so the served dist/ reflects the current run. A
    # build failure MUST fail the synth (previously its rc was swallowed, so a
    # broken build silently shipped a stale dist).
    if getattr(args, "rebuild_site", False):
        if _rebuild_site() != 0:
            print("FAIL: site rebuild failed", file=sys.stderr)
            return 3

    print(f"OK: synthesized {len(iters)} iter(s) → {out_dir}")
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    """Freeze a self-contained, immutable snapshot of the current site, kept
    forever. Keyed by epoch (iter numbers repeat across epochs). Id defaults to
    epoch-{E}-{timestamp}; pass --id to override."""
    from journey_synth import snapshot as snap

    state = sources.read_state(Path(args.runtime) if args.runtime else sources.RUNTIME)
    epoch = int((state or {}).get("epoch", 1) or 1)
    sid = args.id or f"epoch-{epoch}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    return snap.freeze(sid)


def cmd_clean(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir) if args.out_dir else OUT_DIR
    if not out_dir.exists():
        print(f"nothing to clean: {out_dir} doesn't exist")
        return 0
    targets: list[Path] = []
    for p in out_dir.rglob("*.md"):
        if is_synthesizer_file(p):
            targets.append(p)
    # Plus the cache
    from journey_synth.cache import CACHE_PATH
    if CACHE_PATH.exists():
        targets.append(CACHE_PATH)
    if not targets:
        print("nothing to clean (no synthesizer-header files found)")
        return 0
    print("Will delete:")
    for t in targets:
        print(f"  {t}")
    if not args.force:
        try:
            ans = input("Confirm? (y/N): ").strip().lower()
        except EOFError:
            ans = "n"
        if ans != "y":
            print("aborted")
            return 0
    for t in targets:
        try:
            t.unlink()
        except OSError as e:
            print(f"  failed to delete {t}: {e}", file=sys.stderr)
    print(f"deleted {len(targets)} files")
    return 0


def cmd_sanity(args: argparse.Namespace) -> int:
    runtime = Path(args.runtime) if args.runtime else sources.RUNTIME
    sddc = Path(args.sddc) if args.sddc else sources.SDDC
    transcripts_dir = (
        Path(args.transcripts_dir) if args.transcripts_dir else sources.TRANSCRIPTS_DIR
    )
    state = sources.read_state(runtime)
    history = sources.read_history(runtime)
    transcripts = sources.list_transcript_paths(transcripts_dir)
    print(f"runtime: {runtime}")
    print(f"sddc: {sddc}")
    print(f"transcripts dir: {transcripts_dir} ({len(transcripts)} files)")
    print(f"state.json: iter={state.get('iter')} status={state.get('status')}")
    print(f"history entries: {len(history)}")
    for h in history[-5:]:
        print(f"  iter {h.iter_n}: {h.module} → {h.outcome}")
    print(f"wedges: {len(sources.read_wedges(runtime))}")
    print(f"restarts: {len(sources.read_restarts(runtime))}")
    print(f"rule refinements: {len(sources.read_rule_refinements(runtime))}")
    print(f"bypass attempts: {len(sources.read_bypass_attempts(runtime))}")
    print(f"~/sddc commits: {len(sources.read_sddc_commits(sddc))}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="journey_synth", description="autoswe journey synthesizer")
    p.add_argument("--runtime", help="override runtime dir (default ~/.autoswe/rebuild/runtime)")
    p.add_argument("--sddc", help="override sddc dir (default ~/sddc)")
    p.add_argument("--transcripts-dir", help="override Claude Code transcripts dir")
    p.add_argument("--out-dir", help="override output dir (default docs/journey/)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("synthesize", help="render all documents")
    s.add_argument("--full", action="store_true", help="re-parse everything, ignore cache")
    s.add_argument("--public", action="store_true", help="strict mode: fail closed on any leak")
    s.add_argument("--iter", type=int, help="render only this iter")
    s.add_argument("--summary-only", action="store_true", help="just SUMMARY.md")
    s.add_argument("--rebuild-site", action="store_true", help="after synth, rebuild the Astro static site (journey-web) so 8765 reflects the current run")
    s.add_argument(
        "--codex-cleanup",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="post-process SUMMARY.md and lessons.md via codex to strip AI-speak + emdashes (default: on; --no-codex-cleanup to disable)",
    )
    s.set_defaults(func=cmd_synthesize)

    snp = sub.add_parser("snapshot", help="freeze an immutable per-epoch snapshot of the current site")
    snp.add_argument("--id", default=None, help="snapshot id (default: epoch-<E>-<timestamp>)")
    snp.set_defaults(func=cmd_snapshot)

    c = sub.add_parser("clean", help="delete synthesizer-produced files (header-checked)")
    c.add_argument("--force", action="store_true", help="skip prompt")
    c.set_defaults(func=cmd_clean)

    sa = sub.add_parser("sanity", help="dump which artifacts exist")
    sa.set_defaults(func=cmd_sanity)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
