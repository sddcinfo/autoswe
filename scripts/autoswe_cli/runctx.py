"""RunContext - the single authority for run identity (paths + models).

Before this module, run identity was scattered as hardcoded literals: the runtime
lived at ``~/.autoswe/rebuild/runtime``, the Go output at ``~/sddc``, the parity
matrix at ``<repo>/acceptance/parity-matrix.yaml``, the writer model pinned to
Qwen in agent frontmatter, and a dozen hooks/validators/prompts embedded those
same paths. That made the harness single-tenant: one model, one target, one run.

A ``RunContext`` is built from one declarative ``run-config.yaml`` and resolves
EVERY path and per-role model from it. The rule the rest of the harness enforces:
no module, hook, script, or prompt computes a live default or embeds an absolute
checkout/runtime/output path or a model string - they all go through here.

Discovery contract (so non-importing scripts/hooks agree on the active run):
  - ``AUTOSWE_RUN_CONFIG`` -> path to the active run-config.yaml. When set,
    ``RunContext.active()`` loads it and ``to_env()`` propagates it to subprocesses.
  - With nothing set, ``RunContext.legacy()`` reproduces the historical canonical
    paths (the completed Qwen run) so pre-existing tooling keeps working verbatim.

A run is fully self-contained under ``<runs_root>/<run_id>/`` so many runs coexist
and none overwrites another:

    runs/<run_id>/
      run-config.yaml      frozen config snapshot
      manifest.json        harness/target SHA, model mix, outcome metrics
      runtime/             state.json, transcripts, worktrees, archive,
                           parity-progress.jsonl, verdicts.jsonl, source-index.db,
                           baselines/, priors/, journey/
      sddc_out/            the Go output repo for THIS run (own git history)
      report.md
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml


def autoswe_repo_root() -> Path:
    """The autoswe repo root (template checkout). ``AUTOSWE_REPO_ROOT`` wins; else
    derived from this file's location (``scripts/autoswe_cli/runctx.py`` -> parents[2]).

    Defined here (not imported from paths) so ``paths`` can resolve through
    ``RunContext`` at import without a circular import.
    """
    env = os.environ.get("AUTOSWE_REPO_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


# A run_id is used to derive filesystem paths, so it must be a safe slug.
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _version_key(p: Path) -> tuple:
    """Sort key for a mise go install dir name: numeric version tuple, with
    non-numeric names (e.g. 'latest', '1') sorting BELOW real versions, so
    1.26.4 wins over 'latest' (a lexicographic sort picks 'latest', wrongly)."""
    name = p.parent.parent.name  # .../go/<name>/bin/go -> <name>
    parts = name.split(".")
    if all(x.isdigit() for x in parts) and len(parts) >= 2:
        return (1, tuple(int(x) for x in parts))
    return (0, ())  # 'latest', '1', etc. rank below any real X.Y[.Z]


def go_bin() -> str:
    """Absolute path to the newest installed Go, chosen by SEMANTIC version (not a
    lexicographic glob, which picks 'latest'/'1.9' over '1.26.4'). Prefers `mise
    which go`; falls back to the version-sorted mise installs; then bare 'go'."""
    import shutil
    import subprocess
    mise = shutil.which("mise")
    if mise:
        try:
            out = subprocess.run([mise, "which", "go"], capture_output=True, text=True,
                                 timeout=10, check=False).stdout.strip()
            if out and Path(out).exists():
                return out
        except (OSError, subprocess.SubprocessError):
            pass
    installs = list((Path.home() / ".local/share/mise/installs/go").glob("*/bin/go"))
    if installs:
        return str(max(installs, key=_version_key))
    return "go"


def go_env(base: dict | None = None) -> dict:
    """Env for a go subprocess with GOROOT pinned to go_bin()'s OWN install, so a
    stale ambient GOROOT (left from a toolchain bump) can't compile against another
    version's stdlib (`compile: version mismatch` -> the gate FAILs a correct port)."""
    env = dict(base if base is not None else os.environ)
    gb = go_bin()
    if gb != "go":
        env["GOROOT"] = str(Path(gb).resolve().parents[1])
    else:
        env.pop("GOROOT", None)
    env["AUTOSWE_GO_BIN"] = gb
    return env

