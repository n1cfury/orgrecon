"""Offline tests. Run: python -m unittest discover -s tests

All fixtures are synthetic responses for a fictional company. They mimic
the shape of real Wikidata SPARQL and SEC companyfacts output (row
multiplication, parent/subsidiary matches, duplicate filings, unreported
Q4) and include hostile values to check escaping.
"""
import io
from datetime import date
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from recon import regulations  # noqa: E402
from recon.collectors import CollectorError, asn, dns, edgar, rdap, wikidata  # noqa: E402
from recon.normalize import InvalidDomainError, normalize_domain, url_variants  # noqa: E402
from recon.pipeline import build_report  # noqa: E402
from recon.render import _money, render_report  # noqa: E402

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


class FakeResp:
    def __init__(self, status, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Routes by URL; SPARQL split by query text. Values: payload or callable."""

    def __init__(self, main=None, facts=None, sec=None, tickers=None, bootstrap=None,
                 rdap=None, zone=None, doh=None):
        self.routes = {"main": main or FakeResp(200, example_rows()),
                       "facts": facts or FakeResp(200, facts_rows()),
                       "sec": sec or FakeResp(200, companyfacts()),
                       "tickers": tickers or FakeResp(200, {"0": {"cik_str": 999999,
                                                                  "ticker": "EXMP"}}),
                       "bootstrap": bootstrap or FakeResp(200, rdap_bootstrap()),
                       "rdap": rdap or FakeResp(200, rdap_domain())}
        self.zone = ZONE if zone is None else zone
        self.doh = doh  # override: response/exception/list for every DoH call
        self.calls = []
        self.dns_names = []

    def get(self, url, params=None, headers=None, timeout=None):
        if "wikidata" in url:
            key = "facts" if "UNION" in params["query"] else "main"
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
        if isinstance(r, Exception):
            raise r
        return r


def biz_calls(s):
    return [k for k, *_ in s.calls if k in ("main", "facts", "tickers", "sec")]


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


class PipelineTests(unittest.TestCase):
    def test_public_with_sec(self):
        s = FakeSession()
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(biz_calls(s), ["main", "facts", "sec"])
        f = r["financials"]
        self.assertTrue(f["public"])
        self.assertEqual(f["revenue"]["source"], "SEC EDGAR")
        self.assertEqual(f["earnings"]["trend"], "increase")
        self.assertEqual(f["employees"]["value"], 133000)
        self.assertEqual(r["business"]["size"]["band"], "Enterprise")
        self.assertIn("SOX", [g["name"] for g in r["business"]["regulations"]])
        self.assertEqual(r["warnings"], [])
        self.assertEqual([x["name"] for x in r["sources"]],
                         ["Wikidata", "SEC EDGAR", "RDAP", "DNS (DoH)", "Team Cymru IP-to-ASN"])

    def test_cik_resolved_from_ticker(self):
        s = FakeSession(facts=FakeResp(200, facts_rows(cik=False)))
        r = build_report("example.com", contact="x", session=s)
        self.assertEqual(biz_calls(s), ["main", "facts", "tickers", "sec"])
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
        s = FakeSession(main=[err, err], bootstrap=[err, err], doh=err)
        r = build_report("example.com", contact="x", session=s)
        self.assertTrue(r["all_failed"])
        self.assertEqual(r["infosec"]["asn"]["status"], "unavailable")

    def test_not_found(self):
        s = FakeSession(main=FakeResp(200, {"results": {"bindings": []}}), zone={})
        r = build_report("nope.example", contact="x", session=s)
        self.assertFalse(r["found"])
        self.assertEqual(biz_calls(s), ["main"])
        self.assertIn("No Wikidata record found for nope.example", render_report(r))


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.r = build_report("example.com", contact="x", session=FakeSession())

    def test_sections_and_values(self):
        html = render_report(self.r)
        for s in ("InfoSec centric", "Example Registrar, Inc.", "abuse@registrar.test",
                  "Signed", "-all (hard fail)", "p=quarantine", "Microsoft 365, Proofpoint",
                  "AS13335", "CDN/cloud", "No ASN mapping", "Atlassian", "letsencrypt.org",
                  "Business info", "Likely regulations", "Financials", "EXMP",
                  "$95.6B", "−$1.25B", "▲ Increase", "133,000", "Enterprise",
                  "derived: FY − 9 mo", "SEC EDGAR"):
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
            "recon_cli", Path(__file__).resolve().parents[1] / "recon.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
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

    def test_all_sources_failed_exit_code(self):
        with mock.patch("recon.pipeline.wikidata.collect", side_effect=CollectorError("boom")):
            code, _, err = self._run("example.com", "--contact", "x",
                                     "--skip", "rdap", "--skip", "dns", "--skip", "asn")
        self.assertEqual(code, 3)
        self.assertIn("boom", err)


if __name__ == "__main__":
    unittest.main()
