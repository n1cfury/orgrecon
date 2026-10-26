"""English Wikipedia infobox collector.

One request per run: the rendered lead section (which holds the company
infobox) of the article Wikidata linked. Used instead of SEC in --light
mode, and as the fallback for non-US companies, which have no EDGAR data:
key people, industry, HQ, listings, revenue, operating income, net income
(with the infobox's year-over-year arrow), and headcount.

Infobox values are free text written by editors, so every parsed field
keeps its year and the report labels it "Wikipedia". Rendered HTML is
parsed rather than wikitext because templates ({{US$}}, {{increase}},
{{plainlist}}) are already expanded there.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote

import requests

from recon.collectors import CollectorError
from recon.http import get_json, user_agent, warn_no_contact

API_URL = "https://en.wikipedia.org/w/api.php"
ARTICLE_PREFIX = "https://en.wikipedia.org/wiki/"
SOURCE_NAME = "Wikipedia"


def collect(article_url: str, contact: str | None = None,
            session: requests.Session | None = None) -> dict[str, Any]:
    """Return {"source", "title", "url", "infobox"}; infobox is None if the
    article has no company infobox."""
    warn_no_contact(contact)
    session = session or requests.Session()
    title = article_title(article_url)
    if not title:
        raise CollectorError(f"{SOURCE_NAME}: not an English Wikipedia article URL")
    data = get_json(session, API_URL, ua=user_agent(contact), source=SOURCE_NAME, params={
        "action": "parse", "page": title, "prop": "text", "section": "0",
        "redirects": "1", "format": "json", "formatversion": "2",
        "disablelimitreport": "1", "disableeditsection": "1"})
    if "error" in data:
        raise CollectorError(f"{SOURCE_NAME}: {data['error'].get('code', 'API error')}")
    parsed = data.get("parse") or {}
    page = parsed.get("title") or title
    return {
        "source": {"name": SOURCE_NAME, "url": API_URL,
                   "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "title": page,
        "url": ARTICLE_PREFIX + page.replace(" ", "_"),
        "infobox": parse_infobox(parsed.get("text") or ""),
    }


def article_title(url: str | None) -> str | None:
    if not url or not url.startswith(ARTICLE_PREFIX):
        return None
    title = unquote(url[len(ARTICLE_PREFIX):]).split("#")[0].replace("_", " ").strip()
    return title or None


# ------------------------------------------------------------ HTML rows --

class _InfoboxParser(HTMLParser):
    """Collect label/data rows of the first `table.infobox` on the page.

    Each row keeps its flat text, its list items / <br>-separated lines,
    and image alt text (the {{increase}}/{{decrease}} arrows are images).
    """
    _HIDDEN = {"style", "script", "sup"}       # CSS, footnote markers

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[dict] = []
        self.above = ""          # infobox title row: usually the legal name
        self._depth = 0          # table nesting inside the infobox
        self._done = False
        self._hidden = 0
        self._cell: str | None = None
        self._cell_depth = 0

    def handle_starttag(self, tag, attrs):
        if self._done:
            return
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "table":
            if self._depth == 0 and "infobox" not in classes:
                return
            self._depth += 1
            return
        if self._depth == 0:
            return
        if tag in self._HIDDEN:
            self._hidden += 1
            return
        if tag == "tr" and self._depth == 1:
            self.rows.append({"label": "", "text": "", "lines": [""], "imgs": []})
            self._cell = None
        elif tag in ("th", "td") and self._depth == 1 and self.rows:
            if "infobox-above" in classes and not self.above:
                self._cell = "above"
            elif "infobox-label" in classes:
                self._cell = "label"
            elif "infobox-data" in classes:
                self._cell = "text"
        elif self._cell == "text":
            if tag in ("li", "br", "p", "div"):
                self._newline()
            elif tag == "img" and a.get("alt"):
                self.rows[-1]["imgs"].append(a["alt"])

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag in self._HIDDEN and self._depth and not self._done:
            self._hidden -= 1

    def handle_endtag(self, tag):
        if self._done or self._depth == 0:
            return
        if tag in self._HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag == "table":
            self._depth -= 1
            if self._depth == 0:
                self._done = True
        elif tag in ("th", "td") and self._depth == 1:
            self._cell = None
        elif tag in ("li", "p", "div") and self._cell == "text":
            self._newline()

    def handle_data(self, data):
        if self._done or self._hidden or not self._cell or not self.rows:
            return
        if self._cell == "above":
            self.above += data
            return
        row = self.rows[-1]
        row[self._cell] += data
        if self._cell == "text":
            row["lines"][-1] += data

    def _newline(self):
        lines = self.rows[-1]["lines"]
        if lines[-1].strip():
            lines.append("")


def _clean(s: str) -> str:
    s = s.replace("‍", "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def infobox_rows(html: str) -> dict[str, dict]:
    """label (lowercased) -> {"text", "items", "imgs"}; first row wins.
    The infobox title is under the key "" (empty label)."""
    p = _InfoboxParser()
    p.feed(html)
    p.close()
    out: dict[str, dict] = {}
    if _clean(p.above):
        out[""] = {"text": _clean(p.above), "items": [_clean(p.above)], "imgs": []}
    for r in p.rows:
        label = _clean(r["label"]).lower()
        if not label or label in out:
            continue
        items = [i for i in (_clean(x) for x in r["lines"]) if i]
        out[label] = {"text": _clean(" ".join(items)), "items": items, "imgs": r["imgs"]}
    return out


# --------------------------------------------------------------- fields --

def parse_infobox(html: str) -> dict[str, Any] | None:
    rows = infobox_rows(html)
    if not rows:
        return None

    def row(*labels):
        return next((rows[l] for l in labels if l in rows), None)

    out = {
        "legal_name": _text(row("")),
        "type": _first_word(row("type")),
        "listings": parse_listings(row("traded as")),
        "industry": _list(row("industry")),
        "founded": parse_founded(row("founded")),
        "founders": _list(row("founders", "founder")),
        "products": _list(row("products", "services")),     # regulation matching only
        "headquarters": _text(row("headquarters")),
        "key_people": parse_people(row("key people")),
        "revenue": parse_money(row("revenue")),
        "operating_income": parse_money(row("operating income")),
        "net_income": parse_money(row("net income")),
        "employees": parse_count(row("number of employees")),
    }
    return out if any(v for k, v in out.items() if k not in ("products", "legal_name")) else None


_REF = re.compile(r"\[[^\]]*\]")


def _text(r: dict | None) -> str | None:
    if not r:
        return None
    t = re.sub(r"\s+([,;])", r"\1", _REF.sub("", r["text"]))
    return re.sub(r"([,;])\1+", r"\1", t).strip(" ,;") or None


def _first_word(r: dict | None) -> str | None:
    t = _text(r)
    return t.split()[0].strip(",;") if t else None


def _list(r: dict | None) -> list[str]:
    if not r:
        return []
    items = r["items"] if len(r["items"]) > 1 else re.split(r"\s*[,;]\s*", r["text"])
    out = []
    for i in items:
        i = _REF.sub("", i).strip()
        i = re.sub(r"\s*\([^)]*\)$", "", i)      # "Henri Nestlé (… branch)"
        if i and i.lower() not in (x.lower() for x in out):
            out.append(i[0].upper() + i[1:])
    return out


def parse_founded(r: dict | None) -> str | None:
    t = _text(r)
    if not t:
        return None
    # "May 7, 1946; 80 years ago (1946-05-07) in Nihonbashi, Tokyo, Japan"
    return t.split(";")[0].strip() or None


_ROLE = re.compile(r"^(?P<name>.+?)\s*\((?P<role>[^()]+)\)\s*$")


def parse_people(r: dict | None) -> list[dict]:
    if not r:
        return []
    items: list[str] = []
    for line in r["items"]:
        if items and line.startswith("("):      # role on its own line, after a <br>
            items[-1] += " " + line
        else:
            items.append(line)
    if len(items) <= 1:     # "A (chairman)B (CEO)" when lines weren't marked up
        items = _split_people(r["text"])
    people = []
    for i in items:
        i = _REF.sub("", i).strip(" ,;")
        if not i or i.lower().startswith("list of"):
            continue
        m = _ROLE.match(i)
        name, role = (m["name"], m["role"]) if m else (i, "")
        people.append({"name": name.strip(), "role": _title_role(role)})
    return people


_ROLE_PAREN = re.compile(r"\(([^()]+)\)")
_ROLE_WORDS = re.compile(r"\b(CEO|CFO|COO|CTO|chair|chairman|chairwoman|chairperson|president|"
                         r"director|officer|founder|executive|vice|managing|head)\b", re.I)


def _split_people(text: str) -> list[str]:
    """Cut after each role parenthetical; "(Jake)"-style nicknames don't cut."""
    out, start = [], 0
    for m in _ROLE_PAREN.finditer(text):
        if _ROLE_WORDS.search(m[1]) or m[1][:1].islower():
            out.append(text[start:m.end()].strip())
            start = m.end()
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return [x for x in out if x]


