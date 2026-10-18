"""Offline tests. Run: python -m unittest discover -s tests

Fixtures are synthetic SPARQL responses for a fictional company; they mimic
the shape of real Wikidata output (row multiplication, multiple matching
items) and include hostile values to check escaping.
"""
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from recon.collectors import CollectorError, wikidata  # noqa: E402
from recon.normalize import InvalidDomainError, normalize_domain, url_variants  # noqa: E402
from recon.render import render_report  # noqa: E402

WD = "http://www.wikidata.org/entity/"


def uri(q):
    return {"type": "uri", "value": WD + q}


def lit(v, **extra):
    return {"type": "literal", "value": v, **extra}


def example_rows():
    """Parent item Q900001 (rich) + subsidiary Q900002 (sparse).

    Parent: 2 types x 2 industries x 2 founders -> 8 rows; founder Q3 is
    also chair. Includes an XSS label and a javascript: article URL on the
    subsidiary.
    """
    rows = []
    for t, tl in (("Q4830453", "business"), ("Q891723", "public company")):
        for ind, indl in (("Q11661", "information technology"), ("Q880371", "computer hardware")):
            for f, fl in (("Q3", "Ada Example"), ("Q4", "Bob <b>Bold</b> Example")):
                rows.append({
                    "item": uri("Q900001"), "itemLabel": lit("Example Corp", **{"xml:lang": "en"}),
                    "itemDescription": lit("fictional test company"),
                    "type": uri(t), "typeLabel": lit(tl),
                    "exchange": uri("Q82059"), "exchangeLabel": lit("Nasdaq"),
                    "industry": uri(ind), "industryLabel": lit(indl),
                    "inception": lit("1984-02-01T00:00:00Z"),
                    "inceptionPrecision": lit("11"),
                    "hq": uri("Q5"), "hqLabel": lit("Round Rock"),
                    "ceo": uri("Q6"), "ceoLabel": lit("Carol Chief"),
                    "chair": uri("Q3"), "chairLabel": lit("Ada Example"),
                    "founder": uri(f), "founderLabel": lit(fl),
                    "article": lit("https://en.wikipedia.org/wiki/Example_Corp"),
                })
    rows.append({
        "item": uri("Q900002"), "itemLabel": lit("<script>alert(1)</script> Sub"),
        "article": lit("javascript:alert(1)"),
    })
    return {"head": {"vars": []}, "results": {"bindings": rows}}


