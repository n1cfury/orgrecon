"""Run collectors and merge their output into one report dict.

Every source is optional. If one is skipped, blocked, or fails, the rest
of the report still renders and the failure shows up in `warnings`.
`all_failed` is set only when every attempted source failed (CLI exit 3).

Report shape (what render.py consumes):
{
  "domain", "generated_at", "sources": [{"name","url","retrieved_at"}], "warnings": [str],
  "found": bool,                          # Wikidata matched the domain
  "wikidata_status": "ok"|"not_found"|"error"|"skipped",
  "business": {...} | None, "financials": {...} | None, "other_matches": [...],
  "infosec": {
    "whois": {"status", "domain", "data", "note"},
    "dns":   {"status", "records", "email", "verification_tokens", "note"},
    "asn":   {"status", "asns", "unmapped", "truncated", "note"},
  },
  "all_failed": bool,
}
status values: "ok" | "unavailable" | "error" | "skipped"
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import requests

from recon import regulations
from recon.collectors import CollectorError, asn, dns, edgar, rdap, wikidata

OPTIONAL_SOURCES = ("wikidata", "sec", "rdap", "dns", "asn")


def build_report(domain: str, contact: str | None = None, skip: set[str] | None = None,
                 session: requests.Session | None = None) -> dict[str, Any]:
    skip = skip or set()
    session = session or requests.Session()
    report: dict[str, Any] = {
        "domain": domain,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": [], "warnings": [],
        "found": False, "wikidata_status": "skipped",
        "business": None, "financials": None, "other_matches": [],
        "infosec": None, "all_failed": False,
    }
    attempted = failed = 0

    # --- Business + financials (Wikidata, then SEC) -----------------------
    if "wikidata" not in skip:
        attempted += 1
        try:
            wd = wikidata.collect(domain, contact=contact, session=session)
            report["sources"].append(wd["source"])
            report["found"] = wd["found"]
            report["wikidata_status"] = "ok" if wd["found"] else "not_found"
            report["other_matches"] = wd["other_matches"]
            if wd["found"]:
                a, f = _business(report, wd["record"], contact, skip, session)
                attempted, failed = attempted + a, failed + f
        except CollectorError as exc:
            failed += 1
            report["wikidata_status"] = "error"
            report["warnings"].append(f"{exc} — business and financial sections unavailable.")

    # --- InfoSec centric (domain-keyed; runs regardless of Wikidata) ------
    a, f = _infosec(report, domain, contact, skip, session)
    attempted, failed = attempted + a, failed + f

    report["all_failed"] = attempted > 0 and failed == attempted
    return report


def _business(report: dict, rec: dict, contact, skip, session) -> tuple[int, int]:
    attempted = failed = 0
    facts = rec.pop("facts", None) or {}
    public = rec["type"]["ownership"] == "Public"
    listings = facts.get("listings") or [{"exchange": e, "ticker": None}
                                         for e in rec["type"]["exchanges"]]
    sec = None
    if public and "sec" not in skip:
        us_ticker = next((l["ticker"] for l in listings
                          if l["ticker"] and regulations.US_EXCHANGE.search(l["exchange"])), None)
        if facts.get("cik") or us_ticker:
            attempted += 1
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
                failed += 1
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
    return attempted, failed


def _infosec(report: dict, domain: str, contact, skip, session) -> tuple[int, int]:
    attempted = failed = 0
    whois = {"status": "skipped", "domain": domain, "data": None, "note": None}
    dns_out = {"status": "skipped", "records": None, "email": None,
               "verification_tokens": [], "note": None}
    asn_out = {"status": "skipped", "asns": [], "unmapped": [], "truncated": 0, "note": None}

    if "rdap" not in skip:
        attempted += 1
        try:
            res = rdap.collect(domain, contact=contact, session=session)
            report["sources"].append(res["source"])
            whois["domain"] = res["domain"]
            if res["whois"]:
                whois.update(status="ok", data=res["whois"])
            else:
                whois.update(status="unavailable", note=res.get("reason"))
        except CollectorError as exc:
            failed += 1
            whois.update(status="error", note=str(exc))
            report["warnings"].append(f"{exc} — registrar/WHOIS unavailable.")

    resolver = dns.Resolver(session, contact)
    ips: list[str] = []
    if "dns" not in skip:
        attempted += 1
        try:
            res = dns.collect(domain, resolver=resolver)
            report["sources"].append(res["source"])
            ips = res["ips"]
            dns_out.update(status="ok", records=res["records"], email=res["email"],
                           verification_tokens=res["verification_tokens"])
        except CollectorError as exc:
            failed += 1
            dns_out.update(status="error", note=str(exc))
            report["warnings"].append(f"{exc} — DNS records unavailable.")

    if "asn" not in skip:
        if dns_out["status"] != "ok":
            asn_out.update(status="unavailable", note="Needs DNS results to find IPs.")
        elif not ips:
            asn_out.update(status="unavailable", note="Domain has no A/AAAA records.")
        else:
            attempted += 1
            try:
                res = asn.collect(ips, resolver)
                report["sources"].append(res["source"])
                asn_out.update(status="ok", asns=res["asns"], unmapped=res["unmapped"],
                               truncated=res["truncated"])
            except CollectorError as exc:
                failed += 1
                asn_out.update(status="error", note=str(exc))
                report["warnings"].append(f"{exc} — ASN lookup unavailable.")

    report["infosec"] = {"whois": whois, "dns": dns_out, "asn": asn_out}
    return attempted, failed