# Canonical historical surfaces - the ONLY place these literals live. Used solely
# to reproduce the pre-config Qwen run as a legacy context; nothing else defaults
# to them (see module docstring).
_LEGACY_RUNTIME = Path.home() / ".autoswe" / "rebuild" / "runtime"
_LEGACY_SDDC_OUT = Path.home() / "sddc"
_LEGACY_SOURCE_INDEX_DB = Path.home() / ".autoswe" / "rebuild" / "source-index.db"
_DEFAULT_RUNS_ROOT = Path.home() / ".autoswe" / "runs"

# Recognized loop roles. Anthropic roles author/plan/orchestrate; codex roles only
# shell out to the external judge. model_for(role) resolves models.<role> then
# models.all.
ANTHROPIC_ROLES = ("writer", "planner", "plan_reviewer", "retro", "stateio")
CODEX_ROLES = ("judge", "reviewer")
ALL_ROLES = ANTHROPIC_ROLES + CODEX_ROLES


class RunConfigError(Exception):
    """A run-config.yaml is missing, malformed, or internally inconsistent."""


@dataclass(frozen=True)
class ModelSpec:
    """How one role is served. ``provider`` is 'anthropic' (in-harness, served via
    the Claude Code session model) or 'codex' (external ``codex exec`` shell-out)."""

    provider: str
    model: str
    # Anthropic reasoning tier (e.g. 'max'); None for codex roles.
    effort: str | None = None
    # Codex ``model_reasoning_effort`` (e.g. 'xhigh'); None for anthropic roles.
    reasoning: str | None = None

    def as_dict(self) -> dict:
        d = {"provider": self.provider, "model": self.model}
        if self.effort is not None:
            d["effort"] = self.effort
        if self.reasoning is not None:
            d["reasoning"] = self.reasoning
        return d


def _coerce_model(role: str, raw: object) -> ModelSpec:
    """Parse a models.<role> entry. Accepts a mapping or the ``model/effort``
    string shorthand (e.g. ``claude-opus-4-8/max``)."""
    default_provider = "codex" if role in CODEX_ROLES else "anthropic"
    if isinstance(raw, str):
        model, _, tier = raw.partition("/")
        model = model.strip()
        tier = tier.strip() or None
        if default_provider == "codex":
            spec = ModelSpec("codex", model, reasoning=tier or "high")
        else:
            spec = ModelSpec("anthropic", model, effort=tier or "high")
    elif isinstance(raw, dict):
        provider = str(raw.get("provider", default_provider))
        model = str(raw.get("model", "")).strip()
        if not model:
            raise RunConfigError(f"models.{role} has no 'model'")
        if provider == "codex":
            spec = ModelSpec("codex", model, reasoning=str(raw.get("reasoning", "high")))
        else:
            spec = ModelSpec("anthropic", model, effort=str(raw.get("effort", "high")))
    else:
        raise RunConfigError(f"models.{role} must be a string or mapping, got {type(raw).__name__}")
    _validate_model(role, spec)  # both string and mapping forms are validated
    return spec


def _validate_model(role: str, spec: ModelSpec) -> None:
    """Reject cross-provider bindings (the #1 footgun: a `models.all` claude id leaking
    into a codex judge/reviewer role -> `codex exec --model claude-...` which is wrong)."""
    m = spec.model
    if role in CODEX_ROLES:
        if spec.provider != "codex":
            raise RunConfigError(f"models.{role} must be provider: codex (got {spec.provider})")
        if not re.match(r"^(gpt-|o[0-9]|codex)", m):
            raise RunConfigError(f"models.{role} model {m!r} is not a codex model (expected gpt-*/o*/codex*)")
    else:
        if spec.provider != "anthropic":
            raise RunConfigError(f"models.{role} must be provider: anthropic (got {spec.provider})")
        if not m.startswith("claude-") and "/" not in m:  # claude-* (cloud) or Org/Model (local id)
            raise RunConfigError(f"models.{role} model {m!r} is not an anthropic-served model")