class FakeResp:
    def __init__(self, status, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class NormalizeTests(unittest.TestCase):
    def test_variants_of_input(self):
        for raw in ("dell.com", "www.dell.com", "WWW.Dell.COM", "https://www.dell.com/en-us/shop",
                    "http://dell.com:8080/x?y=1#z", "  dell.com.  "):
            self.assertEqual(normalize_domain(raw), "dell.com", raw)

    def test_microsoft_url(self):
        self.assertEqual(normalize_domain("https://www.microsoft.com/en-us"), "microsoft.com")

    def test_rejects(self):
        for raw in ("not a domain", "", "localhost", "192.168.1.1", "-bad-.com",
                    "javascript:alert(1)", "a..com", "http://", "exa_mple.com"):
            with self.assertRaises(InvalidDomainError, msg=raw):
                normalize_domain(raw)

    def test_idn(self):
        self.assertEqual(normalize_domain("bücher.de"), "xn--bcher-kva.de")

    def test_url_variants(self):
        v = url_variants("dell.com")
        self.assertEqual(len(v), 8)
        self.assertIn("https://www.dell.com/", v)
        self.assertIn("http://dell.com", v)
        q = wikidata.build_query("dell.com")
        self.assertIn("<https://www.dell.com/>", q)
        self.assertNotIn("CONTAINS", q.upper())


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.res = wikidata.parse_response("example.com", example_rows())
        self.rec = self.res["record"]

    def test_picks_richest_item(self):
        self.assertTrue(self.res["found"])
        self.assertEqual(self.rec["id"], "Q900001")
        self.assertEqual([m["id"] for m in self.res["other_matches"]], ["Q900002"])

    def test_dedupe(self):
        self.assertEqual(self.rec["type"]["instance_of"], ["business", "public company"])
        self.assertEqual(self.rec["industry"], ["information technology", "computer hardware"])
        self.assertEqual(self.rec["headquarters"], ["Round Rock"])
        self.assertEqual(self.rec["type"]["ownership"], "Public")
        self.assertEqual(self.rec["type"]["exchanges"], ["Nasdaq"])

    def test_people_roles(self):
        people = {p["name"]: p["role"] for p in self.rec["key_people"]}
        self.assertEqual(people["Carol Chief"], "CEO")
        self.assertEqual(people["Ada Example"], "Chair, Founder")
        self.assertEqual(people["Bob <b>Bold</b> Example"], "Founder")
        self.assertEqual(self.rec["key_people"][0]["name"], "Carol Chief")

    def test_founded_precision(self):
        self.assertEqual(self.rec["founded"], "February 1, 1984")
        self.assertEqual(wikidata.format_time("+1984-00-00T00:00:00Z", 9), "1984")
        self.assertEqual(wikidata.format_time("+1984-02-00T00:00:00Z", 10), "February 1984")
        self.assertEqual(wikidata.format_time("-0500-00-00T00:00:00Z", 9), "500 BCE")
        self.assertEqual(wikidata.format_time("+1900-00-00T00:00:00Z", 8), "1900")

    def test_unsafe_article_dropped(self):
        sub = wikidata._group_rows(example_rows()["results"]["bindings"])["Q900002"]
        self.assertIsNone(sub["article"])

    def test_private_when_no_exchange(self):
        data = {"results": {"bindings": [{"item": uri("Q7"), "itemLabel": lit("Tiny LLC")}]}}
        rec = wikidata.parse_response("tiny.example", data)["record"]
        self.assertEqual(rec["type"]["ownership"], "Private/Unknown")
        self.assertIsNone(rec["founded"])

    def test_no_match(self):
        res = wikidata.parse_response("nope.example", {"results": {"bindings": []}})
        self.assertFalse(res["found"])
        self.assertIsNone(res["record"])


class FetchTests(unittest.TestCase):
    def _session(self, *responses):
        s = mock.Mock()
        s.get.side_effect = list(responses)
        return s

    @mock.patch("recon.collectors.wikidata.time.sleep")
    def test_retry_once_on_429(self, _sleep):
        s = self._session(FakeResp(429, headers={"Retry-After": "1"}), FakeResp(200, example_rows()))
        res = wikidata.collect("example.com", contact="test@example.invalid", session=s)
        self.assertTrue(res["found"])
        self.assertEqual(s.get.call_count, 2)
        kwargs = s.get.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 15)
        self.assertEqual(kwargs["params"]["format"], "json")
        self.assertIn("test@example.invalid", kwargs["headers"]["User-Agent"])

    @mock.patch("recon.collectors.wikidata.time.sleep")
    def test_gives_up_after_one_retry(self, _sleep):
        s = self._session(FakeResp(503), FakeResp(502))
        with self.assertRaises(CollectorError):
            wikidata.collect("example.com", contact="x", session=s)
        self.assertEqual(s.get.call_count, 2)

    def test_no_retry_on_400(self):
        s = self._session(FakeResp(400))
        with self.assertRaises(CollectorError):
            wikidata.collect("example.com", contact="x", session=s)
        self.assertEqual(s.get.call_count, 1)

    def test_warns_without_contact(self):
        s = self._session(FakeResp(200, {"results": {"bindings": []}}))
        err = io.StringIO()
        with redirect_stderr(err):
            wikidata.collect("example.com", contact=None, session=s)
        self.assertIn("warning", err.getvalue())
        self.assertIn("no contact configured", s.get.call_args.kwargs["headers"]["User-Agent"])


class RenderTests(unittest.TestCase):
    def test_escapes_and_is_self_contained(self):
        res = wikidata.parse_response("example.com", example_rows())
        res["record"]["key_people"].append({"name": "Evil", "role": "CEO", "url": "javascript:alert(1)"})
        html = render_report(res)
        self.assertIn("&lt;b&gt;Bold&lt;/b&gt;", html)
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("javascript:", html)
        self.assertIn("https://www.wikidata.org/wiki/Q900001", html)
        self.assertIn("https://en.wikipedia.org/wiki/Example_Corp", html)
        self.assertIn("Other matches", html)
        for bad in ("<script", "<link", "src=", "@import", "url("):
            self.assertNotIn(bad, html.lower(), bad)

    def test_empty_fields_show_dash(self):
        data = {"results": {"bindings": [{"item": uri("Q7"), "itemLabel": lit("Tiny LLC")}]}}
        html = render_report(wikidata.parse_response("tiny.example", data))
        self.assertGreaterEqual(html.count("—</span>"), 4)

    def test_not_found(self):
        html = render_report(wikidata.parse_response("nope.example", {"results": {"bindings": []}}))
        self.assertIn("No Wikidata record found for nope.example", html)


class CliTests(unittest.TestCase):
    def _run(self, *args):
        import recon as _  # noqa: F401
        spec = Path(__file__).resolve().parents[1] / "recon.py"
        import importlib.util
        mod_spec = importlib.util.spec_from_file_location("recon_cli", spec)
        cli = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(cli)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_bad_input_exit_code(self):
        code, out, err = self._run("not a domain")
        self.assertNotEqual(code, 0)
        self.assertIn("not a valid domain", err)
        self.assertEqual(out, "")

    def test_writes_report(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wikidata, "_fetch", return_value=example_rows()):
            code, out, _ = self._run("https://www.example.com/en-us", "--contact", "x", "--out-dir", d)
            self.assertEqual(code, 0)
            path = Path(out.strip())
            self.assertEqual(path.name, "example.com.html")
            self.assertIn("Example Corp", path.read_text())

    def test_source_error_exit_code(self):
        with mock.patch.object(wikidata, "_fetch", side_effect=CollectorError("boom")):
            code, _, err = self._run("example.com", "--contact", "x")
        self.assertEqual(code, 3)
        self.assertIn("boom", err)


if __name__ == "__main__":
    unittest.main()
