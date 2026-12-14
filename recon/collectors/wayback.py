"""Wayback Machine collector: the company's own homepage, read from the
Internet Archive's latest snapshot. Free, no API key, and passive: the
target's servers are never contacted.

Two requests: the CDX index (latest capture of the home page that wasn't
an error), then the raw capture (the `id_` URL form returns the page as
archived, without the Wayback toolbar). A captured redirect (sony.com ->
/en/) is followed to the archived target, so sites whose root redirects
still get a current page. From the page:

- schema.org JSON-LD (Organization / LocalBusiness and subtypes): legal
  name, business type, description, phone, address, founding date,
  founders, headcount, services, area served, social profiles. Most
  CMS SEO plugins emit this, so it's the best structured source for
  small private companies that Wikidata and Wikipedia don't cover.
- <title>, meta description, og:site_name: name/description fallback.
- Email addresses on the company's own domain (mailto links and page
  text), for the InfoSec section.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote

import requests

from recon.collectors import CollectorError
from recon.http import get_json, get_text, user_agent, warn_no_contact

SOURCE_NAME = "Wayback Machine"
CDX_URL = "https://web.archive.org/cdx/search/cdx"
RAW_URL = "https://web.archive.org/web/{ts}id_/{url}"
SNAPSHOT_URL = "https://web.archive.org/web/{ts}/{url}"
MAX_EMAILS = 25
MAX_PEOPLE = 15

# schema.org types that describe the business itself (LocalBusiness has
# hundreds of subtypes; anything ending in these words counts too).
_ORG_TYPES = {"Organization", "Corporation", "LocalBusiness", "ProfessionalService",
              "LegalService", "Attorney", "NGO", "EducationalOrganization",
              "MedicalOrganization", "GovernmentOrganization", "OnlineBusiness",
              "FinancialService", "InsuranceAgency", "AccountingService", "Store",
              "MedicalClinic", "Dentist", "Physician", "Hospital", "BankOrCreditUnion"}
_ORG_SUFFIX = re.compile(r"(Business|Service|Organization|Organisation|Company|Store|Agency|"
                         r"Clinic|Office)$")


def collect(domain: str, contact: str | None = None,
            session: requests.Session | None = None) -> dict[str, Any]:
    """Return {"source", "snapshot": {"timestamp","date","url"} | None, "site": {...} | None,
    "page", "page_url"}: page is the raw archived home page (press.py reads its
    newsroom links). No capture is "not found", not an error."""
    warn_no_contact(contact)
    session = session or requests.Session()
    ua = user_agent(contact)
    out: dict[str, Any] = {
        "source": {"name": SOURCE_NAME, "url": "https://web.archive.org/",
                   "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "snapshot": None, "site": None, "page": None, "page_url": None,
    }
    rows = get_json(session, CDX_URL, ua=ua, source=f"{SOURCE_NAME} index", params={
        "url": f"{domain}/", "output": "json", "limit": "-1",
        # 2xx and 3xx: a redirect's mimetype is "unk", so exclude non-pages instead
        "filter": ["!statuscode:[45]..", "!mimetype:(image|audio|video|application)/.*"],
        "fl": "timestamp,original"})
    capture = _latest(rows)
    if not capture:
        return out
    ts, original = capture
    page = get_text(session, RAW_URL.format(ts=ts, url=original), ua=ua,
                    source=f"{SOURCE_NAME} snapshot")
    out["snapshot"] = {"timestamp": ts, "date": f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}",
                       "url": SNAPSHOT_URL.format(ts=ts, url=quote(original, safe=":/?=&%"))}
    out["site"] = parse_page(page, domain)
    out["page"], out["page_url"] = page, original
    return out


def _latest(rows: Any) -> tuple[str, str] | None:
    """CDX JSON is [header, row, ...]; with limit=-1 the one row is the newest."""
    if not isinstance(rows, list) or len(rows) < 2:
        return None
    row = rows[-1]
    if (isinstance(row, list) and len(row) == 2 and re.fullmatch(r"\d{14}", str(row[0]))
            and str(row[1]).startswith(("http://", "https://"))):
        return str(row[0]), str(row[1])
    return None


# ------------------------------------------------------------- parsing --

class _HeadParser(HTMLParser):
    """Title, meta tags, JSON-LD blocks, and mailto/tel links."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.meta: dict[str, str] = {}
        self.jsonld: list[str] = []
        self.mailto: list[str] = []
        self.tel: list[str] = []
        self._in: str | None = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title" and not self.title:
            self._in = "title"
        elif tag == "script" and "ld+json" in a.get("type", "").lower():
            self._in = "jsonld"
            self.jsonld.append("")
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and "content" in a:
                self.meta.setdefault(key, a["content"])
        elif tag == "a":
            href = a.get("href", "").strip()
            if href.lower().startswith("mailto:"):
                self.mailto.append(href[7:].split("?")[0])
            elif href.lower().startswith("tel:"):
                self.tel.append(href[4:])

    def handle_endtag(self, tag):
        if tag in ("title", "script"):
            self._in = None

    def handle_data(self, data):
        if self._in == "title":
            self.title += data
        elif self._in == "jsonld":
            self.jsonld[-1] += data


