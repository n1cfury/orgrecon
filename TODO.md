# TODO

## Next up

- [ ] **Add Shodan to the InfoSec centric section**
  - New optional collector `recon/collectors/shodan.py`. Key from a
    `SHODAN_API_KEY` env var, never hardcoded. Skip with a warning when
    it's unset.
  - Look up the IPs that DNS already resolved (`report["infosec"]["dns"]`),
    so there's no extra resolution.
  - Candidates for the report: open ports and services, product/version
    banners, known CVEs (`vulns`), TLS cert subject/SANs, hostnames, last
    seen.
  - Watch for: CDN-fronted IPs (ASN flagged "CDN/cloud") show the CDN's
    edge, not the company. Flag them the same way. Free-tier query credits
    are limited, so cap the number of IPs per run.
  - Add `"shodan"` to `OPTIONAL_SOURCES` in `pipeline.py` so `--skip shodan`
    works.

## Backlog

- [ ] Breach history: more state AG feeds. Washington publishes notices on
  data.wa.gov (Socrata API, free); Maine's list blocks scripted access
  (403)
- [ ] Breach history: HHS OCR breach portal ("under investigation" list
  for healthcare). It's a session-based JSF app with no plain export, so
  it needs a form-post client
- [ ] Breach history: subsidiary and legal-entity names (Wikidata P355 /
  P1448) to catch notices filed under a different entity

- [ ] Wayback: also read an archived /about, /team, or /contact page when
  the homepage has no JSON-LD or names (one more request, still passive)
- [ ] GLEIF LEI lookup by legal name (free, no key). Useful once a legal
  name is known from JSON-LD, but few small private firms have an LEI
- [ ] crt.sh subdomain discovery: free but frequently returns 502/timeouts;
  needs generous retries and must stay optional

- [ ] Paid enrichment APIs (People Data Labs, Crunchbase, etc.) for private
  companies. Revisit once the tool runs in a browser
- [ ] SEC: list executive officers from the 10-K's "Information about our
  Executive Officers" section, to catch officers who haven't filed a Form 4

## Later (from the original brief)

- [ ] crt.sh / Certificate Transparency: subdomain discovery
- [ ] Caching
- [ ] Web UI (Flask/FastAPI)
- [ ] Docker
