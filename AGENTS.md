# AGENTS.md - autoswe

This repo is the **scaffold** for an autonomous self-improving Go rewrite. The rewrite output lives in a separate repo (`$SDDC_OUT`). This file is the canonical agent contract - Claude Code, Codex CLI, and opencode all read it.

`CLAUDE.md` is a symlink to this file so the Claude Code harness picks it up.

---

## What this system does

A local Qwen3.6 model on GB10 rewrites the existing Python `sddcinfo` codebase into a new Go project, one module at a time, iterating until a non-negotiable parity matrix is fully green. Codex GPT-5.6-sol (xhigh reasoning) is the **sole external judge** - it never authors code, only critiques what Qwen produced.

The loop runs autonomously in a tmux session that humans can attach to locally on GB10 or via SSH. Every byte of model I/O, every judge verdict, every commit is captured to local JSONL transcripts. The accumulated journey docs (`docs/journey/iter-NNNN.md`) become an educational training artifact.

Full design: see internal design notes.

## Less is more - the supervision principle

Every iteration is gated by a **same-model plan-review step** before any code
is written. Qwen3.6 drafts a plan; a separate Qwen3.6 session, in fresh
context with the `plan-self-review` skill mounted, reviews it against six
checks: reinvention, minimum-sufficient, premature-abstraction,
deliverable-size, dependency-hygiene, test-plan. It returns PROCEED,
SCOPE_DOWN, or REWRITE.

This is the cheapest place to enforce simplicity - a plan revision is
hundreds of tokens; a code-and-tests-and-mutation revision is thousands plus
a Codex burn. **Same-model self-review of a plan, before code, catches the
dominant failure mode (over-engineering) at the cheapest possible step.**

The `simplicity` rubric dimension (in `rubrics/code-quality.yaml`) is a
backstop on the OUTPUT side: even if a plan slips through PLAN_REVIEW, the
diff itself gets scored. The retro judge's `Complexity delta` section in
each journey entry is the longitudinal signal: are plan-review loops actually
firing? Are simplicity scores trending up? If not, the inner loop isn't
doing its job and the rubric/skill needs sharpening.

See `steering-rules/feedback_less_is_more.md`
for the parent rule this whole machinery enforces.

---

## Authorship scopes (enforceable invariants)

1. **Production-code authorship.** Every byte of `~/sddc/` (the Go output) merged into a tracked branch after the bootstrap commit MUST come from a Qwen3.6 turn under the `sddc-writer` subagent. Audit trail lives in the git commit history of `~/sddc/` itself (per `reference_claude_code_idioms_2026_05.md`: git+CHANGELOG is the documented Anthropic pattern for long-running autonomous loops).
2. **Harness/config authorship.** This repo (`autoswe/`) - prompts, Skills, hooks, rubrics, this file, the TUI script - is human-authored or Claude-Code-authored from the operator's workstation. It is the scaffold, not the product.
3. **Code execution.** Only Qwen-authored code runs. The `sddc-test-judge` subagent executes it in a `bwrap` sandbox; that's execution, not authorship. Codex CLI never executes Go code; it only reads diffs/test output and emits JSON critiques.
4. **No Claude-cloud (Anthropic API) call from inside the loop.** Local Qwen3.6 only. The harness (`autosre claude`) routes all model calls to `127.0.0.1:8011` (vLLM Qwen3.6 backend).
5. **Everything runs on GB10.** No Mac Studio dependency, no external-CLI dependency. The operator interface is `autoswe` (a Python TUI script in `scripts/autoswe.py`, symlinked to `~/.local/bin/autoswe`). No Go binary in this repo.
6. **No public push until publication gate passes.** Both repos are private; visibility flip is operator-gated via `gh repo edit --visibility public` after manual redaction review.

---

## Subagents (roles)

All five run under the same harness (Claude Code → local Qwen3.6 via `autosre claude`). Judge roles call out to `codex exec --model gpt-5.6-sol --reasoning xhigh` via Bash; they don't think with Qwen, they only orchestrate the Codex call and parse its result. The writer is the only role that authors code.

