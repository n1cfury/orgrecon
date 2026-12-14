"""Offline tests. Run: python -m unittest discover -s tests

All fixtures are synthetic responses for a fictional company. They mimic
the shape of real Wikidata SPARQL and SEC companyfacts output (row
multiplication, parent/subsidiary matches, duplicate filings, unreported
Q4) and include hostile values to check escaping.
"""
import io
import re
import subprocess
from datetime import date, datetime, timedelta, timezone
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from recon import http as recon_http  # noqa: E402
from recon import regulations  # noqa: E402
from recon.collectors import edgar_profile  # noqa: E402
from recon.collectors import CollectorError, asn, dns, edgar, rdap, wikidata  # noqa: E402
from recon.normalize import InvalidDomainError, normalize_domain, url_variants  # noqa: E402
from recon.pipeline import build_report  # noqa: E402
from recon.render import _money, render_report  # noqa: E402

recon_http.MIN_INTERVAL = {}   # no SEC throttling in tests

WD = "http://www.wikidata.org/entity/"
CIK = "0000999999"


def uri(q):
    return {"type": "uri", "value": WD + q}


def lit(v, **extra):
    return {"type": "literal", "value": v, **extra}


def example_rows(industries=(("Q11661", "information technology"),
                             ("Q880371", "computer hardware")), exchange=True):
    """Parent Q900001 (rich) + subsidiary Q900002 (sparse, hostile values)."""
    rows = []
    for t, tl in (("Q4830453", "business"), ("Q891723", "public company")):
        for ind, indl in industries:
            for f, fl in (("Q3", "Ada Example"), ("Q4", "Bob <b>Bold</b> Example")):
                row = {
                    "item": uri("Q900001"), "itemLabel": lit("Example Corp", **{"xml:lang": "en"}),
                    "itemDescription": lit("fictional test company"),
                    "type": uri(t), "typeLabel": lit(tl),
                    "industry": uri(ind), "industryLabel": lit(indl),
                    "inception": lit("1984-02-01T00:00:00Z"),
                    "inceptionPrecision": lit("11"),
                    "hq": uri("Q5"), "hqLabel": lit("Springfield"),
                    "ceo": uri("Q6"), "ceoLabel": lit("Carol Chief"),
                    "chair": uri("Q3"), "chairLabel": lit("Ada Example"),
                    "founder": uri(f), "founderLabel": lit(fl),
                    "article": lit("https://en.wikipedia.org/wiki/Example_Corp"),
                }
                if exchange:
                    row.update({"exchange": uri("Q82059"), "exchangeLabel": lit("Nasdaq")})
                rows.append(row)
    rows.append({
        "item": uri("Q900002"), "itemLabel": lit("<script>alert(1)</script> Sub"),
        "article": lit("javascript:alert(1)"),
    })
    return {"head": {"vars": []}, "results": {"bindings": rows}}


def competitor_rows():
    """Two industries shared by Q700001, one by Q700002; Q700003 has no
    English label; Q700004 ranks last and falls past LIMIT."""
    ind = WD + "Q11661 " + WD + "Q880371"
    rows = [
        {"c": uri("Q700001"), "cLabel": lit("Rival Corp"), "cDescription": lit("big rival"),
         "inds": lit(ind), "score": lit("200"), "site": lit("https://rival.com.cn/"),
         "countryLabel": lit("United States")},
        {"c": uri("Q700001"), "cLabel": lit("Rival Corp"), "inds": lit(ind), "score": lit("200"),
         "site": lit("https://www.rival.com/"), "countryLabel": lit("Canada")},
        {"c": uri("Q700001"), "cLabel": lit("Rival Corp"), "inds": lit(ind), "score": lit("200"),
         "site": lit("https://rival.com/products/widget")},
        {"c": uri("Q700003"), "cLabel": lit("Q700003"), "inds": lit(WD + "Q11661"),
         "score": lit("150")},
        {"c": uri("Q700002"), "cLabel": lit("<b>Peer</b> Inc"), "inds": lit(WD + "Q11661"),
         "score": lit("90"), "site": lit("javascript:alert(1)"), "countryLabel": lit("Q30")},
        {"c": uri("Q700005"), "cLabel": lit("Third Co"), "inds": lit(WD + "Q880371"),
         "score": lit("40"), "site": lit("https://third.example/en/about-us.html")},
        {"c": uri("Q700004"), "cLabel": lit("Fourth Co"), "inds": lit(WD + "Q880371"),
         "score": lit("10")},
    ]
    return {"head": {"vars": []}, "results": {"bindings": rows}}


def facts_rows(cik=True, ticker="EXMP"):
    rows = [
        {"kind": lit("listing"), "exchange": uri("Q82059"), "exchangeLabel": lit("Nasdaq"),
         **({"ticker": lit(ticker)} if ticker else {})},
        {"kind": lit("listing"), "exchange": uri("Q82059"), "exchangeLabel": lit("Nasdaq")},
        {"kind": lit("employees"), "value": lit("120000"), "date": lit("2023-01-31T00:00:00Z")},
        {"kind": lit("employees"), "value": lit("133000"), "date": lit("2024-01-31T00:00:00Z")},
        {"kind": lit("employees"), "value": lit("999999")},  # undated: ignored
        {"kind": lit("revenue"), "value": lit("+88400000000"), "unit": uri("Q4917"),
         "date": lit("2024-01-31T00:00:00Z")},
        {"kind": lit("revenue"), "value": lit("+1"), "unit": uri("Q199"),  # unit '1': dropped
         "date": lit("2025-01-31T00:00:00Z")},
        {"kind": lit("operating_income"), "value": lit("+5200000000"), "unit": uri("Q4917"),
         "date": lit("2024-01-31T00:00:00Z")},
    ]
    if cik:
        rows.append({"kind": lit("cik"), "value": lit("999999")})
    return {"results": {"bindings": rows}}


def fact(start, end, val, filed, form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form,
            "fy": 2025, "fp": "Q1"}


def companyfacts():
    """FY ends Jan 31. Q4 FY2025 not reported standalone -> derive from FY - 9mo.

    Revenue concept switched: SalesRevenueNet (old) -> RevenueFromContract (new).
    Q3 appears twice (original + restated); the later filing wins.
    """
    ni = [
        fact("2023-02-01", "2024-01-31", 3_000_000_000, "2024-03-20", "10-K"),
        fact("2024-02-01", "2024-05-03", 800_000_000, "2024-06-05"),
        fact("2024-05-04", "2024-08-02", 900_000_000, "2024-09-05"),
        fact("2024-08-03", "2024-11-01", 1_000_000_000, "2024-12-05"),
        fact("2024-08-03", "2024-11-01", 1_100_000_000, "2025-03-20"),  # restated
        fact("2024-02-01", "2024-11-01", 2_800_000_000, "2024-12-05"),  # 9-month YTD
        fact("2024-02-01", "2025-01-31", 4_200_000_000, "2025-03-20", "10-K"),
    ]
    return {
        "cik": 999999, "entityName": "EXAMPLE CORP",
        "facts": {"us-gaap": {
            "NetIncomeLoss": {"units": {"USD": ni}},
            "SalesRevenueNet": {"units": {"USD": [
                fact("2018-02-01", "2019-01-31", 50e9, "2019-03-20", "10-K")]}},
            "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
                fact("2023-02-01", "2024-01-31", 88e9, "2024-03-20", "10-K"),
                fact("2024-02-01", "2025-01-31", 95.6e9, "2025-03-20", "10-K")]}},
            "OperatingIncomeLoss": {"units": {"USD": [
                fact("2024-02-01", "2025-01-31", -1.25e9, "2025-03-20", "10-K")]}},
        }},
    }


def rdap_bootstrap():
    return {"services": [[["com", "net"], ["https://rdap.example-registry.test/v1/"]],
                         [["org"], ["http://insecure.test/", "https://rdap.org-registry.test/"]]]}


def rdap_domain(expiry="2031-08-13T04:00:00Z"):
    return {
        "objectClassName": "domain", "ldhName": "EXAMPLE.COM",
        "status": ["client transfer prohibited", "client delete prohibited"],
        "events": [{"eventAction": "registration", "eventDate": "1995-08-14T04:00:00Z"},
                   {"eventAction": "expiration", "eventDate": expiry},
                   {"eventAction": "last changed", "eventDate": "2024-08-14T07:01:34Z"}],
        "nameservers": [{"ldhName": "NS2.EXAMPLE-DNS.TEST"}, {"ldhName": "NS1.EXAMPLE-DNS.TEST"}],
        "secureDNS": {"delegationSigned": True},
        "entities": [
            {"roles": ["registrar"], "handle": "292",
             "publicIds": [{"type": "IANA Registrar ID", "identifier": "292"}],
             "vcardArray": ["vcard", [["version", {}, "text", "4.0"],
                                      ["fn", {}, "text", "Example Registrar, Inc."]]],
             "entities": [{"roles": ["abuse"], "vcardArray": ["vcard", [
                 ["fn", {}, "text", ""], ["tel", {"type": "voice"}, "uri", "tel:+1.5555550100"],
                 ["email", {}, "text", "abuse@registrar.test"]]]}]},
            {"roles": ["registrant"], "vcardArray": ["vcard", [
                ["org", {}, "text", "REDACTED FOR PRIVACY"],
                ["adr", {"cc": "US"}, "text", ["", "", "", "", "", "", ""]]]]},
        ],
    }


# name -> type -> list of Answer dicts. Apex sits on a CDN (Cloudflare-like ASN).
ZONE = {
    "example.com": {
        "A": ["104.16.1.1", "104.16.2.2", "not-an-ip"],
        "AAAA": ["2606:4700::1"],
        "MX": ["10 example-com.mail.protection.outlook.com.", "20 mx2.pphosted.com."],
        "NS": ["ns1.example-dns.test.", "ns2.example-dns.test."],
        "TXT": ['"v=spf1 include:spf.protection.outlook.com " "-all"',
                '"google-site-verification=abc123"', '"MS=ms12345678"',
                '"atlassian-domain-verification=xyz"'],
        "CAA": ['0 issue "letsencrypt.org"'],
    },
    "_dmarc.example.com": {"TXT": ['"v=DMARC1; p=quarantine; rua=mailto:d@example.com"']},
    "www.example.com": {"CNAME": ["example.com.cdn.test."]},
    "1.1.16.104.origin.asn.cymru.com": {"TXT": ['"13335 | 104.16.0.0/13 | US | arin | 2014-03-28"']},
    "2.2.16.104.origin.asn.cymru.com": {"TXT": ['"13335 | 104.16.0.0/13 | US | arin | 2014-03-28"']},
    "AS13335.asn.cymru.com": {"TXT": ['"13335 | US | arin | 2010-07-14 | CLOUDFLARENET - Cloudflare, Inc., US"']},
}
TYPE_NUM = {"A": 1, "NS": 2, "CNAME": 5, "MX": 15, "TXT": 16, "AAAA": 28, "CAA": 257}


def doh_answer(zone, name, rtype):
    if name not in zone:
        return {"Status": 3}
    return {"Status": 0, "Answer": [{"name": name, "type": TYPE_NUM[rtype], "TTL": 300, "data": d}
                                   for d in zone[name].get(rtype, [])]}


