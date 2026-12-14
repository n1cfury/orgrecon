"""Press releases: the company's own newsroom first, wire services second.

1. Website. The newsroom (and any RSS/Atom feed) is found from links on
   the home page, then read for headlines with dates: feed entries,
   schema.org articles, or same-site links with a date next to them.
   Passive by default: home page and newsroom come from their latest
   Wayback Machine captures, so the company is never contacted. With
   active=True (--active) both are fetched live instead; this is the only
   part of orgrecon that touches the target's servers.
2. Google News RSS (one request, no key), when the website gives nothing
   recent: results from PR Newswire, Business Wire, GlobeNewswire and the
   company's own domain, keeping only headlines that start with the
   company's name (a wire search for "Verizon" also returns other
   companies' releases that merely mention it).

Many corporate newsrooms render with JavaScript, so their pages hold no
headlines; those companies fall through to step 2.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from recon.collectors import CollectorError, wayback
from recon.collectors.breach import norm_name
from recon.http import get_json, get_text, user_agent

GOOGLE_RSS = "https://news.google.com/rss/search"
WIRES = {"prnewswire.com": "PR Newswire", "businesswire.com": "Business Wire",
         "globenewswire.com": "GlobeNewswire"}
SHOW = 3                     # releases shown in the report
FRESH_DAYS = 365             # website newer than this: no Google request
MAX_ITEMS = 60

_NEWS_PATH = re.compile(r"(?:^|[/_-])(news|newsroom|press|pressroom|press-?releases?|"
                        r"media|media-?cent(?:er|re)|announcements)(?:$|[/._-])", re.I)
_NEWS_TEXT = re.compile(r"^\s*(news(room)?|press( releases?| room| center)?|media( center)?|"
                        r"announcements|in the news)\s*$", re.I)
_MONTH = {m: i + 1 for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_DATE = re.compile(
    r"\b(?:(?P<mon>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+"
    r"(?P<d1>\d{1,2}),?\s+(?P<y1>20\d\d)"
    r"|(?P<y2>20\d\d)-(?P<m2>\d\d)-(?P<d2>\d\d)"
    r"|(?P<m3>\d{1,2})/(?P<d3>\d{1,2})/(?P<y3>20\d\d))\b", re.I)
_ARTICLE_TYPES = {"NewsArticle", "Article", "BlogPosting", "PressRelease", "Report"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _same_site(url: str, domain: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return host == domain or host.endswith("." + domain)


def _clean(s: Any) -> str | None:
    if not isinstance(s, str):
        return None
    s = re.sub(r"\s+", " ", html.unescape(s)).strip()
    return s or None


def parse_date(s: Any) -> str | None:
    """A date in text, RFC 822 (RSS) or ISO (Atom) -> YYYY-MM-DD."""
    if not isinstance(s, str) or not s.strip():
        return None
    s = s.strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        return _valid(m[1])
    try:
        return parsedate_to_datetime(s).date().isoformat()
    except (TypeError, ValueError, IndexError):
        pass
    m = _DATE.search(s)
    if not m:
        return None
    if m["mon"]:
        y, mo, d = m["y1"], _MONTH[m["mon"][:3].lower()], m["d1"]
    elif m["y2"]:
        y, mo, d = m["y2"], m["m2"], m["d2"]
    else:
        y, mo, d = m["y3"], m["m3"], m["d3"]
    return _valid(f"{int(y):04d}-{int(mo):02d}-{int(d):02d}")


def _valid(iso: str) -> str | None:
    try:
        return date.fromisoformat(iso).isoformat()
    except ValueError:
        return None


# ----------------------------------------------------------- website --

class _LinkParser(HTMLParser):
    """Anchors (href, text, offset in the page) and feed <link>s."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, str, tuple[int, int]]] = []
        self.feeds: list[str] = []
        self._a: list | None = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "a" and a.get("href"):
            self._a = [a["href"].strip(), "", self.getpos()]
        elif tag == "link" and "alternate" in a.get("rel", "").lower() and \
                re.search(r"(rss|atom)\+xml", a.get("type", ""), re.I) and a.get("href"):
            self.feeds.append(a["href"].strip())

    def handle_data(self, data):
        if self._a is not None:
            self._a[1] += data

    def handle_endtag(self, tag):
        if tag == "a" and self._a is not None:
            self.anchors.append((self._a[0], " ".join(self._a[1].split()), self._a[2]))
            self._a = None


