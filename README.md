# company-recon

Give it a company's domain. It looks the company up on Wikidata and writes a
standalone HTML report: type, industry, founding date, HQ, and key people.
It's meant for job-hunt recon and light OSINT.

## Usage

```bash
pip install -r requirements.txt
export RECON_CONTACT="you@example.com"     # or pass --contact
python recon.py dell.com
# -> out/dell.com.html
```

Input can be `dell.com`, `www.dell.com`, or a full URL such as
`https://www.dell.com/en-us/shop`. The tool strips the scheme, path, port,
and a leading `www.`, and lowercases the result. If the input isn't a valid
domain, it prints an error and exits with code 2.

| Exit code | Meaning |
|---|---|
| 0 | Report written. This includes the "no record found" report. |
| 2 | Invalid domain input |
| 3 | Wikidata unreachable or returned an error (after one retry) |

Options: `--contact` (default `$RECON_CONTACT`), `--out-dir` (default `out`).

## Data source

[Wikidata Query Service](https://query.wikidata.org/sparql). The data is CC0.

- A single SPARQL query matches items whose **official website (P856)**
  exactly equals one of 8 URL variants (http/https × www/no-www ×
  trailing slash/none). It returns P31, P414, P452, P571 (with precision),
  P159, P169, P488, P112, and the enwiki sitelink.
- CEO and chair statements that have an **end time (P582)** qualifier are
  left out, so former officeholders don't appear.
- When several items match (for example a parent and a subsidiary), the
  report uses the item with the most populated fields. The others are
  listed under "Other matches".
- Wikimedia's User-Agent policy asks for contact info. Set `RECON_CONTACT`.
  Without it, the tool falls back to a generic UA and prints a warning.
- The request times out after 15 s. It retries once on 429, 5xx, or a
  connection error/timeout.

## Report

The report is one HTML file with inline CSS. It has no JS and loads no
external assets, so it renders offline. A restrictive CSP
(`default-src 'none'`) is set in a meta tag. All query data goes through
Jinja2 with autoescape on. Hyperlinks are emitted only for `https://` URLs,
and Wikipedia links only when they point to `en.wikipedia.org/wiki/`.

## Layout

```
recon.py                    CLI (argparse)
recon/normalize.py          domain cleanup/validation, URL variants
recon/collectors/__init__.py  shared result shape + CollectorError
recon/collectors/wikidata.py  SPARQL query + parse -> plain dict
recon/render.py             dict -> HTML (Jinja2)
recon/templates/report.html
tests/test_recon.py         offline tests (stdlib unittest, mocked HTTP)
```

Every collector returns the same dict shape, documented in
`recon/collectors/__init__.py`. A new source (EDGAR, RDAP, crt.sh) can be
added as another module without touching the renderer.

## Tests

```bash
python -m unittest discover -s tests
```

The tests are fully offline. They run against a synthetic SPARQL response
that covers row multiplication, a parent/subsidiary double match, and
hostile labels/URLs. Live behavior is checked by hand (see below).

## Known limitations

- **Exact website match only.** If Wikidata lists `dell.com/en-us` or
  `delltechnologies.com` as P856, `dell.com` won't match. The same goes for
  subdomains: `shop.example.com` is queried as-is, with no fallback to the
  parent domain.
- **Public/Private is a heuristic.** "Public" means a stock exchange (P414)
  is listed. "Private/Unknown" can still be a public company with incomplete
  data.
- **Data quality is whatever Wikidata has.** Small and private companies
  are often missing or sparse. The CEO is sometimes stale when nobody has
  added an end date.
- Labels are English only. When an item has no English label, the raw
  Q-id is shown.
- No caching, so every run hits the endpoint.

## Manual acceptance checks

```bash
python recon.py dell.com                         # fields populated
python recon.py https://www.microsoft.com/en-us  # normalizes + resolves
python recon.py some-obscure-domain-xyz.com      # "no record found" report
python recon.py "not a domain"; echo $?          # error, exit 2
# open out/dell.com.html with Wi-Fi off           # renders the same
```