def _clean(s: Any) -> str | None:
    if not isinstance(s, str):
        return None
    s = re.sub(r"\s+", " ", html.unescape(s)).strip()
    return s or None


def parse_page(page: str, domain: str) -> dict[str, Any]:
    p = _HeadParser()
    try:
        p.feed(page)
        p.close()
    except Exception:       # malformed markup: keep what was parsed
        pass
    nodes = _jsonld_nodes(p.jsonld)
    org = _pick_org(nodes)
    title = _clean(p.title)
    meta_desc = _clean(p.meta.get("description") or p.meta.get("og:description"))
    site = {
        "name": None, "alternate_name": None, "types": [], "description": None,
        "telephone": None, "email": None, "address": None, "founded": None,
        "founders": [], "employees": None, "services": [], "area_served": None,
        "same_as": [], "people": [],
        "title": title, "site_name": _clean(p.meta.get("og:site_name")),
        "meta_description": meta_desc,
        "emails": _emails(p.mailto, page, domain),
        "email_total": len(_emails(p.mailto, page, domain, cap=None)),
        "email_owners": {},
        "email_pattern": None,
        "jsonld": bool(org),
    }
    if org:
        site.update(
            name=_clean(org.get("legalName")) or _clean(org.get("name")),
            alternate_name=_clean(org.get("alternateName")),
            types=[t for t in _types(org) if t != "Thing"],
            description=_clean(org.get("description")),
            telephone=_clean(org.get("telephone")),
            email=_clean(str(org.get("email") or "").replace("mailto:", "")),
            address=_address(org.get("address")),
            founded=_clean(org.get("foundingDate")),
            founders=_names(org.get("founder") or org.get("founders")),
            employees=_employees(org.get("numberOfEmployees")),
            area_served=_area(org.get("areaServed")),
            same_as=[u for u in _list(org.get("sameAs")) if isinstance(u, str)
                     and u.startswith("https://")][:10],
        )
        site["services"] = _services(nodes, org)
    site["people"] = _people(nodes)
    owners, pattern = match_emails(site["emails"], _visible_text(page))
    site["email_owners"], site["email_pattern"] = owners, pattern
    if not site["name"]:
        site["name"] = site["site_name"] or _title_name(title)
    if not site["description"]:
        site["description"] = meta_desc
    if not site["telephone"] and p.tel:
        site["telephone"] = _phone(p.tel[0])
    elif site["telephone"]:
        site["telephone"] = _phone(site["telephone"])
    return site


def _phone(raw: str) -> str | None:
    """"tel://8772696837" -> "8772696837"; drops anything that isn't a number."""
    s = re.sub(r"[^\d+().\- x]", "", html.unescape(raw).replace("%20", " ")).strip(" -.")
    return s if len(re.sub(r"\D", "", s)) >= 7 else None