def _parse_links(page: str) -> _LinkParser:
    p = _LinkParser()
    try:
        p.feed(page)
        p.close()
    except Exception:            # malformed markup: keep what was parsed
        pass
    return p


def find_newsroom(page: str, base_url: str, domain: str) -> dict[str, list[str]]:
    """Newsroom pages and news feeds linked from a home page, best first."""
    p = _parse_links(page)
    scored: dict[str, int] = {}
    for href, text, _ in p.anchors:
        url = urljoin(base_url, href).split("#")[0]
        if not url.startswith(("http://", "https://")) or not _same_site(url, domain):
            continue
        path = urlsplit(url).path
        if path.count("/") > 3 or len(path) > 60:      # an article, not the newsroom
            continue
        score = (3 if re.search(r"press-?releases?", path, re.I) else 0) \
            + (2 if _NEWS_TEXT.match(text or "") else 0) + (1 if _NEWS_PATH.search(path) else 0)
        if score >= 2 or (score and _NEWS_PATH.search(path)):
            scored[url] = max(scored.get(url, 0), score)
    feeds = [urljoin(base_url, f) for f in p.feeds]
    feeds = [f for f in dict.fromkeys(feeds) if _same_site(f, domain) and "comment" not in f.lower()]
    return {"newsroom": sorted(scored, key=lambda u: -scored[u])[:2], "feeds": feeds[:2]}


def parse_feed(text: str, domain: str) -> list[dict]:
    """RSS 2.0 or Atom entries -> items. Bad XML is no items, not an error."""
    try:
        root = ET.fromstring(text.lstrip("﻿").encode("utf-8", "replace"))
    except ET.ParseError:
        return []
    out = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag not in ("item", "entry"):
            continue
        kids = {c.tag.rsplit("}", 1)[-1]: c for c in el}
        title = _clean(kids["title"].text if "title" in kids else None)
        link = kids.get("link")
        url = (link.get("href") or link.text) if link is not None else None
        when = next((kids[k].text for k in ("pubDate", "published", "updated", "date")
                     if k in kids and kids[k].text), None)
        if title and url:
            out.append({"title": title, "url": url.strip(), "date": parse_date(when),
                        "source": "Company website"})
    return out


def parse_newsroom(page: str, base_url: str, domain: str) -> list[dict]:
    """Dated headlines on a newsroom page: schema.org articles, else
    same-site links with a date within a few hundred characters."""
    items = []
    nodes = wayback._jsonld_nodes(re.findall(
        r"<script[^>]*ld\+json[^>]*>(.*?)</script>", page, re.I | re.S))
    for n in nodes:
        if not set(wayback._types(n)) & _ARTICLE_TYPES:
            continue
        title, url = _clean(n.get("headline") or n.get("name")), n.get("url")
        if title and isinstance(url, str):
            items.append({"title": title, "url": urljoin(base_url, url),
                          "date": parse_date(n.get("datePublished")), "source": "Company website"})
    if items:
        return items
    p = _parse_links(page)
    lines = page.split("\n")
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    pos = [starts[ln - 1] + col if ln - 1 < len(starts) else 0 for _, _, (ln, col) in p.anchors]
    for n, (href, text, _) in enumerate(p.anchors):
        url = urljoin(base_url, href).split("#")[0]
        if (not 25 <= len(text) <= 250 or len(text.split()) < 4
                or not url.startswith(("http://", "https://")) or not _same_site(url, domain)):
            continue
        # The date must sit between the neighboring links, so an undated
        # headline doesn't borrow the date of the one before it.
        at = pos[n]
        lo = max(at - 400, pos[n - 1] + 1 if n else 0)
        hi = min(at + 800, pos[n + 1] if n + 1 < len(pos) else len(page))
        near = html.unescape(re.sub(r"<[^>]+>", " ", page[lo:hi]))
        when = parse_date(m.group(0)) if (m := _DATE.search(near)) else None
        if when:
            items.append({"title": text, "url": url, "date": when, "source": "Company website"})
    return items


