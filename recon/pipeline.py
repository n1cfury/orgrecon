"""Run collectors and merge their output into one report dict.

Every source is optional. If one is skipped, blocked, or fails, the rest
of the report still renders and the failure shows up in `warnings`.
`all_failed` is set only when every attempted source failed (CLI exit 3).

Report shape (what render.py consumes):
{
  "domain", "generated_at", "mode": "full"|"light", "sources": [{"name","url","retrieved_at"}], "warnings": [str],
  "found": bool,                          # Wikidata matched the domain
  "wikidata_status": "ok"|"not_found"|"error"|"skipped",
  "business": {...} | None,              # business["origin"]: "wikidata" | "website"
  "financials": {...} | None, "other_matches": [...],
  "infosec": {
    "whois": {"status", "domain", "data", "note"},
    "dns":   {"status", "records", "email", "verification_tokens", "note"},
    "asn":   {"status", "asns", "unmapped", "truncated", "note"},
    "emails": {"status", "emails", "owners", "pattern", "total", "snapshot", "note"},
    "breach": {"status": red|yellow|green|unknown, "label", "events", "checked", ...},
  },
  "press": {"status", "shown": [{"title","url","date","source"}], "origin", "newsroom", "captured", ...},
  "leadership": {"status": red|yellow|green|unknown|skipped, "when", "events", "checked", ...},
  "active": bool,                          # --active: the company's live site was read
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
from recon.collectors import (CollectorError, asn, breach, competitors, dns, edgar, edgar_profile,
                              leadership, press, rdap, wayback, wikidata, wikipedia)
from recon.http import user_agent

OPTIONAL_SOURCES = ("wikidata", "sec", "wikipedia", "competitors", "wayback", "press",
                    "leadership", "breach", "rdap", "dns", "asn")
STALE_SNAPSHOT_DAYS = 730


def build_report(domain: str, contact: str | None = None, skip: set[str] | None = None,
                 session: requests.Session | None = None, light: bool = False,
                 active: bool = False) -> dict[str, Any]:
    """light=True skips SEC EDGAR (~30 requests) and uses the Wikipedia
    infobox (1 request) for people, headcount, and financials instead.
    active=True reads the company's live newsroom for press releases; it is
    the only option that contacts the company's own servers."""
    skip = set(skip or ())
    user_skipped_sec = "sec" in skip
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
        "infosec": None, "press": None, "leadership": None, "active": active,
        "all_failed": False,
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

    # --- Company website, from the Wayback Machine (passive) -------------
    # The only business source for small private companies that Wikidata
    # doesn't know; for the rest it fills gaps (HQ, phone) and supplies
    # the public email list for the InfoSec section.
    web: dict = {}
    if "wayback" not in skip:
        attempted += 1
        try:
            web = wayback.collect(domain, contact=contact, session=session)
            report["sources"].append(web["source"])
        except CollectorError as exc:
            failed += 1
            report["warnings"].append(f"{exc} — archived website unavailable.")
    site, snap = web.get("site"), web.get("snapshot")
    if site and snap:
        if report["business"]:
            _fill_from_site(report["business"], site, snap)
        elif site.get("name"):
            report["business"], report["financials"] = _business_from_site(site, snap)
        if (report["business"] or {}).get("origin") == "website" and \
                _snapshot_age_days(snap) > STALE_SNAPSHOT_DAYS:
            report["warnings"].append(f"Wayback Machine: newest homepage capture is from "
                                      f"{snap['date']}; website details may be out of date.")

    ctx = report.pop("_breach_ctx", None) or {}
    if site and site.get("jsonld"):      # a <title> tagline isn't a name to search on
        ctx.setdefault("names", []).extend([site.get("name"), site.get("alternate_name")])

    # --- Press releases, then leadership changes (8-K 5.02 + releases) ----
    names = _company_names(report, ctx, domain)
    a, f = _press(report, domain, names, web, active, contact, skip, session)
    attempted, failed = attempted + a, failed + f
    a, f = _leadership(report, domain, names, ctx.get("cik"), contact, skip, session,
                       use_sec=not user_skipped_sec, sec_index=ctx.get("sec_filings"))
    attempted, failed = attempted + a, failed + f

    # --- Breach history (HIBP by domain, CA AG by name, SEC by CIK) ------
    a, f, breach_out = _breach(report, domain, ctx, contact, skip, session,
                               sec_search=light and not user_skipped_sec)
    attempted, failed = attempted + a, failed + f

    # --- InfoSec centric (domain-keyed; runs regardless of Wikidata) ------
    a, f = _infosec(report, domain, contact, skip, session)
    attempted, failed = attempted + a, failed + f
    report["infosec"]["emails"] = _emails_block(web, "wayback" in skip)
    report["infosec"]["breach"] = breach_out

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
    rec["competitors"], a, f = _competitors(report, rec, contact, skip, session)
    attempted, failed = attempted + a, failed + f
    rec["origin"] = "wikidata"
    report["business"] = rec
    report["_breach_ctx"] = {
        "cik": sec.get("cik") or facts.get("cik"),
        "sec_events": sec.get("cyber_events"),          # None = SEC not read
        "sec_filings": sec.get("filings"),
        "names": [rec["name"], rec.get("alternate_name"), (prof or {}).get("name"),
                  wp.get("legal_name")],
    }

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