def _jsonld_nodes(blocks: list[str]) -> list[dict]:
    """Every dict in every JSON-LD block, flattening @graph and lists."""
    out: list[dict] = []

    def walk(x, depth=0):
        if depth > 4:
            return
        if isinstance(x, list):
            for i in x:
                walk(i, depth + 1)
        elif isinstance(x, dict):
            out.append(x)
            if "@graph" in x:
                walk(x["@graph"], depth + 1)
    for b in blocks:
        try:
            walk(json.loads(b.strip()))
        except (ValueError, RecursionError):
            continue        # one broken block shouldn't hide the others
    return out


def _list(v: Any) -> list:
    return v if isinstance(v, list) else [v] if v is not None else []


def _types(node: dict) -> list[str]:
    return [t.rsplit("/", 1)[-1] for t in _list(node.get("@type")) if isinstance(t, str)]


def _is_org(node: dict) -> bool:
    # "Service" alone is an offering (a practice area), not the business.
    return any(t in _ORG_TYPES or (t != "Service" and _ORG_SUFFIX.search(t))
               for t in _types(node))


def _pick_org(nodes: list[dict]) -> dict | None:
    """The richest organization node; schema blocks often repeat the
    business (a bare Organization from the SEO plugin, a full
    LocalBusiness from the theme). Merge same-@id/name duplicates."""
    orgs = [n for n in nodes if _is_org(n) and _clean(n.get("name"))]
    if not orgs:
        return None

    def richness(n):
        return sum(1 for k in ("address", "telephone", "description", "foundingDate",
                               "founder", "numberOfEmployees", "legalName", "areaServed")
                   if n.get(k)) + (1 if any(t != "Organization" for t in _types(n)) else 0)
    best = dict(max(orgs, key=richness))
    for n in orgs:                              # fill gaps from duplicates
        if n is best or _clean(n.get("name")) != _clean(best.get("name")):
            continue
        for k, v in n.items():
            best.setdefault(k, v)
    return best


def _address(a: Any) -> str | None:
    if isinstance(a, list):
        a = next((x for x in a if isinstance(x, (dict, str))), None)
    if isinstance(a, str):
        return _clean(a)
    if not isinstance(a, dict):
        return None
    country = a.get("addressCountry")
    if isinstance(country, dict):
        country = country.get("name")
    region = " ".join(p for p in (_clean(a.get("addressRegion")), _clean(a.get("postalCode"))) if p)
    parts = [_clean(a.get("streetAddress")), _clean(a.get("addressLocality")), region or None,
             _clean(country)]
    return ", ".join(p for p in parts if p) or None


def _names(v: Any) -> list[str]:
    out = []
    for x in _list(v):
        n = _clean(x.get("name")) if isinstance(x, dict) else _clean(x)
        if n and n not in out:
            out.append(n)
    return out


def _employees(v: Any) -> int | None:
    if isinstance(v, dict):
        v = v.get("value") or v.get("maxValue") or v.get("minValue")
    try:
        n = int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _area(v: Any) -> str | None:
    names = [(_clean(x.get("name")) if isinstance(x, dict) else _clean(x)) for x in _list(v)]
    names = [n for n in names if n]
    return "; ".join(names[:5]) or None


def _services(nodes: list[dict], org: dict) -> list[str]:
    out: list[str] = []
    candidates = [n for n in nodes if "Service" in _types(n) and not _is_org(n)]
    for offer in _list(org.get("makesOffer")):
        if isinstance(offer, dict):
            candidates.append(offer.get("itemOffered") if isinstance(offer.get("itemOffered"), dict)
                              else offer)
    for n in candidates:
        name = _clean(n.get("name")) if isinstance(n, dict) else None
        if name and name not in out:
            out.append(name)
    return out[:12]


