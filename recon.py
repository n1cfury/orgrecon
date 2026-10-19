#!/usr/bin/env python3
"""company-recon: domain -> business, financial and infosec recon -> standalone HTML report.

Usage: python recon.py <domain> [--light] [--contact <email>] [--out-dir <dir>] [--skip <source> ...]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from recon.collectors import CollectorError
from recon.pipeline import OPTIONAL_SOURCES, build_report
from recon.normalize import InvalidDomainError, normalize_domain
from recon.render import write_report

# ============================================================== settings ==
# Where reports are written. Leave empty to write them next to this script.
# A relative path is relative to this script's folder; ~ is expanded.
# Examples: OUTPUT_DIR = "~/recon-reports"   OUTPUT_DIR = "reports"
# --out-dir on the command line overrides this.
OUTPUT_DIR = ""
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
    ap = argparse.ArgumentParser(prog="recon.py",
                                 description="Company recon by domain: business, financial and infosec info as an HTML report.")
    ap.add_argument("domain", help='e.g. example.com, www.example.com, or "https://www.example.com/path"')
    ap.add_argument("--contact", default=os.environ.get("RECON_CONTACT"),
                    help="contact info for the User-Agent (default: $RECON_CONTACT)")
    ap.add_argument("--out-dir", default=None,
                    help="output directory (default: OUTPUT_DIR in recon.py, else next to recon.py)")
    ap.add_argument("--skip", action="append", default=[], choices=OPTIONAL_SOURCES,
                    help="skip a source (repeatable), e.g. --skip sec --skip asn")
    ap.add_argument("--light", action="store_true",
                    help="use the Wikipedia infobox instead of SEC EDGAR (1 request instead of ~30)")
    args = ap.parse_args(argv)

    try:
        domain = normalize_domain(args.domain)
    except InvalidDomainError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_BAD_INPUT

    try:
        result = build_report(domain, contact=args.contact, skip=set(args.skip),
                              light=args.light)
    except CollectorError as exc:  # defensive: pipeline catches per source
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SOURCE_ERROR

    for w in result["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    if result["all_failed"]:
        print("error: every source failed; no report written.", file=sys.stderr)
        return EXIT_SOURCE_ERROR
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else default_out_dir()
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