class RunContext:
    """Resolved run identity. Build via ``from_config`` / ``active`` / ``legacy``."""

    def __init__(self, config: dict, *, config_path: Path | None = None) -> None:
        self._cfg = config
        self.config_path = config_path.resolve() if config_path else None

        self.run_id = str(config.get("run_id") or "").strip()
        if not self.run_id:
            raise RunConfigError("run-config requires a non-empty 'run_id'")
        if not _RUN_ID_RE.match(self.run_id):
            raise RunConfigError(
                f"run_id {self.run_id!r} must match {_RUN_ID_RE.pattern} (it derives filesystem paths)"
            )
        if self.run_id == "legacy-qwen-sddc":
            raise RunConfigError("run_id 'legacy-qwen-sddc' is reserved for the legacy run; choose another")

        # The harness checkout this run drives. Config 'repo' wins (the SOTA run
        # points at ~/autoswe-sota); else the canonical AUTOSWE_REPO_ROOT/derived root.
        repo = config.get("repo")
        self.autoswe_repo = Path(repo).expanduser().resolve() if repo else autoswe_repo_root()

        runs_root = config.get("runs_root")
        self.runs_root = (Path(runs_root).expanduser() if runs_root else _DEFAULT_RUNS_ROOT).resolve()
        self.run_dir = (self.runs_root / self.run_id).resolve()
        # Containment: run_dir must stay under runs_root (a crafted run_id or runs_root
        # symlink must not let a run escape into the live tree).
        if self.run_dir != self.runs_root and self.runs_root not in self.run_dir.parents:
            raise RunConfigError(f"run_dir {self.run_dir} escapes runs_root {self.runs_root}")
        # Reserve the canonical live surfaces: a config run must NEVER resolve its
        # run_dir/runtime/output into the legacy runtime tree or ~/sddc.
        _reserved = (_LEGACY_RUNTIME.resolve(), _LEGACY_RUNTIME.parent.resolve(), _LEGACY_SDDC_OUT.resolve())
        for p in (self.run_dir, self.run_dir / "runtime", self.run_dir / "sddc_out"):
            rp = p.resolve()
            if any(rp == r or r in rp.parents or rp in r.parents for r in _reserved):
                raise RunConfigError(f"run path {rp} collides with the reserved live runtime/output tree")
        # Shell-safety: these paths are emitted into `env K=V` command prefixes raw, so
        # reject any value with shell metacharacters up front (run_id is already a slug).
        for label, val in (("runs_root", self.runs_root), ("repo", self.autoswe_repo)):
            if any(c in str(val) for c in " \t\n\"'\\$`;|&<>(){}*?!"):
                raise RunConfigError(f"{label} {val!r} contains shell-unsafe characters")

        # All run state derives from run_dir - never a shared/live default.
        self.runtime = self.run_dir / "runtime"
        self.sddc_out = self.run_dir / "sddc_out"
        self.source_index_db = self.runtime / "source-index.db"
        self.baselines = self.runtime / "baselines"
        self.priors = self.runtime / "priors"
        self.journey = self.runtime / "journey"
        self.manifest_path = self.run_dir / "manifest.json"
        self.report_path = self.run_dir / "report.md"
        self.config_snapshot = self.run_dir / "run-config.yaml"

        self._target = dict(config.get("target") or {})
        if not self._target.get("name"):
            raise RunConfigError("run-config requires 'target.name'")
        self.target_name = str(self._target["name"])
        self.bootstrap_ref = str(self._target.get("bootstrap_ref") or "")

        self._models = self._parse_models(config.get("models") or {})
        self.limits = dict(config.get("limits") or {})
        self.guards = dict(config.get("guards") or {})

    # ── construction ────────────────────────────────────────────────────────
    @classmethod
    def from_config(cls, path: str | Path) -> RunContext:
        p = Path(path).expanduser()
        try:
            data = yaml.safe_load(p.read_text())
        except OSError as e:
            raise RunConfigError(f"cannot read run-config {p}: {e}") from e
        except yaml.YAMLError as e:
            raise RunConfigError(f"run-config {p} is not valid YAML: {e}") from e
        if not isinstance(data, dict):
            raise RunConfigError(f"run-config {p} must be a YAML mapping")
        return cls(data, config_path=p)

    @classmethod
    def active(cls, *, require_config: bool = False) -> RunContext:
        """The run named by AUTOSWE_RUN_CONFIG, else the legacy canonical context.

        Mutating entry points pass ``require_config=True`` so a missing config FAILS
        CLOSED (refuses) instead of silently operating on the live Qwen run.
        """
        cfg = os.environ.get("AUTOSWE_RUN_CONFIG")
        if cfg:
            return cls.from_config(cfg)
        if require_config:
            raise RunConfigError(
                "no AUTOSWE_RUN_CONFIG set: refusing to run a mutating op against the "
                "live canonical run (pass --config, or --legacy to opt into it explicitly)"
            )
        return cls.legacy()

    @classmethod
    def active_or_legacy(cls) -> RunContext:
        """Like active() but never raises: a malformed/missing AUTOSWE_RUN_CONFIG falls
        back to legacy(). For IMPORT-TIME module constants (so `--help` etc. never crash);
        mutating commands re-resolve via from_config()/active() and surface the real error."""
        try:
            return cls.active()
        except RunConfigError:
            return cls.legacy()

    @classmethod
    def legacy(cls) -> RunContext:
        """Reproduce the historical single-tenant Qwen run (no config present).

        This is the ONLY context that resolves to the canonical live surfaces; it
        exists so pre-config tooling and the completed Qwen run keep working. New
        runs always carry an explicit config.
        """
        ctx = cls.__new__(cls)
        ctx._cfg = {}
        ctx.config_path = None
        ctx.run_id = "legacy-qwen-sddc"
        ctx.autoswe_repo = autoswe_repo_root()
        ctx.runs_root = _DEFAULT_RUNS_ROOT.resolve()
        ctx.run_dir = _LEGACY_RUNTIME.parent.resolve()
        ctx.runtime = _LEGACY_RUNTIME
        ctx.sddc_out = _LEGACY_SDDC_OUT
        ctx.source_index_db = _LEGACY_SOURCE_INDEX_DB
        ctx.baselines = _LEGACY_RUNTIME / "baselines"
        ctx.priors = _LEGACY_RUNTIME / "priors"
        ctx.journey = ctx.autoswe_repo / "docs" / "journey"
        ctx.manifest_path = _LEGACY_RUNTIME / "manifest.json"
        ctx.report_path = _LEGACY_RUNTIME / "report.md"
        ctx.config_snapshot = _LEGACY_RUNTIME / "run-config.yaml"
        # Legacy keeps the pre-targets/ matrix locations (acceptance/), not targets/sddc-cli/.
        ctx._target = {
            "name": "sddc-cli",
            "source_repo": str(Path.home() / "sddcinfo" / "repos" / "sddc-cli"),
            "acceptance": "acceptance/parity-matrix.yaml",
            "module_map": "acceptance/module-map.yaml",
            "source_root": str(Path.home() / "sddcinfo" / "repos" / "sddc-cli" / "src" / "sddc"),
        }
        ctx.target_name = "sddc-cli"
        ctx.bootstrap_ref = ""
        ctx._models = {}  # legacy reads model from frontmatter; model_for() is unused
        ctx.limits = {}
        ctx.guards = {}
        return ctx

    # ── models ────────────────────────────────────────────────────────────
    def _parse_models(self, raw: dict) -> dict[str, ModelSpec]:
        if not isinstance(raw, dict):
            raise RunConfigError("'models' must be a mapping")
        out: dict[str, ModelSpec] = {}
        shorthand = raw.get("all")  # the `all` shorthand fills ANTHROPIC roles ONLY.
        for role in ANTHROPIC_ROLES:
            entry = raw.get(role, shorthand)
            if entry is not None:
                out[role] = _coerce_model(role, entry)
        # Codex roles (judge/reviewer) must be configured EXPLICITLY - never via `all`
        # (else a claude `all` id would bind to `codex exec`). Missing -> role-coverage
        # gate refuses the run.
        for role in CODEX_ROLES:
            entry = raw.get(role)
            if entry is not None:
                out[role] = _coerce_model(role, entry)
        return out

    def model_for(self, role: str) -> ModelSpec:
        if role not in ALL_ROLES:
            raise RunConfigError(f"unknown role '{role}' (expected one of {ALL_ROLES})")
        spec = self._models.get(role)
        if spec is None:
            raise RunConfigError(f"run-config has no model for role '{role}' (set models.{role} or models.all)")
        return spec

    def model_mix(self) -> dict[str, dict]:
        return {role: spec.as_dict() for role, spec in self._models.items()}

    # ── target bundle (paths resolve relative to the harness checkout) ────────
    def _target_path(self, key: str, default_rel: str) -> Path:
        rel = self._target.get(key) or default_rel
        p = Path(rel).expanduser()
        return p.resolve() if p.is_absolute() else (self.autoswe_repo / p).resolve()

    @property
    def source_repo(self) -> Path:
        sr = self._target.get("source_repo")
        if not sr:
            raise RunConfigError(f"target '{self.target_name}' has no 'source_repo'")
        return Path(sr).expanduser().resolve()

    @property
    def source_root(self) -> Path:
        """The Python source tree the indexer scans. ``target.source_root`` (absolute,
        or relative to source_repo) wins; else source_repo itself. For sddc-cli this is
        ``<repo>/src/sddc``; for a flat demo it is the source dir directly."""
        sr = self._target.get("source_root")
        if not sr:
            return self.source_repo
        p = Path(sr).expanduser()
        return p.resolve() if p.is_absolute() else (self.source_repo / p).resolve()

    @property
    def target_dir(self) -> Path:
        return (self.autoswe_repo / "targets" / self.target_name).resolve()

    @property
    def parity(self) -> Path:
        return self._target_path("acceptance", f"targets/{self.target_name}/parity-matrix.yaml")

    @property
    def module_map(self) -> Path:
        return self._target_path("module_map", f"targets/{self.target_name}/module-map.yaml")

    @property
    def dep_allowlist(self) -> Path:
        return self._target_path("dep_allowlist", f"targets/{self.target_name}/dependency-allowlist.yaml")

    @property
    def target_baselines(self) -> Path:
        return self._target_path("baselines", f"targets/{self.target_name}/baselines")

    # ── isolation support (preflight) ────────────────────────────────────────
    def run_roots(self) -> list[Path]:
        """The directories a run is allowed to read/write. Everything the resolver
        produces must live under one of these (the preflight asserts it)."""
        return [self.autoswe_repo, self.run_dir]

    def resolved_paths(self) -> dict[str, Path]:
        """Every absolute path this context produces - the forbidden-literal source
        set for the preflight (prompts/hooks must not embed any of these)."""
        return {
            "autoswe_repo": self.autoswe_repo,
            "run_dir": self.run_dir,
            "runtime": self.runtime,
            "sddc_out": self.sddc_out,
            "source_index_db": self.source_index_db,
            "baselines": self.baselines,
            "priors": self.priors,
            "source_repo": self.source_repo if self._target.get("source_repo") else self.run_dir,
            "parity": self.parity,
            "module_map": self.module_map,
            "dep_allowlist": self.dep_allowlist,
        }

    def forbidden_path_literals(self) -> set[str]:
        """All resolved paths in both ``~`` and fully-expanded spellings, so a leaked
        literal trips regardless of how it was written."""
        home = str(Path.home())
        lits: set[str] = set()
        for p in self.resolved_paths().values():
            full = str(p)
            lits.add(full)
            if full.startswith(home):
                lits.add("~" + full[len(home):])
        return lits

    # ── subprocess propagation ────────────────────────────────────────────────
    def to_env(self) -> dict[str, str]:
        """Env a child process needs to rebuild this exact context."""
        env = {
            "AUTOSWE_REPO_ROOT": str(self.autoswe_repo),
            "AUTOSWE_RUNTIME_ROOT": str(self.runtime),
            "AUTOSWE_SDDC_OUT": str(self.sddc_out),
            "AUTOSWE_SOURCE_INDEX_DB": str(self.source_index_db),
            "AUTOSWE_RUN_ID": self.run_id,
            # Aliases the existing env-aware hooks/validators already read, so they
            # become run-scoped with no per-hook edit: verify_evidence (RUNTIME_ROOT),
            # the cell/complete/writer gates (BMAT_GATE_*), orchestrator guard (SDDC_OUT).
            "RUNTIME_ROOT": str(self.runtime),
            "BMAT_GATE_RUNTIME": str(self.runtime),
            "BMAT_GATE_SDDC": str(self.sddc_out),
            "BMAT_GATE_MATRIX": str(self.parity),
            "AUTOSWE_PARITY": str(self.parity),
            "SDDC_OUT": str(self.sddc_out),
            # Route the Claude Code plan-review-loop plugin to the local qwen vLLM
            # for every plan reviewed inside this run. AUTOSWE_RUN_ID above is the
            # plugin's autoswe-mode signal (it forces the "local" provider and skips
            # the interactive backend picker); these three configure that provider:
            # same vLLM autoswe already uses, a focused token cap, and the focused
            # short-scope system prompt. AUTOSWE_VLLM_URL overrides the default.
            "CLAUDE_PLAN_REVIEW_LOCAL_URL": os.environ.get(
                "AUTOSWE_VLLM_URL", "http://10.96.0.30:8010"
            ),
            "CLAUDE_PLAN_REVIEW_LOCAL_MAX_TOKENS": "3072",
            "CLAUDE_PLAN_REVIEW_LOCAL_FOCUSED": "1",
        }
        if self.config_path:
            env["AUTOSWE_RUN_CONFIG"] = str(self.config_path)
        # Shared Go toolchain (semver-correct) + matching GOROOT for every go subprocess.
        gb = go_bin()
        env["AUTOSWE_GO_BIN"] = gb
        if gb != "go":
            env["GOROOT"] = str(Path(gb).resolve().parents[1])
        return env

    def workflow_args(self) -> dict:
        """The explicit ``args`` object handed to the Workflow (route 1 in
        rebuild-iteration-loop.js), so it never falls back to a live-path file read."""
        return {
            "runtime": str(self.runtime),
            "repo": str(self.autoswe_repo),
            "sddcOut": str(self.sddc_out),
            "runId": self.run_id,
            "runConfig": str(self.config_path or ""),
        }

    def write_workflow_paths(self) -> Path:
        """Persist workflow-paths.json (the file-fallback route) under THIS run's
        runtime, pointing at this run's sddc_out - never the live default."""
        self.runtime.mkdir(parents=True, exist_ok=True)
        p = self.runtime / "workflow-paths.json"
        p.write_text(json.dumps({
            "repo": str(self.autoswe_repo), "sddcOut": str(self.sddc_out), "runId": self.run_id,
        }) + "\n")
        return p
