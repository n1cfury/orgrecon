"""Wikidata SPARQL collector.

One query finds items whose official website (P856) is on the domain and
pulls all report fields. Two ways in, UNIONed:
- exact: P856 equals one of 8 URL variants (https/http, www, slash);
- host: a full-text search for the domain's name, kept only when P856's
  host is the domain. This catches companies listed under a locale path
  (Sony Group: https://www.sony.com/en/), which an exact match misses.
Deep-path matches (a product page, an executive's bio) are dropped; the
rest are ranked by sitelink count, so a heavily linked parent wins over a
stray item that happens to list the bare domain.
OPTIONAL multi-value fields multiply rows; grouping/dedup happens in
Python (_group_rows).
"""
from __future__ import annotations

import calendar
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import requests

from recon.http import get_json, user_agent, warn_no_contact
from recon.normalize import url_variants

ENDPOINT = "https://query.wikidata.org/sparql"
SOURCE_NAME = "Wikidata"

_QID_RE = re.compile(r"^Q[1-9][0-9]*$")
_ENWIKI_PREFIX = "https://en.wikipedia.org/wiki/"

QUERY_TEMPLATE = """
SELECT ?item ?itemLabel ?itemDescription
       ?type ?typeLabel ?exchange ?exchangeLabel
       ?industry ?industryLabel
       ?inception ?inceptionPrecision
       ?hq ?hqLabel
       ?ceo ?ceoLabel ?chair ?chairLabel ?founder ?founderLabel
       ?article ?site ?sitelinks
WHERE {
  {
    SELECT DISTINCT ?item ?site WHERE {
      {
        VALUES ?site { %(values)s }
        ?item wdt:P856 ?site .
      } UNION {
        SERVICE wikibase:mwapi {
          bd:serviceParam wikibase:endpoint "www.wikidata.org" ;
                          wikibase:api "Search" ;
                          mwapi:srsearch "haswbstatement:P856 %(term)s" ;
                          mwapi:srlimit "50" .
          ?item wikibase:apiOutputItem mwapi:title .
        }
        ?item wdt:P856 ?site .
        FILTER(REGEX(STR(?site), "%(host_re)s", "i"))
      }
    }
  }
  OPTIONAL { ?item wikibase:sitelinks ?sitelinks . }
  OPTIONAL { ?item wdt:P31 ?type . }
  OPTIONAL { ?item wdt:P414 ?exchange . }
  OPTIONAL { ?item wdt:P452 ?industry . }
  OPTIONAL {
    ?item p:P571 ?incSt .
    ?incSt ps:P571 ?inception ; psv:P571/wikibase:timePrecision ?inceptionPrecision ;
           wikibase:rank ?incRank .
    FILTER(?incRank != wikibase:DeprecatedRank)
  }
  OPTIONAL { ?item wdt:P159 ?hq . }
  OPTIONAL {
    ?item p:P169 ?ceoSt . ?ceoSt ps:P169 ?ceo ; wikibase:rank ?ceoRank .
    FILTER(?ceoRank != wikibase:DeprecatedRank)
    FILTER NOT EXISTS { ?ceoSt pq:P582 ?ceoEnd . }
  }
  OPTIONAL {
    ?item p:P488 ?chairSt . ?chairSt ps:P488 ?chair ; wikibase:rank ?chairRank .
    FILTER(?chairRank != wikibase:DeprecatedRank)
    FILTER NOT EXISTS { ?chairSt pq:P582 ?chairEnd . }
  }
  OPTIONAL { ?item wdt:P112 ?founder . }
  OPTIONAL {
    ?article schema:about ?item ;
             schema:isPartOf <https://en.wikipedia.org/> .
  }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul". }
}
LIMIT 10000
"""