def _competitors(report: dict, rec: dict, contact, skip, session) -> tuple[dict, int, int]:
    """Same-industry companies from Wikidata: (block, attempted, failed)."""
    industries = rec.get("industry_ids") or {}
    block = {"status": "ok", "companies": [], "basis": list(industries.values()), "note": None}
    if "competitors" in skip:
        return {**block, "status": "skipped"}, 0, 0
    if not industries:
        return {**block, "status": "unavailable",
                "note": "Wikidata lists no industry for this company"}, 0, 0
    try:
        res = competitors.collect(rec["id"], industries, contact=contact, session=session)
    except CollectorError as exc:
        report["warnings"].append(f"{exc} — potential competitors unavailable.")
        return {**block, "status": "error", "note": str(exc)}, 1, 1
    report["sources"].append(res["source"])
    block["companies"] = res["competitors"]
    return block, 1, 0


def _company_names(report: dict, ctx: dict, domain: str) -> list[str]:
    """Names a company's own press releases would lead with: the brand from
    the domain ("verizon") plus the names already found. Empty when nothing
    identified the company, so a bare domain word isn't searched on its own."""
    found = [n for n in ctx.get("names") or [] if n]
    if not report["business"] or not found:
        return []
    out, seen = [], set()
    for n in [wikidata.search_term(domain), *found]:
        k = breach.norm_name(n)
        if k and k not in seen:
            seen.add(k)
            out.append(n)
    return out


def _press(report: dict, domain: str, names: list[str], web: dict, active: bool,
           contact, skip, session) -> tuple[int, int]:
    if "press" in skip:
        report["press"] = {"status": "skipped", "shown": [], "items": []}
        return 0, 0
    home = {"html": web.get("page"), "url": web.get("page_url")} if web.get("page") else None
    res = press.collect(domain, names, home=home, active=active, contact=contact,
                        session=session)
    report["sources"] += res["sources"]
    report["warnings"] += [f"{n} — press releases incomplete." for n in res["notes"]]
    tried = bool(res["sources"] or res["notes"])
    report["press"] = {**res, "status": "ok" if res["shown"] else "none" if tried else
                       "unavailable", "names": names}
    return (1, 1) if res["notes"] and not res["sources"] else (int(tried), 0)


def _leadership(report: dict, domain: str, names: list[str], cik: str | None, contact,
                skip, session, use_sec: bool, sec_index: list | None = None) -> tuple[int, int]:
    if "leadership" in skip:
        report["leadership"] = {"status": "skipped", "when": "skipped", "events": [],
                                "checked": []}
        return 0, 0
    attempted = failed = 0
    events: list[dict] = []
    checked: list[str] = []
    notes: list[str] = []
    if cik and use_sec:
        attempted += 1
        try:
            ev, notes = leadership.sec_changes(cik, contact, session, index=sec_index)
            events += ev
            checked.append(leadership.SEC_SOURCE)
            report["sources"].append(leadership.source())
        except CollectorError as exc:
            failed += 1
            report["warnings"].append(f"{exc} — leadership changes from SEC unavailable.")
    releases = list((report["press"] or {}).get("items") or [])
    if names:
        attempted += 1
        try:
            releases += press.google_news(names, domain, session, user_agent(contact),
                                          terms=leadership.GOOGLE_TERMS)
        except CollectorError as exc:
            failed += 1
            report["warnings"].append(f"{exc} — leadership press releases unavailable.")
    if releases:                     # the company's releases are covered: absence means something
        checked.append("Press releases")
    events += leadership.from_releases(releases)
    report["leadership"] = {**leadership.assess(events, checked), "notes": notes}
    return attempted, failed


