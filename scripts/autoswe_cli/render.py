"""Render a per-run harness checkout from the template autoswe repo.

This is what makes per-role model config REAL rather than dead data. The template
agent frontmatter pins Qwen and the codex calls pin gpt-5.6-sol/xhigh; a config run needs
each role on its configured model. We copy the template's config/code surfaces into
the run's own harness dir and rewrite, in that copy only:

  - ``.claude/agents/*.md`` frontmatter ``model:``/``effort:`` per role (so e.g. the
    SOTA run's sddc-writer actually runs Opus, not Qwen);
  - the codex model + reasoning in the rubric/meta-judge + reviewer/test-judge prompts;
  - ``.claude/settings.json`` per ``guards`` (drop translate_watch for cloud runs).

A COPY (not a git worktree) is used deliberately so the harness includes the current
working tree's wiring, not just committed state. The template dev tree is never
mutated. ``runs init`` then rewrites the frozen run-config's ``repo:`` to this harness
so every later process resolves ``autoswe_repo`` here and reads the rendered surfaces.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .runctx import RunContext

# Only the surfaces the orchestrator + workflow read. Keeps the copy small and avoids
# the 9MB of archived .claude/worktrees + caches in the template.
_COPY_TOP = ("scripts", "deploy", "targets", "acceptance", "rubrics",
             "AGENTS.md", "CLAUDE.md", "pyproject.toml", ".mise.toml")
_COPY_CLAUDE = ("agents", "skills", "hooks", "workflows", "settings.json", "preflight-allowlist.txt")
_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*_cache", ".pytest_cache", ".ruff_cache",
                                 ".mypy_cache", "node_modules", ".git")

# Which configured role drives each agent's frontmatter model. The two codex roles
# (test-judge, reviewer) only ORCHESTRATE the external codex call, so their subagent
# context model is the anthropic 'stateio' tier; their codex model is rendered separately.
_AGENT_ROLE = {
    "sddc-writer": "writer",
    "plan-reviewer": "plan_reviewer",
    "sddc-retro": "retro",
    "stateio": "stateio",
    "sddc-accept": "stateio",
    "sddc-test-judge": "stateio",
    "sddc-reviewer": "stateio",
}

_MODEL_LINE = re.compile(r"^(model:\s*)(\S+)(.*)$", re.MULTILINE)
_EFFORT_LINE = re.compile(r"^(effort:\s*)(\S+)(.*)$", re.MULTILINE)


def copy_harness(template: Path, dest: Path) -> None:
    """Copy the template's config/code surfaces into the run's harness dir."""
    dest.mkdir(parents=True, exist_ok=True)
    for name in _COPY_TOP:
        src = template / name
        if not src.exists():
            continue
        if src.is_dir():
            shutil.copytree(src, dest / name, dirs_exist_ok=True, ignore=_IGNORE)
        else:
            shutil.copyfile(src, dest / name)
    # The orchestrator launch reads .autoswe/scenarios/iter-prompt.md; copy it so a
    # rendered harness can actually launch (without it, _prep() fails).
    sc_src = template / ".autoswe" / "scenarios"
    if sc_src.is_dir():
        shutil.copytree(sc_src, dest / ".autoswe" / "scenarios", dirs_exist_ok=True, ignore=_IGNORE)
    cl_src, cl_dst = template / ".claude", dest / ".claude"
    cl_dst.mkdir(parents=True, exist_ok=True)
    for name in _COPY_CLAUDE:
        s = cl_src / name
        if not s.exists():
            continue
        if s.is_dir():
            shutil.copytree(s, cl_dst / name, dirs_exist_ok=True, ignore=_IGNORE)
        else:
            shutil.copyfile(s, cl_dst / name)


def render_agent_models(harness: Path, ctx: RunContext) -> list[str]:
    """Rewrite each agent's frontmatter model:/effort: from the configured role."""
    changed: list[str] = []
    agents = harness / ".claude" / "agents"
    for md in sorted(agents.glob("*.md")):
        role = _AGENT_ROLE.get(md.stem)
        if not role:
            continue
        try:
            spec = ctx.model_for(role)
        except Exception:  # noqa: BLE001 - role not configured -> leave the template value
            continue
        text = md.read_text()
        # Replace the whole model: line (dropping the template's trailing comment, which
        # references the old Qwen/claude-opus-4-7 default and would otherwise read as an
        # off-config model string).
        new = _MODEL_LINE.sub(lambda m: f"{m.group(1)}{spec.model}", text, count=1)
        if spec.effort:
            if _EFFORT_LINE.search(new):
                new = _EFFORT_LINE.sub(lambda m: f"{m.group(1)}{spec.effort}", new, count=1)
            else:
                # No effort: line in this agent's frontmatter - insert one right after the
                # rendered model: line so the configured reasoning tier is actually applied.
                new = _MODEL_LINE.sub(lambda m: f"{m.group(1)}{spec.model}\neffort: {spec.effort}", new, count=1)
        if new != text:
            md.write_text(new)
            changed.append(md.name)
    return changed