# Dated/numeric facts for ONE item. UNION (not OPTIONAL) so each statement
# is its own row and nothing multiplies.
FACTS_QUERY = """
SELECT ?kind ?value ?unit ?date ?exchange ?exchangeLabel ?ticker WHERE {
  VALUES ?item { wd:%(qid)s }
  {
    ?item p:P414 ?st . ?st ps:P414 ?exchange ; wikibase:rank ?rank .
    OPTIONAL { ?st pq:P249 ?ticker . }
    FILTER NOT EXISTS { ?st pq:P582 ?delisted . }
    BIND("listing" AS ?kind)
  } UNION {
    ?item wdt:P5531 ?value . BIND("cik" AS ?kind)
  } UNION {
    ?item p:P1128 ?st . ?st psv:P1128/wikibase:quantityAmount ?value ; wikibase:rank ?rank .
    OPTIONAL { ?st pq:P585 ?date . }
    BIND("employees" AS ?kind)
  } UNION {
    ?item p:P2139 ?st . ?st psv:P2139 ?qv ; wikibase:rank ?rank .
    ?qv wikibase:quantityAmount ?value ; wikibase:quantityUnit ?unit .
    OPTIONAL { ?st pq:P585 ?date . }
    BIND("revenue" AS ?kind)
  } UNION {
    ?item p:P3362 ?st . ?st psv:P3362 ?qv ; wikibase:rank ?rank .
    ?qv wikibase:quantityAmount ?value ; wikibase:quantityUnit ?unit .
    OPTIONAL { ?st pq:P585 ?date . }
    BIND("operating_income" AS ?kind)
  }
  FILTER(!BOUND(?rank) || ?rank != wikibase:DeprecatedRank)
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul". }
}
"""

# Common currency items -> ISO code. Anything else falls back to None.
_CURRENCIES = {"Q4917": "USD", "Q4916": "EUR", "Q25224": "GBP", "Q8146": "JPY",
               "Q1104069": "CAD", "Q259502": "AUD", "Q25344": "CHF", "Q39099": "CNY",
               "Q80524": "INR", "Q202040": "KRW", "Q122922": "SEK", "Q132643": "NOK",
               "Q25417": "DKK", "Q208526": "TWD", "Q31015": "HKD", "Q173117": "BRL"}

# Field name in the SPARQL row -> grouping key.
_MULTI = {
    "type": "instance_of",
    "exchange": "exchanges",
    "industry": "industry",
    "hq": "headquarters",
}
_PEOPLE = (("ceo", "CEO"), ("chair", "Chair"), ("founder", "Founder"))


# Second-level labels that aren't the brand: sony.co.jp -> "sony".
_GENERIC_SLD = {"co", "com", "net", "org", "ac", "gov", "edu", "ne", "or", "go", "gv", "ltd", "plc"}

# Paths that are still "the company's home page" when P856 carries them.
_HOME_PATH = re.compile(r"^/(?:[a-z]{2}(?:[-_][a-z]{2,4})?|global|corporate|home|index\.html?|"
                        r"[a-z]{2}(?:[-_][a-z]{2})?/(?:home|index\.html?))/?$", re.I)


def search_term(domain: str) -> str:
    labels = domain.split(".")[:-1]
    while len(labels) > 1 and labels[-1] in _GENERIC_SLD:
        labels.pop()
    return labels[-1].replace("-", " ")


def build_query(domain: str) -> str:
    # domain is normalized ([a-z0-9.-] only), so it's safe in SPARQL literals.
    values = " ".join(f"<{u}>" for u in url_variants(domain))
    host_re = r"^https?://(www\\.)?" + domain.replace(".", r"\\.") + r"([/?#:]|$)"
    return QUERY_TEMPLATE % {"values": values, "term": search_term(domain), "host_re": host_re}


def site_rank(site: str | None) -> int:
    """2 = site root, 1 = locale/home path, 0 = deep link (not the company)."""
    if not site:
        return 2
    path = urlsplit(site).path
    if path in ("", "/"):
        return 2
    return 1 if _HOME_PATH.match(path) else 0


def build_facts_query(qid: str) -> str:
    if not _QID_RE.match(qid):
        raise ValueError(f"bad QID: {qid!r}")
    return FACTS_QUERY % {"qid": qid}


def collect(domain: str, contact: str | None = None,
            session: requests.Session | None = None) -> dict[str, Any]:
    """Find the company by domain, then pull dated facts for the best match."""
    warn_no_contact(contact)
    session = session or requests.Session()
    ua = user_agent(contact)
    result = parse_response(domain, _fetch(build_query(domain), ua, session))
    if result["found"]:
        facts_data = _fetch(build_facts_query(result["record"]["id"]), ua, session)
        result["record"]["facts"] = parse_facts(facts_data)
    return result