| Subagent | Defined in | Tools allowed | Purpose |
|---|---|---|---|
| `sddc-writer` | `.claude/agents/sddc-writer.md` | Read, Edit, Write, Grep, Bash (allowlisted) | The only authoring role - generates the Go diff for the module the planner picked. Single-concurrency. |
| `sddc-test-judge` | `.claude/agents/sddc-test-judge.md` | Bash (bwrap-sandboxed), Read | Runs `bwrap`-sandboxed go vet/build/test, ghost-symbol scan, gremlins mutation, Codex test-rubric. |
| `sddc-reviewer` | `.claude/agents/sddc-reviewer.md` | Bash (`codex exec` only), Read | Independent Codex review of the writer's diff. Returns blocking findings or accept. |
| `sddc-retro` | `.claude/agents/sddc-retro.md` | Read, Write (skills/, docs/journey/) | End-of-iteration journey entry; promotes generalizable skills from `sddc/` to `core/`. |

Planner role is handled in the main thread (not a separate subagent) since it picks what subagent runs next.

---

## Plan reviewer

A same-model (Qwen3.6) adversarial review runs via `/plan-review`. The rebuild Workflow (`.claude/workflows/rebuild-iteration-loop.js`) dispatches you at its PLAN_REVIEW stage, between the PLAN vertex (writer drafts `PLAN.md`) and the WRITE vertex (writer implements). You run via `context: fork` - fresh isolated context, no chat history pollution from the planning session.

You read `~/.autoswe/rebuild/runtime/worktrees/iter-NNNN/PLAN.md`, the relevant priors, relevant Python baselines, `acceptance/dependency-allowlist.yaml`, the `~/sddc/` current state, and the 7-item checklist. You return a verdict JSON: `PROCEED`, `SCOPE_DOWN`, or `REWRITE` with findings.

Bias toward `SCOPE_DOWN` and `REWRITE` early. The cheapest revision is a revised plan. Worst-case `SCOPE_DOWN`: one extra iter that's quick. Worst-case false `PROCEED`: sandbox failure + revise loop later.

---

## Skills

`.autoswe/scenarios/iter-prompt.md` is the outer loop body - `scripts/autoswe_cli/loop.py` renders it into the runtime prompt and the orchestrator executes it via the Workflow tool. Other skills under `.claude/skills/` are role playbooks (`rewrite-module`, `ghost-symbol-scan`, `codex-judge`, `retro-journal`).

---

## Hooks (`.claude/settings.json`)

All safety guardrails are bash scripts in `.claude/hooks/`, registered as `PreToolUse` / `PostToolUse` / `Stop` hooks. Two pause levels:

- **Soft pause** - `~/.autoswe/rebuild/runtime/PAUSE` blocks Bash/Edit/Write at next vertex boundary; Read/Grep/Codex still complete the in-flight vertex.
- **Hard pause** - `~/.autoswe/rebuild/runtime/PAUSE_HARD` blocks every tool type immediately (incident stop).

See `.claude/hooks/` for the full hook set.

---

## Operator CLI

`autoswe` is the Python TUI at `scripts/autoswe.py`, symlinked to `~/.local/bin/autoswe`. Launch it from any shell on GB10:

```
autoswe
```

Menu loop (rich-based, ~200 LOC):

```
s status p pause P pause HARD
r resume a attach tmux
v verdicts j journey R rules review
q quit
```

Lifecycle of the loop itself runs under systemd (`autoswe.service`):

```
systemctl --user start autoswe # start (or restart) the loop
systemctl --user stop autoswe # stop
systemctl --user status autoswe # show service state
journalctl --user -u autoswe -f # tail logs
```

Pause/resume during a run is via `autoswe` (the TUI) - touches sentinel files
under `~/.autoswe/rebuild/runtime/`. Hooks (`.claude/hooks/pause_{soft,hard}.py`)
detect the sentinels and deny tool calls accordingly.

---

## Repo layout

