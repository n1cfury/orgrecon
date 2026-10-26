"""Collectors fetch data from one source and return a plain dict (no HTML).

Each collector returns its data plus a `source` block
({"name", "url", "retrieved_at"}). recon/pipeline.py merges collector
output into the single report dict that render.py consumes, so adding a
source means: new module here + a few lines in pipeline.py. The renderer
is untouched unless the new data needs new fields on the page.

- wikidata.collect(domain) -> {"domain", "found", "source", "record", "other_matches"}
  record also carries "facts" (listings, CIK, employees, revenue, op income).
- edgar.collect(cik, ticker) -> {"source", "cik", "financials"}
- wikipedia.collect(article_url) -> {"source", "title", "url", "infobox"}
- wayback.collect(domain) -> {"source", "snapshot", "site"}
- breach.hibp / ca_ag / sec_from_filings / sec_search -> [event]; breach.assess(events) -> status
- rdap.collect(domain) -> {"source", "available", "domain", "whois", "reason"?}
- dns.collect(domain) -> {"source", "records", "email", "verification_tokens", "ips"}
- asn.collect(ips, resolver) -> {"source", "asns", "unmapped", "truncated"}

All are optional: the pipeline turns a CollectorError into a warning.
"""


class CollectorError(RuntimeError):
    """A source could not be queried (network, HTTP, parse failure).

    "No match" is NOT an error; collectors return found=False / None for that.
    """