def render_codex(harness: Path, ctx: RunContext) -> list[str]:
    """Rewrite the external codex model + reasoning per role: the reviewer prompt uses
    models.reviewer; the rubric/test-judge/meta-judge use models.judge."""
    def spec(role: str):
        try:
            s = ctx.model_for(role)
            return s.model, (s.reasoning or "xhigh")
        except Exception:  # noqa: BLE001
            return None

    judge = spec("judge")
    reviewer = spec("reviewer") or judge  # fall back to judge if reviewer unset
    # codex_meta_judge.py is an OPERATOR loop-health diagnostic, not a per-iteration run
    # surface, so it is intentionally NOT rendered/hashed here (it is not part of what the
    # rewrite run executes). The per-iteration judge rubric + reviewer prompt are.
    by_file = {
        harness / "deploy" / "codex-rubric.py": judge,
        harness / ".claude" / "agents" / "sddc-test-judge.md": judge,
        harness / ".claude" / "agents" / "sddc-reviewer.md": reviewer,
    }
    changed: list[str] = []
    for f, sp in by_file.items():
        if not f.is_file() or sp is None:
            continue
        model, reasoning = sp
        text = f.read_text()
        new = text.replace("gpt-5.6-sol", model)
        new = new.replace("model_reasoning_effort=xhigh", f"model_reasoning_effort={reasoning}")
        new = new.replace("--reasoning xhigh", f"--reasoning {reasoning}")
        if new != text:
            f.write_text(new)
            changed.append(f.name)
    return changed


def render_settings(harness: Path, ctx: RunContext) -> bool:
    """Drop guard hooks the run disables (e.g. translate_watch for a cloud run).

    Parses + rewrites the JSON STRUCTURALLY (a naive line delete leaves a dangling
    ``"type":"command",`` and breaks settings.json), removing matching hook entries
    and any hook group left empty, then validates by re-serializing.
    """
    if ctx.guards.get("translate_watch", True) not in (False, "off", "false", 0):
        return False
    sf = harness / ".claude" / "settings.json"
    if not sf.is_file():
        return False
    data = json.loads(sf.read_text())
    removed = False
    hooks = data.get("hooks", {})
    for event, groups in list(hooks.items()):
        new_groups = []
        for g in groups:
            kept = [h for h in g.get("hooks", []) if "translate_watch" not in str(h.get("command", ""))]
            if len(kept) != len(g.get("hooks", [])):
                removed = True
            if kept:
                g = {**g, "hooks": kept}
                new_groups.append(g)
            elif not g.get("hooks"):
                new_groups.append(g)
            # otherwise the group's hooks were all removed; drop the group entirely
        hooks[event] = new_groups
    if removed:
        sf.write_text(json.dumps(data, indent=2) + "\n")
    return removed


# Body path prefixes to rewrite (canonical live -> this run's). Ordered longest/most-
# specific first; sddc last with a word boundary so it never eats ~/sddcinfo.
_BODY_GLOBS = ("**/*.md", ".autoswe/scenarios/*.md")


def _body_replacements(ctx: RunContext) -> list[tuple[re.Pattern, str]]:
    rt, repo, out, src = (str(ctx.runtime), str(ctx.autoswe_repo),
                          str(ctx.sddc_out), str(ctx.source_repo) if ctx._target.get("source_repo") else "")
    home = re.escape(str(Path.home()))
    # ``H`` matches the canonical home prefix in any spelling: ``~``, ``$HOME``, or the
    # fully-expanded ``/home/<user>``. Ordered longest/most-specific first; sddc last
    # with a word boundary so it never eats ``sddcinfo``.
    H = rf"(?:~|\$HOME|{home})"
    reps = [
        (re.compile(rf"{H}/\.autoswe/rebuild/runtime"), rt),
        (re.compile(rf"{H}/sddcinfo/repos/sddc-cli"), src or repo),
        (re.compile(rf"{H}/sddcinfo/(?:repos/)?autoswe"), repo),
        (re.compile(rf"{H}/autoswe(?![\w-])"), repo),
        (re.compile(rf"{H}/sddc(?![\w-])"), out),
    ]
    return [(p, r) for p, r in reps if r]


def render_body_paths(harness: Path, ctx: RunContext) -> int:
    """Rewrite canonical live-path prefixes in prompt BODIES to this run's paths, so the
    instructional examples point at the run (and preflight sees only in-run literals)."""
    reps = _body_replacements(ctx)
    n = 0
    roots = [harness / ".claude" / "agents", harness / ".claude" / "skills",
             harness / ".autoswe" / "scenarios"]
    # CLAUDE.md is a symlink to AGENTS.md in the template, but copy_harness
    # dereferences it (shutil.copyfile follows symlinks), so the harness holds two
    # independent files. CLAUDE.md is the one the Claude Code harness actually reads,
    # so it must be rewritten too, not just AGENTS.md.
    files = [harness / "AGENTS.md", harness / "CLAUDE.md"]
    for root in roots:
        if root.is_dir():
            files.extend(root.rglob("*.md"))
    wf = harness / ".claude" / "workflows"
    if wf.is_dir():
        files.extend(wf.glob("*.js"))  # example-comment paths in the loop script
    for f in files:
        if not f.is_file():
            continue
        text = f.read_text(errors="replace")
        new = text
        for pat, repl in reps:
            new = pat.sub(repl, new)
        if new != text:
            f.write_text(new)
            n += 1
    return n


def render_all(harness: Path, ctx: RunContext) -> dict:
    """Render every per-run surface in an already-copied harness dir."""
    return {
        "agents": render_agent_models(harness, ctx),
        "codex": render_codex(harness, ctx),
        "body_paths_rewritten": render_body_paths(harness, ctx),
        "settings_translate_watch_dropped": render_settings(harness, ctx),
    }