def _people(nodes: list[dict]) -> list[dict]:
    out, seen = [], set()
    for n in nodes:
        if "Person" not in _types(n):
            continue
        name = _clean(n.get("name"))
        if not name or name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "role": _clean(n.get("jobTitle")) or ""})
    return out[:MAX_PEOPLE]


_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _emails(mailto: list[str], page: str, domain: str, cap: int | None = MAX_EMAILS) -> list[str]:
    """Addresses on the company's own domain (or a subdomain), lowercased."""
    found: list[str] = []
    for raw in mailto + _EMAIL.findall(html.unescape(page)):
        e = raw.strip().strip(".").lower()
        host = e.rsplit("@", 1)[-1]
        if "@" in e and (host == domain or host.endswith("." + domain)) and e not in found:
            found.append(e)
    return found[:cap] if cap else found


def _title_name(title: str | None) -> str | None:
    """"Acme | Widgets for Everyone" -> "Acme"."""
    if not title:
        return None
    return re.split(r"\s+[|–—-]\s+", title)[0].strip() or None


def _visible_text(page: str) -> str:
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))


_ROLE_BOX = re.compile(r"^(info|contact|admin|office|hello|support|sales|hr|jobs|careers|marketing|"
                       r"press|media|billing|accounts?|help|team|webmaster|noreply|no-reply|"
                       r"reception|intake|privacy|legal)$")
_CAP_WORD = re.compile(r"[A-Z][a-z]+(?:-[A-Z][a-z]+)?|[A-Z]\.?(?=\s)")


def _name_candidates(text: str) -> list[tuple[str, str, str]]:
    """(first, last, full) for every run of 2-4 adjacent capitalized words.

    Overlapping windows, because staff lists often run names together
    ("Alice Smallfirm Robert B. Partner"); the email match decides which
    windows are real names. Middle words must be initials.
    """
    out = []
    for run in re.finditer(r"(?:(?:[A-Z][a-z]+(?:-[A-Z][a-z]+)?|[A-Z]\.)\s+)+"
                           r"(?:[A-Z][a-z]+(?:-[A-Z][a-z]+)?)", text):
        words = run[0].split()
        for i in range(len(words)):
            for j in range(i + 1, min(i + 4, len(words))):
                first, last, middle = words[i], words[j], words[i + 1:j]
                if len(first) < 2 or len(last) < 2 or first.endswith(".") or last.endswith("."):
                    continue
                if any(len(m.rstrip(".")) > 1 for m in middle):
                    continue
                out.append((first.lower(), last.lower().replace("-", ""), " ".join(words[i:j + 1])))
    return out


_FORMATS = (("flast", lambda f, l: f[0] + l), ("first.last", lambda f, l: f"{f}.{l}"),
            ("firstlast", lambda f, l: f + l), ("first_last", lambda f, l: f"{f}_{l}"),
            ("firstl", lambda f, l: f + l[0]), ("f.last", lambda f, l: f"{f[0]}.{l}"),
            ("first", lambda f, l: f))


def match_emails(emails: list[str], text: str) -> tuple[dict[str, str], dict | None]:
    """Match mailbox names to people named on the page.

    Returns ({email: "Full Name"}, {"format", "matched", "total"}). The
    format is the convention that explains the most mailboxes, which is
    what a phishing assessment wants to know.
    """
    names = _name_candidates(text)
    personal = [e for e in emails if not _ROLE_BOX.match(e.split("@")[0])]
    if not personal or not names:
        return {}, None
    best: tuple[str, dict[str, str]] = ("", {})
    for label, fmt in _FORMATS:
        hits: dict[str, str] = {}
        for e in personal:
            local = e.split("@")[0]
            for f, l, full in names:
                if fmt(f, l) == local:
                    hits.setdefault(e, full)
                    break
        if len(hits) > len(best[1]):
            best = (label, hits)
    label, hits = best
    if len(hits) < 2:
        return {}, None
    return hits, {"format": label, "matched": len(hits), "total": len(personal)}
