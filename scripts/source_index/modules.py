"""Phase C - tier2 per-module (per-directory) synthesis via local Qwen3.6.

Enriched for the rewrite: hexagonal_role, public_contract, parity_dimensions,
rewrite_notes, plus the usual architecture/entry_points/cross_module_deps.
Built from the tier1 summaries + symbol lists (no re-reading file bodies).
Serial, priority-10, thinking disabled, short per-module transactions.
"""
from __future__ import annotations

import json
import sqlite3
import time

from . import llm

PROMPT_HEADER = """You are analyzing one MODULE (a directory) of Python `sddcinfo` being rewritten \
into Go with hexagonal architecture. Below are the tier1 summaries of the files \
in this module. Synthesize the module. Return ONLY a JSON object:
{
  "hexagonal_role": "domain | port | adapter | app | cli | mixed | infra",
  "purpose": "one line: what this module is responsible for",
  "summary": "3-4 sentences: architecture, key responsibilities, how it fits",
  "public_contract": ["the external interface the Go rewrite must preserve"],
  "entry_points": ["main exported functions/classes callers use"],
  "cross_module_deps": ["other modules/dirs this depends on"],
  "key_patterns": ["notable design patterns"],
  "parity_dimensions": ["which apply: config-compat, api-contract, state-transitions, idempotency, failure-handling, migration-safety, golden-outputs, cli-surface"],
  "rewrite_notes": "concrete guidance for porting this module to Go"
}
No prose, no markdown fence. MODULE: """


def _modules_from_files(con: sqlite3.Connection) -> dict[str, list[sqlite3.Row]]:
    rows = con.execute(
        "SELECT path, tier1_purpose, tier1_summary, suggested_go_module, "
        "symbols_json, tier1_json FROM source_files WHERE summary_state='ok'"
    ).fetchall()
    groups: dict[str, list] = {}
    for r in rows:
        d = "/".join(r["path"].split("/")[:-1]) or "."
        groups.setdefault(d, []).append(r)
    return groups


def _build_prompt(dir_name: str, files: list[sqlite3.Row]) -> str:
    parts = [PROMPT_HEADER, dir_name, "\n\nFILES:\n"]
    for r in files:
        t1 = {}
        try:
            t1 = json.loads(r["tier1_json"]) if r["tier1_json"] else {}
        except json.JSONDecodeError:
            pass
        syms = []
        try:
            syms = [s.get("name") for s in json.loads(r["symbols_json"] or "[]")]
        except json.JSONDecodeError:
            pass
        parts.append(
            f"- {r['path']}: {r['tier1_purpose']} "
            f"[side_effects={t1.get('side_effects','?')}; "
            f"tools={t1.get('external_tools',[])}; symbols={syms[:12]}]\n"
        )
    return "".join(parts)


def _parse(text: str) -> dict | None:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1].lstrip("json").strip() if "```" in t[3:] else t
    s, e = t.find("{"), t.rfind("}")
    if s < 0 or e < 0:
        return None
    try:
        obj = json.loads(t[s:e + 1])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def synthesize(con: sqlite3.Connection, gen: int) -> dict:
    model = llm._model_id()
    groups = _modules_from_files(con)
    ok = failed = 0
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for dir_name, files in sorted(groups.items()):
        prompt = _build_prompt(dir_name, files)
        try:
            out = llm.chat(prompt, max_tokens=3000)
            obj = _parse(out)
        except Exception as e:  # noqa: BLE001
            obj = None
            con.execute("INSERT INTO scan_errors (path, phase, error, ts) VALUES (?,?,?,?)",
                        (dir_name, "tier2", f"{type(e).__name__}: {e}"[:500], now))
        if obj:
            con.execute(
                "INSERT INTO source_modules (dir, hexagonal_role, purpose, summary, "
                "tier2_json, file_count, summary_model, summary_state, generation, scanned_at) "
                "VALUES (?,?,?,?,?,?,?, 'ok', ?, ?) "
                "ON CONFLICT(dir) DO UPDATE SET hexagonal_role=excluded.hexagonal_role, "
                "purpose=excluded.purpose, summary=excluded.summary, tier2_json=excluded.tier2_json, "
                "file_count=excluded.file_count, summary_model=excluded.summary_model, "
                "summary_state='ok', generation=excluded.generation, scanned_at=excluded.scanned_at",
                (dir_name, obj.get("hexagonal_role", ""), obj.get("purpose", ""),
                 obj.get("summary", ""), json.dumps(obj), len(files), model, gen, now),
            )
            con.commit()
            ok += 1
        else:
            con.execute(
                "INSERT INTO source_modules (dir, file_count, summary_state, generation, scanned_at) "
                "VALUES (?,?, 'failed', ?, ?) ON CONFLICT(dir) DO UPDATE SET "
                "summary_state='failed', generation=excluded.generation",
                (dir_name, len(files), gen, now),
            )
            con.commit()
            failed += 1
    return {"modules": len(groups), "ok": ok, "failed": failed}
