"""Wikidata SPARQL collector.

One query finds items whose official website (P856) exactly matches a URL
variant of the domain and pulls all report fields. OPTIONAL multi-value
fields multiply rows; grouping/dedup happens in Python (_group_rows).
"""
from __future__ import annotations

import calendar
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

import requests

from recon import __version__
from recon.collectors import CollectorError
from recon.normalize import url_variants

ENDPOINT = "https://query.wikidata.org/sparql"
TIMEOUT = 15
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
       ?article
WHERE {
  VALUES ?site { %(values)s }
  ?item wdt:P856 ?site .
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
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
}
LIMIT 10000
"""

# Field name in the SPARQL row -> grouping key.
_MULTI = {
    "type": "instance_of",
    "exchange": "exchanges",
    "industry": "industry",
    "hq": "headquarters",
}
_PEOPLE = (("ceo", "CEO"), ("chair", "Chair"), ("founder", "Founder"))


def build_query(domain: str) -> str:
    values = " ".join(f"<{u}>" for u in url_variants(domain))
    return QUERY_TEMPLATE % {"values": values}


def user_agent(contact: str | None) -> str:
    if contact:
        return f"company-recon/{__version__} (OSINT company lookup; contact: {contact}) python-requests/{requests.__version__}"
    return f"company-recon/{__version__} (OSINT company lookup; no contact configured) python-requests/{requests.__version__}"


def collect(domain: str, contact: str | None = None,
            session: requests.Session | None = None) -> dict[str, Any]:
    if not contact:
        print("warning: no contact set (RECON_CONTACT or --contact); using a generic "
              "User-Agent. Wikimedia asks for contact info and may throttle you.",
              file=sys.stderr)
    data = _fetch(build_query(domain), user_agent(contact), session or requests.Session())
    return parse_response(domain, data)


def _fetch(query: str, ua: str, session: requests.Session) -> dict:
    headers = {"User-Agent": ua, "Accept": "application/sparql-results+json"}
    params = {"query": query, "format": "json"}
    last_err = "unknown error"
    for attempt in range(2):  # initial try + one retry
        try:
            resp = session.get(ENDPOINT, params=params, headers=headers, timeout=TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as exc:
            # str(exc) embeds the full query URL; keep the message readable
            last_err = f"{type(exc).__name__} connecting to query.wikidata.org"
            if attempt == 0:
                time.sleep(2)
                continue
            break
        if resp.status_code == 429 or resp.status_code >= 500:
            last_err = f"HTTP {resp.status_code}"
            if attempt == 0:
                time.sleep(_retry_after(resp))
                continue
            break
        if resp.status_code != 200:
            raise CollectorError(f"Wikidata query failed: HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise CollectorError("Wikidata returned a non-JSON response") from None
    raise CollectorError(f"Wikidata query failed after retry: {last_err}")


def _retry_after(resp: requests.Response) -> float:
    try:
        return min(max(float(resp.headers.get("Retry-After", 2)), 1.0), 10.0)
    except ValueError:
        return 2.0


# ---------------------------------------------------------------- parsing --

def parse_response(domain: str, data: dict) -> dict[str, Any]:
    rows = (data.get("results") or {}).get("bindings") or []
    items = _group_rows(rows)
    result = {
        "domain": domain,
        "found": bool(items),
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

    ranked = sorted(items.values(), key=lambda it: (-_score(it), _qnum(it["id"])))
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
        })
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
        "founded": _founded(it["inception"]),
        "headquarters": list(it["headquarters"].values()),
        "key_people": people,
        "links": links,
    }
