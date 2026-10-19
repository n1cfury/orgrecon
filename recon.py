#!/usr/bin/env python3
"""company-recon: domain -> business, financial and infosec recon -> standalone HTML report.

Usage: python recon.py <domain> [--light] [--contact <email>] [--out-dir out] [--skip <source> ...]
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from recon.collectors import CollectorError
from recon.pipeline import OPTIONAL_SOURCES, build_report
from recon.normalize import InvalidDomainError, normalize_domain
from recon.render import write_report

# Reports go next to this script, not the caller's cwd, so running from a
# parent repo doesn't scatter out/ folders outside the ignored path.
DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "out"
EXIT_BAD_INPUT = 2
EXIT_SOURCE_ERROR = 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="recon.py",
                                 description="Company recon by domain: business, financial and infosec info as an HTML report.")
    ap.add_argument("domain", help='e.g. example.com, www.example.com, or "https://www.example.com/path"')
    ap.add_argument("--contact", default=os.environ.get("RECON_CONTACT"),
                    help="contact info for the User-Agent (default: $RECON_CONTACT)")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR),
                    help="output directory (default: out/ next to recon.py)")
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
    path = write_report(result, args.out_dir)
    if result["wikidata_status"] == "not_found":
        print(f"No Wikidata record found for {domain}", file=sys.stderr)
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