```
autoswe/
├── AGENTS.md / CLAUDE.md # this file (CLAUDE.md is a symlink)
├── README.md # quickstart
├── .mise.toml # RUNTIME_ROOT + tui task; no Go pins (no Go code)
├── .claude/{settings.json,skills,agents,hooks}
├── rubrics/{test-usefulness,code-quality,public-readiness,publication-deny}.yaml
├── acceptance/{parity-matrix.yaml,dependency-allowlist.yaml}
├── scripts/autoswe.py # the operator TUI (Python, rich-based)
├── deploy/{autoswe.service,run-autoswe.sh,sandbox-bwrap.sh}
├── .autoswe/scenarios/iter-prompt.md # canonical prompt fed to autosre claude
├── docs/journey/iter-NNNN.md # redacted journey entries from retro subagent
└── audit/ # operator-side audit artifacts
```

`docs/journey/iter-NNNN.md` holds **redacted** retro entries; raw retro output stays in the private runtime root.

---

## Runtime state

Everything operational lives in `~/.autoswe/rebuild/runtime/` on GB10 (mode 0700, owner = the operator user):

- `state.json` - durable state machine
- `PAUSE`, `PAUSE_HARD` - operator sentinels
- `transcripts/iter-NNNN/turn-MMM.jsonl`
- `tmux/iter-NNNN.log`
- `archive/iter-NNNN/` - variant archive (DGM-style)
- `worktrees/iter-NNNN/` - per-iteration git worktree (writer's cwd)
- `sandbox-work/iter-NNNN-turn-MMM/` - disposable CoW snapshots
- `cache/go-toolchain/`, `cache/gomodcache/` - hermetic toolchain + module cache
- `priors/by-path/*.json` - local Qwen3.6 priors output
- `baselines/` - frozen Python ground truth
- `evidence/` - append-only signer-owned mirror of transcripts
- `publish-staging/` - redacted derivatives for publication-gate dry-run
- `translate-baseline.json`, `translate-override.json` - translate guard

---

## Translate priority (sacred)

The writer model = the same vLLM Qwen3.6 endpoint that serves production translate on GB10. The writer must never starve translate. `.claude/hooks/translate-watch.sh` reads `translate proxy-metrics --json` (multi-signal: p95/p99 over 5/15/60-min, queue depth, error rate, GPU mem) and denies writer tool calls when any signal trips. Baseline at `~/.autoswe/rebuild/runtime/translate-baseline.json` (per-hour buckets, refreshed weekly).

---

## Writing conventions (enforced on every push)

Everything committed here must read as human-written, in comments and docstrings
as much as in user-facing strings:

* No em-dashes or en-dashes. Use a comma, a colon, or parentheses.
* No AI-speak: skip stock hype words and filler openers; write plainly. The
  prose gate carries the exact banned-phrase list, so run it to see them.
* No decorative emoji (functional UI glyphs are fine).
* No hand-authored code file over 1000 lines. Split into modules.
* No noise comments: never narrate the next line ("# Build the payload") and
  never commit commented-out code (ruff ERA enforces the latter). Comments
  say why, not what.

The prose-hygiene gate and the 1000-line ceiling both run in `.githooks/pre-push`
(and as tests). Do not bypass with `--no-verify`. Auto-fix dashes and emoji with
`python tools/check_prose_hygiene.py --fix` (or `sddc repo audit prose --fix`);
reword AI-speak and delete narration by hand.

## Repo-root resolution (no hardcoded paths)

Never hardcode `~/sddcinfo/repos/autoswe`. The repo root comes from one helper,
`autoswe_cli.paths.autoswe_repo_root()` (`AUTOSWE_REPO_ROOT` env, else derived
from `__file__`), so autoswe installs and runs from any location, including
`/data/repos/autoswe` on a provisioned appliance. Service-launched scripts that
cannot import the package derive the same way from their own `__file__`. Install
the systemd units with `autoswe install-units` (it renders the `@AUTOSWE_REPO_ROOT@`
templates and leaves the loop idle).

---

## License

Apache 2.0 (matches Qwen3.6 weights and the codex+gremlins toolchain).
