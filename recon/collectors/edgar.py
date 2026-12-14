"""SEC EDGAR collector. Optional source; only US SEC filers have data.

- submissions: industry (SIC), HQ, listings, filer details  (edgar_profile)
- Forms 3/4: current officers and directors                  (edgar_profile)
- XBRL companyfacts: annual revenue / operating income, quarterly net
  income for the earnings trend, and dei headcount when tagged (this file)
- latest 10-K text: headcount fallback                       (edgar_profile)
Any failure is non-fatal to the report: the pipeline falls back to Wikidata.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import requests

from recon.collectors import CollectorError
from recon.collectors import breach
from recon.collectors import edgar_profile as profile
from recon.http import get_json, user_agent, warn_no_contact

SOURCE_NAME = "SEC EDGAR"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

# Concept preference per metric. Companies switch concepts over the years
# (e.g. SalesRevenueNet -> RevenueFromContract...), so we pick whichever
# candidate has the most recent data, not simply the first that exists.
CONCEPTS = {
    "revenue": [("us-gaap", "Revenues"),
                ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
                ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
                ("us-gaap", "SalesRevenueNet"),
                ("ifrs-full", "Revenue")],
    "operating_income": [("us-gaap", "OperatingIncomeLoss"),
                         ("ifrs-full", "ProfitLossFromOperatingActivities")],
    "net_income": [("us-gaap", "NetIncomeLoss"),
                   ("us-gaap", "ProfitLoss"),
                   ("ifrs-full", "ProfitLossAttributableToOwnersOfParent"),
                   ("ifrs-full", "ProfitLoss")],
}

_ANNUAL = (350, 380)
_QUARTER = (80, 100)
_NINE_MONTHS = (260, 285)
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def collect(cik: str | None, ticker: str | None = None, contact: str | None = None,
            session: requests.Session | None = None, today: date | None = None) -> dict[str, Any]:
    """Return {"source", "cik", "profile", "officers", "headcount", "financials", "notes"}.

    Needs a CIK, or a US ticker to resolve one. The submissions index is
    required (CollectorError if unreachable); everything after it is
    best-effort and reports problems in `notes` instead of raising.
    """
    warn_no_contact(contact)
    session = session or requests.Session()
    ua = user_agent(contact)
    out: dict[str, Any] = {"source": _source(), "cik": None, "profile": None, "officers": [],
                           "headcount": None, "financials": None, "notes": [],
                           "cyber_events": None, "filings": None}
    if not cik and ticker:
        cik = resolve_cik(ticker, session, ua)
    if not cik:
        return out
    out["cik"] = cik

    subs = get_json(session, profile.SUBMISSIONS_URL.format(cik=cik), ua=ua, source=SOURCE_NAME)
    out["profile"] = profile.parse_submissions(subs, cik)
    filings = profile.recent_filings(subs)
    out["cyber_events"] = breach.sec_from_filings(cik, filings)   # 8-K Item 1.05, no extra request
    out["filings"] = filings                                      # leadership: 8-K Item 5.02

    facts = None
    try:
        facts = get_json(session, FACTS_URL.format(cik=cik), ua=ua, source=SOURCE_NAME)
        out["financials"] = parse_companyfacts(facts)
    except CollectorError as exc:
        if "404" not in str(exc):          # 404 = filer has no XBRL data
            out["notes"].append(f"{exc} (XBRL financials)")

    try:
        out["officers"], notes = profile.insiders(cik, filings, session, ua, today=today)
        out["notes"] += notes
    except CollectorError as exc:
        out["notes"].append(f"{exc} (insider filings)")

    out["headcount"] = profile.headcount_from_xbrl(facts) if facts else None
    if not out["headcount"]:
        try:
            out["headcount"] = profile.headcount_from_10k(cik, filings, session, ua)
        except CollectorError as exc:
            out["notes"].append(f"{exc} (10-K headcount)")
    return out


def resolve_cik(ticker: str, session: requests.Session, ua: str) -> str | None:
    data = get_json(session, TICKERS_URL, ua=ua, source=SOURCE_NAME)
    want = ticker.strip().upper()
    for row in (data.values() if isinstance(data, dict) else []):
        if isinstance(row, dict) and str(row.get("ticker", "")).upper() == want:
            try:
                return str(int(row["cik_str"])).zfill(10)
            except (KeyError, TypeError, ValueError):
                return None
    return None


def _source() -> dict:
    return {"name": SOURCE_NAME, "url": "https://www.sec.gov/edgar",
            "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


# ---------------------------------------------------------------- parsing --

def _d(s: str) -> date | None:
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def _entries(facts: dict, taxonomy: str, concept: str) -> tuple[str | None, list[dict]]:
    """Duration facts for one concept in its best currency unit, deduped.

    Same period appears in many filings (comparatives, restatements):
    keep the most recently filed value per (start, end).
    """
    units = (((facts.get(taxonomy) or {}).get(concept) or {}).get("units") or {})
    currencies = [u for u in units if _CURRENCY_RE.match(u)]
    if not currencies:
        return None, []
    unit = "USD" if "USD" in currencies else currencies[0]
    best: dict[tuple, dict] = {}
    for e in units[unit]:
        start, end = _d(e.get("start")), _d(e.get("end"))
        val = e.get("val")
        if not start or not end or not isinstance(val, (int, float)):
            continue
        key = (start, end)
        filed = e.get("filed") or ""
        if key not in best or filed > best[key]["filed"]:
            best[key] = {"start": start, "end": end, "days": (end - start).days,
                         "val": float(val), "filed": filed, "form": e.get("form") or ""}
    return unit, list(best.values())


def _in(days: int, rng: tuple[int, int]) -> bool:
    return rng[0] <= days <= rng[1]


def _annuals(entries: list[dict]) -> list[dict]:
    return sorted((e for e in entries if _in(e["days"], _ANNUAL)), key=lambda e: e["end"])


def _quarters(entries: list[dict]) -> list[dict]:
    """Standalone quarters, deriving Q4 = FY - 9-month YTD when not reported."""
    q = {e["end"]: e for e in entries if _in(e["days"], _QUARTER)}
    nine = {(e["start"], e["end"]): e for e in entries if _in(e["days"], _NINE_MONTHS)}
    for fy in _annuals(entries):
        if fy["end"] in q:
            continue
        ytd = [e for (s, _), e in nine.items() if s == fy["start"] and e["end"] < fy["end"]]
        if not ytd:
            continue
        ytd9 = max(ytd, key=lambda e: e["end"])
        start = ytd9["end"] + timedelta(days=1)
        if _in((fy["end"] - start).days, _QUARTER):
            q[fy["end"]] = {"start": start, "end": fy["end"], "days": (fy["end"] - start).days,
                            "val": fy["val"] - ytd9["val"], "filed": fy["filed"],
                            "form": fy["form"], "derived": True}
    return sorted(q.values(), key=lambda e: e["end"])


def _pick(facts: dict, metric: str, want) -> tuple[str | None, list[dict], str | None]:
    """Candidate concept whose `want` series ends most recently."""
    best = (None, [], None)
    best_end = date.min
    for taxonomy, concept in CONCEPTS[metric]:
        unit, entries = _entries(facts, taxonomy, concept)
        series = want(entries)
        if series and series[-1]["end"] > best_end:
            best, best_end = (unit, series, f"{taxonomy}:{concept}"), series[-1]["end"]
    return best


def _fmt_period(e: dict) -> str:
    return f"{e['end'].strftime('%b')} {e['end'].day}, {e['end'].year}"


def _annual_fact(facts: dict, metric: str) -> dict | None:
    unit, series, concept = _pick(facts, metric, _annuals)
    if not series:
        return None
    e = series[-1]
    return {"value": e["val"], "currency": unit, "as_of": e["end"].isoformat(),
            "period": f"Fiscal year ended {_fmt_period(e)}", "concept": concept,
            "source": SOURCE_NAME}


def _earnings(facts: dict) -> dict | None:
    unit, series, concept = _pick(facts, "net_income", _quarters)
    if len(series) < 1:
        return None
    latest = series[-1]
    prev = series[-2] if len(series) >= 2 else None
    # Only compare adjacent quarters; a gap means a missing filing.
    if prev and (latest["start"] - prev["end"]).days > 10:
        prev = None
    trend = None
    if prev:
        trend = ("increase" if latest["val"] > prev["val"]
                 else "decrease" if latest["val"] < prev["val"] else "flat")

    def q(e):
        return {"label": f"Quarter ended {_fmt_period(e)}", "end": e["end"].isoformat(),
                "value": e["val"], "derived": bool(e.get("derived"))}
    return {"metric": "Net income", "currency": unit, "concept": concept,
            "latest": q(latest), "previous": q(prev) if prev else None, "trend": trend,
            "source": SOURCE_NAME}


def parse_companyfacts(data: dict) -> dict[str, Any] | None:
    facts = data.get("facts") or {}
    out = {
        "revenue": _annual_fact(facts, "revenue"),
        "operating_income": _annual_fact(facts, "operating_income"),
        "earnings": _earnings(facts),
        "entity_name": data.get("entityName"),
    }
    if not any(out[k] for k in ("revenue", "operating_income", "earnings")):
        return None
    return out
