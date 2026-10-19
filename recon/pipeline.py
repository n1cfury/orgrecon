"""Run collectors and merge their output into one report dict.

Every source is optional. If one is skipped, blocked, or fails, the rest
of the report still renders and the failure shows up in `warnings`.
`all_failed` is set only when every attempted source failed (CLI exit 3).

Report shape (what render.py consumes):
{
  "domain", "generated_at", "mode": "full"|"light", "sources": [{"name","url","retrieved_at"}], "warnings": [str],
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

import re
from datetime import datetime, timezone
from typing import Any

import requests

from recon import regulations
from recon.collectors import (CollectorError, asn, dns, edgar, edgar_profile, rdap, wikidata,
                              wikipedia)

OPTIONAL_SOURCES = ("wikidata", "sec", "wikipedia", "rdap", "dns", "asn")


def build_report(domain: str, contact: str | None = None, skip: set[str] | None = None,
                 session: requests.Session | None = None, light: bool = False) -> dict[str, Any]:
    """light=True skips SEC EDGAR (~30 requests) and uses the Wikipedia
    infobox (1 request) for people, headcount, and financials instead."""
    skip = set(skip or ())
    if light:
        skip.add("sec")
    session = session or requests.Session()
    report: dict[str, Any] = {
        "domain": domain,
        "mode": "light" if light else "full",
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
                a, f = _business(report, wd["record"], contact, skip, session, light)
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


def _business(report: dict, rec: dict, contact, skip, session, light=False) -> tuple[int, int]:
    attempted = failed = 0
    facts = rec.pop("facts", None) or {}
    public = rec["type"]["ownership"] == "Public"
    listings = facts.get("listings") or [{"exchange": e, "ticker": None}
                                         for e in rec["type"]["exchanges"]]

    # SEC runs for anything with a CIK or a US ticker, even if Wikidata
    # didn't mark it public: the filing index is the better signal.
    sec: dict = {}
    us_ticker = next((l["ticker"] for l in listings
                      if l["ticker"] and regulations.US_EXCHANGE.search(l["exchange"])), None)
    if "sec" in skip:
        if public and not light:
            report["warnings"].append("SEC EDGAR skipped (--skip sec).")
    elif facts.get("cik") or us_ticker:
        attempted += 1
        try:
            sec = edgar.collect(facts.get("cik"), ticker=us_ticker, contact=contact,
                                session=session)
            report["sources"].append(sec["source"])
            report["warnings"] += sec["notes"]
            if not sec["cik"]:
                report["warnings"].append("SEC EDGAR: no CIK found for this ticker.")
        except CollectorError as exc:
            failed += 1
            report["warnings"].append(f"{exc} — using Wikidata data only.")

    prof = sec.get("profile")
    fin = sec.get("financials") or {}

    # Wikipedia infobox: the light-mode source, and the fallback wherever
    # SEC has nothing (non-US companies; foreign filers skip Forms 3/4 and
    # the 10-K). One request, so only made when something is missing.
    wp: dict = {}
    article = next((l["url"] for l in rec["links"] if l["label"].startswith("Wikipedia")), None)
    rev = fin.get("revenue")
    fresh_rev = rev and (rev.get("as_of") or "")[:4] >= str(datetime.now(timezone.utc).year - 2)
    if "wikipedia" not in skip and article and not (
            fresh_rev and sec.get("officers") and sec.get("headcount")):
        attempted += 1
        try:
            res = wikipedia.collect(article, contact=contact, session=session)
            report["sources"].append(res["source"])
            wp = res["infobox"] or {}
        except CollectorError as exc:
            failed += 1
            report["warnings"].append(f"{exc} — Wikipedia fallback unavailable.")

    if wp.get("type") == "Public" and not public:
        public = True
        rec["type"]["ownership"] = "Public"
    elif wp.get("type") == "Private" and not public:
        rec["type"]["ownership"] = "Private"
    if wp.get("listings") and not (prof and prof["listings"]):
        listings = _merge_wp_listings(wp["listings"], listings)
    rec["headquarters_source"] = "Wikidata" if rec["headquarters"] else None
    if wp.get("headquarters"):
        rec["headquarters"] = [wp["headquarters"]]     # fuller than Wikidata's city
        rec["headquarters_source"] = "Wikipedia"
    seen_ind = {i.lower() for i in rec["industry"]}
    rec["industry"] += [i for i in wp.get("industry") or [] if i.lower() not in seen_ind]
    rec["founded"] = rec["founded"] or wp.get("founded")
    if prof:
        if prof["listings"]:
            public = True
            rec["type"]["ownership"] = "Public"
            listings = _merge_listings(prof["listings"], listings)
        if prof["headquarters"]:
            rec["headquarters"] = [prof["headquarters"]]
            rec["headquarters_source"] = "SEC filing"
        rec["sic"] = prof["sic"]
        rec["sec"] = {k: prof[k] for k in ("cik", "category", "incorporated",
                                           "fiscal_year_end", "url")}
    else:
        rec["sic"] = None
        rec["sec"] = None
    wp_people = [{"name": p["name"], "role": p["role"] or "Key person", "source": "Wikipedia"}
                 for p in wp.get("key_people") or []]
    wp_people += [{"name": n, "role": "Founder", "source": "Wikipedia"}
                  for n in wp.get("founders") or []]
    current = sec.get("officers") or [p for p in wp_people if p["role"] != "Founder"]
    people = _merge_people(current, rec["key_people"])
    rec["key_people"] = _merge_people(people, [p for p in wp_people if p["role"] == "Founder"],
                                      default_source="Wikipedia")

    wd_emp = facts.get("employees")
    employees = sec.get("headcount") or _newest(
        {**wp["employees"], "source": "Wikipedia", "evidence": None,
         "url": article} if wp.get("employees") else None,
        {"value": wd_emp["value"], "as_of": wd_emp["as_of"], "source": "Wikidata",
         "evidence": None} if wd_emp else None)
    rec["size"] = ({"employees": employees["value"], "as_of": employees["as_of"],
                    "band": regulations.size_band(employees["value"]),
                    "source": employees["source"], "evidence": employees.get("evidence"),
                    "url": employees.get("url")} if employees else None)
    rec["people_note"] = ("Officers and directors from SEC Forms 3/4 filed in the last "
                          "18 months; founders from Wikidata." if sec.get("officers")
                          else "Key people from the Wikipedia infobox; check the article for "
                               "recent changes." if wp.get("key_people") else None)
    rec["regulations"] = regulations.assess(
        rec["industry"] + rec["type"]["instance_of"] + [rec.get("description") or ""]
        + (wp.get("products") or []),
        public=public, exchanges=[l["exchange"] for l in listings],
        sec_filer=bool(prof and prof["listings"]), sic=rec["sic"])
    report["business"] = rec

    def wd_money(key):
        v = facts.get(key)
        return {**v, "period": f"As of {v['as_of']}" if v["as_of"] else None,
                "source": "Wikidata"} if v else None

    def wp_money(key):
        v = wp.get(key)
        return {**v, "period": f"Fiscal year {v['as_of']}" if v["as_of"] else None,
                "source": "Wikipedia"} if v else None

    report["financials"] = {
        "public": public,
        "traded_as": listings,
        # SEC wins ties, but some foreign filers' XBRL stops years back.
        "revenue": _newest(fin.get("revenue"), wp_money("revenue"), wd_money("revenue")),
        "operating_income": _newest(fin.get("operating_income"), wp_money("operating_income"),
                                    wd_money("operating_income")),
        "employees": employees,
        "earnings": fin.get("earnings") or _annual_earnings(wp.get("net_income")),
    }
    return attempted, failed


def _newest(*candidates: dict | None) -> dict | None:
    """Latest as_of year wins; ties go to the earlier candidate."""
    best = None
    for c in candidates:
        if c and (best is None or (c.get("as_of") or "")[:4] > (best.get("as_of") or "")[:4]):
            best = c
    return best


def _annual_earnings(ni: dict | None) -> dict | None:
    """Wikipedia net income + its YoY arrow, shaped like SEC's quarterly trend."""
    if not ni:
        return None
    label = f"Fiscal year {ni['as_of']}" if ni["as_of"] else "Latest fiscal year"
    return {"metric": "Net income", "kind": "annual", "currency": ni["currency"],
            "latest": {"label": label, "value": ni["value"], "derived": False},
            "previous": None, "trend": ni["trend"], "source": "Wikipedia"}


