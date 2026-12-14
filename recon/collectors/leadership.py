"""Leadership changes: SEC 8-K Item 5.02 filings and press-release headlines.

- SEC (public companies): one EDGAR full-text search request lists every
  8-K of the last WINDOW_YEARS with its item numbers. Item 5.02 covers
  director and officer departures and appointments, but also executive
  pay arrangements, so the newest MAX_DOCS 5.02 filings are read and kept
  only if their Item 5.02 text names an appointment, election,
  resignation, retirement or departure. 8-K/A amendments are skipped:
  they almost always add committee assignments to an earlier filing.
- Press releases: headlines (from press.collect and one extra Google News
  query for leadership terms) that pair a change verb with a role, e.g.
  "Dexcom Appoints Glenn Boehnlein to Board of Directors".

Status of the newest change (see assess):
  red     within the last RECENT_DAYS
  yellow  within WINDOW_YEARS
  green   none within WINDOW_YEARS, though a source was checked
  unknown no source could be checked (no SEC filings, no press releases)
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import requests

from recon.collectors import CollectorError
from recon.collectors.breach import EFTS_URL
from recon.collectors.edgar_profile import ARCHIVE_URL, html_to_text
from recon.http import get_json, get_text, user_agent

RECENT_DAYS = 365
WINDOW_YEARS = 3
MAX_DOCS = 8              # 5.02 filings read (newest first)
SHOW = 3                  # changes listed in the report
SEC_SOURCE = "SEC 8-K Item 5.02"

# Search terms for the extra Google News query.
GOOGLE_TERMS = ('appoints OR names OR "named" OR resigns OR retires OR "steps down" '
                'OR promotes OR successor OR "new CEO"')

_VERB = re.compile(
    r"\b(appoint(?:s|ed|ment)?|elect(?:s|ed|ion)?|resign(?:s|ed|ation)?|retire(?:s|d|ment)?|"
    r"depart(?:s|ed|ure)|step(?:s|ped)? down|terminat(?:ed|ion)|succeed(?:s|ed)?|successor|"
    r"name[sd]?|hire[sd]?|promot(?:es|ed|ion)|join(?:s|ed)|welcomes?|"
    r"(?:will )?not (?:to )?stand for re-?election|separat(?:es|ed|ion) from|"
    r"leadership transition)\b", re.I)
_ROLE = re.compile(
    r"\b(CEO|CFO|COO|CTO|CIO|CISO|CMO|CRO|CHRO|CLO|Chief|President|Chair(?:man|woman|person)?|"
    r"Board|Directors?|Officer|Executive|General Counsel|Treasurer|Controller|Head of|"
    r"(?:Senior |Executive )?Vice President|SVP|EVP)\b")
# The Item 5.02 caption names every verb; strip it before classifying.
_CAPTION = re.compile(
    r"Departure of Directors or (?:Certain )?Officers;?\s*Election of Directors;?\s*"
    r"Appointment of (?:Certain )?Officers;?\s*(?:and\s*)?Compensatory Arrangements of "
    r"(?:Certain )?Officers\.?", re.I)
# Verbs that state a change outright; the rest of _VERB ("named", "joins",
# "transition") only count when no sentence has one of these.
_STRONG = re.compile(
    r"\b(appoint(?:s|ed)?|elect(?:s|ed)?|resign(?:s|ed|ation)?|retire(?:s|d|ment)?|"
    r"depart(?:s|ed|ure)|step(?:s|ped)? down|terminat(?:ed|ion)|succeed(?:s|ed)?|"
    r"promot(?:es|ed|ion)|not (?:to )?stand for re-?election)\b", re.I)
# A sentence about a contract or pay counts only with one of these: pay
# agreements mention "termination" and "successor" routinely.
_PAYISH = re.compile(r"\b(entered into|amend\w*|agreement|award|salary|bonus|severance|"
                     r"compensation|equity|grant(?:ed)?|incentive)\b", re.I)
_CORE = re.compile(
    r"\b(appoint(?:s|ed)?|elect(?:s|ed)?|resign(?:s|ed|ation)?|retire(?:s|d|ment)?|"
    r"depart(?:s|ed|ure)|step(?:s|ped)? down|promot(?:es|ed|ion)|"
    r"not (?:to )?stand for re-?election)\b", re.I)
# Periods that don't end a sentence: titles, company suffixes, initials.
_ABBREV = re.compile(r"\b(Mr|Ms|Mrs|Dr|Jr|Sr|Inc|Corp|Co|Ltd|No|St|U\.S|[A-Z])\.")
# Pay language that would otherwise pass as "named" + "Executive".
_PAY_TERMS = re.compile(r"\bnamed executive officers?\b|\bNEOs?\b", re.I)
_SECTION = re.compile(r"Item\s*5\.02\.?(.*?)(?=Item\s*\d\.\d\d\b|SIGNATURES?\b|$)", re.I | re.S)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _window_start(today: date) -> date:
    try:
        return today.replace(year=today.year - WINDOW_YEARS)
    except ValueError:                        # Feb 29
        return today.replace(year=today.year - WINDOW_YEARS, day=28)


# --------------------------------------------------------------- SEC --

def sec_filings(cik: str, session: requests.Session, ua: str, today: date) -> list[dict]:
    """8-K (not 8-K/A) filings with Item 5.02 in the window, newest first."""
    data = get_json(session, EFTS_URL, ua=ua, source="SEC full-text search", params={
        "forms": "8-K", "ciks": cik.zfill(10), "dateRange": "custom",
        "startdt": _window_start(today).isoformat(), "enddt": today.isoformat()})
    out = []
    for h in ((data.get("hits") or {}).get("hits") or []) if isinstance(data, dict) else []:
        s = h.get("_source") or {}
        if s.get("form") != "8-K" or "5.02" not in (s.get("items") or []):
            continue
        adsh, _, doc = str(h.get("_id") or "").partition(":")
        acc = re.sub(r"\D", "", adsh)
        if not acc or not re.fullmatch(r"[\w.\-]+", doc) or ".." in doc:
            continue
        filed = str(s.get("file_date") or "")[:10]
        out.append({"date": filed, "url": ARCHIVE_URL.format(cik_int=int(cik), acc=acc, doc=doc)})
    return sorted(out, key=lambda f: f["date"], reverse=True)


def from_index(cik: str, filings: list[dict], today: date) -> list[dict] | None:
    """The same list from the submissions index the full run already has.
    None when the index doesn't reach back WINDOW_YEARS (big filers list
    only their newest ~1,000 filings), so the caller searches instead."""
    start = _window_start(today).isoformat()
    dates = [str(f.get("filingDate") or "") for f in filings if f.get("filingDate")]
    if not dates or (len(filings) >= 1000 and min(dates) > start):
        return None
    out = []
    for f in filings:
        doc, acc = str(f.get("primaryDocument") or ""), re.sub(r"\D", "", str(f.get("accessionNumber") or ""))
        if (f.get("form") != "8-K" or "5.02" not in str(f.get("items") or "")
                or str(f.get("filingDate") or "") < start or not acc
                or not re.fullmatch(r"[\w.\-]+", doc) or ".." in doc):
            continue
        out.append({"date": f["filingDate"], "url": ARCHIVE_URL.format(cik_int=int(cik), acc=acc, doc=doc)})
    return sorted(out, key=lambda f: f["date"], reverse=True)


def summarize_502(text: str) -> str | None:
    """The leadership sentence of an 8-K's Item 5.02, or None when the item
    only covers pay arrangements."""
    m = _SECTION.search(text)
    body = _PAY_TERMS.sub("pay group", _CAPTION.sub(" ", m.group(1) if m else text))
    body = _ABBREV.sub(lambda m: m.group(1) + "\x00", body)
    sentences = [" ".join(x.replace("\x00", ".").split())
                 for x in re.split(r"(?<=[.;])\s+(?=[A-Z(“\"])", body)]
    for verb in (_STRONG, _VERB):
        for s in sentences:
            if (verb.search(s) and _ROLE.search(s) and not re.search(r"\bnot yet been\b", s)
                    and (not _PAYISH.search(s) or _CORE.search(s))):
                return s if len(s) <= 240 else s[:237].rsplit(" ", 1)[0] + "…"
    return None


def sec_changes(cik: str, contact: str | None, session: requests.Session,
                index: list[dict] | None = None,
                today: date | None = None) -> tuple[list[dict], list[str]]:
    """Leadership changes from 5.02 filings: (events, notes). index: the
    submissions filing list, when the run already fetched it."""
    today = today or datetime.now(timezone.utc).date()
    ua = user_agent(contact)
    filings = from_index(cik, index, today) if index else None
    if filings is None:
        filings = sec_filings(cik, session, ua, today)
    events, notes, failed = [], [], 0
    for f in filings[:MAX_DOCS]:
        try:
            summary = summarize_502(html_to_text(get_text(session, f["url"], ua=ua,
                                                          source="SEC 8-K")))
        except CollectorError:
            failed += 1
            summary = "Item 5.02 filing (text could not be read)"
        if summary:
            events.append({"date": f["date"], "summary": summary, "source": SEC_SOURCE,
                           "url": f["url"]})
    if failed:
        notes.append(f"SEC: {failed} Item 5.02 filing(s) could not be read; listed unchecked.")
    if len(filings) > MAX_DOCS:
        notes.append(f"SEC: {len(filings) - MAX_DOCS} older Item 5.02 filing(s) not read.")
    return events, notes


# ---------------------------------------------------- press releases --

def from_releases(items: list[dict]) -> list[dict]:
    """Release headlines that pair a change verb with a role."""
    out = []
    for i in items:
        t = i.get("title") or ""
        if i.get("date") and _VERB.search(t) and _ROLE.search(t):
            out.append({"date": i["date"], "summary": t,
                        "source": f"Press release ({i.get('source') or 'web'})", "url": i.get("url")})
    return out


# ------------------------------------------------------------ status --

def _month(iso: str) -> str:
    return datetime.strptime(iso[:7], "%Y-%m").strftime("%b %Y")


def assess(events: list[dict], checked: list[str], today: date | None = None) -> dict[str, Any]:
    today = today or datetime.now(timezone.utc).date()
    seen, uniq = set(), []
    for e in sorted(events, key=lambda e: e["date"], reverse=True):
        k = (e["date"][:7], e["summary"][:60].lower())
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    start = _window_start(today).isoformat()
    recent = (today - timedelta(days=RECENT_DAYS)).isoformat()
    latest = uniq[0]["date"] if uniq else None
    if not checked and not uniq:
        status, when = "unknown", "not enough data"
    elif latest and latest >= recent:
        status, when = "red", _month(latest)
    elif latest and latest >= start:
        status, when = "yellow", _month(latest)
    else:
        status = "green"
        when = _month(latest) if latest else f"none since {_month(start)}"
    return {"status": status, "when": when, "latest": latest, "events": uniq[:SHOW],
            "total": len(uniq), "checked": checked, "recent_days": RECENT_DAYS,
            "window_years": WINDOW_YEARS}


def source() -> dict:
    return {"name": SEC_SOURCE, "url": EFTS_URL, "retrieved_at": _now()}
