"""Run collectors and merge their output into one report dict.

Wikidata is required (it identifies the company). Every other source is
optional: if it's skipped, blocked, or fails, the report still renders and
the failure shows up in `warnings`.

Report shape (what render.py consumes):
{
  "domain": str, "found": bool, "generated_at": str,
  "sources": [{"name", "url", "retrieved_at"}], "warnings": [str],
  "business": {...wikidata record..., "size": {...}|None, "regulations": [...]} | None,
  "financials": {"public": bool, "traded_as": [...], "revenue", "operating_income",
                 "employees", "earnings"} | None,
  "other_matches": [...],
}
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import requests

from recon import regulations
from recon.collectors import CollectorError, edgar, wikidata

OPTIONAL_SOURCES = ("sec",)


def build_report(domain: str, contact: str | None = None, skip: set[str] | None = None,
                 session: requests.Session | None = None) -> dict[str, Any]:
    skip = skip or set()
    session = session or requests.Session()
    wd = wikidata.collect(domain, contact=contact, session=session)  # fatal on failure
    report = {
        "domain": domain, "found": wd["found"],
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": [wd["source"]], "warnings": [],
        "business": None, "financials": None,
        "other_matches": wd["other_matches"],
    }
    if not wd["found"]:
        return report

    rec = wd["record"]
    facts = rec.pop("facts", None) or {}
    public = rec["type"]["ownership"] == "Public"
    listings = facts.get("listings") or [{"exchange": e, "ticker": None}
                                         for e in rec["type"]["exchanges"]]

    sec = None
    if public and "sec" not in skip:
        us_ticker = next((l["ticker"] for l in listings
                          if l["ticker"] and regulations.US_EXCHANGE.search(l["exchange"])), None)
        if facts.get("cik") or us_ticker:
            try:
                res = edgar.collect(facts.get("cik"), ticker=us_ticker,
                                    contact=contact, session=session)
                report["sources"].append(res["source"])
                sec = res["financials"]
                if not res["cik"]:
                    report["warnings"].append("SEC EDGAR: no CIK found for this ticker.")
                elif not sec:
                    report["warnings"].append("SEC EDGAR: no usable XBRL financials.")
            except CollectorError as exc:
                report["warnings"].append(f"{exc} — using Wikidata figures only.")
    elif public and "sec" in skip:
        report["warnings"].append("SEC EDGAR skipped (--skip sec).")

    employees = facts.get("employees")
    if employees:
        employees = {**employees, "source": "Wikidata"}
    rec["size"] = ({"employees": employees["value"], "as_of": employees["as_of"],
                    "band": regulations.size_band(employees["value"])}
                   if employees else None)
    rec["regulations"] = regulations.assess(
        rec["industry"] + rec["type"]["instance_of"] + [rec.get("description") or ""],
        public=public, exchanges=[l["exchange"] for l in listings],
        sec_filer=bool(sec))
    report["business"] = rec

    def wd_money(key):
        v = facts.get(key)
        return {**v, "period": f"As of {v['as_of']}" if v["as_of"] else None,
                "source": "Wikidata"} if v else None

    sec = sec or {}
    report["financials"] = {
        "public": public,
        "traded_as": listings,
        "revenue": sec.get("revenue") or wd_money("revenue"),
        "operating_income": sec.get("operating_income") or wd_money("operating_income"),
        "employees": employees,
        "earnings": sec.get("earnings"),
    }
    return report