def _merge_wp_listings(wp_listings: list[dict], wd_listings: list[dict]) -> list[dict]:
    """Wikipedia's tickers first; keep Wikidata listings on other exchanges."""
    out = list(wp_listings)
    have = {l["exchange"].lower() for l in out}
    tickers = {l["ticker"].split()[0].upper() for l in out}
    out += [l for l in wd_listings if (l.get("exchange") or "").lower() not in have
            and (l.get("ticker") or "").upper() not in tickers]
    return out


def _merge_listings(sec_listings: list[dict], wd_listings: list[dict]) -> list[dict]:
    """SEC tickers first (current); add Wikidata listings for other exchanges."""
    out = list(sec_listings)
    seen = {l["ticker"].upper() for l in out if l.get("ticker")}
    for l in wd_listings:
        if l.get("ticker") and l["ticker"].upper() in seen:
            continue
        if not regulations.US_EXCHANGE.search(l.get("exchange") or ""):
            out.append(l)       # e.g. a foreign secondary listing
    return out


def _merge_people(sec_people: list[dict], wd_people: list[dict],
                  default_source: str = "Wikidata") -> list[dict]:
    """SEC insiders (or Wikipedia's key people) are current; keep Wikidata
    founders (and anyone else) they don't list, tagging each person's source."""
    out = [{"name": p["name"], "role": p["role"], "url": p.get("url"),
            "source": p["source"], "as_of": p.get("as_of")} for p in sec_people]
    keys = {edgar_profile.name_key(p["name"]): p for p in out}
    for p in wd_people:
        k = edgar_profile.name_key(p["name"])
        if k in keys:
            hit = keys[k]
            hit["url"] = hit["url"] or p.get("url")
            if "Founder" in p["role"] and "Founder" not in hit["role"]:
                hit["role"] += ", Founder"
            continue
        if sec_people and re.search(r"\b(CEO|Chair)\b", p["role"]) and "Founder" not in p["role"]:
            continue    # SEC has current officers; Wikidata CEO/chair may be stale
        out.append({**p, "url": p.get("url"), "source": p.get("source") or default_source})
    return out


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