def _title_role(role: str) -> str:
    acronyms = {"ceo", "cfo", "coo", "cto", "cio", "ciso", "evp", "svp"}
    words = re.split(r"(\W+)", role.strip())
    return "".join(w.upper() if w.lower() in acronyms
                   else w.capitalize() if w.isalpha() and w.lower() not in ("and", "of", "the")
                   else w for w in words)


# Exchange abbreviations as Wikipedia prints them -> names regulations.py
# and the report expect.
_EXCHANGES = {"nyse": "New York Stock Exchange", "nasdaq": "Nasdaq",
              "tyo": "Tokyo Stock Exchange", "tse": "Tokyo Stock Exchange",
              "lse": "London Stock Exchange", "fwb": "Frankfurt Stock Exchange",
              "six": "SIX Swiss Exchange", "euronext": "Euronext", "krx": "Korea Exchange",
              "sehk": "Hong Kong Stock Exchange", "hkex": "Hong Kong Stock Exchange",
              "tsx": "Toronto Stock Exchange", "asx": "Australian Securities Exchange",
              "nse": "National Stock Exchange of India", "bse": "Bombay Stock Exchange",
              "sse": "Shanghai Stock Exchange", "szse": "Shenzhen Stock Exchange",
              "twse": "Taiwan Stock Exchange", "omx": "Nasdaq Nordic", "bmad": "Bolsa de Madrid",
              "bit": "Borsa Italiana", "b3": "B3", "nag": "Nagoya Stock Exchange",
              "otc pink": "OTC Pink", "otcqx": "OTCQX"}
