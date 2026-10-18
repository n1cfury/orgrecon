"""Collectors fetch data from one source and return a plain dict (no HTML).

Each collector returns its data plus a `source` block
({"name", "url", "retrieved_at"}). recon/pipeline.py merges collector
output into the single report dict that render.py consumes, so adding a
source means: new module here + a few lines in pipeline.py. The renderer
is untouched unless the new data needs new fields on the page.

- wikidata.collect(domain) -> {"domain", "found", "source", "record", "other_matches"}
  record also carries "facts" (listings, CIK, employees, revenue, op income).
  Required: a failure here is fatal.
- edgar.collect(cik, ticker) -> {"source", "cik", "financials"}
  Optional: failures become report warnings.
"""


class CollectorError(RuntimeError):
    """A source could not be queried (network, HTTP, parse failure).

    "No match" is NOT an error; collectors return found=False / None for that.
    """
