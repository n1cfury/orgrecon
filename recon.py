#!/usr/bin/env python3
"""company-recon: domain -> Wikidata company info -> standalone HTML report.

Usage: python recon.py dell.com [--contact you@example.com] [--out-dir out]
"""
from __future__ import annotations

import argparse
import os
import sys

from recon.collectors import CollectorError
from recon.collectors import wikidata
from recon.normalize import InvalidDomainError, normalize_domain
from recon.render import write_report

EXIT_BAD_INPUT = 2
EXIT_SOURCE_ERROR = 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="recon.py",
                                 description="Look up a company by domain on Wikidata and write an HTML report.")
    ap.add_argument("domain", help='e.g. dell.com, www.dell.com, or "https://www.dell.com/en-us"')
    ap.add_argument("--contact", default=os.environ.get("RECON_CONTACT"),
                    help="contact info for the User-Agent (default: $RECON_CONTACT)")
    ap.add_argument("--out-dir", default="out", help="output directory (default: out)")
    args = ap.parse_args(argv)

    try:
        domain = normalize_domain(args.domain)
    except InvalidDomainError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_BAD_INPUT

    try:
        result = wikidata.collect(domain, contact=args.contact)
    except CollectorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SOURCE_ERROR

    path = write_report(result, args.out_dir)
    if not result["found"]:
        print(f"No Wikidata record found for {domain}", file=sys.stderr)
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