def _archived(url: str, session: requests.Session, ua: str) -> tuple[str, str] | None:
    """Latest good capture of one URL: (body, YYYY-MM-DD), or None."""
    rows = get_json(session, wayback.CDX_URL, ua=ua, source="Wayback Machine index", params={
        "url": url, "output": "json", "limit": "-1",
        "filter": ["statuscode:200"], "fl": "timestamp,original"})
    cap = wayback._latest(rows)
    if not cap:
        return None
    ts, original = cap
    body = get_text(session, wayback.RAW_URL.format(ts=ts, url=original), ua=ua,
                    source="Wayback Machine snapshot")
    return body, f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"


def from_website(domain: str, home: dict | None, active: bool,
                 session: requests.Session, ua: str) -> dict[str, Any]:
    """home: {"html", "url"} of the archived home page (passive mode)."""
    out: dict[str, Any] = {"items": [], "newsroom": None, "captured": None}

    def fetch(url):
        if active:
            return get_text(session, url, ua=ua, source=f"{domain} (live)"), None
        return _archived(url, session, ua) or (None, None)

    if active:
        base = f"https://{domain}/"
        page = get_text(session, base, ua=ua, source=f"{domain} (live)")
    elif home and home.get("html"):
        base, page = home["url"], home["html"]
    else:
        return out
    links = find_newsroom(page, base, domain)
    for feed in links["feeds"]:
        try:
            body, when = fetch(feed)
        except CollectorError:
            continue
        items = parse_feed(body, domain) if body else []
        if items:
            out.update(items=items, newsroom=feed, captured=when)
            return out
    for url in links["newsroom"]:
        try:
            body, when = fetch(url)
        except CollectorError:
            continue
        if not body:
            continue
        items = parse_newsroom(body, url, domain)
        if not items:                                 # the newsroom may advertise a feed
            for feed in find_newsroom(body, url, domain)["feeds"]:
                try:
                    fbody, fwhen = fetch(feed)
                except CollectorError:
                    continue
                if fbody and (items := parse_feed(fbody, domain)):
                    url, when = feed, fwhen
                    break
        if items:
            out.update(items=items, newsroom=url, captured=when)
            return out
    return out


# ------------------------------------------------------- Google News --

def name_keys(names: list[str]) -> list[str]:
    """Normalized names a company's own headline would start with."""
    keys = []
    for n in names:
        k = norm_name(n)
        if k and len(k) >= 3 and k not in keys:
            keys.append(k)
    return keys


def _headline_key(title: str) -> str:
    s = title.lower().replace("&", " and ").replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def by_company(title: str, keys: list[str]) -> bool:
    h = _headline_key(title)
    return any(h == k or h.startswith(k + " ") for k in keys)


def google_query(names: list[str], domain: str, terms: str | None = None) -> str:
    quoted = " OR ".join(f'"{n}"' for n in list(dict.fromkeys(n for n in names if n))[:3])
    sites = " OR ".join(f"site:{s}" for s in (*WIRES, domain))
    return f"({quoted}) ({sites})" + (f" ({terms})" if terms else "")


