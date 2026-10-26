"""SEC EDGAR company profile, insiders, and headcount.

Used by edgar.collect. Everything here comes from mandatory SEC filings:
- submissions JSON: SIC industry code, business address, tickers,
  exchanges, filer category, state of incorporation, fiscal year end,
  and the recent-filings index.
- Forms 3/4 (insider ownership reports, structured XML): each reporting
  owner's officer title / director flag. This is the most consistent
  machine-readable source of current officers and directors.
- Headcount: XBRL dei:EntityNumberOfEmployees when a filer tags it (few
  do), else a pattern match in the latest 10-K text (the "Human Capital"
  section is required by Reg S-K Item 101). The matched sentence is kept
  so the report can show its evidence.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from typing import Any

import requests

from recon.collectors import CollectorError
from recon.http import get_text

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc}/{doc}"
COMPANY_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}"

MAX_INSIDER_DOCS = 25          # Form 3/4 XML documents fetched per run
INSIDER_WINDOW_DAYS = 548      # ~18 months: older filers may have left
MAX_XML_BYTES = 2 * 1024 * 1024

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# ------------------------------------------------------------- profile --

def parse_submissions(data: dict, cik: str) -> dict[str, Any]:
    addr = ((data.get("addresses") or {}).get("business") or {})
    city = (addr.get("city") or "").strip()
    region = (addr.get("stateOrCountryDescription") if _foreign(addr.get("stateOrCountry"))
              else addr.get("stateOrCountry")) or ""
    hq = ", ".join(p for p in (_title(city), region.strip()) if p) or None

    sic = str(data.get("sic") or "").strip()
    tickers = [t for t in data.get("tickers") or [] if isinstance(t, str)]
    exchanges = [e for e in data.get("exchanges") or [] if isinstance(e, str) or e is None]
    listings = []
    for i, t in enumerate(tickers):
        ex = exchanges[i] if i < len(exchanges) else None
        listings.append({"ticker": t, "exchange": ex or "OTC/unlisted"})

    return {
        "name": data.get("name"),
        "cik": cik,
        "sic": {"code": sic, "description": _title(data.get("sicDescription") or "")}
        if sic.isdigit() else None,
        "headquarters": hq,
        "listings": listings,
        "category": (data.get("category") or "").replace("<br>", ", ").strip() or None,
        "incorporated": (data.get("stateOfIncorporationDescription")
                         or data.get("stateOfIncorporation") or None),
        "fiscal_year_end": _fye(data.get("fiscalYearEnd")),
        "url": COMPANY_URL.format(cik=cik),
    }


def _foreign(code: Any) -> bool:
    # US states are 2 letters; EDGAR foreign codes look like "X0", "A1", "2M".
    return isinstance(code, str) and bool(re.match(r"^(?:[A-Z]\d|\d[A-Z])$", code))


def _title(s: str) -> str:
    s = s.strip()
    return s.title() if s.isupper() else s


def _fye(v: Any) -> str | None:
    if isinstance(v, str) and re.match(r"^\d{4}$", v):
        m, d = int(v[:2]), int(v[2:])
        if 1 <= m <= 12 and 1 <= d <= 31:
            return f"{_MONTHS[m - 1]} {d}"
    return None


def recent_filings(data: dict) -> list[dict]:
    """Columnar filings.recent -> list of dicts, newest first."""
    rec = ((data.get("filings") or {}).get("recent") or {})
    cols = ("accessionNumber", "form", "filingDate", "reportDate", "primaryDocument")
    arrays = [rec.get(c) or [] for c in cols]
    n = min((len(a) for a in arrays), default=0)
    rows = [dict(zip(cols, (a[i] for a in arrays))) for i in range(n)]
    items = rec.get("items") or []           # 8-K item numbers, e.g. "1.05,9.01"
    if len(items) >= n:
        for i, r in enumerate(rows):
            r["items"] = items[i] if isinstance(items[i], str) else ""
    return sorted(rows, key=lambda r: r.get("filingDate") or "", reverse=True)


def archive_url(cik: str, filing: dict, doc: str | None = None) -> str | None:
    acc = re.sub(r"[^0-9]", "", filing.get("accessionNumber") or "")
    doc = doc or filing.get("primaryDocument") or ""
    if not acc or not re.match(r"^[\w.\-/]+$", doc) or ".." in doc:
        return None
    return ARCHIVE_URL.format(cik_int=int(cik), acc=acc, doc=doc)


# ------------------------------------------------------------ insiders --

def insiders(cik: str, filings: list[dict], session: requests.Session, ua: str,
             today: date | None = None) -> tuple[list[dict], list[str]]:
    """Current officers/directors from recent Form 3/4 filings.

    Returns (people, notes). Individual document failures are tolerated.
    """
    today = today or datetime.now(timezone.utc).date()
    cutoff = (today - timedelta(days=INSIDER_WINDOW_DAYS)).isoformat()
    people: dict[str, dict] = {}
    seen_ciks: set[str] = set()
    fetched = failures = 0
    for f in filings:
        if fetched >= MAX_INSIDER_DOCS:
            break
        if f.get("form") not in ("3", "4", "3/A", "4/A"):
            continue
        if (f.get("filingDate") or "") < cutoff:
            break  # newest-first: everything after this is older
        url = archive_url(cik, f, _raw_xml_path(f.get("primaryDocument") or ""))
        if not url:
            continue
        fetched += 1
        try:
            doc = get_text(session, url, ua=ua, source="SEC Form 3/4", accept="application/xml")
        except CollectorError:
            failures += 1
            continue
        for p in parse_ownership_xml(doc, issuer_cik=cik):
            p["as_of"] = f.get("filingDate")
            key = name_key(p["name"])                 # newest filing wins
            if key not in people and not (p["owner_cik"] and p["owner_cik"] in seen_ciks):
                people[key] = p
                if p["owner_cik"]:
                    seen_ciks.add(p["owner_cik"])
    notes = []
    if failures:
        notes.append(f"SEC: {failures} of {fetched} insider filings could not be read.")
    return sort_people(list(people.values())), notes


def _raw_xml_path(doc: str) -> str:
    # submissions point at the XSL-rendered view: "xslF345X05/form4.xml".
    return doc.split("/", 1)[1] if doc.startswith("xsl") and "/" in doc else doc


def _flag(el: ET.Element | None, tag: str) -> bool:
    v = (el.findtext(tag) if el is not None else None) or ""
    return v.strip().lower() in ("1", "true")


def parse_ownership_xml(doc: str, issuer_cik: str) -> list[dict]:
    if len(doc) > MAX_XML_BYTES or "<!DOCTYPE" in doc[:2000].upper() or "<!ENTITY" in doc.upper():
        return []   # untrusted XML: no DTDs/entities, bounded size
    try:
        root = ET.fromstring(doc)
    except ET.ParseError:
        return []
    issuer = re.sub(r"\D", "", root.findtext("issuer/issuerCik") or "")
    if issuer and issuer.zfill(10) != issuer_cik:
        return []   # the company is the *owner* here, not the issuer
    out = []
    for ro in root.findall("reportingOwner"):
        rel = ro.find("reportingOwnerRelationship")
        is_officer, is_director = _flag(rel, "isOfficer"), _flag(rel, "isDirector")
        if not (is_officer or is_director):
            continue  # 10% holders etc. are usually funds, not people
        raw = (ro.findtext("reportingOwnerId/rptOwnerName") or "").strip()
        if not raw:
            continue
        title = _clean_title((rel.findtext("officerTitle") if rel is not None else "") or "")
        roles = []
        if is_officer:
            roles.append(title or "Officer")
        if is_director and not re.search(r"director|chair", title, re.I):
            roles.append("Director")
        out.append({
            "name": sec_name(raw),
            "role": ", ".join(roles),
            "owner_cik": re.sub(r"\D", "", ro.findtext("reportingOwnerId/rptOwnerCik") or "") or None,
            "is_officer": is_officer, "is_director": is_director,
            "source": "SEC Form 3/4",
        })
    return out


def name_key(name: str) -> str:
    """'Carol A. Chief' and 'Carol Chief' -> 'carol chief'."""
    parts = [p for p in re.sub(r"[^a-z ]", "", name.lower()).split() if len(p) > 1]
    return f"{parts[0]} {parts[-1]}" if len(parts) >= 2 else " ".join(parts)


_SUFFIXES = {"JR", "JR.", "SR", "SR.", "II", "III", "IV", "MD", "PHD", "PH.D."}


def sec_name(raw: str) -> str:
    """EDGAR stores insiders as 'LAST FIRST MIDDLE' -> 'First Middle Last'."""
    raw = re.sub(r"\s+", " ", raw.replace(",", " ")).strip()
    parts = raw.split(" ")
    suffix = []
    while len(parts) > 2 and parts[-1].upper() in _SUFFIXES:
        suffix.insert(0, parts.pop())
    if len(parts) >= 2:
        parts = parts[1:] + parts[:1]
    name = " ".join(parts + suffix)
    return _smart_title(name) if raw.isupper() or raw.islower() else name


def _smart_title(s: str) -> str:
    def fix(w: str) -> str:
        if w.upper() in ("II", "III", "IV"):
            return w.upper()
        t = w.capitalize()
        t = re.sub(r"^(Mc|O')([a-z])", lambda m: m.group(1) + m.group(2).upper(), t)
        return re.sub(r"-([a-z])", lambda m: "-" + m.group(1).upper(), t)
    return " ".join(fix(w) for w in s.split(" "))


_ABBR = {r"\bceo\b": "CEO", r"\bcfo\b": "CFO", r"\bcoo\b": "COO", r"\bcto\b": "CTO",
         r"\bciso\b": "CISO", r"\bcio\b": "CIO", r"\bevp\b": "EVP", r"\bsvp\b": "SVP",
         r"\bvp\b": "VP", r"\bgc\b": "GC"}


def _clean_title(t: str) -> str:
    t = html.unescape(re.sub(r"\s+", " ", t)).strip(" ,;")
    if t.isupper() or t.islower():
        t = t.title()
    for rx, rep in _ABBR.items():
        t = re.sub(rx, rep, t, flags=re.I)
    return t


def _rank(p: dict) -> tuple:
    r = p["role"].lower()
    if re.search(r"chief executive|\bceo\b", r):
        k = 0
    elif re.search(r"chief financial|\bcfo\b", r):
        k = 1
    elif re.search(r"\bchair", r):
        k = 2
    elif p.get("is_officer"):
        k = 3 if re.search(r"chief|president", r) else 4
    else:
        k = 5
    return (k, p["name"])


def sort_people(people: list[dict]) -> list[dict]:
    return sorted(people, key=_rank)


# ----------------------------------------------------------- headcount --

def headcount_from_xbrl(companyfacts: dict) -> dict | None:
    concept = ((companyfacts.get("facts") or {}).get("dei") or {}).get("EntityNumberOfEmployees")
    if not concept:
        return None
    best = None
    for unit_vals in (concept.get("units") or {}).values():
        for e in unit_vals:
            v = e.get("val")
            if isinstance(v, (int, float)) and v > 0 and (
                    best is None or (e.get("filed") or "") > (best.get("filed") or "")):
                best = e
    if not best:
        return None
    return {"value": int(best["val"]), "as_of": best.get("end"), "source": "SEC XBRL (dei)",
            "evidence": None}


_NUM = r"(\d{1,3}(?:,\d{3})+|\d{2,7})"
_PEOPLE = r"(?:employees|people|team members|associates|colleagues|personnel|staff|workers)"
_QUAL = r"(?:full[- ]time(?:\s+equivalent)?\s+|global\s+|total\s+|regular\s+|permanent\s+)?"
_NEAR = re.compile(_NUM + r"\s+" + _QUAL + _PEOPLE, re.I)
_STRICT = re.compile(
    r"(?:had|employ(?:ed|s)?|have|with|of)\s+(?:a total of\s+)?"
    r"(?:approximately|about|around|roughly|nearly|over|more than|in excess of)?\s*"
    + _NUM + r"\s+" + _QUAL + _PEOPLE, re.I)


def html_to_text(doc: str) -> str:
    doc = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", doc)
    doc = re.sub(r"(?s)<[^>]+>", " ", doc)
    return re.sub(r"\s+", " ", html.unescape(doc).replace("\xa0", " ")).strip()


def headcount_from_text(text: str) -> tuple[int, str] | None:
    """Find the headcount sentence. Prefer the Human Capital section."""
    candidates = []
    for m in re.finditer(r"human capital", text, re.I):
        window = text[m.end(): m.end() + 6000]
        hit = _NEAR.search(window)
        if hit:
            candidates.append((window, hit))
            break
    if not candidates:
        hit = _STRICT.search(text)
        if hit:
            candidates.append((text, hit))
    for src, hit in candidates:
        n = int(hit.group(1).replace(",", ""))
        if 1 <= n <= 5_000_000:
            a, b = max(0, hit.start() - 90), min(len(src), hit.end() + 40)
            snippet = src[a:b].strip()
            return n, ("…" if a else "") + snippet + ("…" if b < len(src) else "")
    return None


def headcount_from_10k(cik: str, filings: list[dict], session: requests.Session,
                       ua: str) -> dict | None:
    tenk = next((f for f in filings if f.get("form") in ("10-K", "10-K405", "10-KT")), None)
    if not tenk:
        return None
    url = archive_url(cik, tenk)
    if not url:
        return None
    text = html_to_text(get_text(session, url, ua=ua, source="SEC 10-K"))
    found = headcount_from_text(text)
    if not found:
        return None
    n, snippet = found
    return {"value": n, "as_of": tenk.get("reportDate") or tenk.get("filingDate"),
            "source": f"SEC 10-K ({tenk.get('filingDate')})", "evidence": snippet,
            "url": url}