def _fetch(query: str, ua: str, session: requests.Session) -> dict:
    return get_json(session, ENDPOINT, ua=ua, source=SOURCE_NAME,
                    params={"query": query, "format": "json"},
                    accept="application/sparql-results+json")


# ---------------------------------------------------------------- parsing --

def parse_response(domain: str, data: dict) -> dict[str, Any]:
    rows = (data.get("results") or {}).get("bindings") or []
    items = _group_rows(rows)
    result = {
        "domain": domain,
        "found": False,
        "source": {
            "name": SOURCE_NAME,
            "url": ENDPOINT,
            "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "record": None,
        "other_matches": [],
    }
    if not items:
        return result

    items = {q: it for q, it in items.items() if it["site_rank"] > 0}
    if not items:
        return result
    result["found"] = True
    ranked = sorted(items.values(),
                    key=lambda it: (-it["sitelinks"], -_score(it), _qnum(it["id"])))
    best = ranked[0]
    result["record"] = _to_record(best)
    result["other_matches"] = [
        {"id": it["id"], "name": it["name"], "url": _wd_url(it["id"])} for it in ranked[1:]
    ]
    return result


def _val(row: dict, key: str) -> str | None:
    cell = row.get(key)
    return cell.get("value") if isinstance(cell, dict) else None


def _qid(uri: str | None) -> str | None:
    if not uri:
        return None
    tail = uri.rsplit("/", 1)[-1]
    return tail if _QID_RE.match(tail) else None


def _wd_url(qid: str) -> str:
    return f"https://www.wikidata.org/wiki/{qid}"


def _group_rows(rows: list[dict]) -> dict[str, dict]:
    items: dict[str, dict] = {}
    for row in rows:
        qid = _qid(_val(row, "item"))
        if not qid:
            continue
        it = items.setdefault(qid, {
            "id": qid, "name": _val(row, "itemLabel") or qid,
            "description": _val(row, "itemDescription"),
            **{k: {} for k in _MULTI.values()},   # qid -> label, keeps order
            "people": {},                          # (qid, role) -> label
            "inception": {},                       # value -> precision
            "article": None,
            "site_rank": 0, "sitelinks": 0,
        })
        it["site_rank"] = max(it["site_rank"], site_rank(_val(row, "site")))
        sl = _val(row, "sitelinks")
        if sl and sl.isdigit():
            it["sitelinks"] = max(it["sitelinks"], int(sl))
        for src, dest in _MULTI.items():
            ref = _val(row, src)
            if ref:
                it[dest].setdefault(ref, _val(row, f"{src}Label") or _qid(ref) or ref)
        for src, role in _PEOPLE:
            ref = _val(row, src)
            if ref:
                it["people"].setdefault((ref, role), _val(row, f"{src}Label") or ref)
        inc = _val(row, "inception")
        if inc:
            prec = _val(row, "inceptionPrecision")
            it["inception"].setdefault(inc, int(prec) if prec and prec.isdigit() else 9)
        art = _val(row, "article")
        if art and art.startswith(_ENWIKI_PREFIX) and not it["article"]:
            it["article"] = art
    return items


def _score(it: dict) -> int:
    fields = [it["instance_of"], it["exchanges"], it["industry"], it["headquarters"],
              it["people"], it["inception"], it["article"], it["description"]]
    return sum(1 for f in fields if f)


def _qnum(qid: str) -> int:
    return int(qid[1:])


def format_time(value: str, precision: int) -> str | None:
    """Format a Wikidata time value to its stated precision.

    precision: 9=year, 10=month, 11=day; coarser (decade etc.) -> year.
    """
    m = re.match(r"^([+-]?)(\d+)-(\d{2})-(\d{2})T", value)
    if not m:
        return None
    sign, year, month, day = m.groups()
    y = str(int(year))
    if sign == "-":
        y = f"{y} BCE"
    mo, d = int(month), int(day)
    if not 1 <= mo <= 12:
        return y
    if precision >= 11 and 1 <= d <= 31:
        return f"{calendar.month_name[mo]} {d}, {y}"
    if precision >= 10:
        return f"{calendar.month_name[mo]} {y}"
    return y


def _founded(inceptions: dict[str, int]) -> str | None:
    if not inceptions:
        return None
    # Multiple statements: prefer the most precise, then earliest.
    value, prec = sorted(inceptions.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    return format_time(value, prec)


def _to_record(it: dict) -> dict:
    # One entry per person; someone who is founder + chair shows both roles.
    role_order = {r: i for i, (_, r) in enumerate(_PEOPLE)}
    merged: dict[str, dict] = {}
    for (ref, role), label in it["people"].items():
        q = _qid(ref)
        p = merged.setdefault(ref, {"name": label, "roles": [],
                                    "url": _wd_url(q) if q else None})
        if role not in p["roles"]:
            p["roles"].append(role)
    people = []
    for p in merged.values():
        p["roles"].sort(key=lambda r: role_order.get(r, 99))
        people.append({"name": p["name"], "role": ", ".join(p["roles"]), "url": p["url"],
                       "_rank": role_order.get(p["roles"][0], 99)})
    people.sort(key=lambda p: p.pop("_rank"))
    links = [{"label": "Wikidata", "url": _wd_url(it["id"])}]
    if it["article"]:
        links.append({"label": "Wikipedia (en)", "url": it["article"]})
    return {
        "id": it["id"],
        "name": it["name"],
        "description": it["description"],
        "type": {
            "ownership": "Public" if it["exchanges"] else "Private/Unknown",
            "instance_of": list(it["instance_of"].values()),
            "exchanges": list(it["exchanges"].values()),
        },
        "industry": list(it["industry"].values()),
        "industry_ids": {q: label for ref, label in it["industry"].items() if (q := _qid(ref))},
        "founded": _founded(it["inception"]),
        "headquarters": list(it["headquarters"].values()),
        "key_people": people,
        "links": links,
    }


def parse_facts(data: dict) -> dict[str, Any]:
    """Rows from FACTS_QUERY -> latest-dated value per fact, plus listings/CIK."""
    rows = (data.get("results") or {}).get("bindings") or []
    listings: dict[tuple, dict] = {}
    cik = None
    series: dict[str, list] = {"employees": [], "revenue": [], "operating_income": []}
    for row in rows:
        kind = _val(row, "kind")
        if kind == "listing":
            ex = _val(row, "exchangeLabel") or _qid(_val(row, "exchange")) or "?"
            ticker = _val(row, "ticker")
            listings.setdefault((ex, ticker), {"exchange": ex, "ticker": ticker})
        elif kind == "cik":
            digits = re.sub(r"\D", "", _val(row, "value") or "")
            if digits and len(digits) <= 10:
                cik = digits.zfill(10)
        elif kind in series:
            try:
                value = float(_val(row, "value"))
            except (TypeError, ValueError):
                continue
            date = (_val(row, "date") or "")[:10].lstrip("+") or None
            unit = _qid(_val(row, "unit"))
            series[kind].append({"value": value, "as_of": date,
                                 "currency": _CURRENCIES.get(unit) if unit else None})
    # A ticker-less duplicate of an exchange that also has a ticker is noise.
    with_ticker = {k[0] for k in listings if k[1]}
    traded = [v for k, v in listings.items() if k[1] or k[0] not in with_ticker]
    out: dict[str, Any] = {"listings": traded, "cik": cik}
    for kind, vals in series.items():
        out[kind] = _latest(vals, money=(kind != "employees"))
    if out["employees"]:
        out["employees"]["value"] = int(out["employees"]["value"])
    return out


def _latest(vals: list[dict], money: bool) -> dict | None:
    if money:  # a value we can't put a currency on is useless in the report
        vals = [v for v in vals if v["currency"]]
    if not vals:
        return None
    # Latest dated value; undated only if nothing is dated.
    return sorted(vals, key=lambda v: (v["as_of"] is not None, v["as_of"] or "", v["value"]))[-1]