_LISTING = re.compile(r"^(?P<ex>[A-Za-z][\w .&-]{0,40}?)\s*:\s*(?P<ticker>[A-Z0-9][A-Z0-9.\-]{0,11})"
                      r"(?P<rest>.*)$")


def parse_listings(r: dict | None) -> list[dict]:
    if not r:
        return []
    out, seen = [], set()
    for i in r["items"]:
        m = _LISTING.match(_REF.sub("", i).strip())
        if not m:
            continue                # "S&P 500 component" and similar
        ex = _EXCHANGES.get(m["ex"].strip().lower(), m["ex"].strip())
        ticker = m["ticker"] + (" (ADR)" if "ADR" in m["rest"] else "")
        if (ex, ticker) not in seen:
            seen.add((ex, ticker))
            out.append({"exchange": ex, "ticker": ticker})
    return out


# Longest prefixes first so "US$" wins over "$".
_CURRENCY_SYMBOLS = [
    ("US$", "USD"), ("CA$", "CAD"), ("C$", "CAD"), ("A$", "AUD"), ("AU$", "AUD"),
    ("NZ$", "NZD"), ("HK$", "HKD"), ("NT$", "TWD"), ("S$", "SGD"), ("R$", "BRL"),
    ("MX$", "MXN"), ("JP¥", "JPY"), ("CN¥", "CNY"), ("RMB", "CNY"), ("€", "EUR"),
    ("£", "GBP"), ("₩", "KRW"), ("₹", "INR"), ("₽", "RUB"), ("₺", "TRY"), ("R", "ZAR"),
    ("¥", "JPY"), ("$", "USD"),
]
_SCALE = {"thousand": 1e3, "million": 1e6, "mn": 1e6, "m": 1e6, "billion": 1e9, "bn": 1e9,
          "b": 1e9, "trillion": 1e12, "tn": 1e12, "crore": 1e7, "lakh": 1e5}
_AMOUNT = re.compile(r"(?P<neg>[−–-])?\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*"
                     r"(?P<scale>thousand|million|billion|trillion|crore|lakh|mn|bn|tn|[mb])?\b",
                     re.I)
_YEAR = re.compile(r"\((?:FY\s?)?(\d{4})(?:[/–-]\d{2,4})?\)|\bFY\s?(\d{4})\b")
_TRENDS = {"increase": "increase", "decrease": "decrease", "steady": "flat"}


def parse_money(r: dict | None) -> dict | None:
    """"US$4.66 billion (2025)" + Increase arrow -> value/currency/as_of/trend."""
    if not r:
        return None
    text = _REF.sub("", r["text"])
    first = text.split("(US$")[0]            # "¥13 trillion (US$88 billion)": native first
    currency, rest = _currency(first)
    m = _AMOUNT.search(rest)
    if not currency or not m:
        return None
    value = float(m["num"].replace(",", "")) * _SCALE.get((m["scale"] or "").lower(), 1)
    neg = bool(m["neg"])
    year = _year(text)
    trend = next((_TRENDS[a.lower()] for a in r["imgs"] if a.lower() in _TRENDS), None)
    return {"value": -value if neg else value, "currency": currency,
            "as_of": year, "trend": trend}


def _currency(text: str) -> tuple[str | None, str]:
    t = text.strip().lstrip("−–- ")
    neg = text.strip()[:1] in ("−", "–", "-")
    for sym, code in _CURRENCY_SYMBOLS:
        if t.startswith(sym) and (sym != "R" or re.match(r"R\s?\d", t)):
            return code, ("-" if neg else "") + t[len(sym):]
    m = re.match(r"([A-Z]{3})\s*(.*)$", t)
    if m:
        return m[1], ("-" if neg else "") + m[2]
    m = re.match(r"(.*?\d.*?)\s*([A-Z]{3})\b", t)         # "89.5 billion CHF"
    if m:
        return m[2], ("-" if neg else "") + m[1]
    return None, text


def _year(text: str) -> str | None:
    m = _YEAR.search(text) or re.search(r"\b((?:19|20)\d{2})\b", text)
    return next(g for g in m.groups() if g) if m else None


def parse_count(r: dict | None) -> dict | None:
    if not r:
        return None
    text = _REF.sub("", r["text"])
    m = re.search(r"(\d[\d,.]*)", text)
    if not m:
        return None
    raw = m[1].rstrip(".,")
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", raw):     # "94.900" is 94,900, not 94.9
        n = int(re.sub(r"[.,]", "", raw))
    else:
        try:
            n = int(float(raw.replace(",", "")))
        except ValueError:
            return None
        if re.search(r"\bthousand\b", text, re.I):
            n *= 1000
    return {"value": n, "as_of": _year(text)} if n > 0 else None