def _humanize(schema_type: str) -> str:
    """"LegalService" -> "Legal Service"."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", schema_type)


_GENERIC_TYPES = {"Organization", "LocalBusiness", "Corporation", "Thing", "OnlineBusiness"}
_WEB_SOURCE = "Company website (archived)"


def _breach(report: dict, domain: str, ctx: dict, contact, skip, session,
            sec_search: bool) -> tuple[int, int, dict]:
    """Run the breach sources that apply and combine them (breach.assess)."""
    if "breach" in skip:
        return 0, 0, {"status": "skipped", "label": "Breach check skipped", "events": [],
                      "checked": []}
    attempted = failed = 0
    events: list[dict] = []
    checked: list[str] = []
    names, seen = [], set()
    for n in ctx.get("names") or []:
        k = breach.norm_name(n)
        if k and k not in seen:          # "Dexcom, Inc." and "DEXCOM INC" are one name
            seen.add(k)
            names.append(n)

    def run(label, url, fn):
        nonlocal attempted, failed
        attempted += 1
        try:
            events.extend(fn())
            checked.append(label)
            report["sources"].append(breach.source(label, url))
        except CollectorError as exc:
            failed += 1
            report["warnings"].append(f"{exc} — breach check incomplete.")

    run("Have I Been Pwned", breach.HIBP_URL, lambda: breach.hibp(domain, contact, session))
    if names:
        run("California AG breach list", breach.CA_AG_PAGE,
            lambda: breach.ca_ag(names, contact, session))
    cik = ctx.get("cik")
    if ctx.get("sec_events") is not None:
        events.extend(ctx["sec_events"])                # read with the filing index
        checked.append("SEC 8-K Item 1.05")
    elif cik and sec_search:
        run("SEC 8-K Item 1.05", breach.EFTS_URL, lambda: breach.sec_search(cik, contact, session))
    out = breach.assess(events, checked)
    out["names"] = names
    return attempted, failed, out


def _snapshot_age_days(snap: dict) -> int:
    try:
        taken = datetime.strptime(snap["timestamp"][:8], "%Y%m%d").replace(tzinfo=timezone.utc)
    except (KeyError, ValueError):
        return 0
    return (datetime.now(timezone.utc) - taken).days


def _site_links(site: dict, snap: dict) -> list[dict]:
    links = [{"label": f"Archived homepage ({snap['date']})", "url": snap["url"]}]
    for u in site.get("same_as") or []:
        host = re.sub(r"^www\.", "", u.split("/")[2]) if u.count("/") >= 2 else u
        links.append({"label": host, "url": u})
    return links


def _contact(site: dict) -> dict | None:
    c = {"phone": site.get("telephone"), "email": site.get("email"),
         "area_served": site.get("area_served")}
    return c if any(c.values()) else None


def _business_from_site(site: dict, snap: dict) -> tuple[dict, dict]:
    """Business card for a company Wikidata doesn't know, from its own
    homepage's schema.org markup and meta tags."""
    types = [_humanize(t) for t in site.get("types") or []]
    specific = [_humanize(t) for t in site.get("types") or [] if t not in _GENERIC_TYPES]
    people = [{"name": n, "role": "Founder", "url": None, "source": _WEB_SOURCE}
              for n in site.get("founders") or []]
    people += [{"name": p["name"], "role": p["role"] or "Staff", "url": None,
                "source": _WEB_SOURCE} for p in site.get("people") or []
               if p["name"] not in {x["name"] for x in people}]
    emp = site.get("employees")
    rec = {
        "id": None, "origin": "website", "snapshot": snap,
        "name": site["name"],
        "alternate_name": site.get("alternate_name") if site.get("alternate_name") != site["name"]
        else None,
        "description": site.get("description"),
        "type": {"ownership": "Private/Unknown", "instance_of": types, "exchanges": []},
        "industry": specific,
        "founded": site.get("founded"),
        "headquarters": [site["address"]] if site.get("address") else [],
        "headquarters_source": _WEB_SOURCE if site.get("address") else None,
        "key_people": people,
        "people_note": ("Named in the website's structured data." if people else None),
        "links": _site_links(site, snap),
        "sic": None, "sec": None,
        "size": ({"employees": emp, "as_of": snap["date"], "band": regulations.size_band(emp),
                  "source": _WEB_SOURCE, "evidence": None, "url": snap["url"]} if emp else None),
        "contact": _contact(site),
        "services": site.get("services") or [],
        "competitors": {"status": "unavailable", "companies": [], "basis": [],
                        "note": "No Wikidata record, so no industry to match on"},
    }
    # Types only: marketing copy ("title insurance litigation") misfires.
    rec["regulations"] = regulations.assess(types, public=False, exchanges=[], sec_filer=False)
    financials = {"public": False, "traded_as": [], "revenue": None, "operating_income": None,
                  "employees": None, "earnings": None}
    return rec, financials


def _fill_from_site(rec: dict, site: dict, snap: dict) -> None:
    """Wikidata found the company: the website only fills gaps."""
    rec["contact"] = _contact(site)
    rec["services"] = site.get("services") or []
    if not rec["headquarters"] and site.get("address"):
        rec["headquarters"] = [site["address"]]
        rec["headquarters_source"] = _WEB_SOURCE
    rec["founded"] = rec["founded"] or site.get("founded")
    if not rec.get("description"):
        rec["description"] = site.get("description")
    rec["links"].append({"label": f"Archived homepage ({snap['date']})", "url": snap["url"]})


def _emails_block(web: dict, skipped: bool) -> dict:
    out = {"status": "skipped" if skipped else "unavailable", "emails": [], "owners": {},
           "pattern": None, "total": 0, "snapshot": web.get("snapshot"), "note": None}
    site = web.get("site")
    if skipped:
        return out
    if not web:
        out.update(status="error", note="Wayback Machine unreachable.")
    elif not site:
        out["note"] = "No archived copy of the homepage."
    elif not site["emails"]:
        out["note"] = "No addresses on this domain in the archived homepage."
    else:
        out.update(status="ok", emails=site["emails"], owners=site["email_owners"],
                   pattern=site["email_pattern"], total=site["email_total"])
    return out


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
