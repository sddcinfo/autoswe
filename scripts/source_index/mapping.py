"""Phase D - module -> Python mapping (auditable, override-able).

Never asserts a confident-but-wrong answer (the exact failure this index
removes). Resolution order: manual overrides > deterministic rules >
fuzzy-with-confidence. Low-confidence/ambiguous results expose candidates so
the planner confirms instead of trusting one wrong file.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from autoswe_cli.runctx import RunContext

# Run-scoped: the target bundle's matrix/module-map + the Python source tree.
_ctx = RunContext.active_or_legacy()
REPO = _ctx.autoswe_repo
PARITY = _ctx.parity
OVERRIDES = _ctx.module_map
SOURCE_ROOT = _ctx.source_root

CONF_HIGH = 0.75
CONF_MARGIN = 0.15  # if top two are within this, call it ambiguous


def _yaml_load(p: Path):
    import yaml
    return yaml.safe_load(p.read_text()) if p.exists() else None


def _parity_modules() -> list[str]:
    data = _yaml_load(PARITY) or {}
    return [m["id"] for m in data.get("modules", []) if "id" in m]


def _overrides() -> dict:
    data = _yaml_load(OVERRIDES) or {}
    return data.get("modules", {}) if isinstance(data, dict) else {}


def _exists(rel: str) -> bool:
    return (SOURCE_ROOT / rel).exists()


def _rule_map(go_module: str) -> dict | None:
    """High-confidence deterministic rules. Returns None if no clean rule."""
    if go_module in ("internal/ports", "internal/runtime"):
        return {"has_python_baseline": "false", "python_paths": [],
                "confidence": 1.0, "source": "rule", "note": "pure-Go architectural module"}
    m = re.match(r"internal/adapters/([a-z0-9_]+)$", go_module)
    if m:
        rel = f"tools/{m.group(1)}.py"
        if _exists(rel):
            return {"has_python_baseline": "true", "python_paths": [rel],
                    "confidence": 0.95, "source": "rule", "note": "adapters->tools rule"}
    m = re.match(r"internal/app/([a-z0-9_]+)$", go_module)
    if m:
        rel = f"commands/{m.group(1)}.py"
        if _exists(rel):
            return {"has_python_baseline": "true", "python_paths": [rel],
                    "confidence": 0.9, "source": "rule", "note": "app->commands rule"}
    if go_module == "internal/cli":
        cmds = sorted(str(p.relative_to(SOURCE_ROOT)) for p in (SOURCE_ROOT / "commands").glob("*.py")) \
            if (SOURCE_ROOT / "commands").exists() else []
        if cmds:
            return {"has_python_baseline": "true", "python_paths": cmds,
                    "confidence": 0.9, "source": "rule", "note": "cli->all commands"}
    return None


def _fuzzy_map(con: sqlite3.Connection, go_module: str) -> dict:
    """Rank source files for a module rules didn't resolve (mostly domain/*)."""
    name = go_module.rstrip("/").split("/")[-1].lower()
    rows = con.execute(
        "SELECT path, tier1_summary, suggested_go_module, symbols_json "
        "FROM source_files WHERE summary_state='ok'"
    ).fetchall()
    scored: list[tuple[float, str]] = []
    for r in rows:
        score = 0.0
        # strongest signal: tier1 already suggested this exact go module
        if (r["suggested_go_module"] or "").strip() == go_module:
            score += 0.6
        elif name in (r["suggested_go_module"] or "").lower():
            score += 0.3
        # name in path
        if name in r["path"].lower():
            score += 0.25
        # name as a symbol (class) name
        try:
            syms = json.loads(r["symbols_json"] or "[]")
            if any(name == (s.get("name") or "").lower() for s in syms):
                score += 0.25
            elif any(name in (s.get("name") or "").lower() for s in syms):
                score += 0.1
        except json.JSONDecodeError:
            pass
        # name in summary
        if name in (r["tier1_summary"] or "").lower():
            score += 0.1
        if score > 0:
            scored.append((min(score, 1.0), r["path"]))
    scored.sort(reverse=True)
    candidates = [{"path": p, "score": round(s, 2)} for s, p in scored[:5]]
    if not scored:
        return {"has_python_baseline": "ambiguous", "python_paths": [],
                "confidence": 0.0, "candidates": candidates, "source": "fuzzy",
                "note": "no source file matched; needs override or none"}
    top = scored[0][0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if top >= CONF_HIGH and (top - second) >= CONF_MARGIN:
        return {"has_python_baseline": "true", "python_paths": [scored[0][1]],
                "confidence": round(top, 2), "candidates": candidates,
                "source": "fuzzy", "note": "confident fuzzy match"}
    return {"has_python_baseline": "ambiguous", "python_paths": [],
            "confidence": round(top, 2), "candidates": candidates, "source": "fuzzy",
            "note": "ambiguous - planner should confirm from candidates"}


def build(con: sqlite3.Connection, gen: int) -> dict:
    overrides = _overrides()
    modules = _parity_modules()
    counts = {"override": 0, "rule": 0, "fuzzy": 0, "ambiguous": 0, "no_baseline": 0}
    for go_module in modules:
        if go_module in overrides:
            ov = overrides[go_module]
            if ov is False or ov == "none":
                res = {"has_python_baseline": "false", "python_paths": [],
                       "confidence": 1.0, "source": "override", "note": "operator: no baseline"}
            else:
                paths = ov if isinstance(ov, list) else [ov]
                res = {"has_python_baseline": "true", "python_paths": paths,
                       "confidence": 1.0, "source": "override", "note": "operator override"}
            counts["override"] += 1
        else:
            res = _rule_map(go_module)
            if res:
                counts["rule"] += 1
            else:
                res = _fuzzy_map(con, go_module)
                counts["fuzzy" if res["has_python_baseline"] == "true" else "ambiguous"] += 1
        if res.get("has_python_baseline") == "false":
            counts["no_baseline"] += 1
        con.execute(
            "INSERT INTO module_map (go_module, has_python_baseline, python_paths_json, "
            "confidence, candidates_json, source, note, generation) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(go_module) DO UPDATE SET has_python_baseline=excluded.has_python_baseline, "
            "python_paths_json=excluded.python_paths_json, confidence=excluded.confidence, "
            "candidates_json=excluded.candidates_json, source=excluded.source, "
            "note=excluded.note, generation=excluded.generation",
            (go_module, res["has_python_baseline"], json.dumps(res.get("python_paths", [])),
             res.get("confidence", 0.0), json.dumps(res.get("candidates", [])),
             res["source"], res.get("note", ""), gen),
        )
    con.commit()
    return {"modules": len(modules), **counts}
