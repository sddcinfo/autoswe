#!/usr/bin/env python3
"""journey_server - HTTP server for the autoswe journey site.

Serves the Astro-built static site from `journey-web/dist/` AND exposes the
raw synthesized markdown under `/api/journey/<path>` so the static client
can fetch and render content without a rebuild.

Routes:
  GET  /api/journey/<path>     → raw markdown from docs/journey/ (text/markdown)
  GET  /healthz                → {"ok": true}
  GET  /status                 → synth state + file listing (JSON)
  POST /synthesize             → atomically write a trigger file; the host-side
                                 ``autoswe-synth-bridge.path`` unit picks it up
                                 and runs synthesize-journey.sh on the host where
                                 pnpm/codex credentials live.
  GET  /raw                    → legacy stdlib UI (fallback if dist/ missing)
  GET  /                       → serves dist/index.html (Astro build)
  GET  /<anything-else>        → static file under dist/, or dist/<path>/index.html
                                  (Astro trailingSlash: ignore), or 404

Usage:
    python3 scripts/journey_server.py [--bind 0.0.0.0] [--port 8765] \\
        [--repo PATH] [--trigger-dir PATH]
    autoswe serve                       # via the TUI subcommand

In-pod usage (auto-sre's autoswe-journey-server Deployment): the repo is
mounted read-only at /repo, the trigger dir is a hostPath at /data/autoswe.

Access from the same network: http://<gb10-lan-ip>:8765/  (host install)
                              http://<gb10-lan-ip>:30765/ (k3s NodePort)
Access from anywhere via SSH tunnel: ssh -L 8765:localhost:8765 gb10
"""
from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

try:
    import markdown as md_pkg
except ImportError:
    md_pkg = None  # fallback /raw renders with <pre> escape only


@dataclass(frozen=True)
class Paths:
    """All filesystem paths the server reads from, derived from ``--repo``.

    The host installation defaults to the repo this file lives in (or
    ``$AUTOSWE_REPO_ROOT``); in-pod we pass ``--repo /repo``.
    """

    repo: Path
    trigger_dir: Path

    @property
    def journey(self) -> Path:
        return self.repo / "docs" / "journey"

    @property
    def dist(self) -> Path:
        return self.repo / "journey-web" / "dist"

    @property
    def snapshots(self) -> Path:
        return self.repo / "journey-web" / "snapshots"

    @property
    def trigger_file(self) -> Path:
        return self.trigger_dir / "synth-trigger"


# Set in main() before serve() so module-level helpers don't need plumbing.
PATHS: Paths

# Publish mode (JOURNEY_PUBLISH=1 or --public). When on, the server exposes ONLY
# the leak-scanned static dist/ (and snapshots): the raw debug surfaces
# (/api/journey, /raw, /status, POST /synthesize) serve markdown straight from
# docs/journey/ that the dist-only leak scan never sees, so they are 404'd. This
# keeps the served surface and the published content inside one redaction
# boundary. Default OFF for operator/dev use.
PUBLISH_MODE: bool = False


def _publish_mode() -> bool:
    return PUBLISH_MODE or os.environ.get("JOURNEY_PUBLISH", "").lower() in ("1", "true", "yes")

# Background synth trigger state (one queued request at a time is enough).
_synth_lock = threading.Lock()
_synth_state: dict[str, object] = {
    "last_trigger_id": None,
    "last_trigger_at": None,
    "trigger_count": 0,
}


def _list_journey_files() -> list[Path]:
    """All .md files under journey dir, top-level first, then generated/."""
    journey = PATHS.journey
    if not journey.exists():
        return []
    out: list[Path] = []
    out.extend(sorted(journey.glob("*.md")))
    gen = journey / "generated"
    if gen.exists():

        def key(p: Path) -> tuple[int, str]:
            stem = p.stem
            try:
                return (int(stem.split("-")[-1]), stem)
            except (ValueError, IndexError):
                return (9999, stem)

        out.extend(sorted(gen.glob("*.md"), key=key))
    return out


