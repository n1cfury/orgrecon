"""Breach history: free public sources, combined into one status.

- Have I Been Pwned (`/api/v3/breaches?domain=`): breaches whose leaked
  accounts came from this domain. Free, no key; matched on the domain.
- California AG data-breach notices (CSV export of every notice since
  2012): organizations of any size, public or private. Matched on the
  company's names; this is the source that covers small private firms.
- SEC 8-K Item 1.05 ("material cybersecurity incident", required since
  Dec 2023): matched on CIK. Full mode reads the items from the
  submissions index EDGAR already fetched; light mode makes one
  full-text search request instead.

Status (see assess):
  red     a breach disclosed in the last RECENT_DAYS: likely still under
          active investigation (SEC 8-K 1.05, a fresh AG notice, a new
          HIBP listing). Only exact matches can set red.
  yellow  a breach within the last 10 years.
  green   none in the last 10 years (older ones are still listed).
  unknown no breach source could be checked.

Absence from these sources isn't proof of no breach: most breaches are
never public, HIBP only lists credential dumps, and the AG list only has
breaches that affected California residents.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import requests

from recon.collectors import CollectorError
from recon.http import get_json, get_text, user_agent

HIBP_URL = "https://haveibeenpwned.com/api/v3/breaches"
HIBP_PAGE = "https://haveibeenpwned.com/Breach/{name}"
CA_AG_CSV = "https://oag.ca.gov/privacy/databreach/list-export"
CA_AG_PAGE = "https://oag.ca.gov/privacy/databreach/list"
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
SEC_FILING = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc}/"

RECENT_DAYS = 365          # red: disclosed within this window
WINDOW_YEARS = 10          # yellow vs green


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------- HIBP --

def hibp(domain: str, contact: str | None, session: requests.Session) -> list[dict]:
    data = get_json(session, HIBP_URL, ua=user_agent(contact), source="Have I Been Pwned",
                    params={"domain": domain})
    return parse_hibp(data, domain)


def parse_hibp(data: Any, domain: str) -> list[dict]:
    out = []
    for b in data if isinstance(data, list) else []:
        if not isinstance(b, dict) or (b.get("Domain") or "").lower() != domain:
            continue
        if b.get("IsFabricated") or b.get("IsSpamList"):
            continue                    # not a breach of this company
        name = str(b.get("Name") or "")
        out.append({
            "source": "Have I Been Pwned", "match": "domain", "exact": True,
            "title": b.get("Title") or name,
            "breach_date": _iso(b.get("BreachDate")),
            "disclosed": _iso(b.get("AddedDate")),
            "detail": _hibp_detail(b),
            "url": HIBP_PAGE.format(name=quote(name)) if re.fullmatch(r"[\w.-]+", name) else None,
        })
    return out


def _hibp_detail(b: dict) -> str:
    n = b.get("PwnCount")
    classes = [c for c in b.get("DataClasses") or [] if isinstance(c, str)][:6]
    parts = [f"{n:,} accounts" if isinstance(n, int) else None,
             ", ".join(classes) or None,
             None if b.get("IsVerified", True) else "unverified"]
    return " · ".join(p for p in parts if p)


# ------------------------------------------------- California AG --

def ca_ag(names: list[str], contact: str | None, session: requests.Session) -> list[dict]:
    text = get_text(session, CA_AG_CSV, ua=user_agent(contact), source="California AG breach list",
                    accept="text/csv,*/*")
    return parse_ca_ag(text, names)


def parse_ca_ag(text: str, names: list[str]) -> list[dict]:
    wanted = {k: n for n in names if (k := norm_name(n))}
    if not wanted:
        return []
    out = []
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    next(reader, None)                                     # header
    for row in reader:
        if len(row) < 3:
            continue
        org, breach_dates, reported = row[0].strip(), row[1], row[2]
        kind = _name_match(org, wanted)
        if not kind:
            continue
        dates = sorted(d for d in (_us_date(x) for x in breach_dates.split(",")) if d)
        out.append({
            "source": "California AG", "match": f"name: {org}", "exact": kind == "exact",
            "title": org if kind == "exact" else f"{org} (related entity)",
            "breach_date": dates[0] if dates else None,
            "disclosed": _us_date(reported),
            "detail": "Notice of a breach affecting California residents",
            "url": CA_AG_PAGE,
        })
    return out


_SUFFIXES = {"inc", "incorporated", "llc", "llp", "lllp", "lp", "ltd", "limited", "corp",
             "corporation", "co", "company", "plc", "pc", "pllc", "pa", "group", "holdings",
             "holding", "sa", "ag", "se", "nv", "bv", "gmbh", "kk", "na", "the"}


def norm_name(name: str | None) -> str:
    """"Dillon, Miller, Ahuja, & Boss, LLP" -> "dillon miller ahuja and boss"."""
    if not name:
        return ""
    s = name.lower().replace("&", " and ").replace("'", "")
    tokens = re.sub(r"[^a-z0-9]+", " ", s).split()
    while tokens and tokens[0] == "the":
        tokens.pop(0)
    while tokens and tokens[-1] in _SUFFIXES:
        tokens.pop()
    while tokens and tokens[-1] == "and":           # "Smith, & Co" -> "smith"
        tokens.pop()
    return " ".join(tokens)


def _variants(org: str) -> list[str]:
    """CA AG names carry aliases: "X, LLC (d/b/a Y)", "A / B", "X (subsidiary of Z)"."""
    base = re.split(r"\(", org)[0]
    out = [org, base]
    for m in re.finditer(r"\(([^)]*)\)", org):
        inner = m[1]
        if re.match(r"\s*(subsidiar|parent|on behalf)", inner, re.I):
            continue                                    # a parent isn't the breached org
        out.append(re.sub(r"^\s*(d/?b/?a|dba|formerly|fka|aka)\s+", "", inner, flags=re.I))
    for part in re.split(r"\s+/\s+|\bd/?b/?a\b", base, flags=re.I):
        out.append(part)
    return [v for v in (norm_name(x) for x in out) if v]


def _name_match(org: str, wanted: dict[str, str]) -> str | None:
    variants = _variants(org)
    if any(v in wanted for v in variants):
        return "exact"
    for v in variants:
        for w in wanted:
            # "kaiser permanente" -> "kaiser permanente health plan": a related
            # entity. One-word names ("apple", "target") aren't distinctive
            # enough: they'd match Apple Valley USD and Target Marketing.
            if " " in w and v.startswith(w + " "):
                return "related"
    return None


# -------------------------------------------------------------- SEC --

def sec_from_filings(cik: str, filings: list[dict]) -> list[dict]:
    """8-K/8-K/A with Item 1.05, from the submissions index EDGAR returned."""
    out = []
    for f in filings:
        if not str(f.get("form", "")).startswith("8-K") or "1.05" not in str(f.get("items", "")):
            continue
        out.append(_sec_event(cik, f.get("form"), f.get("filingDate"), f.get("accessionNumber")))
    return out


def sec_search(cik: str, contact: str | None, session: requests.Session,
               today: date | None = None) -> list[dict]:
    """Light mode: one EDGAR full-text search request instead of the index."""
    today = today or date.today()
    data = get_json(session, EFTS_URL, ua=user_agent(contact), source="SEC full-text search",
                    params={"forms": "8-K,8-K/A", "ciks": cik.zfill(10), "dateRange": "custom",
                            "startdt": "2023-12-18", "enddt": today.isoformat(),
                            "q": '"Item 1.05"'})
    out = []
    for h in ((data.get("hits") or {}).get("hits") or []) if isinstance(data, dict) else []:
        s = h.get("_source") or {}
        if "1.05" in (s.get("items") or []):
            out.append(_sec_event(cik, s.get("form"), s.get("file_date"), s.get("adsh")))
    return out


def _sec_event(cik: str, form: Any, filed: Any, acc: Any) -> dict:
    acc_digits = re.sub(r"\D", "", str(acc or ""))
    amend = str(form or "").endswith("/A")
    return {
        "source": "SEC EDGAR", "match": "CIK", "exact": True,
        "title": f"Form {form}: Item 1.05 material cybersecurity incident"
                 + (" (update)" if amend else ""),
        "breach_date": None, "disclosed": _iso(filed),
        "detail": "Amended disclosure: investigation or impact assessment ongoing" if amend
        else "Public company disclosed a material cybersecurity incident",
        "url": SEC_FILING.format(cik_int=int(cik), acc=acc_digits) if acc_digits else None,
    }


# --------------------------------------------------------- status --

def assess(events: list[dict], checked: list[str], today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    events = _dedupe(events)
    # Newest breach first (the report's year column), disclosure date as tiebreak.
    events.sort(key=lambda e: (e.get("breach_date") or e.get("disclosed") or "",
                               e.get("disclosed") or ""), reverse=True)
    recent_cut = (today - timedelta(days=RECENT_DAYS)).isoformat()
    window_cut = today.replace(year=today.year - WINDOW_YEARS).isoformat() \
        if not (today.month == 2 and today.day == 29) else f"{today.year - WINDOW_YEARS}-02-28"

    def when(e):                 # the breach itself if known, else when it surfaced
        return e.get("breach_date") or e.get("disclosed") or ""

    recent = [e for e in events if e["exact"] and (e.get("disclosed") or "") >= recent_cut]
    in_window = [e for e in events if when(e) >= window_cut]
    older = [e for e in events if when(e) and when(e) < window_cut]
    years = sorted({when(e)[:4] for e in in_window if when(e)}, reverse=True)

    if not checked:
        status, label = "unknown", "Breach history not checked"
    elif recent:
        y = (recent[0].get("breach_date") or recent[0]["disclosed"])[:4]
        status, label = "red", f"Recent breach ({y}): likely under active investigation"
    elif in_window:
        status, label = "yellow", f"Breached within the last {WINDOW_YEARS} years ({', '.join(years)})"
    else:
        status = "green"
        label = f"No known breach in the last {WINDOW_YEARS} years"
        if older:
            label += f" (last known: {when(older[0])[:4]})"
    return {"status": status, "label": label, "events": events, "checked": checked,
            "recent_days": RECENT_DAYS, "window_years": WINDOW_YEARS}


def _dedupe(events: list[dict]) -> list[dict]:
    seen, out = set(), []
    for e in events:
        k = (e["source"], e["title"], e.get("breach_date"), e.get("disclosed"))
        if k not in seen:
            seen.add(k)
            out.append(e)
    return out


def _iso(v: Any) -> str | None:
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", str(v or ""))
    return m[1] if m else None


def _us_date(v: str) -> str | None:
    m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$", v or "")
    if not m:
        return None
    try:
        return date(int(m[3]), int(m[1]), int(m[2])).isoformat()
    except ValueError:
        return None


def source(name: str, url: str) -> dict:
    return {"name": name, "url": url, "retrieved_at": _now()}


__all__ = ["hibp", "ca_ag", "sec_from_filings", "sec_search", "assess", "norm_name",
           "CollectorError"]