def google_news(names: list[str], domain: str, session: requests.Session, ua: str,
                terms: str | None = None) -> list[dict]:
    """Wire-service and own-domain headlines that start with the company's name."""
    names = [n for n in names if n]
    if not names:
        return []
    text = get_text(session, GOOGLE_RSS, ua=ua, source="Google News",
                    params={"q": google_query(names, domain, terms), "hl": "en-US",
                            "gl": "US", "ceid": "US:en"},
                    accept="application/rss+xml,application/xml")
    return parse_google(text, name_keys(names), domain)


def parse_google(text: str, keys: list[str], domain: str) -> list[dict]:
    try:
        root = ET.fromstring(text.encode("utf-8", "replace"))
    except ET.ParseError:
        raise CollectorError("Google News returned an unreadable feed") from None
    out = []
    for it in root.iter("item"):
        src = it.find("source")
        src_host = (urlsplit(src.get("url") or "").hostname or "").lower() if src is not None else ""
        src_host = src_host.removeprefix("www.")
        if src_host in WIRES:
            label = WIRES[src_host]
        elif src_host == domain:
            label = "Company website"
        else:                                   # edge.prnewswire.com etc.: not releases
            continue
        title = _clean(it.findtext("title")) or ""
        if src is not None and src.text and title.endswith(" - " + src.text.strip()):
            title = title[: -len(src.text.strip()) - 3].strip()
        url = (it.findtext("link") or "").strip()
        if label == "Company website" and " | " in title:   # a site page title, not a release
            continue
        if title and url.startswith("https://") and by_company(title, keys):
            out.append({"title": title, "url": url, "date": parse_date(it.findtext("pubDate")),
                        "source": label})
    return out


# ------------------------------------------------------------ collect --

def _merge(*lists: list[dict]) -> list[dict]:
    seen, out = set(), []
    for item in (i for lst in lists for i in lst):
        k = _headline_key(item["title"])
        if k not in seen:
            seen.add(k)
            out.append(item)
    out.sort(key=lambda i: i.get("date") or "", reverse=True)
    return out[:MAX_ITEMS]


def collect(domain: str, names: list[str], home: dict | None = None, active: bool = False,
            contact: str | None = None, session: requests.Session | None = None,
            today: date | None = None) -> dict[str, Any]:
    """Returns {"items": all found (newest first, for leadership matching),
    "shown": the newest SHOW, "origin", "newsroom", "captured", "sources",
    "notes", "google_checked"}."""
    session = session or requests.Session()
    ua = user_agent(contact)
    today = today or datetime.now(timezone.utc).date()
    out: dict[str, Any] = {"items": [], "shown": [], "origin": None, "newsroom": None,
                           "captured": None, "sources": [], "notes": [], "google_checked": False}
    site: dict[str, Any] = {"items": []}
    try:
        site = from_website(domain, home, active, session, ua)
    except CollectorError as exc:
        out["notes"].append(f"{exc} (company newsroom)")
    if site["items"]:
        out["sources"].append({"name": "Company newsroom" + (" (live)" if active else " (archived)"),
                               "url": site["newsroom"], "retrieved_at": _now()})
        out.update(newsroom=site["newsroom"], captured=site["captured"])
    newest = max((i["date"] for i in site["items"] if i.get("date")), default=None)
    fresh = newest and newest >= (today - timedelta(days=FRESH_DAYS)).isoformat()
    wire: list[dict] = []
    if not fresh and names:
        try:
            wire = google_news(names, domain, session, ua)
            out["google_checked"] = True
            out["sources"].append({"name": "Google News (wire services)", "url": GOOGLE_RSS,
                                   "retrieved_at": _now()})
        except CollectorError as exc:
            out["notes"].append(f"{exc} (wire-service press releases)")
    out["items"] = _merge(site["items"], wire)
    out["shown"] = out["items"][:SHOW]
    kinds = {i["source"] == "Company website" for i in out["shown"]}
    out["origin"] = (None if not out["shown"] else "website" if kinds == {True}
                     else "google" if kinds == {False} else "mixed")
    return out