def _write_synth_trigger() -> str:
    """Atomically drop the synth-trigger file so the host bridge fires.

    Returns the trigger ID written to the file (an opaque UUID the operator
    can correlate with host journalctl). The host unit is
    ``autoswe-synth-bridge.path`` which watches ``synth-trigger`` via
    ``PathExists=``; the paired ``autoswe-synth-bridge.service`` runs
    ``synthesize-journey.sh synthesize --rebuild-site`` and removes the
    trigger file when done.
    """
    trigger_id = uuid.uuid4().hex
    payload = f"{trigger_id} {int(time.time())}\n".encode()
    PATHS.trigger_dir.mkdir(parents=True, exist_ok=True)
    tmp = PATHS.trigger_dir / f".synth-trigger.{trigger_id}.tmp"
    tmp.write_bytes(payload)
    # os.replace is atomic on POSIX - the host PathExists= unit will never
    # observe a partial file.
    tmp.replace(PATHS.trigger_file)

    with _synth_lock:
        _synth_state["last_trigger_id"] = trigger_id
        _synth_state["last_trigger_at"] = time.time()
        count = int(_synth_state.get("trigger_count", 0)) + 1
        _synth_state["trigger_count"] = count
    return trigger_id


# ---------- static dist serving ----------


def _resolve_under(base: Path, rel: str) -> Path | None:
    """Map a relative request path to a static file under ``base`` (Astro layout),
    refusing path traversal. Shared by the live dist/ and snapshot serving."""
    if not base.exists():
        return None
    rel = rel.lstrip("/")
    if ".." in rel.split("/"):
        return None
    if rel == "" or rel.endswith("/"):
        candidate = base / rel / "index.html"
        return candidate if candidate.is_file() else None
    for c in (base / rel, base / rel / "index.html", base / f"{rel}.html"):
        try:
            c_resolved = c.resolve()
            c_resolved.relative_to(base.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        if c_resolved.is_file():
            return c_resolved
    return None


def _resolve_static(req_path: str) -> Path | None:
    """Map a request path to a file under DIST_DIR (or None for 404).

    Astro's `trailingSlash: ignore` + static output produces:
      /                  → dist/index.html
      /how               → dist/how/index.html  (or dist/how.html)
      /how/              → dist/how/index.html
      /assets/foo.js     → dist/assets/foo.js

    Defense in depth: refuses path traversal via .. or absolute paths.
    """
    dist = PATHS.dist
    if not dist.exists():
        return None
    rel = req_path.lstrip("/")
    # Block traversal
    if ".." in rel.split("/"):
        return None
    if rel == "" or rel.endswith("/"):
        candidate = dist / rel / "index.html"
        return candidate if candidate.is_file() else None
    # Try: exact file, then dir/index.html, then file.html
    candidates = [
        dist / rel,
        dist / rel / "index.html",
        dist / f"{rel}.html",
    ]
    for c in candidates:
        try:
            c_resolved = c.resolve()
        except (OSError, RuntimeError):
            continue
        # Containment check against resolved dist
        try:
            c_resolved.relative_to(dist.resolve())
        except ValueError:
            continue
        if c_resolved.is_file():
            return c_resolved
    return None


# ---------- legacy /raw UI (fallback when dist/ missing) ----------


def _render_markdown(text: str) -> str:
    if md_pkg is None:
        return f"<pre>{html.escape(text)}</pre>"
    return md_pkg.markdown(text, extensions=["fenced_code", "tables", "toc", "sane_lists"])


def _raw_nav_html() -> str:
    files = _list_journey_files()
    parts = ['<nav class="sidebar"><h2>journey docs</h2><ul>']
    journey = PATHS.journey
    for f in files:
        rel = f.relative_to(journey).as_posix()
        parts.append(f'<li><a href="/raw/view/{rel}">{html.escape(rel)}</a></li>')
    parts.append("</ul></nav>")
    return "".join(parts)


RAW_PAGE_TPL = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font-family:-apple-system,sans-serif;background:#0d1117;color:#c9d1d9;margin:0;display:flex;min-height:100vh}}
.sidebar{{width:240px;padding:20px;background:#161b22;border-right:1px solid #30363d;position:fixed;top:0;left:0;bottom:0;overflow-y:auto}}
main{{margin-left:240px;padding:24px 32px;max-width:900px;line-height:1.55}}
a{{color:#58a6ff}}h1,h2{{color:#79c0ff}}pre{{background:#161b22;padding:12px;border-radius:6px;overflow-x:auto;border:1px solid #30363d}}
table{{border-collapse:collapse;margin:14px 0}}th,td{{border:1px solid #30363d;padding:6px 12px}}th{{background:#161b22}}</style></head>
<body>{nav}<main><p><a href="/">← back to the journey site</a></p>{body}</main></body></html>"""


# ---------- HTTP handler ----------


class Handler(BaseHTTPRequestHandler):
    server_version = "autoswe-journey/2.1"

    def log_message(self, format: str, *args) -> None:  # quieter  # noqa: A002
        pass

    # --- send helpers ---
    def _send(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra_headers: dict | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_text(
        self, body: str, status: int = 200, content_type: str = "text/plain; charset=utf-8"
    ) -> None:
        self._send(status, content_type, body.encode("utf-8"))

    def _send_html(self, body: str, status: int = 200) -> None:
        self._send(status, "text/html; charset=utf-8", body.encode("utf-8"))

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, default=str).encode("utf-8")
        self._send(status, "application/json", body)

    def _send_file(self, path: Path) -> None:
        ctype, _ = mimetypes.guess_type(str(path))
        if ctype is None:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype == "application/javascript" or ctype.endswith("+json"):
            ctype = f"{ctype}; charset=utf-8" if "charset" not in ctype else ctype
        try:
            data = path.read_bytes()
        except OSError as e:
            self._send_text(f"error reading {path}: {e}", status=500)
            return
        # Cache hashed assets long; HTML short
        cache = "public, max-age=300" if path.suffix in (".html",) else "public, max-age=3600"
        if "/assets/" in str(path):
            cache = "public, max-age=31536000, immutable"
        self._send(200, ctype, data, extra_headers={"Cache-Control": cache})

    # --- routing ---
    def do_HEAD(self) -> None:
        # Delegate to do_GET; _send() honors self.command to suppress the body.
        self.do_GET()

    def do_GET(self) -> None:
        path = unquote(self.path)
        if "?" in path:
            path = path.split("?", 1)[0]

        # --- Publish mode: the unscanned raw debug surfaces are closed. Only the
        # leak-scanned static dist/ (+ snapshots) is reachable. /healthz stays. ---
        if _publish_mode() and (
            path.startswith("/api/journey/")
            or path == "/raw"
            or path == "/raw/"
            or path.startswith("/raw/view/")
            or path == "/status"
        ):
            return self._send_text("404: not available in publish mode", status=404)

        # --- Snapshots: immutable per-epoch archived sites (always available,
        # they are leak-scanned static builds; reused iter numbers across epochs
        # are disambiguated by the epoch-keyed snapshot id) ---
        if path == "/snapshots" or path == "/snapshots/":
            return self._serve_snapshots_index()
        if path.startswith("/snapshots/"):
            resolved = _resolve_under(PATHS.snapshots, path[len("/snapshots/") :])
            if resolved is not None:
                return self._send_file(resolved)
            self._send_text(f"404: {path}", status=404)
            return

        # --- API: raw markdown content ---
        if path.startswith("/api/journey/"):
            rel = path[len("/api/journey/") :]
            return self._serve_journey_md(rel)

        if path == "/healthz":
            return self._send_json({"ok": True, "dist_present": PATHS.dist.exists()})

        if path == "/status":
            files = _list_journey_files()
            data = {
                "synth_state": dict(_synth_state),
                "files": [str(f.relative_to(PATHS.journey)) for f in files],
                "files_count": len(files),
                "dist_present": PATHS.dist.exists(),
                "trigger_dir": str(PATHS.trigger_dir),
                "version": self.server_version,
            }
            return self._send_json(data)

        # --- Legacy /raw fallback UI (always available) ---
        if path == "/raw" or path == "/raw/":
            files = _list_journey_files()
            return self._send_html(
                RAW_PAGE_TPL.format(
                    title="journey · raw",
                    nav=_raw_nav_html(),
                    body=f"<h1>Raw journey markdown</h1><p>{len(files)} files. Pick from the sidebar.</p>",
                )
            )
        if path.startswith("/raw/view/"):
            rel = path[len("/raw/view/") :]
            return self._serve_raw_doc(rel)

        # --- Astro dist (default) ---
        if PATHS.dist.exists():
            resolved = _resolve_static(path)
            if resolved is not None:
                return self._send_file(resolved)
            # 404: serve dist/404.html with HTTP 404 if present; never serve index.html as 404
            fallback = PATHS.dist / "404.html"
            if fallback.is_file():
                try:
                    data = fallback.read_bytes()
                except OSError:
                    data = b"<h1>404 not found</h1>"
                self._send(404, "text/html; charset=utf-8", data)
                return
            self._send_text(f"404: {path}", status=404)
            return

        # --- dist missing: fall back to legacy /raw layout for / ---
        if path == "/" or path == "":
            self._send_html(
                "<h1>autoswe journey</h1>"
                "<p>The Astro site hasn't been built yet. Run:</p>"
                "<pre>cd &lt;autoswe-repo&gt;/journey-web &amp;&amp; npm install &amp;&amp; npm run build</pre>"
                "<p>Or browse the raw markdown: <a href=\"/raw\">/raw</a></p>"
            )
            return

        self._send_text(f"404: {path}", status=404)

    def do_POST(self) -> None:
        path = unquote(self.path)
        if _publish_mode():
            # No operator actions on a public server.
            self.send_response(404)
            self.end_headers()
            return
        if path == "/synthesize":
            try:
                trigger_id = _write_synth_trigger()
            except OSError as e:
                self._send_json(
                    {"ok": False, "error": f"could not write trigger: {e}"},
                    status=503,
                )
                return
            self._send_json(
                {
                    "ok": True,
                    "trigger_id": trigger_id,
                    "trigger_file": str(PATHS.trigger_file),
                    "note": (
                        "Host-side autoswe-synth-bridge.path picks this up and "
                        "runs synthesize-journey.sh; tail journalctl --user "
                        "-u autoswe-synth-bridge to follow progress."
                    ),
                },
                status=202,
            )
            return
        self.send_response(404)
        self.end_headers()

    # --- handlers ---
    def _serve_snapshots_index(self) -> None:
        """List the immutable per-epoch snapshots from snapshots/index.json."""
        idx_path = PATHS.snapshots / "index.json"
        try:
            entries = json.loads(idx_path.read_text())
        except (OSError, json.JSONDecodeError):
            entries = []
        rows = []
        for e in sorted(entries, key=lambda x: str(x.get("id", "")), reverse=True):
            sid = html.escape(str(e.get("id", "")))
            when = html.escape(str(e.get("generatedDisplay", "")))
            rows.append(
                f'<li><a href="/snapshots/{sid}/">{sid}</a>'
                f' &mdash; epoch {html.escape(str(e.get("epoch", "?")))}, '
                f'{html.escape(str(e.get("iterCount", "?")))} iters, '
                f'{html.escape(str(e.get("greenCount", "?")))} green'
                f'{f" &middot; {when}" if when else ""}</li>'
            )
        body = (
            "<h1>Journey snapshots</h1>"
            "<p>Each snapshot is an immutable, self-contained copy of the site for one "
            "run/epoch, kept forever. Iteration numbers repeat across epochs, so each is "
            "keyed by its epoch.</p>"
            f"<ul>{''.join(rows) if rows else '<li>No snapshots yet.</li>'}</ul>"
            '<p><a href="/">&larr; back to the live site</a></p>'
        )
        self._send_html(
            "<!DOCTYPE html><html><head><meta charset='utf-8'><title>snapshots</title>"
            "<style>body{font-family:-apple-system,sans-serif;max-width:760px;margin:40px auto;"
            "padding:0 16px;line-height:1.6}a{color:#0969da}li{margin:.3em 0}</style></head>"
            f"<body>{body}</body></html>"
        )

    def _serve_journey_md(self, rel: str) -> None:
        journey = PATHS.journey
        target = (journey / rel).resolve()
        try:
            target.relative_to(journey.resolve())
        except ValueError:
            return self._send_text("403 path traversal blocked", status=403)
        if not target.is_file():
            return self._send_text(
                f"404: {rel} not found. The synthesizer may not have run yet.",
                status=404,
            )
        try:
            text = target.read_text()
        except OSError as e:
            return self._send_text(f"500: {e}", status=500)
        self._send_text(
            text,
            content_type="text/markdown; charset=utf-8",
        )

    def _serve_raw_doc(self, rel: str) -> None:
        journey = PATHS.journey
        target = (journey / rel).resolve()
        try:
            target.relative_to(journey.resolve())
        except ValueError:
            return self._send_html("<h1>403</h1>", status=403)
        if not target.is_file():
            return self._send_html(
                RAW_PAGE_TPL.format(
                    title="not found",
                    nav=_raw_nav_html(),
                    body=f"<h1>{html.escape(rel)} not found</h1>",
                ),
                status=404,
            )
        text = target.read_text(errors="replace")
        body = _render_markdown(text)
        self._send_html(
            RAW_PAGE_TPL.format(
                title=target.stem,
                nav=_raw_nav_html(),
                body=body,
            )
        )


def serve(bind: str, port: int) -> None:
    server = ThreadingHTTPServer((bind, port), Handler)
    print(f"autoswe-journey HTTP server on http://{bind}:{port}/")
    print(f"  repo:        {PATHS.repo}")
    print(f"  dist:        {PATHS.dist}  (present: {PATHS.dist.exists()})")
    print(f"  markdown:    {PATHS.journey}")
    print(f"  trigger dir: {PATHS.trigger_dir}")
    print(f"  same-host:   http://localhost:{port}/")
    print(f"  LAN:         http://<host-ip>:{port}/")
    if _publish_mode():
        print("  publish mode: ON (raw debug surfaces /api,/raw,/status disabled)")
    else:
        print(f"  raw UI:      http://<host>:{port}/raw  (publish mode OFF)")
    print("  Ctrl-C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
        server.server_close()


def main() -> int:
    p = argparse.ArgumentParser(description="autoswe journey HTTP server")
    p.add_argument("--bind", default="0.0.0.0", help="bind address (default 0.0.0.0)")
    p.add_argument("--port", type=int, default=8765, help="port (default 8765)")
    p.add_argument(
        "--repo",
        type=Path,
        # Repo root with NO monorepo assumption: AUTOSWE_REPO_ROOT wins, else
        # derive from this file's location (scripts/journey_server.py →
        # parents[1] is the repo root). Pass /repo in-pod.
        default=Path(
            os.environ.get("AUTOSWE_REPO_ROOT", str(Path(__file__).resolve().parents[1]))
        ).expanduser(),
        help="autoswe repo root (default: $AUTOSWE_REPO_ROOT or the repo this file lives in). Pass /repo in-pod.",
    )
    p.add_argument(
        "--trigger-dir",
        type=Path,
        default=Path("/data/autoswe"),
        help=(
            "Directory the synthesize-trigger file is written to. Watched by the "
            "host-side autoswe-synth-bridge.path systemd unit. Default: /data/autoswe."
        ),
    )
    p.add_argument(
        "--public",
        action="store_true",
        help=(
            "Publish mode: serve ONLY the leak-scanned static dist/ (+ snapshots); "
            "disable the raw debug surfaces (/api/journey, /raw, /status, POST "
            "/synthesize). Also enabled by JOURNEY_PUBLISH=1."
        ),
    )
    args = p.parse_args()

    global PATHS, PUBLISH_MODE  # noqa: PLW0603 - single-process startup configuration
    PATHS = Paths(repo=args.repo, trigger_dir=args.trigger_dir)
    PUBLISH_MODE = args.public
    serve(args.bind, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