# ---------------------------------------------------------- SEC fixtures --
# Dates are relative to "now" so the 18-month insider window keeps working.
def _ago(days):
    return (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()


def form4_xml(owner, name, title="", officer=True, director=False, ten=False,
              issuer="0000999999"):
    def b(v):
        return "1" if v else "0"
    return f"""<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <issuer><issuerCik>{issuer}</issuerCik><issuerName>EXAMPLE CORP</issuerName></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>{owner}</rptOwnerCik><rptOwnerName>{name}</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>{b(director)}</isDirector><isOfficer>{b(officer)}</isOfficer>
      <isTenPercentOwner>{b(ten)}</isTenPercentOwner><isOther>0</isOther>
      <officerTitle>{title}</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
</ownershipDocument>"""


FORM4S = {
    "0001": form4_xml("0001", "CHIEF CAROL A", "PRESIDENT &amp; CEO", director=True),
    "0002": form4_xml("0002", "CHIEF CAROL A", "President and CEO", director=True),  # older dup
    "0003": form4_xml("0003", "MONEY MIKE", "EVP, CFO"),
    "0004": form4_xml("0004", "EXAMPLE ADA", officer=False, director=True),
    "0005": form4_xml("0005", "BIG FUND LP", officer=False, ten=True),
    "0006": form4_xml("0006", "OTHER PERSON", "CEO", issuer="0000123456"),  # we're the owner
    "0007": form4_xml("0007", "GONE GARY", "COO"),                          # outside window
    "0008": "<!DOCTYPE x [<!ENTITY a 'b'>]><ownershipDocument/>",          # hostile
}

TENK_HTML = """<html><body><p>Item 1. Business</p>
<p>Our 2,000 employees bonus plan...</p>
<h2>Human Capital</h2><p>As of December&nbsp;31, 2025, we employed approximately
<b>9,600</b> full-time employees worldwide, of whom about 1,200 work in R&amp;D.</p>
</body></html>"""


def submissions(with_10k=True):
    rows = [  # (accession, form, filed, report, primaryDocument)
        ("0000999999-26-000101", "4", _ago(5), _ago(7), "xslF345X05/f4-0001.xml"),
        ("0000999999-26-000102", "4", _ago(40), _ago(42), "xslF345X05/f4-0002.xml"),
        ("0000999999-26-000103", "4", _ago(60), _ago(62), "xslF345X05/f4-0003.xml"),
        ("0000999999-26-000104", "4", _ago(90), _ago(92), "xslF345X05/f4-0004.xml"),
        ("0000999999-26-000105", "4", _ago(100), _ago(102), "xslF345X05/f4-0005.xml"),
        ("0000999999-26-000106", "4", _ago(110), _ago(112), "xslF345X05/f4-0006.xml"),
        ("0000999999-26-000108", "4", _ago(120), _ago(122), "xslF345X05/f4-0008.xml"),
        ("0000999999-26-000020", "10-Q", _ago(80), _ago(95), "exmp-10q.htm"),
        ("0000999999-25-000107", "4", _ago(700), _ago(702), "xslF345X05/f4-0007.xml"),
    ]
    if with_10k:
        rows.insert(7, ("0000999999-26-000010", "10-K", _ago(200), _ago(260), "exmp-20251231.htm"))
    cols = list(zip(*rows))
    return {
        "cik": "999999", "name": "EXAMPLE CORP", "sic": "3841",
        "sicDescription": "SURGICAL & MEDICAL INSTRUMENTS & APPARATUS",
        "tickers": ["EXMP"], "exchanges": ["Nasdaq"],
        "category": "Large accelerated filer", "fiscalYearEnd": "1231",
        "stateOfIncorporation": "DE", "stateOfIncorporationDescription": "DE",
        "addresses": {"business": {"street1": "1 EXAMPLE WAY", "city": "SPRINGFIELD",
                                   "stateOrCountry": "IL", "zipCode": "62701"}},
        "filings": {"recent": {"accessionNumber": list(cols[0]), "form": list(cols[1]),
                               "filingDate": list(cols[2]), "reportDate": list(cols[3]),
                               "primaryDocument": list(cols[4])}},
    }


def archive_route(url):
    m = re.search(r"/f4-(\d{4})\.xml$", url)
    if m:
        return FakeResp(200, text=FORM4S[m.group(1)])
    if url.endswith("exmp-20251231.htm"):
        return FakeResp(200, text=TENK_HTML)
    return FakeResp(404)


# Rendered lead section of a fictional Japanese company's article, shaped
# like MediaWiki's Infobox company output: <br>-separated roles, a nickname
# in parentheses, increase/decrease arrows as images, footnote <sup>s,
# inline <style>, a nested table, and a European thousands separator.
INFOBOX_HTML = """<div class="mw-parser-output"><style>.x{color:red}</style>
<table class="infobox ib-company vcard"><tbody>
<tr><th colspan="2" class="infobox-above fn org">Kaisha Example K.K.</th></tr>
<tr><th scope="row" class="infobox-label">Type</th><td class="infobox-data"><a href="/wiki/Public_company">Public</a></td></tr>
<tr><th scope="row" class="infobox-label">Traded as</th><td class="infobox-data"><div class="plainlist"><ul>
<li><a href="/wiki/TSE">TYO</a>: <a href="https://jpx.test">9999</a></li>
<li><a href="/wiki/NYSE">NYSE</a>:&#160;<a href="https://nyse.test">KXMP</a> (ADR)</li>
<li>Nikkei 225 component</li></ul></div></td></tr>
<tr><th scope="row" class="infobox-label">Industry</th><td class="infobox-data">Medical devices<br>Health care</td></tr>
<tr><th scope="row" class="infobox-label">Founded</th><td class="infobox-data">7 May 1946<span>; 80 years ago</span> in Tokyo</td></tr>
<tr><th scope="row" class="infobox-label">Founders</th><td class="infobox-data">Taro Example<br>Hanako Example</td></tr>
<tr><th scope="row" class="infobox-label">Headquarters</th><td class="infobox-data"><div class="locality">Minato, Tokyo</div>,<div class="country">Japan</div></td></tr>
<tr><th scope="row" class="infobox-label">Key&#160;people</th><td class="infobox-data">Jiro (JJ) Example<br>(chairman and CEO)<sup class="reference">[1]</sup><br>Eve &lt;script&gt;x&lt;/script&gt; Finance (CFO)</td></tr>
<tr><th scope="row" class="infobox-label">Revenue</th><td class="infobox-data"><img alt="Increase" src="//up.png"> &#165;12.48 trillion (2025)<sup>[2]</sup> (US$78.8 billion)</td></tr>
<tr><th scope="row" class="infobox-label">Operating income</th><td class="infobox-data"><img alt="Decrease" src="//d.png"> &#8722;&#165;1.4 trillion (FY2025)</td></tr>
<tr><th scope="row" class="infobox-label">Net income</th><td class="infobox-data"><img alt="Decrease" src="//d.png"> &#165;970 billion (2025)</td></tr>
<tr><th scope="row" class="infobox-label">Number of employees</th><td class="infobox-data">94.900 (2026)</td></tr>
<tr><td colspan="2"><table class="nested"><tr><th class="infobox-label">Revenue</th><td class="infobox-data">$1</td></tr></table></td></tr>
<tr><th scope="row" class="infobox-label">Website</th><td class="infobox-data">example.jp</td></tr>
</tbody></table><p>Kaisha Example is a fictional company.</p></div>"""


# Homepage of a fictional small law firm, as a WordPress SEO plugin and
# theme would emit it: a bare Organization node plus a richer
# LegalService node, Service offerings, a broken JSON-LD block, staff
# mailto links, and hostile values.
SITE_HTML = """<!doctype html><html><head>
<title>Smallfirm | Business &amp; Real Estate Attorneys</title>
<meta name="description" content="Business attorneys in Springfield.">
<meta property="og:site_name" content="Smallfirm Law">
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[
 {"@type":"WebSite","name":"Smallfirm Law"},
 {"@type":"Organization","@id":"/#organization","name":"Smallfirm, Partner & Co, LLP","logo":"x.png"}]}</script>
<script type="application/ld+json">{ not json </script>
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[
 {"@type":["LegalService","LocalBusiness"],"name":"Smallfirm, Partner & Co, LLP",
  "alternateName":"Smallfirm Law","telephone":"+15555550123",
  "description":"Business law <b>and</b> real estate law.",
  "foundingDate":"2001",
  "address":{"@type":"PostalAddress","streetAddress":"1 Main St #200","addressLocality":"Springfield",
             "addressRegion":"IL","postalCode":"62701","addressCountry":"US"},
  "areaServed":{"@type":"AdministrativeArea","name":"Sangamon County, IL"},
  "sameAs":["https://www.linkedin.com/company/smallfirm","javascript:alert(1)"]},
 {"@type":"Service","name":"Business Law","provider":{"@id":"#business"}},
 {"@type":"Service","name":"Title Insurance","provider":{"@id":"#business"}},
 {"@type":"Person","name":"Pat Partner","jobTitle":"Managing Partner"}]}</script>
</head><body><nav>Our Team Alice Smallfirm Robert B. Partner Carol Associate Dan Evil-Name</nav>
<a href="mailto:asmallfirm@example.com">Email</a> <a href="mailto:RPARTNER@example.com?subject=hi">x</a>
<a href="mailto:info@example.com">info</a> <a href="mailto:someone@gmail.com">no</a>
<a href="tel:555-555-0123">Call</a> Reach cassociate@example.com or devilname@mail.example.com.
</body></html>"""

CA_HEADER = '"Organization Name","Date(s) of Breach  (if known)","Reported Date"\n'
CDX_HIT = [["timestamp", "original"], ["20260801120000", "https://example.com/"]]


def wp_parse(text, title="Example Corp"):
    return {"parse": {"title": title, "pageid": 1, "text": text}}


def google_rss(items):
    """items: (title, source_host, pubDate)."""
    body = "".join(
        f"<item><title>{t} - Src</title><link>https://news.google.com/rss/articles/{i}</link>"
        f"<pubDate>{d}</pubDate><source url=\"https://{h}\">Src</source></item>"
        for i, (t, h, d) in enumerate(items))
    return f"<?xml version=\"1.0\"?><rss><channel>{body}</channel></rss>"


class FakeResp:
    def __init__(self, status, payload=None, headers=None, text=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.content = text.encode("utf-8") if text is not None else None
        self.encoding = "utf-8"

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Routes by URL; SPARQL split by query text. Values: payload or callable."""

    def __init__(self, main=None, facts=None, sec=None, tickers=None, bootstrap=None,
                 rdap=None, zone=None, doh=None, subs=None, archive=None, wikipedia=None,
                 cdx=None, snapshot=None, hibp=None, caag=None, efts=None, competitors=None,
                 google=None, live=None):
        self.routes = {"main": main or FakeResp(200, example_rows()),
                       "facts": facts or FakeResp(200, facts_rows()),
                       "sec": sec or FakeResp(200, companyfacts()),
                       "tickers": tickers or FakeResp(200, {"0": {"cik_str": 999999,
                                                                  "ticker": "EXMP"}}),
                       "bootstrap": bootstrap or FakeResp(200, rdap_bootstrap()),
                       "rdap": rdap or FakeResp(200, rdap_domain()),
                       "subs": subs or FakeResp(200, submissions()),
                       "archive": archive or archive_route,
                       "wikipedia": wikipedia or FakeResp(200, wp_parse("<p>No infobox.</p>"))}
        self.routes["cdx"] = cdx or FakeResp(200, [["timestamp", "original"]])  # no capture
        self.routes["snapshot"] = snapshot or FakeResp(200, text=SITE_HTML)
        self.routes["hibp"] = hibp or FakeResp(200, [])
        self.routes["caag"] = caag or FakeResp(200, text=CA_HEADER)
        self.routes["efts"] = efts or FakeResp(200, {"hits": {"hits": []}})
        self.routes["competitors"] = competitors or FakeResp(200, competitor_rows())
        self.routes["google"] = google or FakeResp(200, text=google_rss([]))
        self.routes["live"] = live or FakeResp(200, text=SITE_HTML)
        self.google_queries = []
        self.efts_all = []
        self.wp_titles = []
        self.zone = ZONE if zone is None else zone
        self.doh = doh  # override: response/exception/list for every DoH call
        self.calls = []
        self.dns_names = []

    def get(self, url, params=None, headers=None, timeout=None):
        if "wikidata" in url:
            q = params["query"]
            key = "facts" if "?kind" in q else "competitors" if "?inds" in q else "main"
        elif "haveibeenpwned.com" in url:
            key = "hibp"
        elif "oag.ca.gov" in url:
            key = "caag"
        elif "news.google.com" in url:
            key = "google"
            self.google_queries.append(params["q"])
        elif "efts.sec.gov" in url:
            key = "efts"
            self.efts_params = params
            self.efts_all.append(params)
        elif "web.archive.org/cdx" in url:
            key = "cdx"
        elif "web.archive.org/web/" in url:
            key = "snapshot"
            self.calls.append((key, url, timeout))
            r = self.routes[key]
            r = r.pop(0) if isinstance(r, list) else r(url) if callable(r) else r
            if isinstance(r, Exception):
                raise r
            return r
        elif "wikipedia.org" in url:
            key = "wikipedia"
            self.wp_titles.append(params["page"])
        elif "company_tickers" in url:
            key = "tickers"
        elif "data.iana.org" in url:
            key = "bootstrap"
        elif "/domain/" in url:
            key = "rdap"
            self.calls.append((key, url, timeout))
            r = self.routes[key]
            if callable(r):
                return r(url)
            return r if not isinstance(r, list) else r.pop(0)
        elif "/Archives/edgar/" in url:
            self.calls.append(("archive", url, timeout))
            r = self.routes["archive"]
            r = r(url) if callable(r) else r
            if isinstance(r, Exception):
                raise r
            return r
        elif "data.sec.gov/submissions" in url:
            key = "subs"
        elif re.match(r"https://(www\.)?example\.com/", url):
            key = "live"
            self.calls.append((key, url, timeout))
            r = self.routes[key]
            r = r(url) if callable(r) else r
            if isinstance(r, Exception):
                raise r
            return r
        elif "dns-query" in url:
            self.calls.append(("dns", headers, timeout))
            self.dns_names.append((params["name"], params["type"]))
            if self.doh is not None:
                r = self.doh.pop(0) if isinstance(self.doh, list) else self.doh
                if isinstance(r, Exception):
                    raise r
                return r
            return FakeResp(200, doh_answer(self.zone, params["name"], params["type"]))
        else:
            key = "sec"
        self.calls.append((key, headers, timeout))
        r = self.routes[key]
        if isinstance(r, list):
            r = r.pop(0)
        elif callable(r):
            r = r(url, params)
        if isinstance(r, Exception):
            raise r
        return r


def biz_calls(s):
    return [k for k, *_ in s.calls if k in ("main", "facts", "tickers", "subs", "sec", "wikipedia")]


# ----------------------------------------------------------------- tests --

class NormalizeTests(unittest.TestCase):
    def test_variants_of_input(self):
        for raw in ("example.com", "www.example.com", "WWW.Example.COM",
                    "https://www.example.com/en-us/shop", "http://example.com:8080/x?y=1#z",
                    "  example.com.  "):
            self.assertEqual(normalize_domain(raw), "example.com", raw)

    def test_rejects(self):
        for raw in ("not a domain", "", "localhost", "192.168.1.1", "-bad-.com",
                    "javascript:alert(1)", "a..com", "http://", "exa_mple.com"):
            with self.assertRaises(InvalidDomainError, msg=raw):
                normalize_domain(raw)

    def test_idn(self):
        self.assertEqual(normalize_domain("bücher.de"), "xn--bcher-kva.de")

    def test_url_variants(self):
        v = url_variants("example.com")
        self.assertEqual(len(v), 8)
        q = wikidata.build_query("example.com")
        self.assertIn("<https://www.example.com/>", q)
        self.assertNotIn("CONTAINS", q.upper())

    def test_facts_query_rejects_bad_qid(self):
        with self.assertRaises(ValueError):
            wikidata.build_facts_query("Q1 } DROP")


class WikidataParseTests(unittest.TestCase):
    def setUp(self):
        self.res = wikidata.parse_response("example.com", example_rows())
        self.rec = self.res["record"]

    def test_picks_richest_item(self):
        self.assertEqual(self.rec["id"], "Q900001")
        self.assertEqual([m["id"] for m in self.res["other_matches"]], ["Q900002"])

    def test_dedupe(self):
        self.assertEqual(self.rec["type"]["instance_of"], ["business", "public company"])
        self.assertEqual(self.rec["industry"], ["information technology", "computer hardware"])
        self.assertEqual(self.rec["type"]["ownership"], "Public")

    def test_people_roles(self):
        people = {p["name"]: p["role"] for p in self.rec["key_people"]}
        self.assertEqual(people["Ada Example"], "Chair, Founder")
        self.assertEqual(self.rec["key_people"][0]["name"], "Carol Chief")

    def test_founded_precision(self):
        self.assertEqual(self.rec["founded"], "February 1, 1984")
        self.assertEqual(wikidata.format_time("+1984-02-00T00:00:00Z", 10), "February 1984")
        self.assertEqual(wikidata.format_time("-0500-00-00T00:00:00Z", 9), "500 BCE")

    def test_facts(self):
        f = wikidata.parse_facts(facts_rows())
        self.assertEqual(f["cik"], CIK)
        self.assertEqual(f["listings"], [{"exchange": "Nasdaq", "ticker": "EXMP"}])
        self.assertEqual(f["employees"], {"value": 133000, "as_of": "2024-01-31", "currency": None})
        self.assertEqual(f["revenue"]["value"], 88.4e9)
        self.assertEqual(f["revenue"]["currency"], "USD")

    def test_no_match(self):
        res = wikidata.parse_response("nope.example", {"results": {"bindings": []}})
        self.assertFalse(res["found"])


class WikidataMatchTests(unittest.TestCase):
    def rows(self, *items):
        return {"results": {"bindings": [
            {"item": uri(q), "itemLabel": lit(name), "site": lit(site), "sitelinks": lit(str(sl))}
            for q, name, site, sl in items]}}

    def test_locale_path_parent_beats_stray_exact_match(self):
        r = wikidata.parse_response("example.com", self.rows(
            ("Q900003", "Defunct Namesake", "http://www.example.com/", 1),
            ("Q900001", "Example Group", "https://www.example.com/en/", 114),
            ("Q900001", "Example Group", "https://www.example.com/ja/", 114),
            ("Q900004", "Example Exec", "https://www.example.com/leadership/bob.html", 19),
            ("Q900005", "Example Film", "http://example.com/BFG", 40)))
        self.assertEqual(r["record"]["name"], "Example Group")
        self.assertEqual([m["id"] for m in r["other_matches"]], ["Q900003"])

    def test_only_deep_links_is_not_found(self):
        r = wikidata.parse_response("example.com", self.rows(
            ("Q900004", "Some Product", "https://example.com/products/x", 3)))
        self.assertFalse(r["found"])
        self.assertIsNone(r["record"])

    def test_site_rank(self):
        for site, want in (("https://example.com", 2), ("https://www.example.com/", 2),
                           ("https://example.com/en-us/", 1), ("https://example.com/en_US/index.html", 1),
                           ("https://example.com/global/", 1), ("https://example.com/leo/", 0),
                           ("https://example.com/en/products/", 0)):
            self.assertEqual(wikidata.site_rank(site), want, site)

    def test_query_searches_by_host(self):
        q = wikidata.build_query("example.co.jp")
        self.assertIn('haswbstatement:P856 example"', q)
        self.assertIn(r'^https?://(www\\.)?example\\.co\\.jp([/?#:]|$)', q)
        self.assertIn("<https://www.example.co.jp/>", q)
        self.assertEqual(wikidata.search_term("shop.my-brand.com"), "my brand")


class WikipediaTests(unittest.TestCase):
    def setUp(self):
        from recon.collectors import wikipedia
        self.wp = wikipedia
        self.box = wikipedia.parse_infobox(INFOBOX_HTML)

    def test_fields(self):
        b = self.box
        self.assertEqual(b["type"], "Public")
        self.assertEqual(b["listings"], [{"exchange": "Tokyo Stock Exchange", "ticker": "9999"},
                                         {"exchange": "New York Stock Exchange", "ticker": "KXMP (ADR)"}])
        self.assertEqual(b["industry"], ["Medical devices", "Health care"])
        self.assertEqual(b["founded"], "7 May 1946")
        self.assertEqual(b["founders"], ["Taro Example", "Hanako Example"])
        self.assertEqual(b["headquarters"], "Minato, Tokyo, Japan")
        self.assertEqual(b["employees"], {"value": 94_900, "as_of": "2026"})

    def test_people(self):
        self.assertEqual(self.box["key_people"], [
            {"name": "Jiro (JJ) Example", "role": "Chairman and CEO"},
            {"name": "Eve <script>x</script> Finance", "role": "CFO"}])
        row = {"text": "Ann One (chairman)Bob (Bobby) Two (president & CEO)", "items": [], "imgs": []}
        self.assertEqual([p["name"] for p in self.wp.parse_people(row)], ["Ann One", "Bob (Bobby) Two"])

    def test_money(self):
        self.assertEqual(self.box["revenue"], {"value": 12.48e12, "currency": "JPY",
                                               "as_of": "2025", "trend": "increase"})
        self.assertEqual(self.box["operating_income"]["value"], -1.4e12)
        self.assertEqual(self.box["net_income"]["trend"], "decrease")

        def money(text):
            m = self.wp.parse_money({"text": text, "items": [text], "imgs": []})
            return m and (m["value"], m["currency"], m["as_of"])
        self.assertEqual(money("US$4.66 billion (2025)"), (4.66e9, "USD", "2025"))
        self.assertEqual(money("CHF 89.49 billion (2025)"), (89.49e9, "CHF", "2025"))
        self.assertEqual(money("€36.8 billion (2025)"), (36.8e9, "EUR", "2025"))
        self.assertEqual(money("₹2,40,893 crore (FY2024)"), (240893e7, "INR", "2024"))
        self.assertEqual(money("89.5 billion SEK (2023)"), (89.5e9, "SEK", "2023"))
        self.assertIsNone(money("Undisclosed"))

    def test_no_infobox(self):
        self.assertIsNone(self.wp.parse_infobox("<p>Just prose.</p><table class='wikitable'></table>"))

    def test_article_title(self):
        self.assertEqual(self.wp.article_title("https://en.wikipedia.org/wiki/Nestl%C3%A9"), "Nestlé")
        self.assertIsNone(self.wp.article_title("https://evil.test/wiki/X"))


class WaybackTests(unittest.TestCase):
    def setUp(self):
        from recon.collectors import wayback
        self.wb = wayback
        self.site = wayback.parse_page(SITE_HTML, "example.com")

    def test_business_fields(self):
        s = self.site
        self.assertEqual(s["name"], "Smallfirm, Partner & Co, LLP")
        self.assertEqual(s["alternate_name"], "Smallfirm Law")
        self.assertEqual(s["types"], ["LegalService", "LocalBusiness"])
        self.assertEqual(s["telephone"], "+15555550123")
        self.assertEqual(s["address"], "1 Main St #200, Springfield, IL 62701, US")
        self.assertEqual(s["founded"], "2001")
        self.assertEqual(s["area_served"], "Sangamon County, IL")
        self.assertEqual(s["services"], ["Business Law", "Title Insurance"])
        self.assertEqual(s["people"], [{"name": "Pat Partner", "role": "Managing Partner"}])
        self.assertEqual(s["same_as"], ["https://www.linkedin.com/company/smallfirm"])

    def test_emails_and_format(self):
        s = self.site
        self.assertEqual(s["emails"], ["asmallfirm@example.com", "rpartner@example.com",
                                       "info@example.com", "cassociate@example.com",
                                       "devilname@mail.example.com"])
        self.assertEqual(s["email_pattern"], {"format": "flast", "matched": 4, "total": 4})
        self.assertEqual(s["email_owners"]["rpartner@example.com"], "Robert B. Partner")

    def test_meta_fallback_without_jsonld(self):
        s = self.wb.parse_page("<title>Acme Widgets | Home</title>"
                               "<meta name='description' content='We make widgets.'>", "acme.test")
        self.assertEqual((s["name"], s["description"], s["jsonld"]),
                         ("Acme Widgets", "We make widgets.", False))

    def test_latest_capture(self):
        self.assertEqual(self.wb._latest(CDX_HIT), ("20260801120000", "https://example.com/"))
        self.assertIsNone(self.wb._latest([["timestamp", "original"]]))
        self.assertIsNone(self.wb._latest([["h"], ["x", "javascript:1"]]))
        self.assertEqual(self.wb._phone("tel://877-269-6837"), "877-269-6837")
        self.assertIsNone(self.wb._phone("javascript:void(0)"))

    def test_collect_uses_raw_capture(self):
        s = FakeSession(cdx=FakeResp(200, CDX_HIT))
        out = self.wb.collect("example.com", contact="x", session=s)
        url = next(u for k, u, _ in s.calls if k == "snapshot")
        self.assertEqual(url, "https://web.archive.org/web/20260801120000id_/https://example.com/")
        self.assertEqual(out["snapshot"]["date"], "2026-08-01")
        self.assertNotIn("example.com", [u.split("/")[2] for k, u, _ in s.calls
                                         if k == "snapshot" and not u.startswith("https://web.archive.org")])


TODAY = date(2026, 10, 25)
CA_CSV = CA_HEADER + "\n".join([
    '"Example Corp","07/01/2026","08/17/2026"',                       # exact, recent
    '"Example Corp, Inc. (d/b/a Exmp Labs)","02/21/2019","05/30/2019"',
    '"Example Corp Health Plan","","04/12/2024"',                     # related, no breach date
    '"Examples Unlimited LLC","01/01/2025","02/01/2025"',             # different company
    '"Apple Valley Unified School District","11/04/2019","06/12/2020"',
    '"bad row"',
    '"Old Corp","13/45/2010","n/a"',
])
HIBP_ROWS = [
    {"Name": "ExampleCorp", "Title": "Example Corp", "Domain": "example.com",
     "BreachDate": "2014-03-01", "AddedDate": "2014-05-01T00:00:00Z", "PwnCount": 1200000,
     "DataClasses": ["Email addresses", "Passwords"], "IsVerified": True},
    {"Name": "ExampleSpam", "Title": "Spam list", "Domain": "example.com",
     "BreachDate": "2025-01-01", "AddedDate": "2025-02-01T00:00:00Z", "IsSpamList": True},
    {"Name": "Other", "Domain": "other.test", "BreachDate": "2025-01-01"},
]


class BreachTests(unittest.TestCase):
    def setUp(self):
        from recon.collectors import breach
        self.b = breach

    def test_norm_name(self):
        n = self.b.norm_name
        self.assertEqual(n("Dillon, Miller, Ahuja, & Boss, LLP"), "dillon miller ahuja and boss")
        self.assertEqual(n("The Example Group, Inc."), "example")
        self.assertEqual(n(None), "")

    def test_ca_ag_matching(self):
        ev = self.b.parse_ca_ag(CA_CSV, ["Example Corp"])
        got = [(e["title"], e["exact"], e["breach_date"], e["disclosed"]) for e in ev]
        self.assertEqual(got, [
            ("Example Corp", True, "2026-07-01", "2026-08-17"),
            ("Example Corp, Inc. (d/b/a Exmp Labs)", True, "2019-02-21", "2019-05-30")])
        self.assertEqual(self.b.parse_ca_ag(CA_CSV, ["Exmp Labs"])[0]["exact"], True)  # d/b/a alias

    def test_related_entity_needs_multiword_name(self):
        csv_ = CA_HEADER + '"Acme Widgets Health Plan","","04/12/2024"\n"Acme Hotels","01/01/2024","02/01/2024"'
        ev = self.b.parse_ca_ag(csv_, ["Acme Widgets, Inc."])
        self.assertEqual([(e["title"], e["exact"]) for e in ev],
                         [("Acme Widgets Health Plan (related entity)", False)])

    def test_one_word_names_need_exact_match(self):
        self.assertEqual(self.b.parse_ca_ag(CA_CSV, ["Apple"]), [])

    def test_hibp_skips_spam_and_other_domains(self):
        ev = self.b.parse_hibp(HIBP_ROWS, "example.com")
        self.assertEqual([e["title"] for e in ev], ["Example Corp"])
        self.assertIn("1,200,000 accounts", ev[0]["detail"])

    def test_sec_items_from_index(self):
        filings = [{"form": "8-K", "items": "1.05,9.01", "filingDate": "2026-07-31",
                    "accessionNumber": "0000999999-26-000200"},
                   {"form": "8-K", "items": "2.02", "filingDate": "2026-08-04",
                    "accessionNumber": "x"},
                   {"form": "8-K/A", "items": "1.05", "filingDate": "2026-09-30",
                    "accessionNumber": "0000999999-26-000300"}]
        ev = self.b.sec_from_filings(CIK, filings)
        self.assertEqual([e["disclosed"] for e in ev], ["2026-07-31", "2026-09-30"])
        self.assertIn("(update)", ev[1]["title"])
        self.assertEqual(ev[0]["url"], "https://www.sec.gov/Archives/edgar/data/999999/000099999926000200/")

    def test_status_colors(self):
        a = lambda ev, checked=("x",): self.b.assess(ev, list(checked), today=TODAY)
        def ev(breach=None, disclosed=None, exact=True):
            return {"source": "s", "title": f"t{breach}{disclosed}{exact}", "breach_date": breach,
                    "disclosed": disclosed, "exact": exact}
        self.assertEqual(a([])["status"], "green")
        self.assertEqual(a([], checked=())["status"], "unknown")
        old = a([ev("2013-11-27", "2013-12-20")])
        self.assertEqual((old["status"], old["label"]),
                         ("green", "No known breach in the last 10 years (last known: 2013)"))
        mid = a([ev("2019-02-21", "2019-05-30"), ev("2023-01-01", "2023-03-01")])
        self.assertEqual((mid["status"], mid["label"]),
                         ("yellow", "Breached within the last 10 years (2023, 2019)"))
        red = a([ev("2026-07-01", "2026-08-17"), ev("2019-01-01", "2019-02-01")])
        self.assertEqual((red["status"], red["label"]),
                         ("red", "Recent breach (2026): likely under active investigation"))
        self.assertEqual(a([ev(None, "2026-09-30")])["status"], "red")            # SEC: filing date only
        self.assertEqual(a([ev("2026-07-01", "2026-08-17", exact=False)])["status"], "yellow")
        self.assertEqual(a([ev("2016-11-01", "2016-12-01")])["status"], "yellow")  # inside 10 years
        self.assertEqual(a([ev("2016-09-01", "2016-11-01")])["status"], "green")   # breach date rules


class EdgarParseTests(unittest.TestCase):
    def setUp(self):
        self.fin = edgar.parse_companyfacts(companyfacts())

    def test_revenue_uses_newest_concept(self):
        self.assertEqual(self.fin["revenue"]["value"], 95.6e9)
        self.assertIn("RevenueFromContract", self.fin["revenue"]["concept"])
        self.assertEqual(self.fin["revenue"]["period"], "Fiscal year ended Jan 31, 2025")

    def test_negative_operating_income(self):
        self.assertEqual(self.fin["operating_income"]["value"], -1.25e9)

    def test_q4_derived_and_trend(self):
        e = self.fin["earnings"]
        # Q4 = 4.2B - 2.8B = 1.4B; previous = restated Q3 1.1B
        self.assertEqual(e["latest"]["value"], 1.4e9)
        self.assertTrue(e["latest"]["derived"])
        self.assertEqual(e["previous"]["value"], 1.1e9)
        self.assertEqual(e["trend"], "increase")

    def test_decrease(self):
        cf = companyfacts()
        cf["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"].append(
            fact("2025-02-01", "2025-05-02", 300_000_000, "2025-06-05"))
        e = edgar.parse_companyfacts(cf)["earnings"]
        self.assertEqual(e["trend"], "decrease")
        self.assertEqual(e["latest"]["label"], "Quarter ended May 2, 2025")

    def test_gap_means_no_trend(self):
        cf = companyfacts()
        cf["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"].append(
            fact("2025-08-02", "2025-10-31", 300_000_000, "2025-12-05"))
        self.assertIsNone(edgar.parse_companyfacts(cf)["earnings"]["trend"])

    def test_empty(self):
        self.assertIsNone(edgar.parse_companyfacts({"facts": {}}))


class RegulationTests(unittest.TestCase):
    def test_industry_keywords(self):
        names = lambda texts, **kw: [r["name"] for r in regulations.assess(
            texts, public=kw.get("public", False), exchanges=kw.get("ex", []),
            sec_filer=kw.get("sec", False))]
        self.assertEqual(names(["health care"]), ["HIPAA"])
        self.assertEqual(names(["medical device"]), ["FDA 21 CFR"])
        self.assertIn("GLBA", names(["banking"]))
        self.assertEqual(names(["higher education"]), ["FERPA"])
        self.assertEqual(names(["software"]), [])
        self.assertEqual(names(["bankruptcy law"]), [])  # word boundary
        self.assertEqual(names(["software"], public=True, ex=["Nasdaq"]), ["SOX"])
        self.assertEqual(names(["software"], public=True, ex=["Tokyo Stock Exchange"]), [])

    def test_size_band(self):
        self.assertEqual(regulations.size_band(12), "Small")
        self.assertEqual(regulations.size_band(400), "Mid-size")
        self.assertEqual(regulations.size_band(5000), "Large")
        self.assertEqual(regulations.size_band(133000), "Enterprise")
        self.assertIsNone(regulations.size_band(None))


class RdapTests(unittest.TestCase):
    def test_parse(self):
        w = rdap.parse_rdap(rdap_domain(), today=date(2026, 10, 17))
        self.assertEqual(w["registrar"], {"name": "Example Registrar, Inc.", "iana_id": "292"})
        self.assertEqual(w["abuse_contact"], {"email": "abuse@registrar.test", "phone": "+1.5555550100"})
        self.assertEqual(w["registrant"], {"org": "Redacted", "country": "US"})
        self.assertEqual(w["created"], "1995-08-14")
        self.assertEqual(w["age_years"], 31.2)
        self.assertFalse(w["expiring_soon"])
        self.assertTrue(w["dnssec"])
        self.assertEqual(w["nameservers"], ["ns1.example-dns.test", "ns2.example-dns.test"])

    def test_expiring_soon(self):
        w = rdap.parse_rdap(rdap_domain("2026-11-01T00:00:00Z"), today=date(2026, 10, 17))
        self.assertTrue(w["expiring_soon"])
        self.assertEqual(w["days_to_expiry"], 15)

    def test_https_base_only(self):
        self.assertEqual(rdap._rdap_base(rdap_bootstrap(), "org"), "https://rdap.org-registry.test/")
        self.assertIsNone(rdap._rdap_base(rdap_bootstrap(), "zz"))

    def test_no_rdap_for_tld(self):
        s = FakeSession()
        res = rdap.collect("example.zz", contact="x", session=s)
        self.assertFalse(res["available"])
        self.assertIn(".zz", res["reason"])

    def test_walks_up_from_subdomain(self):
        def route(url):
            return FakeResp(200, rdap_domain()) if url.endswith("/domain/example.com") \
                else FakeResp(404)
        s = FakeSession(rdap=route)
        res = rdap.collect("shop.example.com", contact="x", session=s)
        self.assertEqual(res["domain"], "example.com")
        self.assertEqual([u for k, u, _ in s.calls if k == "rdap"][-1],
                         "https://rdap.example-registry.test/v1/domain/example.com")


class DnsTests(unittest.TestCase):
    def setUp(self):
        self.s = FakeSession()
        self.res = dns.collect("example.com", resolver=dns.Resolver(self.s, "x"))

    def test_records(self):
        rec = self.res["records"]
        self.assertEqual(rec["A"], ["104.16.1.1", "104.16.2.2"])  # junk dropped
        self.assertEqual(rec["AAAA"], ["2606:4700::1"])
        self.assertEqual(rec["MX"][0], {"pref": 10, "host": "example-com.mail.protection.outlook.com"})
        self.assertEqual(rec["www_CNAME"], ["example.com.cdn.test"])
        self.assertEqual(rec["CAA"], ['0 issue "letsencrypt.org"'])

    def test_email_posture(self):
        em = self.res["email"]
        self.assertEqual(em["spf"], "v=spf1 include:spf.protection.outlook.com -all")
        self.assertEqual(em["spf_all"], "-all (hard fail)")
        self.assertEqual(em["dmarc_policy"], "quarantine")
        self.assertEqual(em["mail_providers"], ["Microsoft 365", "Proofpoint"])

    def test_tokens(self):
        self.assertEqual(self.res["verification_tokens"], ["Google", "Microsoft 365", "Atlassian"])

    def test_spf_variants(self):
        p = lambda spf: dns.email_posture([], [spf], [])["spf_all"]
        self.assertEqual(p("v=spf1 ~all"), "~all (soft fail)")
        self.assertEqual(p("v=spf1 +all"), "+all (allow any!)")
        self.assertEqual(p("v=spf1 include:x"), "no 'all' (open-ended)")
        self.assertIsNone(dns.email_posture([], [], [])["spf"])

    def test_null_mx(self):
        em = dns.email_posture([{"pref": 0, "host": ""}], [], [])
        self.assertFalse(em["accepts_mail"])

    def test_servfail(self):
        s = FakeSession(doh=FakeResp(200, {"Status": 2}))
        with self.assertRaises(CollectorError):
            dns.collect("example.com", resolver=dns.Resolver(s, "x"))

    def test_doh_url_env(self):
        with mock.patch.dict("os.environ", {"RECON_DOH_URL": "https://doh.internal.test/dns-query"}):
            self.assertEqual(dns.Resolver(FakeSession()).url, "https://doh.internal.test/dns-query")


class AsnTests(unittest.TestCase):
    def test_origin_names(self):
        self.assertEqual(asn.origin_name("104.16.1.1"), "1.1.16.104.origin.asn.cymru.com")
        self.assertTrue(asn.origin_name("2606:4700::1").endswith(".0.0.7.4.6.0.6.2.origin6.asn.cymru.com"))

    def test_collect(self):
        s = FakeSession()
        res = asn.collect(["104.16.1.1", "104.16.2.2", "2606:4700::1"], dns.Resolver(s, "x"))
        self.assertEqual(len(res["asns"]), 1)
        a = res["asns"][0]
        self.assertEqual(a["asn"], 13335)
        self.assertEqual(a["ips"], ["104.16.1.1", "104.16.2.2"])
        self.assertTrue(a["shared_infra"])
        self.assertEqual(res["unmapped"], ["2606:4700::1"])
        # one name lookup per ASN, not per IP
        self.assertEqual([n for n, _ in s.dns_names].count("AS13335.asn.cymru.com"), 1)


class EdgarProfileTests(unittest.TestCase):
    def test_parse_submissions(self):
        prof = edgar_profile.parse_submissions(submissions(), CIK)
        self.assertEqual(prof["sic"], {"code": "3841",
                                       "description": "Surgical & Medical Instruments & Apparatus"})
        self.assertEqual(prof["headquarters"], "Springfield, IL")
        self.assertEqual(prof["listings"], [{"ticker": "EXMP", "exchange": "Nasdaq"}])
        self.assertEqual(prof["fiscal_year_end"], "Dec 31")
        self.assertEqual(prof["category"], "Large accelerated filer")

    def test_foreign_address(self):
        d = submissions()
        d["addresses"]["business"] = {"city": "LONDON", "stateOrCountry": "X0",
                                      "stateOrCountryDescription": "United Kingdom"}
        self.assertEqual(edgar_profile.parse_submissions(d, CIK)["headquarters"],
                         "London, United Kingdom")
        d["addresses"]["business"] = {"city": "WALLDORF", "stateOrCountry": "2M",
                                      "stateOrCountryDescription": "Germany"}
        self.assertEqual(edgar_profile.parse_submissions(d, CIK)["headquarters"],
                         "Walldorf, Germany")

    def test_insiders(self):
        s = FakeSession()
        filings = edgar_profile.recent_filings(submissions())
        people, notes = edgar_profile.insiders(CIK, filings, s, "ua")
        names = [(p["name"], p["role"]) for p in people]
        self.assertEqual(names, [("Carol A Chief", "President & CEO, Director"),  # newest filing
                                 ("Mike Money", "EVP, CFO"),
                                 ("Ada Example", "Director")])
        self.assertEqual(notes, [])
        urls = [u for k, u, _ in s.calls if k == "archive"]
        self.assertIn("https://www.sec.gov/Archives/edgar/data/999999/000099999926000101/f4-0001.xml",
                      urls)
        self.assertFalse(any("f4-0007" in u for u in urls))  # outside 18-month window

    def test_insider_failures_noted(self):
        s = FakeSession(archive=lambda url: FakeResp(503))
        with mock.patch("recon.http.time.sleep"):
            people, notes = edgar_profile.insiders(
                CIK, edgar_profile.recent_filings(submissions()), s, "ua")
        self.assertEqual(people, [])
        self.assertIn("could not be read", notes[0])

    def test_hostile_or_foreign_xml(self):
        self.assertEqual(edgar_profile.parse_ownership_xml(FORM4S["0008"], CIK), [])
        self.assertEqual(edgar_profile.parse_ownership_xml("<not xml", CIK), [])
        self.assertEqual(edgar_profile.parse_ownership_xml(FORM4S["0006"], CIK), [])
        self.assertEqual(edgar_profile.parse_ownership_xml(FORM4S["0005"], CIK), [])

    def test_sec_name(self):
        n = edgar_profile.sec_name
        self.assertEqual(n("CHIEF CAROL A"), "Carol A Chief")
        self.assertEqual(n("MCDONALD JAMES JR"), "James McDonald Jr")
        self.assertEqual(n("SMITH-JONES ANNE"), "Anne Smith-Jones")
        self.assertEqual(n("Already Mixed"), "Mixed Already")

    def test_archive_url_rejects_traversal(self):
        f = {"accessionNumber": "0000999999-26-000101", "primaryDocument": "../../etc/passwd"}
        self.assertIsNone(edgar_profile.archive_url(CIK, f))

    def test_headcount_text_variants(self):
        h = lambda t: edgar_profile.headcount_from_text(t)
        self.assertEqual(h("Human Capital. We had approximately 12,345 full-time employees.")[0], 12345)
        self.assertEqual(h("Human Capital Resources As of year end, our 850 employees...")[0], 850)
        self.assertEqual(h("At year end we employed over 3,100 people globally.")[0], 3100)
        self.assertIsNone(h("Revenue grew 12% in 2025."))
        n, ev = h(edgar_profile.html_to_text(TENK_HTML))
        self.assertEqual(n, 9600)                      # Human Capital wins over earlier "2,000"
        self.assertIn("approximately 9,600 full-time employees", ev)

    def test_headcount_xbrl_preferred(self):
        cf = companyfacts()
        cf["facts"]["dei"] = {"EntityNumberOfEmployees": {"units": {"pure": [
            {"end": "2024-12-31", "val": 9000, "filed": "2025-02-01"},
            {"end": "2025-12-31", "val": 9700, "filed": "2026-02-01"}]}}}
        s = FakeSession(sec=FakeResp(200, cf))
        res = edgar.collect(CIK, contact="x", session=s)
        self.assertEqual(res["headcount"]["value"], 9700)
        self.assertFalse(any("exmp-20251231" in u for k, u, _ in s.calls if k == "archive"))

    def test_no_xbrl_is_not_a_warning(self):
        s = FakeSession(sec=FakeResp(404))
        res = edgar.collect(CIK, contact="x", session=s)
        self.assertIsNone(res["financials"])
        self.assertEqual(res["notes"], [])
        self.assertEqual(res["profile"]["sic"]["code"], "3841")

    def test_sic_regulations(self):
        regs = lambda code: [r["name"] for r in regulations.assess(
            [], public=False, exchanges=[], sec_filer=False,
            sic={"code": code, "description": "x"})]
        self.assertEqual(regs("3841"), ["FDA 21 CFR"])
        self.assertEqual(regs("8062"), ["HIPAA"])
        self.assertEqual(regs("6022"), ["GLBA"])
        self.assertEqual(regs("7372"), [])


class SecPipelineTests(unittest.TestCase):
    def test_sec_fills_wikidata_gaps(self):
        """Wikidata item with no industry/HQ/people/size: SEC fills them."""
        bare = {"results": {"bindings": [{"item": uri("Q900001"), "itemLabel": lit("Example Corp"),
                                          "type": uri("Q891723"), "typeLabel": lit("public company")}]}}
        r = build_report("example.com", contact="x", session=FakeSession(main=FakeResp(200, bare)))
        b = r["business"]
        self.assertEqual(b["type"]["ownership"], "Public")       # from SEC tickers
        self.assertEqual(b["sic"]["code"], "3841")
        self.assertEqual(b["headquarters"], ["Springfield, IL"])
        self.assertEqual(b["size"]["employees"], 9600)
        self.assertEqual([p["name"] for p in b["key_people"]],
                         ["Carol A Chief", "Mike Money", "Ada Example"])
        self.assertEqual([g["name"] for g in b["regulations"]], ["FDA 21 CFR", "SOX"])

    def test_stale_wikidata_ceo_dropped_founder_kept(self):
        r = build_report("example.com", contact="x", session=FakeSession())
        people = {p["name"]: p for p in r["business"]["key_people"]}
        self.assertNotIn("Carol Chief", people)                  # merged into SEC entry
        self.assertEqual(people["Carol A Chief"]["url"], "https://www.wikidata.org/wiki/Q6")
        self.assertEqual(people["Ada Example"]["role"], "Director, Founder")
        self.assertEqual(people["Bob <b>Bold</b> Example"]["source"], "Wikidata")

    @mock.patch("recon.http.time.sleep")
    def test_submissions_blocked_falls_back(self, _sleep):
        err = requests.ConnectionError("blocked")
        r = build_report("example.com", contact="x", session=FakeSession(subs=[err, err]))
        self.assertIsNone(r["business"]["sic"])
        self.assertEqual(r["business"]["size"]["source"], "Wikidata")
        self.assertEqual(r["financials"]["revenue"]["source"], "Wikidata")
        self.assertTrue(any("data.sec.gov" in w for w in r["warnings"]))


class PipelineTests(unittest.TestCase):
    def test_public_with_sec(self):
        s = FakeSession()
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(biz_calls(s), ["main", "facts", "subs", "sec"])
        f = r["financials"]
        self.assertTrue(f["public"])
        self.assertEqual(f["revenue"]["source"], "SEC EDGAR")
        self.assertEqual(f["earnings"]["trend"], "increase")
        self.assertEqual(f["employees"]["value"], 9600)            # 10-K beats Wikidata
        self.assertTrue(f["employees"]["source"].startswith("SEC 10-K"))
        self.assertEqual(r["business"]["size"]["band"], "Large")
        self.assertIn("SOX", [g["name"] for g in r["business"]["regulations"]])
        self.assertEqual(r["warnings"], [])
        self.assertEqual([x["name"] for x in r["sources"]],
                         ["Wikidata", "SEC EDGAR", "Wikidata (same-industry companies)",
                          "Wayback Machine", "Google News (wire services)",
                          "SEC 8-K Item 5.02", "Have I Been Pwned",
                          "California AG breach list", "RDAP", "DNS (DoH)",
                          "Team Cymru IP-to-ASN"])

    def test_competitors(self):
        s = FakeSession()
        r = build_report("example.com", contact="x", session=s)
        comp = r["business"]["competitors"]
        self.assertEqual(comp["status"], "ok")
        self.assertEqual(comp["basis"], ["information technology", "computer hardware"])
        self.assertEqual([c["name"] for c in comp["companies"]],
                         ["Rival Corp", "<b>Peer</b> Inc", "Third Co"])   # 3 max; no-label item dropped
        rival = comp["companies"][0]
        self.assertEqual(rival["website"], "https://www.rival.com/")       # root, shortest host
        self.assertEqual(rival["countries"], ["United States", "Canada"])
        self.assertEqual(rival["shared_industries"], ["information technology", "computer hardware"])
        self.assertEqual(comp["companies"][1]["countries"], [])             # unlabeled QID dropped
        self.assertEqual(comp["companies"][2]["website"],                  # deep link beats none
                         "https://third.example/en/about-us.html")

    def test_competitors_skipped_or_no_industry(self):
        r = build_report("example.com", contact="x", session=FakeSession(),
                         skip={"competitors"})
        self.assertEqual(r["business"]["competitors"]["status"], "skipped")
        self.assertNotIn("Wikidata (same-industry companies)", [x["name"] for x in r["sources"]])
        s = FakeSession(main=FakeResp(200, example_rows(industries=())))
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(r["business"]["competitors"]["status"], "unavailable")
        self.assertNotIn("competitors", [k for k, *_ in s.calls])

    @mock.patch("recon.http.time.sleep")
    def test_competitors_error_is_a_warning(self, _sleep):
        s = FakeSession(competitors=FakeResp(503, {}))
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(r["business"]["competitors"]["status"], "error")
        self.assertTrue(any("potential competitors unavailable" in w for w in r["warnings"]))
        self.assertIsNotNone(r["financials"])

    def test_competitor_query(self):
        from recon.collectors import competitors
        q = competitors.build_query("Q2283")
        self.assertIn("wd:Q2283 wdt:P452 ?ind", q)
        self.assertIn("hint:runLast", q)
        with self.assertRaises(ValueError):
            competitors.build_query("Q1 } DROP")

    def test_cik_resolved_from_ticker(self):
        s = FakeSession(facts=FakeResp(200, facts_rows(cik=False)))
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(biz_calls(s), ["main", "facts", "tickers", "subs", "sec"])
        self.assertEqual(r["financials"]["revenue"]["source"], "SEC EDGAR")

    @mock.patch("recon.http.time.sleep")
    def test_sec_blocked_falls_back(self, _sleep):
        err = requests.ConnectionError("proxy 403 " + "x" * 500)
        s = FakeSession(sec=[err, err])
        r = build_report("example.com", contact="x", session=s)
        f = r["financials"]
        self.assertEqual(f["revenue"]["source"], "Wikidata")
        self.assertEqual(f["revenue"]["value"], 88.4e9)
        self.assertIsNone(f["earnings"])
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("data.sec.gov", r["warnings"][0])
        self.assertLess(len(r["warnings"][0]), 200)

    def test_skip_sec(self):
        s = FakeSession()
        r = build_report("example.com", contact="x", skip={"sec"}, session=s)
        self.assertNotIn("sec", [k for k, *_ in s.calls])
        self.assertEqual(r["financials"]["revenue"]["source"], "Wikidata")

    def test_private(self):
        s = FakeSession(main=FakeResp(200, example_rows(
            industries=(("Q1", "health care"),), exchange=False)),
            facts=FakeResp(200, {"results": {"bindings": []}}))
        r = build_report("example.com", contact="x", session=s)
        self.assertFalse(r["financials"]["public"])
        self.assertNotIn("sec", [k for k, *_ in s.calls])
        self.assertEqual([g["name"] for g in r["business"]["regulations"]], ["HIPAA"])
        html = render_report(r)
        self.assertIn("Private company, limited information is available", html)

    @mock.patch("recon.http.time.sleep")
    def test_wikidata_retry_then_ok(self, _sleep):
        s = FakeSession(main=[FakeResp(429, headers={"Retry-After": "1"}),
                              FakeResp(200, example_rows())])
        r = build_report("example.com", contact="test@example.invalid", session=s)
        self.assertTrue(r["found"])
        key, headers, timeout = s.calls[1]
        self.assertEqual(timeout, 15)
        self.assertIn("test@example.invalid", headers["User-Agent"])

    @mock.patch("recon.http.time.sleep")
    def test_wikidata_failure_not_fatal(self, _sleep):
        s = FakeSession(main=[FakeResp(503), FakeResp(502)])
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(r["wikidata_status"], "error")
        self.assertIsNone(r["business"])
        self.assertFalse(r["all_failed"])
        self.assertEqual(r["infosec"]["dns"]["status"], "ok")
        html = render_report(r)
        self.assertIn("Wikidata could not be reached", html)
        self.assertIn("InfoSec centric", html)

    @mock.patch("recon.http.time.sleep")
    def test_everything_blocked(self, _sleep):
        err = requests.ConnectionError("blocked")
        s = FakeSession(main=[err, err], bootstrap=[err, err], doh=err, cdx=[err, err],
                        hibp=[err, err])
        r = build_report("example.com", contact="x", session=s)
        self.assertTrue(r["all_failed"])
        self.assertEqual(r["infosec"]["asn"]["status"], "unavailable")

    def test_not_found(self):
        s = FakeSession(main=FakeResp(200, {"results": {"bindings": []}}), zone={})
        r = build_report("nope.example", contact="x", session=s)
        self.assertFalse(r["found"])
        self.assertEqual(biz_calls(s), ["main"])
        self.assertIn("No Wikidata record found for nope.example", render_report(r))


class WikipediaPipelineTests(unittest.TestCase):
    def wp_session(self, **kw):
        return FakeSession(wikipedia=FakeResp(200, wp_parse(INFOBOX_HTML)), **kw)

    def test_light_mode_skips_sec(self):
        s = self.wp_session()
        r = build_report("example.com", contact="x", session=s, light=True)
        self.assertEqual(biz_calls(s), ["main", "facts", "wikipedia"])
        self.assertEqual(s.wp_titles, ["Example Corp"])
        self.assertEqual(r["mode"], "light")
        self.assertEqual(r["warnings"], [])
        f, b = r["financials"], r["business"]
        self.assertEqual(f["revenue"]["source"], "Wikipedia")   # 2025 beats Wikidata's 2024
        self.assertEqual(f["revenue"]["period"], "Fiscal year 2025")
        self.assertEqual(f["employees"]["value"], 94_900)
        self.assertEqual(f["earnings"]["kind"], "annual")
        self.assertEqual(f["earnings"]["trend"], "decrease")
        self.assertEqual(b["size"]["band"], "Enterprise")
        self.assertEqual(b["headquarters_source"], "Wikipedia")
        people = {p["name"]: p for p in b["key_people"]}
        self.assertEqual(people["Jiro (JJ) Example"]["source"], "Wikipedia")
        self.assertNotIn("Carol Chief", people)                  # stale Wikidata CEO dropped
        self.assertIn("Ada Example", people)                     # Wikidata founder kept
        self.assertEqual(people["Hanako Example"]["role"], "Founder")
        self.assertIn("Health care", b["industry"])
        self.assertIn("HIPAA", [g["name"] for g in b["regulations"]])
        html = render_report(r)
        for want in ("Annual earnings", "▼ Decrease", "¥12.48T", "Light: Wikipedia",
                     "Wikipedia infobox", "&lt;script&gt;x"):
            self.assertIn(want, html, want)
        self.assertNotIn("<script>x", html)

    def test_non_us_company_uses_wikipedia(self):
        """No CIK, no US ticker: SEC isn't tried, Wikipedia fills the gaps."""
        facts = {"results": {"bindings": [
            {"kind": lit("listing"), "exchange": uri("Q217475"),
             "exchangeLabel": lit("Tokyo Stock Exchange"), "ticker": lit("9999")}]}}
        s = self.wp_session(facts=FakeResp(200, facts))
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(biz_calls(s), ["main", "facts", "wikipedia"])
        f = r["financials"]
        self.assertTrue(f["public"])
        self.assertEqual(f["revenue"]["currency"], "JPY")
        self.assertEqual([l["ticker"] for l in f["traded_as"]], ["9999", "KXMP (ADR)"])
        self.assertIn("SOX", [g["name"] for g in r["business"]["regulations"]])  # NYSE ADR
        self.assertIn("Wikipedia infobox", r["business"]["people_note"])

    def test_stale_sec_xbrl_loses_to_newer_wikipedia(self):
        """Some foreign filers' XBRL stops years back; the newest figure wins."""
        stale = companyfacts()
        for concept in stale["facts"]["us-gaap"].values():
            for e in concept["units"]["USD"]:
                e["start"], e["end"] = "2016" + e["start"][4:], "2017" + e["end"][4:]
        s = self.wp_session(sec=FakeResp(200, stale))
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(r["financials"]["revenue"]["source"], "Wikipedia")

    def test_products_feed_regulations(self):
        html = INFOBOX_HTML.replace("Medical devices<br>Health care", "Conglomerate").replace(
            '<tr><th scope="row" class="infobox-label">Website', '<tr><th scope="row" '
            'class="infobox-label">Products</th><td class="infobox-data">Medical devices</td></tr>'
            '<tr><th scope="row" class="infobox-label">Website')
        s = FakeSession(main=FakeResp(200, example_rows(industries=(("Q1", "conglomerate"),))),
                        wikipedia=FakeResp(200, wp_parse(html)))
        r = build_report("example.com", contact="x", session=s, light=True)
        self.assertIn("FDA 21 CFR", [g["name"] for g in r["business"]["regulations"]])
        self.assertNotIn("Medical devices", r["business"]["industry"])

    def test_full_sec_data_skips_wikipedia(self):
        s = self.wp_session()
        build_report("example.com", contact="x", session=s)
        self.assertNotIn("wikipedia", biz_calls(s))

    @mock.patch("recon.http.time.sleep")
    def test_wikipedia_failure_not_fatal(self, _sleep):
        s = FakeSession(wikipedia=[FakeResp(503), FakeResp(503)])
        r = build_report("example.com", contact="x", session=s, light=True)
        self.assertEqual(r["financials"]["revenue"]["source"], "Wikidata")
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("Wikipedia", r["warnings"][0])

    def test_skip_wikipedia(self):
        s = self.wp_session()
        r = build_report("example.com", contact="x", session=s, light=True, skip={"wikipedia"})
        self.assertEqual(biz_calls(s), ["main", "facts"])
        self.assertIsNone(r["financials"]["earnings"])
        self.assertIn("Light mode: SEC quarterly filings not queried", render_report(r))


class WebsitePipelineTests(unittest.TestCase):
    def no_wikidata(self, cdx=None, **kw):
        return FakeSession(main=FakeResp(200, {"results": {"bindings": []}}),
                           cdx=cdx or FakeResp(200, CDX_HIT), **kw)

    def test_small_firm_without_wikidata(self):
        s = self.no_wikidata()
        r = build_report("example.com", contact="x", session=s)
        b = r["business"]
        self.assertEqual(b["origin"], "website")
        self.assertEqual(b["name"], "Smallfirm, Partner & Co, LLP")
        self.assertEqual(b["headquarters_source"], "Company website (archived)")
        self.assertEqual(b["contact"]["phone"], "+15555550123")
        self.assertEqual(b["industry"], ["Legal Service"])
        regs = [g["name"] for g in b["regulations"]]
        self.assertEqual(regs, ["ABA Model Rules 1.1 / 1.6(c)"])     # not GLBA from "Title Insurance"
        self.assertEqual(b["competitors"]["status"], "unavailable")
        self.assertFalse(r["financials"]["public"])
        self.assertEqual(r["infosec"]["emails"]["pattern"]["format"], "flast")
        self.assertEqual(r["warnings"], [])
        html = render_report(r)
        for want in ("Smallfirm, Partner &amp; Co, LLP", "Also known as Smallfirm Law",
                     "No Wikidata record. Built from", "2026-08-01", "+15555550123",
                     "Title Insurance", "Format: flast", "Robert B. Partner",
                     "ABA Model Rules", "Private company, limited information",
                     "linkedin.com", "No Wikidata record, so no industry to match on"):
            self.assertIn(want, html, want)
        self.assertNotIn("javascript:", html)
        self.assertNotIn("<b>and</b>", html)

    def test_no_capture_keeps_not_found_card(self):
        s = FakeSession(main=FakeResp(200, {"results": {"bindings": []}}))
        r = build_report("example.com", contact="x", session=s)
        self.assertIsNone(r["business"])
        self.assertEqual(r["infosec"]["emails"]["note"], "No archived copy of the homepage.")
        self.assertIn("No Wikidata record found", render_report(r))

    def test_wikidata_match_gets_gaps_filled(self):
        bare = {"results": {"bindings": [{"item": uri("Q900001"), "itemLabel": lit("Example Corp")}]}}
        s = FakeSession(main=FakeResp(200, bare), cdx=FakeResp(200, CDX_HIT),
                        facts=FakeResp(200, {"results": {"bindings": []}}))
        r = build_report("example.com", contact="x", session=s)
        b = r["business"]
        self.assertEqual(b["name"], "Example Corp")                  # Wikidata stays primary
        self.assertEqual(b["headquarters"], ["1 Main St #200, Springfield, IL 62701, US"])
        self.assertEqual(b["contact"]["phone"], "+15555550123")

    @mock.patch("recon.http.time.sleep")
    def test_wayback_down_not_fatal(self, _sleep):
        err = requests.ConnectionError("down")
        s = self.no_wikidata(cdx=[err, err])
        r = build_report("example.com", contact="x", session=s)
        self.assertIsNone(r["business"])
        self.assertTrue(any("Wayback" in w for w in r["warnings"]))
        self.assertEqual(r["infosec"]["emails"]["status"], "error")

    def test_stale_snapshot_warns(self):
        s = self.no_wikidata(cdx=FakeResp(200, [["timestamp", "original"],
                                                ["20190101000000", "https://example.com/"]]))
        r = build_report("example.com", contact="x", session=s)
        self.assertTrue(any("2019-01-01" in w for w in r["warnings"]))

    def test_skip_wayback(self):
        s = self.no_wikidata()
        r = build_report("example.com", contact="x", session=s, skip={"wayback"})
        self.assertNotIn("cdx", [k for k, *_ in s.calls])
        self.assertEqual(r["infosec"]["emails"]["status"], "skipped")


class BreachPipelineTests(unittest.TestCase):
    def test_red_from_sec_index_and_ca_ag(self):
        subs = submissions()
        rec = subs["filings"]["recent"]
        n = len(rec["form"])
        rec["items"] = [""] * n
        rec["form"][0], rec["items"][0], rec["filingDate"][0] = "8-K", "1.05", date.today().isoformat()
        s = FakeSession(subs=FakeResp(200, subs), hibp=FakeResp(200, HIBP_ROWS),
                        caag=FakeResp(200, text=CA_CSV))
        r = build_report("example.com", contact="x", session=s)
        b = r["infosec"]["breach"]
        self.assertEqual(b["checked"], ["Have I Been Pwned", "California AG breach list",
                                        "SEC 8-K Item 1.05"])
        self.assertEqual(b["status"], "red")
        self.assertIn("Example Corp", b["names"])
        self.assertNotIn("efts", [k for k, *_ in s.calls])   # full mode: no extra SEC request
        html = render_report(r)
        for want in ('class="flag bad breach"', "likely under active investigation",
                     "Item 1.05 material cybersecurity incident", "1,200,000 accounts",
                     "Checked: Have I Been Pwned"):
            self.assertIn(want, html, want)

    def test_light_mode_uses_one_sec_search(self):
        hit = {"hits": {"hits": [{"_source": {"items": ["1.05"], "form": "8-K",
                                              "file_date": "2024-06-01", "adsh": "0000999999-24-1"}}]}}
        s = FakeSession(efts=FakeResp(200, hit))
        r = build_report("example.com", contact="x", session=s, light=True)
        self.assertEqual(s.efts_params["ciks"], CIK)
        self.assertNotIn("subs", [k for k, *_ in s.calls])
        b = r["infosec"]["breach"]
        self.assertEqual((b["status"], b["events"][0]["source"]), ("yellow", "SEC EDGAR"))

    def test_light_mode_respects_skip_sec(self):
        s = FakeSession()
        build_report("example.com", contact="x", session=s, light=True, skip={"sec"})
        self.assertNotIn("efts", [k for k, *_ in s.calls])

    def test_domain_only_company_still_checked_on_hibp(self):
        s = FakeSession(main=FakeResp(200, {"results": {"bindings": []}}), hibp=FakeResp(200, HIBP_ROWS))
        r = build_report("example.com", contact="x", session=s)
        b = r["infosec"]["breach"]
        self.assertEqual(b["checked"], ["Have I Been Pwned"])
        self.assertEqual(b["status"], "green")                    # 2014 is outside 10 years
        self.assertIn("last known: 2014", render_report(r))

    @mock.patch("recon.http.time.sleep")
    def test_breach_sources_down(self, _sleep):
        err = requests.ConnectionError("down")
        s = FakeSession(hibp=[err, err], caag=[err, err])
        r = build_report("example.com", contact="x", session=s, skip={"sec"})
        self.assertEqual(r["infosec"]["breach"]["status"], "unknown")
        self.assertEqual(sum("breach check incomplete" in w for w in r["warnings"]), 2)

    def test_skip_breach(self):
        s = FakeSession()
        r = build_report("example.com", contact="x", session=s, skip={"breach"})
        self.assertNotIn("hibp", [k for k, *_ in s.calls])
        self.assertIn("Breach check skipped", render_report(r))


def submissions_502(rows_502):
    """submissions() plus 8-K rows with an items column: (filed, items, doc)."""
    d = submissions()
    rec = d["filings"]["recent"]
    rec["items"] = [""] * len(rec["form"])
    for n, (filed, items, doc) in enumerate(rows_502):
        rec["accessionNumber"].append(f"0000999999-26-0009{n:02d}")
        rec["form"].append("8-K")
        rec["filingDate"].append(filed)
        rec["reportDate"].append(filed)
        rec["primaryDocument"].append(doc)
        rec["items"].append(items)
    return d


EIGHTK_502 = """<html><body><p>Item 5.02 Departure of Directors or Certain Officers; Election of
Directors; Appointment of Certain Officers; Compensatory Arrangements of Certain Officers.</p>
<p>On {day}, Example Corp, Inc. (the &#8220;Company&#8221;) announced that Jane Q. Doe will
retire as Chief Financial Officer. The Board appointed Mr. John Roe as interim CFO.</p>
<p>Item 9.01 Financial Statements and Exhibits.</p><p>SIGNATURES</p></body></html>"""

EIGHTK_PAY = """<html><body><p>Item 5.02 Departure of Directors or Certain Officers; Election of
Directors; Appointment of Certain Officers; Compensatory Arrangements of Certain Officers.</p>
<p>On May 1, 2026, the Company and its Chief Executive Officer entered into an amendment to his
employment agreement providing severance on termination without cause.</p>
<p>The Compensation Committee approved bonuses for the named executive officers.</p>
<p>SIGNATURES</p></body></html>"""


def archive_502(url):
    if url.endswith("lead-8k.htm"):
        return FakeResp(200, text=EIGHTK_502.format(day="May 1, 2026"))
    if url.endswith("pay-8k.htm"):
        return FakeResp(200, text=EIGHTK_PAY)
    return archive_route(url)


NEWS_HOME = """<html><head>
<link rel="alternate" type="application/rss+xml" href="/feed/">
<link rel="alternate" type="application/rss+xml" href="/comments/feed/">
<link rel="alternate" type="application/rss+xml" href="https://evil.test/feed">
</head><body>
<a href="/about">About</a> <a href="/newsroom">Newsroom</a> <a href="https://news.example.com/press-releases">Press</a>
<a href="https://other.test/news">News</a> <a href="/news/2026/05/some-long-article-slug-here">x</a>
</body></html>"""

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Example Corp Names Jane Doe Chief Executive Officer</title><link>https://example.com/news/ceo</link>
<pubDate>Tue, 05 May 2026 13:00:00 GMT</pubDate></item>
<item><title>Example Corp Reports Results</title><link>https://example.com/news/q1</link>
<pubDate>Tue, 14 Apr 2026 13:00:00 GMT</pubDate></item>
</channel></rss>"""

ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Atom &amp; Co Launches Widget</title><link href="https://example.com/a"/>
<updated>2025-11-02T10:00:00Z</updated></entry></feed>"""

NEWSROOM_HTML = """<html><body>
<div><span>March 3, 2026</span><a href="/news/widget-launch">Example Corp Launches the New Widget Line Today</a></div>
<div><span>2026-02-01</span><a href="https://techpress.test/story">Coverage: Example Corp Has a Very Good Year</a></div>
<div><a href="/news/undated">Example Corp Undated Headline Without Any Date</a></div>
</body></html>"""


class PressTests(unittest.TestCase):
    def setUp(self):
        from recon.collectors import press
        self.press = press

    def test_parse_date(self):
        p = self.press.parse_date
        self.assertEqual(p("Tue, 05 May 2026 13:00:00 GMT"), "2026-05-05")
        self.assertEqual(p("2025-11-02T10:00:00Z"), "2025-11-02")
        self.assertEqual(p("Posted Sept. 9, 2025 by staff"), "2025-09-09")
        self.assertEqual(p("3/14/2026"), "2026-03-14")
        self.assertIsNone(p("2026-02-30"))
        self.assertIsNone(p("no date here"))
        self.assertIsNone(p(None))

    def test_find_newsroom_same_site_only(self):
        links = self.press.find_newsroom(NEWS_HOME, "https://www.example.com/", "example.com")
        self.assertEqual(links["feeds"], ["https://www.example.com/feed/"])   # no comments, no evil.test
        self.assertEqual(links["newsroom"][0], "https://news.example.com/press-releases")
        self.assertIn("https://www.example.com/newsroom", links["newsroom"])
        self.assertFalse(any("other.test" in u or "slug" in u for u in links["newsroom"]))

    def test_parse_rss_and_atom(self):
        items = self.press.parse_feed(RSS, "example.com")
        self.assertEqual([(i["date"], i["url"]) for i in items],
                         [("2026-05-05", "https://example.com/news/ceo"),
                          ("2026-04-14", "https://example.com/news/q1")])
        atom = self.press.parse_feed(ATOM, "example.com")
        self.assertEqual((atom[0]["title"], atom[0]["date"]), ("Atom & Co Launches Widget", "2025-11-02"))
        self.assertEqual(self.press.parse_feed("<html>not xml", "example.com"), [])

    def test_parse_newsroom_dated_same_site_links(self):
        items = self.press.parse_newsroom(NEWSROOM_HTML, "https://example.com/newsroom", "example.com")
        self.assertEqual([(i["title"], i["date"]) for i in items],
                         [("Example Corp Launches the New Widget Line Today", "2026-03-03")])

    def test_google_keeps_company_releases_only(self):
        rss = google_rss([
            ("Example Corp Appoints New CFO", "www.businesswire.com", "Mon, 04 May 2026 12:00:00 GMT"),
            ("Acme Announces Deal With Example Corp", "www.prnewswire.com", "Mon, 04 May 2026 12:00:00 GMT"),
            ("Example Corp stock jumps", "www.reuters.com", "Mon, 04 May 2026 12:00:00 GMT"),
            ("Example Widget | Fast and safe", "example.com", "Mon, 04 May 2026 12:00:00 GMT"),
            ("Example Corp Opens Office", "example.com", "Sun, 03 May 2026 12:00:00 GMT"),
            ("Example Corp Tips", "edge.prnewswire.com", "Sun, 03 May 2026 12:00:00 GMT"),
        ])
        keys = self.press.name_keys(["Example Corp", "Example Corp Inc."])
        items = self.press.parse_google(rss, keys, "example.com")
        self.assertEqual([(i["title"], i["source"]) for i in items],
                         [("Example Corp Appoints New CFO", "Business Wire"),
                          ("Example Corp Opens Office", "Company website")])

    def test_google_query(self):
        q = self.press.google_query(["Example Corp", "Example Corp", None], "example.com")
        self.assertEqual(q, '("Example Corp") (site:prnewswire.com OR site:businesswire.com '
                            'OR site:globenewswire.com OR site:example.com)')


class LeadershipTests(unittest.TestCase):
    def setUp(self):
        from recon.collectors import leadership
        self.L = leadership

    def test_summary_keeps_changes_drops_pay(self):
        text = edgar_profile.html_to_text(EIGHTK_502.format(day="May 1, 2026"))
        self.assertEqual(self.L.summarize_502(text),
                         "On May 1, 2026, Example Corp, Inc. (the “Company”) announced that "
                         "Jane Q. Doe will retire as Chief Financial Officer.")
        self.assertIsNone(self.L.summarize_502(edgar_profile.html_to_text(EIGHTK_PAY)))
        self.assertIsNone(self.L.summarize_502(
            "Item 5.02 Ms. Roe has not yet been named to a Board committee. SIGNATURES"))

    def test_strong_verb_beats_weak(self):
        t = ("Item 5.02 The Company named a new Board committee chair. "
             "Separately, the Board elected Sam Poe as a director. SIGNATURES")
        self.assertTrue(self.L.summarize_502(t).startswith("Separately, the Board elected"))

    def test_release_headlines(self):
        ev = self.L.from_releases([
            {"title": "Example Corp Appoints Jane Doe Chief Revenue Officer", "date": "2026-01-02",
             "url": "u", "source": "Business Wire"},
            {"title": "Example Corp Names Best Places to Work", "date": "2026-01-03"},
            {"title": "Example Corp CEO Steps Down", "date": None}])
        self.assertEqual([e["summary"] for e in ev], ["Example Corp Appoints Jane Doe Chief Revenue Officer"])
        self.assertEqual(ev[0]["source"], "Press release (Business Wire)")

    def test_from_index(self):
        today = date(2026, 12, 14)
        idx = edgar_profile.recent_filings(submissions_502([
            ("2026-05-01", "5.02,9.01", "lead-8k.htm"), ("2022-01-01", "5.02", "old-8k.htm"),
            ("2026-06-01", "7.01", "other-8k.htm"), ("2026-07-01", "5.02", "../evil.htm")]))
        got = self.L.from_index("999999", idx, today)
        self.assertEqual([f["date"] for f in got], ["2026-05-01"])
        self.assertTrue(got[0]["url"].startswith("https://www.sec.gov/Archives/edgar/data/999999/"))
        big = [{"form": "4", "filingDate": "2026-01-01"}] * 1000    # index doesn't reach back 3 years
        self.assertIsNone(self.L.from_index("999999", big, today))

    def test_assess_colors(self):
        today = date(2026, 12, 14)
        def st(d, checked=("SEC 8-K Item 5.02",)):
            ev = [{"date": d, "summary": "x"}] if d else []
            a = self.L.assess(ev, list(checked), today=today)
            return a["status"], a["when"]
        self.assertEqual(st("2026-01-10"), ("red", "Jan 2026"))
        self.assertEqual(st("2025-12-14"), ("red", "Dec 2025"))
        self.assertEqual(st("2025-12-13"), ("yellow", "Dec 2025"))
        self.assertEqual(st("2023-12-14"), ("yellow", "Dec 2023"))
        self.assertEqual(st("2023-12-13"), ("green", "Dec 2023"))
        self.assertEqual(st(None), ("green", "none since Dec 2023"))
        self.assertEqual(st(None, checked=()), ("unknown", "not enough data"))
        self.assertEqual(st("2026-01-10", checked=()), ("red", "Jan 2026"))  # a found change still counts


class PressLeadershipPipelineTests(unittest.TestCase):
    def test_full_run_uses_filing_index_and_wires(self):
        s = FakeSession(subs=FakeResp(200, submissions_502([
                            (_ago(30), "5.02,9.01", "lead-8k.htm"), (_ago(60), "5.02", "pay-8k.htm")])),
                        archive=archive_502,
                        google=FakeResp(200, text=google_rss([
                            ("Example Corp Launches Widget", "www.prnewswire.com", "Mon, 04 May 2026 12:00:00 GMT"),
                            ("Example Corp Appoints Jane Doe Chief Revenue Officer", "www.businesswire.com",
                             "Fri, 01 May 2026 12:00:00 GMT")])))
        r = build_report("example.com", contact="x", session=s)
        ld, pr = r["leadership"], r["press"]
        self.assertEqual(ld["status"], "red")
        self.assertEqual(ld["checked"], ["SEC 8-K Item 5.02", "Press releases"])
        self.assertIn("will retire as Chief Financial Officer", ld["events"][0]["summary"])
        self.assertNotIn("severance", " ".join(e["summary"] for e in ld["events"]))
        self.assertEqual([e for e in s.efts_all if "q" not in e], [])   # no extra search: index used
        self.assertEqual(pr["origin"], "google")
        self.assertEqual(len(pr["shown"]), 2)
        self.assertEqual(len(s.google_queries), 2)                        # releases + leadership terms
        self.assertIn('"example"', s.google_queries[0].lower())
        self.assertFalse(r["active"])
        self.assertNotIn("live", [c[0] for c in s.calls])

    def test_light_mode_searches_sec(self):
        s = FakeSession(efts=FakeResp(200, {"hits": {"hits": [
            {"_id": "0000999999-26-000900:lead-8k.htm",
             "_source": {"form": "8-K", "items": ["5.02"], "file_date": _ago(500)}},
            {"_id": "0000999999-26-000901:amend.htm",
             "_source": {"form": "8-K/A", "items": ["5.02"], "file_date": _ago(10)}}]}}),
            archive=archive_502)
        r = build_report("example.com", contact="x", session=s, light=True)
        self.assertEqual(r["leadership"]["status"], "yellow")
        self.assertEqual(len(r["leadership"]["events"]), 1)                # 8-K/A skipped
        self.assertTrue(any(e.get("forms") == "8-K" and "q" not in e for e in s.efts_all))

    def test_website_feed_passive(self):
        def snap(url):
            return FakeResp(200, text=RSS if "/feed/" in url else NEWS_HOME)
        def cdx(url, params):          # each URL's own capture
            u = params["url"]
            return FakeResp(200, [["timestamp", "original"],
                                  ["20260801120000", u if "://" in u else "https://" + u]])
        s = FakeSession(cdx=cdx, snapshot=snap)
        r = build_report("example.com", contact="x", session=s)
        pr = r["press"]
        self.assertEqual(pr["origin"], "website")
        self.assertEqual(pr["newsroom"], "https://example.com/feed/")
        self.assertEqual(pr["captured"], "2026-08-01")
        self.assertNotIn("live", [c[0] for c in s.calls])

    def test_active_reads_live_site(self):
        def live(url):
            return FakeResp(200, text=RSS if url.endswith("/feed/") else NEWS_HOME)
        s = FakeSession(live=live)
        r = build_report("example.com", contact="x", session=s, active=True)
        self.assertTrue(r["active"])
        self.assertEqual(r["press"]["origin"], "website")
        self.assertEqual([c[1] for c in s.calls if c[0] == "live"],
                         ["https://example.com/", "https://example.com/feed/"])
        self.assertIn("Company newsroom (live)", [x["name"] for x in r["sources"]])
        ld = r["leadership"]
        self.assertTrue(any("Names Jane Doe Chief Executive" in e["summary"] for e in ld["events"]))

    def test_skip_and_no_identity(self):
        s = FakeSession()
        r = build_report("example.com", contact="x", session=s, skip={"press", "leadership"})
        self.assertEqual((r["press"]["status"], r["leadership"]["status"]), ("skipped", "skipped"))
        self.assertEqual(s.google_queries, [])
        s = FakeSession(main=FakeResp(200, {"results": {"bindings": []}}))
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(s.google_queries, [])          # nothing identified the company: no search
        self.assertEqual(r["leadership"]["status"], "unknown")

    def test_google_down_is_a_warning(self):
        s = FakeSession(google=FakeResp(503))
        r = build_report("example.com", contact="x", session=s)
        self.assertTrue(any("press releases" in w for w in r["warnings"]))
        self.assertEqual(r["press"]["status"], "none")

    def test_render(self):
        s = FakeSession(subs=FakeResp(200, submissions_502([(_ago(30), "5.02", "lead-8k.htm")])),
                        archive=archive_502,
                        google=FakeResp(200, text=google_rss([
                            ("Example Corp <b>Launches</b> Widget", "www.prnewswire.com",
                             "Mon, 04 May 2026 12:00:00 GMT")])))
        r = build_report("example.com", contact="x", session=s)
        html = render_report(r)
        self.assertRegex(html, r'<h3 class="lead lead-red">Leadership Changes <span aria-hidden="true">→</span> \w{3} \d{4}</h3>')
        self.assertIn("Press releases", html)
        self.assertIn('href="https://news.google.com/rss/articles/0"', html)
        self.assertNotIn("<b>Launches</b>", html)                      # escaped
        self.assertIn("PR Newswire", html)
        r["leadership"] = {"status": "unknown", "when": "not enough data", "events": [],
                           "checked": [], "total": 0, "window_years": 3}
        self.assertIn('class="lead lead-gray">Leadership Changes <span aria-hidden="true">→</span> not enough data', render_report(r))


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.r = build_report("example.com", contact="x", session=FakeSession())

    def test_sections_and_values(self):
        html = render_report(self.r)
        for s in ("InfoSec centric", "Example Registrar, Inc.", "abuse@registrar.test",
                  "Signed", "-all (hard fail)", "p=quarantine", "Microsoft 365, Proofpoint",
                  "AS13335", "CDN/cloud", "No ASN mapping", "9,600", "SIC 3841", "Springfield, IL",
                  "Large accelerated filer", "Mike Money", "SEC Forms 3/4", "Atlassian", "letsencrypt.org",
                  "Business info", "Likely regulations", "Financials", "EXMP",
                  "$95.6B", "−$1.25B", "▲ Increase",
                  "derived: FY − 9 mo", "SEC EDGAR",
                  "Potential competitors", 'href="https://www.rival.com/"', "Rival Corp",
                  "Shared industry: information technology, computer hardware",
                  "United States, Canada", "&lt;b&gt;Peer&lt;/b&gt; Inc", "Third Co"):
            self.assertIn(s, html, s)

    def test_escapes_and_self_contained(self):
        self.r["business"]["key_people"].append({"name": "Evil", "role": "CEO",
                                                 "url": "javascript:alert(1)"})
        html = render_report(self.r)
        self.assertIn("&lt;b&gt;Bold&lt;/b&gt;", html)
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("javascript:", html)
        for bad in ("<script", "<link", "src=", "@import", "url("):
            self.assertNotIn(bad, html.lower(), bad)

    def test_money(self):
        self.assertEqual(_money(1_234_000, "USD"), "$1.23M")
        self.assertEqual(_money(5e9, "SEK"), "5B SEK")
        self.assertEqual(_money(None), "—")


class CliTests(unittest.TestCase):
    def _run(self, *args):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "recon_cli", Path(__file__).resolve().parents[1] / "orgrecon.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        self.cli = cli
        args = list(args)
        if "--out-dir" not in args:      # never write history/reports into the repo
            self._tmp = tempfile.TemporaryDirectory()
            self.addCleanup(self._tmp.cleanup)
            args += ["--out-dir", self._tmp.name]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(args)
        return code, out.getvalue(), err.getvalue()

    def test_bad_input_exit_code(self):
        code, out, err = self._run("not a domain")
        self.assertEqual(code, 2)
        self.assertIn("not a valid domain", err)

    def test_writes_report(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("recon.pipeline.requests.Session", return_value=FakeSession()):
            code, out, _ = self._run("https://www.example.com/en-us", "--contact", "x",
                                     "--out-dir", d)
            self.assertEqual(code, 0)
            path = Path(out.strip())
            self.assertEqual(path.name, "example.com.html")
            self.assertIn("Example Corp", path.read_text())

    def test_default_out_dir_is_program_dir(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "recon_cli", Path(__file__).resolve().parents[1] / "orgrecon.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        prog = Path(__file__).resolve().parents[1]
        self.assertEqual(cli.default_out_dir(""), prog)
        self.assertEqual(cli.default_out_dir("reports"), prog / "reports")
        self.assertEqual(cli.default_out_dir("/tmp/x"), Path("/tmp/x").resolve())
        self.assertEqual(cli.default_out_dir("~/r"), Path.home() / "r")

    def test_reports_are_gitignored(self):
        """Reports written next to orgrecon.py must never be picked up by git."""
        prog = Path(__file__).resolve().parents[1]
        try:
            res = subprocess.run(["git", "-C", str(prog), "check-ignore", "--no-index", "-v",
                                  "sony.com.html", "out/x.html", "reports/x.html",
                                  "recon/templates/report.html"],
                                 capture_output=True, text=True, timeout=5)
        except OSError:
            self.skipTest("git not installed")
        if res.returncode == 128:
            self.skipTest("not in a git checkout")
        ignored = {line.split("\t")[-1] for line in res.stdout.splitlines()
                   if not line.split("\t")[0].split(":")[-1].startswith("!")}
        self.assertEqual(ignored, {"sony.com.html", "out/x.html", "reports/x.html"})

    def test_light_flag(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("recon.pipeline.requests.Session", return_value=FakeSession()) as _, \
                mock.patch("recon.pipeline.edgar.collect") as sec:
            code, out, _ = self._run("example.com", "--light", "--contact", "x", "--out-dir", d)
            self.assertEqual(code, 0)
            sec.assert_not_called()

    def test_active_flag(self):
        import json
        from recon import audit
        s = FakeSession()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("recon.pipeline.requests.Session", return_value=s):
            code, out, err = self._run("example.com", "--active", "--contact", "x", "--out-dir", d)
            self.assertEqual(code, 0)
            self.assertIn("will be contacted", err)
            self.assertIn("https://example.com/", [c[1] for c in s.calls if c[0] == "live"])
            rec = json.loads((Path(d) / audit.LOG_NAME).read_text().splitlines()[-1])
            self.assertEqual(rec["mode"], "full+active")

    def test_history_logs_every_run(self):
        import json
        from recon import audit
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("recon.pipeline.requests.Session", return_value=FakeSession()):
            self._run("https://www.example.com/x", "--contact", "x", "--out-dir", d, "--light")
            report = (Path(d) / "example.com.html").read_text()
            self._run("not a domain", "--out-dir", d)
            self._run("other.example", "--contact", "x", "--out-dir", d, "--no-audit")
            log = Path(d) / audit.LOG_NAME
            recs = [json.loads(l) for l in log.read_text().splitlines()]
            self.assertEqual(oct(log.stat().st_mode & 0o777), "0o600")
            for page in ("example.com.html", audit.PAGE_NAME):
                self.assertEqual(oct((Path(d) / page).stat().st_mode & 0o777), "0o600")
            self.assertEqual([(r["domain"], r["status"]) for r in recs],
                             [("example.com", "ok"), (None, "bad_input")])
            ok = recs[0]
            self.assertEqual(ok["queried"], "https://www.example.com/x")
            self.assertEqual((ok["mode"], ok["report"], ok["company"]),
                             ("light", "example.com.html", "Example Corp"))
            self.assertRegex(ok["generated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertIn(ok["generated_at"], report)             # same timestamp as the report
            self.assertIn('href="recon-history.html"', report)
            page = (Path(d) / audit.PAGE_NAME).read_text()
            for want in ('<a href="example.com.html">example.com</a>', "input: https://www.example.com/x",
                         "Bad input", "not a domain", "Example Corp", ok["generated_at"]):
                self.assertIn(want, page, want)
            code, out, _ = self._run("--history", "5", "--out-dir", d)
            self.assertEqual(code, 0)
            self.assertEqual(len(out.splitlines()), 2)
            self.assertIn("example.com", out)

    def test_history_page_escapes_log_data(self):
        from recon import audit
        from recon.render import render_history
        recs = [{"generated_at": "2026-01-01T00:00:00Z", "queried": "<script>x</script>",
                 "domain": None, "status": "bad_input", "report": "../../etc/passwd.html"},
                {"generated_at": "2026-01-02T00:00:00Z", "domain": "a.test", "status": "ok",
                 "report": "javascript:alert(1).html", "user": "<b>u</b>", "container": True}]
        html = render_history(recs, audit.summary(recs))
        self.assertNotIn("<script>x", html)
        self.assertNotIn('href="../', html)
        self.assertNotIn("javascript:", html.split("</style>")[-1])
        self.assertIn("&lt;b&gt;u&lt;/b&gt;", html)
        self.assertIn("container", html)

    def test_container_detection(self):
        from recon import audit
        real_exists = Path.exists
        with mock.patch.object(Path, "exists", lambda p: str(p) == "/.dockerenv" or real_exists(p)):
            self.assertTrue(audit.in_container())
        with mock.patch.object(Path, "exists", lambda p: False), \
                mock.patch.object(Path, "read_text", return_value="0::/system.slice/docker-abc.scope"):
            self.assertTrue(audit.in_container())
        with mock.patch.object(Path, "exists", lambda p: False), \
                mock.patch.object(Path, "read_text", side_effect=OSError):
            self.assertFalse(audit.in_container())

    def test_corrupt_log_lines_skipped(self):
        from recon import audit
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / audit.LOG_NAME
            log.write_text('{"generated_at":"2026-01-01T00:00:00Z","domain":"a.test"}\n'
                           '{half a line\n[1,2]\n')
            self.assertEqual([r["domain"] for r in audit.read(log)], ["a.test"])

    def test_unwritable_history_does_not_fail_run(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("recon.pipeline.requests.Session", return_value=FakeSession()), \
                mock.patch("recon.audit.append", side_effect=PermissionError("read-only")):
            code, _, err = self._run("example.com", "--contact", "x", "--out-dir", d)
            self.assertEqual(code, 0)
            self.assertIn("request history not updated", err)

    def test_all_sources_failed_exit_code(self):
        with mock.patch("recon.pipeline.wikidata.collect", side_effect=CollectorError("boom")):
            code, _, err = self._run("example.com", "--contact", "x",
                                     "--skip", "rdap", "--skip", "dns", "--skip", "asn",
                                     "--skip", "wayback", "--skip", "breach")
        self.assertEqual(code, 3)
        self.assertIn("boom", err)


def _load_viewer():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "orgrecon_serve", Path(__file__).resolve().parents[1] / "docker" / "serve.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ViewerTests(unittest.TestCase):
    """docker/serve.py serves report pages only, never code or the raw log."""

    def setUp(self):
        import threading
        from http.server import ThreadingHTTPServer
        self.viewer = _load_viewer()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for name, body in (("example.com.html", "<h1>Example</h1>"),
                           ("recon-history.html", "<h1>History</h1>"),
                           ("recon-history.jsonl", '{"domain":"secret.example"}'),
                           ("orgrecon.py", "print('code')"), (".env", "KEY=1"),
                           ("Bad Name.html", "x")):
            (self.root / name).write_text(body)
        (self.root / "sub").mkdir()
        (self.root / "sub" / "inner.com.html").write_text("x")
        outside = Path(self._tmp.name + "-outside.html")
        outside.write_text("outside")
        self.addCleanup(outside.unlink)
        (self.root / "link.com.html").symlink_to(outside)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.viewer.make_handler(self.root))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def get(self, path):
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(self.base + path) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, "", e.headers

    def test_serves_reports_and_index(self):
        with redirect_stderr(io.StringIO()):
            code, body, headers = self.get("/example.com.html")
            self.assertEqual((code, body), (200, "<h1>Example</h1>"))
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            code, body, _ = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn('href="example.com.html"', body)
        self.assertIn('href="recon-history.html"', body)
        self.assertNotIn("Bad Name", body)

    def test_refuses_everything_else(self):
        with redirect_stderr(io.StringIO()):
            for path in ("/recon-history.jsonl", "/orgrecon.py", "/.env", "/Bad%20Name.html",
                         "/sub/inner.com.html", "/../etc/passwd", "/%2e%2e/x.html",
                         "/..%2fexample.com.html", "/link.com.html", "/missing.com.html"):
                self.assertEqual(self.get(path)[0], 404, path)

    def test_port_validation(self):
        import argparse
        self.assertEqual(self.viewer.port_number("9000"), 9000)
        for bad in ("0", "65536", "80a", ""):
            with self.assertRaises(argparse.ArgumentTypeError):
                self.viewer.port_number(bad)


class RunScriptTests(unittest.TestCase):
    """docker/run.sh in dry-run mode: prints the docker command, runs nothing."""

    SCRIPT = Path(__file__).resolve().parents[1] / "docker" / "run.sh"

    def run_sh(self, *args, env=None):
        import os
        e = {k: v for k, v in os.environ.items() if not k.startswith("ORGRECON_")}
        e.update({"ORGRECON_DRY_RUN": "1", **(env or {})})
        return subprocess.run(["bash", str(self.SCRIPT), *args], capture_output=True,
                              text=True, env=e, stdin=subprocess.DEVNULL, timeout=30)

    def free_port(self):
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def test_serve_port_option_env_and_default(self):
        p = self.free_port()
        out = self.run_sh("serve", "--port", str(p)).stdout
        self.assertIn(f"-p 127.0.0.1:{p}:8765", out)
        out = self.run_sh("serve", env={"ORGRECON_PORT": str(p)}).stdout
        self.assertIn(f"-p 127.0.0.1:{p}:8765", out)
        out = self.run_sh("--public", "serve", "--port", str(p)).stdout
        self.assertIn(f"-p 0.0.0.0:{p}:8765", out)

    def test_rejects_bad_or_busy_port(self):
        import socket
        r = self.run_sh("serve", "--port", "70000")
        self.assertEqual(r.returncode, 2)
        self.assertIn("isn't a port number", r.stderr)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            busy = s.getsockname()[1]
            r = self.run_sh("serve", "--port", str(busy))
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"port {busy} is already in use", r.stderr)

    def test_scan_mounts_data_folder(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_sh("--data", d, "scan", "example.com", "--light")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"-v \S+:/data orgrecon scan example.com --light")
        self.assertNotIn(" -p ", r.stdout)                   # scans publish no port
        self.assertEqual(self.run_sh("scan").returncode, 2)


if __name__ == "__main__":
    unittest.main()
