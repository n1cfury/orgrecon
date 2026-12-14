#!/usr/bin/env python3
"""orgrecon: domain -> business, financial and infosec recon -> standalone HTML report.

Usage: python orgrecon.py <domain> [--light] [--active] [--contact <email>] [--out-dir <dir>] [--skip <source> ...]
       python orgrecon.py --history [N]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

from recon import audit
from recon.collectors import CollectorError
from recon.pipeline import OPTIONAL_SOURCES, build_report
from recon.normalize import InvalidDomainError, normalize_domain
from recon.render import write_history, write_report

# ============================================================== settings ==
# Where reports are written. Leave empty to write them next to this script.
# A relative path is relative to this script's folder; ~ is expanded.
# Examples: OUTPUT_DIR = "~/recon-reports"   OUTPUT_DIR = "reports"
# --out-dir on the command line overrides this.
OUTPUT_DIR = ""

# Request history. Every run (failed ones too) is appended to
# recon-history.jsonl in the report folder, and recon-history.html is
# rebuilt from it. Set to False, or pass --no-audit, to turn it off.
AUDIT = True
# ==========================================================================

PROGRAM_DIR = Path(__file__).resolve().parent


def default_out_dir(setting: str = OUTPUT_DIR) -> Path:
    # Resolved against this script, not the caller's cwd, so running from
    # elsewhere doesn't scatter reports outside the ignored path.
    if not setting.strip():
        return PROGRAM_DIR
    return (PROGRAM_DIR / Path(setting.strip()).expanduser()).resolve()


def unignored_in_git(path: Path) -> bool:
    """True if `path` sits in a git work tree and .gitignore doesn't cover it,
    i.e. the next `git add` would pick up a report."""
    try:
        res = subprocess.run(["git", "-C", str(path.parent), "check-ignore", "-q", path.name],
                             capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 1          # 0 = ignored, 128 = not a repo


EXIT_BAD_INPUT = 2
EXIT_SOURCE_ERROR = 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="orgrecon.py",
                                 description="Company recon by domain: business, financial and infosec info as an HTML report.")
    ap.add_argument("domain", nargs="?",
                    help='e.g. example.com, www.example.com, or "https://www.example.com/path"')
    ap.add_argument("--contact", default=os.environ.get("RECON_CONTACT"),
                    help="contact info for the User-Agent (default: $RECON_CONTACT)")
    ap.add_argument("--out-dir", default=None,
                    help="output directory (default: OUTPUT_DIR in orgrecon.py, else next to orgrecon.py)")
    ap.add_argument("--skip", action="append", default=[], choices=OPTIONAL_SOURCES,
                    help="skip a source (repeatable), e.g. --skip sec --skip asn")
    ap.add_argument("--light", action="store_true",
                    help="use the Wikipedia infobox instead of SEC EDGAR (1 request instead of ~30)")
    ap.add_argument("--active", action="store_true",
                    help="read the company's live newsroom for press releases (contacts the "
                         "company's servers; default: archived copy only)")
    ap.add_argument("--no-audit", action="store_true",
                    help="don't record this run in the request history")
    ap.add_argument("--history", nargs="?", type=int, const=20, metavar="N",
                    help="print the last N runs from the request history (default 20) and exit")
    args = ap.parse_args(argv)
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else default_out_dir()

    if args.history is not None:
        return print_history(out_dir, args.history)
    if not args.domain:
        ap.error("a domain is required (or use --history)")

    mode = ("light" if args.light else "full") + ("+active" if args.active else "")
    run = Run(out_dir, enabled=AUDIT and not args.no_audit, queried=args.domain,
              mode=mode, skipped=args.skip)

    try:
        domain = normalize_domain(args.domain)
    except InvalidDomainError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return run.finish("bad_input", EXIT_BAD_INPUT)
    run.domain = domain

    try:
        if args.active:
            print(f"note: --active: {domain}'s own website will be contacted.", file=sys.stderr)
        result = build_report(domain, contact=args.contact, skip=set(args.skip),
                              light=args.light, active=args.active)
    except CollectorError as exc:  # defensive: pipeline catches per source
        print(f"error: {exc}", file=sys.stderr)
        return run.finish("error", EXIT_SOURCE_ERROR)

    for w in result["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    if result["all_failed"]:
        print("error: every source failed; no report written.", file=sys.stderr)
        return run.finish("all_failed", EXIT_SOURCE_ERROR, result=result)
    if run.enabled:
        result["history_page"] = audit.PAGE_NAME
    path = write_report(result, out_dir)
    if unignored_in_git(path):
        print(f"warning: {path.name} is inside a git repo and not gitignored; "
              "don't commit it.", file=sys.stderr)
    if result["wikidata_status"] == "not_found":
        if (result["business"] or {}).get("origin") == "website":
            print(f"No Wikidata record for {domain}; business info is from the archived "
                  f"homepage.", file=sys.stderr)
        else:
            print(f"No Wikidata record found for {domain}", file=sys.stderr)
    print(path)
    return run.finish("ok", 0, result=result, report=path)


class Run:
    """One CLI invocation's audit record. Logging must never break a run:
    a read-only or full disk gets a warning, not a traceback."""

    def __init__(self, out_dir: Path, *, enabled: bool, queried: str, mode: str,
                 skipped: list[str]):
        self.out_dir, self.enabled = out_dir, enabled
        self.queried, self.mode, self.skipped = queried, mode, skipped
        self.domain: str | None = None
        self.started = time.monotonic()

    def finish(self, status: str, code: int, result: dict | None = None,
               report: Path | None = None) -> int:
        if not self.enabled:
            return code
        rec = audit.entry(queried=self.queried, domain=self.domain, status=status,
                          exit_code=code, generated_at=(result or {}).get("generated_at"),
                          mode=self.mode, skipped=self.skipped, report=report, result=result,
                          started=self.started, finished=time.monotonic())
        try:
            log = self.out_dir / audit.LOG_NAME
            audit.append(log, rec)
            records = audit.read(log)
            write_history(records, audit.summary(records), self.out_dir, audit.PAGE_NAME,
                          generated_at=audit.now_utc())
        except OSError as exc:
            print(f"warning: request history not updated: {exc}", file=sys.stderr)
        return code


def print_history(out_dir: Path, n: int) -> int:
    records = audit.read(out_dir / audit.LOG_NAME)
    if not records:
        print(f"No request history in {out_dir}", file=sys.stderr)
        return 0
    for r in records[-max(n, 1):]:
        who = f"{r.get('user') or '?'}@{r.get('host') or '?'}" + (" [container]" if r.get("container") else "")
        print(f"{r['generated_at']}  {str(r.get('domain') or r.get('queried'))[:40]:<40}  "
              f"{r.get('status', '?'):<10}  {r.get('mode', 'full'):<5}  {who}")
    sys.stdout.flush()
    print(f"{len(records)} runs total · {out_dir / audit.PAGE_NAME}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
