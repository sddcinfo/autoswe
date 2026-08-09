"""Phase B - tier1 per-file summaries via local Qwen3.6.

Enriched for a Python->Go hexagonal rewrite (not the generic findings shape).
Each file gets: purpose, summary, public_api, side_effects, external_tools,
external_libs, error_modes, config_shapes, state, rewrite_hazards,
suggested_go_module. Stored as a JSON blob + promoted columns.

Serial, priority-10 (via llm.py), JSON-validated with retry-half + quarantine,
each batch upserted in its own short transaction tagged with the new generation.
"""
from __future__ import annotations

import json
import sqlite3
import time

from autoswe_cli.runctx import RunContext

from . import llm

SOURCE_ROOT = RunContext.active_or_legacy().source_root  # run-scoped Python source tree
BATCH_BYTES = 48000  # ~12K tokens at ~4 bytes/token; conservative single-stream

TIER1_FIELDS = {
    "file_path", "purpose", "summary", "public_api", "side_effects",
    "external_tools", "external_libs", "error_modes", "config_shapes",
    "state", "rewrite_hazards", "suggested_go_module",
}

PROMPT_HEADER = """You are analyzing Python source files from `sddcinfo` that are being rewritten \
into Go using hexagonal architecture (internal/domain, internal/ports, \
internal/adapters, internal/app, internal/cli). Your output grounds an \
automated planner/writer, so be precise and factual - no guessing.

For EACH file below return a JSON array entry with EXACTLY these keys:
[
  {
    "file_path": "<the relative path exactly as given>",
    "purpose": "one line: what this file does",
    "summary": "2-3 sentences: role, key functions, important patterns",
    "public_api": ["names the Go rewrite must replicate, each with a terse note"],
    "side_effects": "I/O it performs: subprocess | file | network | none | mixed (describe briefly)",
    "external_tools": ["external binaries invoked, e.g. ipmitool, racadm, helm; [] if none"],
    "external_libs": ["notable third-party imports; [] if none"],
    "error_modes": ["error/exception paths it produces - for failure-handling parity"],
    "config_shapes": "YAML/JSON shapes it loads or emits, if any, for config-compat/golden parity; '' if none",
    "state": "stateless | mutable-state (domain types must become immutable Go values)",
    "rewrite_hazards": ["Python-isms tricky to port: **kwargs, decorators, dynamic dispatch, monkeypatch; [] if none"],
    "suggested_go_module": "best-guess hexagonal target: internal/domain/<x> | internal/adapters/<x> | internal/app/<x> | internal/cli | none"
  }
]
Return ONLY the JSON array. No prose, no markdown fence.

FILES:
"""


def _make_batches(files: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    batches: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] = []
    cur_bytes = 0
    for rel, content in files:
        c = content[:20000]  # cap any single huge file
        if cur and cur_bytes + len(c) > BATCH_BYTES:
            batches.append(cur)
            cur, cur_bytes = [], 0
        cur.append((rel, c))
        cur_bytes += len(c)
    if cur:
        batches.append(cur)
    return batches


def _build_prompt(batch: list[tuple[str, str]]) -> str:
    parts = [PROMPT_HEADER]
    for rel, content in batch:
        parts.append(f"\n===== FILE: {rel} =====\n{content}\n")
    return "".join(parts)


def _parse(text: str) -> list[dict] | None:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1] if "```" in t[3:] else t
        t = t.lstrip("json").strip()
    start, end = t.find("["), t.rfind("]")
    if start < 0 or end < 0:
        return None
    try:
        arr = json.loads(t[start:end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(arr, list):
        return None
    out = []
    for e in arr:
        if isinstance(e, dict) and "file_path" in e and "summary" in e:
            out.append(e)
    return out or None


def _log_error(con: sqlite3.Connection, path: str, err: str) -> None:
    con.execute(
        "INSERT INTO scan_errors (path, phase, error, ts) VALUES (?,?,?,?)",
        (path, "tier1", err[:500], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
    )


def _upsert(con: sqlite3.Connection, rel: str, entry: dict, gen: int, model: str) -> None:
    con.execute(
        "UPDATE source_files SET tier1_purpose=?, tier1_summary=?, "
        "suggested_go_module=?, tier1_json=?, summary_model=?, summary_state='ok', "
        "generation=? WHERE path=?",
        (entry.get("purpose", ""), entry.get("summary", ""),
         entry.get("suggested_go_module", ""), json.dumps(entry), model, gen, rel),
    )


def _summarize_batch(con: sqlite3.Connection, batch: list[tuple[str, str]],
                     gen: int, model: str) -> int:
    """Returns count summarized ok. Retries at half size once, then quarantines."""
    prompt = _build_prompt(batch)
    try:
        out = llm.chat(prompt, max_tokens=min(8000, 400 * len(batch) + 1000))
        parsed = _parse(out)
    except Exception as e:  # noqa: BLE001
        parsed = None
        err = f"{type(e).__name__}: {e}"
    else:
        err = "unparseable response"

    if parsed:
        by_path = {e.get("file_path", "").split("/")[-1]: e for e in parsed}
        ok = 0
        # short transaction: upsert this batch's results
        for rel, _ in batch:
            entry = None
            for e in parsed:
                if e.get("file_path") == rel or e.get("file_path", "").endswith(rel):
                    entry = e
                    break
            if entry is None:
                entry = by_path.get(rel.split("/")[-1])
            if entry:
                _upsert(con, rel, entry, gen, model)
                ok += 1
        con.commit()
        if ok == len(batch):
            return ok
        # partial: fall through to retry the missing ones individually
        missing = [(r, c) for r, c in batch if con.execute(
            "SELECT summary_state FROM source_files WHERE path=?", (r,)
        ).fetchone()["summary_state"] != "ok"]
        batch = missing

    # retry: split in half (or singletons) once
    if len(batch) > 1:
        mid = len(batch) // 2
        return (_summarize_batch(con, batch[:mid], gen, model)
                + _summarize_batch(con, batch[mid:], gen, model))

    # single file still failing -> quarantine
    rel = batch[0][0]
    con.execute("UPDATE source_files SET summary_state='failed', generation=? WHERE path=?",
                (gen, rel))
    _log_error(con, rel, err)
    con.commit()
    return 0


def summarize(con: sqlite3.Connection, gen: int, only_pending: bool = True) -> dict:
    model = llm._model_id()
    q = "SELECT path FROM source_files"
    if only_pending:
        q += " WHERE summary_state IN ('pending','failed')"
    rels = [r["path"] for r in con.execute(q)]
    files: list[tuple[str, str]] = []
    for rel in rels:
        p = SOURCE_ROOT / rel
        if p.exists():
            files.append((rel, p.read_text(errors="replace")))
    batches = _make_batches(files)
    total_ok = 0
    for i, batch in enumerate(batches):
        total_ok += _summarize_batch(con, batch, gen, model)
    failed = con.execute(
        "SELECT COUNT(*) c FROM source_files WHERE summary_state='failed'"
    ).fetchone()["c"]
    return {"to_summarize": len(files), "ok": total_ok, "failed": failed,
            "batches": len(batches)}
