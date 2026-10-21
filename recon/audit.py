"""Request history: an append-only audit log of every run, plus the data
for the history page.

One JSON object per line in `recon-history.jsonl`, kept next to the
reports so a Docker volume mounted there keeps the history too. Failed
runs (bad input, every source down) are logged as well: an audit trail
that only records successes isn't one.

The file is created owner-only (0600) because the queried domains are
themselves sensitive, and appends take an exclusive lock so concurrent
runs (a future web front end, parallel shells) can't interleave lines.
"""
from __future__ import annotations

import getpass
import json
import os
import socket
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:          # Windows: no advisory locks; appends are still line-sized
    fcntl = None

from recon import __version__

LOG_NAME = "recon-history.jsonl"
PAGE_NAME = "recon-history.html"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_container() -> bool:
    """Docker creates /.dockerenv; Podman creates /run/.containerenv."""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(errors="replace")
    except OSError:
        return False
    return any(k in cgroup for k in ("docker", "containerd", "kubepods", "libpod"))


def _user() -> str | None:
    try:
        return getpass.getuser()
    except Exception:        # no passwd entry (common for arbitrary container UIDs)
        return os.environ.get("USER") or str(os.getuid()) if hasattr(os, "getuid") else None


def entry(*, queried: str, domain: str | None, status: str, exit_code: int,
          generated_at: str | None = None, mode: str = "full", skipped: list[str] | None = None,
          report: Path | None = None, result: dict | None = None,
          started: float | None = None, finished: float | None = None) -> dict[str, Any]:
    """Build one log record. status: ok | bad_input | all_failed | error."""
    business = (result or {}).get("business") or {}
    return {
        "id": uuid.uuid4().hex[:12],
        "generated_at": generated_at or now_utc(),
        "queried": queried[:300],
        "domain": domain,
        "company": business.get("name"),
        "mode": mode,
        "skipped": sorted(skipped or []),
        "status": status,
        "exit_code": exit_code,
        "report": report.name if report else None,
        "sources": [s["name"] for s in (result or {}).get("sources", [])],
        "warnings": len((result or {}).get("warnings", [])),
        "duration_s": round(finished - started, 1) if started and finished else None,
        "user": _user(),
        "host": socket.gethostname(),
        "container": in_container(),
        "version": __version__,
    }


def append(log_path: Path, record: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, line.encode("utf-8"))
    finally:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def read(log_path: Path) -> list[dict[str, Any]]:
    """All records, oldest first. Unreadable lines are skipped, not fatal:
    a half-written or hand-edited line shouldn't hide the rest."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("generated_at"), str):
            out.append(rec)
    return out


def summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    domains: dict[str, int] = {}
    for r in records:
        if r.get("domain"):
            domains[r["domain"]] = domains.get(r["domain"], 0) + 1
    return {
        "runs": len(records),
        "ok": sum(1 for r in records if r.get("status") == "ok"),
        "failed": sum(1 for r in records if r.get("status") != "ok"),
        "domains": sorted(domains.items(), key=lambda kv: (-kv[1], kv[0])),
        "first": records[0]["generated_at"] if records else None,
        "last": records[-1]["generated_at"] if records else None,
    }
