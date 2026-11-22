"""Potential competitors: companies in the same industries on Wikidata.

One SPARQL query. Candidates are items sharing an industry (P452) with
the company, ranked by (industries shared x sitelinks): sharing more
industries makes a closer peer, and sitelinks (Wikipedia articles in how
many languages) favor established companies over the thousands of
one-line stubs that share a broad industry like "retail". Dissolved
companies, the company's parents and its subsidiaries are dropped.

This is an industry match, not market research: a conglomerate's peers
come from whichever of its industries Wikidata lists, and companies
without a Wikidata industry get no competitors at all.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import requests

from recon.collectors.wikidata import ENDPOINT, _QID_RE, _qid, _val, _wd_url, site_rank
from recon.http import get_json, user_agent

SOURCE_NAME = "Wikidata (same-industry companies)"
LIMIT = 3              # shown in the report
CANDIDATES = 40        # ranked server-side, before the exclusion filters

QUERY_TEMPLATE = """
SELECT ?c ?cLabel ?cDescription ?inds ?score ?site ?countryLabel WHERE {
  { SELECT ?c ?inds ((?shared * ?sitelinks) AS ?score) WHERE {
      { SELECT ?c (COUNT(DISTINCT ?ind) AS ?shared)
               (GROUP_CONCAT(DISTINCT STR(?ind)) AS ?inds) WHERE {
          wd:%(qid)s wdt:P452 ?ind . ?c wdt:P452 ?ind .
        } GROUP BY ?c }
      ?c wikibase:sitelinks ?sitelinks .
      hint:Prior hint:runLast true .
    } ORDER BY DESC(?shared * ?sitelinks) LIMIT %(candidates)d }
  FILTER(?c != wd:%(qid)s)
  FILTER NOT EXISTS { ?c wdt:P576 ?dissolved . }
  FILTER NOT EXISTS { ?c wdt:P749|wdt:P127 wd:%(qid)s . }
  FILTER NOT EXISTS { wd:%(qid)s wdt:P749|wdt:P127|wdt:P355 ?c . }
  OPTIONAL { ?c wdt:P856 ?site . }
  OPTIONAL { ?c wdt:P17 ?country . }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul". }
}
"""
# The runLast hint matters: without it the optimizer joins sitelinks
# before the industry match and the query times out.


def build_query(qid: str) -> str:
    if not _QID_RE.match(qid):
        raise ValueError(f"bad QID: {qid!r}")
    return QUERY_TEMPLATE % {"qid": qid, "candidates": CANDIDATES}


def collect(qid: str, industries: dict[str, str], contact: str | None = None,
            session: requests.Session | None = None) -> dict[str, Any]:
    """industries: the company's own industry QID -> label (for "shared")."""
    session = session or requests.Session()
    data = get_json(session, ENDPOINT, ua=user_agent(contact), source=SOURCE_NAME,
                    params={"query": build_query(qid), "format": "json"},
                    accept="application/sparql-results+json")
    return {
        "source": {"name": SOURCE_NAME, "url": ENDPOINT,
                   "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "competitors": parse_response(data, industries),
    }


def parse_response(data: dict, industries: dict[str, str]) -> list[dict]:
    rows = (data.get("results") or {}).get("bindings") or []
    items: dict[str, dict] = {}
    for row in rows:
        qid = _qid(_val(row, "c"))
        if not qid:
            continue
        it = items.setdefault(qid, {
            "id": qid, "name": _label(_val(row, "cLabel")), "description": _val(row, "cDescription"),
            "score": _int(_val(row, "score")), "sites": set(), "countries": [],
            "shared": [industries[q] for q in (_qid(u) for u in (_val(row, "inds") or "").split())
                       if q in industries],
        })
        if _val(row, "site"):
            it["sites"].add(_val(row, "site"))
        country = _val(row, "countryLabel")
        if country and not _QID_RE.match(country) and country not in it["countries"]:
            it["countries"].append(country)
    out = []
    for it in sorted(items.values(), key=lambda it: (-it["score"], int(it["id"][1:]))):
        if not it["name"]:              # no English or multilingual label
            continue
        out.append({"name": it["name"], "description": it["description"],
                    "website": _best_site(it["sites"]), "countries": it["countries"],
                    "shared_industries": it["shared"], "url": _wd_url(it["id"])})
        if len(out) == LIMIT:
            break
    return out


def _best_site(sites: set[str]) -> str | None:
    """Site root first, then the shortest host: apple.com over apple.com.cn.
    A deep link (vw.com/en.html) still beats no link."""
    def key(u):
        host = (urlsplit(u).hostname or "").removeprefix("www.")
        return (-site_rank(u), not u.startswith("https://"), len(host), u)
    ranked = sorted(sites, key=key)
    return ranked[0] if ranked else None


def _label(v: str | None) -> str | None:
    """The label service falls back to the bare QID when there's no label."""
    return None if not v or _QID_RE.match(v) else v


def _int(v: str | None) -> int:
    try:
        return int(float(v or 0))
    except ValueError:
        return 0
