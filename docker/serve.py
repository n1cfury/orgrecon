#!/usr/bin/env python3
"""Read-only web viewer for orgrecon reports.

Serves the report pages in one folder and nothing else: only top-level
files named like a report (`example.com.html`, `recon-history.html`).
Code, the raw history log, .env files and subfolders are never served,
so it's safe to point at the repo folder where reports land by default.
`/` lists the reports, newest first.

Used by the Docker image (`docker/run.sh serve`), and works without
Docker too (standard library only):

    python docker/serve.py --port 9090        # serves reports next to orgrecon.py
"""
from __future__ import annotations

import argparse
import html
import os
import re
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

DEFAULT_PORT = 8765
HISTORY_PAGE = "recon-history.html"
# Same shape as a normalized domain + ".html" (see recon/render.py).
_REPORT = re.compile(r"^[a-z0-9][a-z0-9.-]*\.html$")

# Reports carry the same policy in a meta tag; the header covers the index.
_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def report_path(root: Path, url_path: str) -> Path | None:
    """The file a request maps to, or None if it isn't a servable report."""
    name = unquote(urlsplit(url_path).path).lstrip("/")
    if not _REPORT.match(name):
        return None
    path = root / name
    try:
        # A symlinked report must still resolve inside the folder.
        if path.is_file() and path.resolve().parent == root.resolve():
            return path
    except OSError:
        pass
    return None


def list_reports(root: Path) -> list[Path]:
    out = [p for p in root.iterdir() if _REPORT.match(p.name) and p.name != HISTORY_PAGE
           and p.is_file()]
    return sorted(out, key=lambda p: p.stat().st_mtime, reverse=True)


def index_page(root: Path) -> str:
    rows = "".join(
        f'<li><a href="{html.escape(p.name)}">{html.escape(p.name[:-5])}</a>'
        f' <span>{datetime.fromtimestamp(p.stat().st_mtime):%Y-%m-%d %H:%M}</span></li>'
        for p in list_reports(root))
    history = (f'<p><a href="{HISTORY_PAGE}">Request history</a></p>'
               if (root / HISTORY_PAGE).is_file() else "")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>orgrecon reports</title>
<style>
  :root {{ --bg: #f5f5f2; --ink: #1c1c1a; --muted: #6b6b66; --accent: #2f5d8a; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg: #141413; --ink: #ebeae5; --muted: #9a9993; --accent: #8fb4dc; }}
  }}
  body {{ margin: 0; padding: 32px 16px; background: var(--bg); color: var(--ink);
         font: 15px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  main {{ max-width: 720px; margin: 0 auto; }}
  h1 {{ font-size: 22px; margin: 0 0 12px; }}
  ul {{ list-style: none; padding: 0; }}
  a {{ color: var(--accent); text-decoration: none; }}
  span, .empty {{ color: var(--muted); font-size: 13px; }}
</style></head>
<body><main>
<h1>orgrecon reports</h1>
{history}
{f"<ul>{rows}</ul>" if rows else '<p class="empty">No reports yet. Run a scan first.</p>'}
</main></body></html>
"""


def make_handler(root: Path):
    class Handler(BaseHTTPRequestHandler):
        server_version = "orgrecon-viewer"
        sys_version = ""

        def do_GET(self):
            self._respond(body=True)

        def do_HEAD(self):
            self._respond(body=False)

        def _respond(self, body: bool):
            if urlsplit(self.path).path in ("/", "/index.html"):
                data = index_page(root).encode("utf-8")
            else:
                path = report_path(root, self.path)
                if path is None:
                    return self._send(404, b"Not found\n", "text/plain; charset=utf-8", body)
                data = path.read_bytes()
            self._send(200, data, "text/html; charset=utf-8", body)

        def _send(self, code: int, data: bytes, ctype: str, body: bool):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in _HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(data)

        def log_message(self, fmt, *args):     # one short line per request
            sys.stderr.write(f"{self.command} {self.path.split('?')[0]} -> {args[1]}\n")

    return Handler


def port_number(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a port number: {value!r}") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"port must be 1-65535, got {port}")
    return port


def main(argv: list[str] | None = None) -> int:
    default_dir = Path(__file__).resolve().parent.parent      # next to orgrecon.py
    ap = argparse.ArgumentParser(description="Serve orgrecon reports read-only.")
    ap.add_argument("--port", type=port_number,
                    default=os.environ.get("ORGRECON_PORT", DEFAULT_PORT),
                    help=f"port to listen on (default: $ORGRECON_PORT or {DEFAULT_PORT})")
    ap.add_argument("--bind", default="127.0.0.1",
                    help="address to listen on (default 127.0.0.1; the container uses 0.0.0.0)")
    ap.add_argument("--dir", type=Path, default=default_dir,
                    help="folder holding the reports (default: next to orgrecon.py)")
    args = ap.parse_args(argv)
    port = port_number(str(args.port))
    root = args.dir.expanduser()
    if not root.is_dir():
        print(f"error: {root} is not a folder", file=sys.stderr)
        return 2
    try:
        server = ThreadingHTTPServer((args.bind, port), make_handler(root))
    except OSError as exc:
        print(f"error: can't listen on port {port}: {exc.strerror}. "
              f"Try another, e.g. --port {port + 1}", file=sys.stderr)
        return 1
    # In Docker the host-side port differs from ours; run.sh passes it in.
    shown = os.environ.get("ORGRECON_HOST_PORT") or port
    print(f"Serving reports from {root} on http://localhost:{shown}/ (Ctrl+C to stop)",
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
