# company-recon

Give it a company domain. It writes a standalone HTML report with two
sections:

- **Business info**: name, type, industry, company size, founding date,
  HQ, key people, and a table of likely regulations.
- **Financials** (public companies only): trading symbol, revenue,
  operating income, employee count, and the quarterly earnings trend.
  Private companies get "Private company, limited information is
  available."

## Usage

```bash
pip install -r requirements.txt
export RECON_CONTACT="<your-email>"     # or pass --contact
python recon.py <domain>
# -> out/<domain>.html
```

The domain can be a bare domain, a `www.` host, or a full URL. The scheme,
path, port, and leading `www.` are stripped.

| Option | Default | Purpose |
|---|---|---|
| `--contact` | `$RECON_CONTACT` | Contact info for the User-Agent string |
| `--out-dir` | `out` | Where reports are written |
| `--skip sec` | off | Don't call SEC EDGAR (use it if that site is blocked or slow) |

| Exit | Meaning |
|---|---|
| 0 | Report written. This includes "no record found" and runs where an optional source failed. |
| 2 | Invalid domain input |
| 3 | Wikidata unreachable or returned an error (after one retry) |

## Data sources

| Source | Required? | Used for |
|---|---|---|
| Wikidata SPARQL (`query.wikidata.org`) | Yes | Identity, business fields, ticker, CIK, employee count, fallback revenue and operating income |
| SEC EDGAR XBRL (`data.sec.gov`, `www.sec.gov`) | No | Latest fiscal-year revenue and operating income, and quarterly net income |

- **Optional sources never block a report.** If SEC can't be reached, or
  returns an error, or is skipped, the report falls back to Wikidata
  figures. The failure is shown as a warning in the report and on stderr.
- **Wikidata matching:** the domain must equal the item's official website
  (P856) under one of 8 URL variants. A second query, run only for the
  matched item, fetches the dated facts.
- **SEC lookup:** the CIK comes from Wikidata P5531. If that's missing, the
  US ticker is resolved through SEC's ticker list. Only US SEC filers have
  EDGAR data.
- **Quarterly earnings** means net income for the latest quarter compared
  with the quarter before it, shown as Increase or Decrease. Fiscal Q4 is
  rarely filed on its own, so when it's missing it's computed as full year
  minus nine-month YTD, and labeled "derived".
- Set a contact address. Both Wikimedia and SEC ask for one in the
  User-Agent, and SEC may block requests without it.

## Company size bands

Small: under 50 employees. Mid-size: 50–999. Large: 1,000–9,999.
Enterprise: 10,000 or more. The employee count is the latest dated
Wikidata value (P1128).

## Regulations table

`recon/regulations.py` matches keywords in the company's industry, type,
and description. The current rules cover HIPAA, FDA 21 CFR, FERPA, GLBA,
PCI DSS, NERC CIP, and CMMC/DFARS. SOX is added for public companies that
are SEC registrants or listed on a US exchange. To add a regulation, add an
entry to `RULES`. The table is an indicative screen for recon, not a legal
determination.

## Report

The report is one HTML file with inline CSS. It has no JS and loads no
external assets, so it renders offline. A restrictive CSP is set in a meta
tag. All fetched data goes through Jinja2 with autoescape on, and links are
emitted only for `https://` URLs.

## Layout

```
recon.py                      CLI
recon/normalize.py            domain cleanup/validation
recon/http.py                 shared GET+retry, User-Agent
recon/collectors/wikidata.py  required source
recon/collectors/edgar.py     optional source
recon/regulations.py          regulation rules + size bands (offline)
recon/pipeline.py             runs collectors, merges into the report dict
recon/render.py               report dict -> HTML
recon/templates/report.html
tests/test_recon.py           offline tests (mocked HTTP)
```

To add a source, write a module in `collectors/`, add a few lines in
`pipeline.py`, and add its name to `OPTIONAL_SOURCES` so it can be skipped.

## Tests

```bash
python -m unittest discover -s tests
```

The tests are fully offline and use synthetic fixtures for a fictional
company.

## Known limitations

- **Exact website match only.** If Wikidata lists a regional or path URL
  as the official website, or a different brand domain, the bare domain
  won't match. Subdomains are queried as-is.
- **Public/Private is a heuristic.** "Public" means Wikidata lists a stock
  exchange.
- **Non-US public companies** don't have SEC data. They show Wikidata
  revenue and operating income where available, and no quarterly trend.
- **Wikidata figures can be stale or missing**, especially for smaller
  companies. Each value shows its "as of" date and source.
- Regulation matching only sees the industry labels Wikidata has.
- No caching.

## Manual checks

```bash
python recon.py <large-public-company-domain>   # both sections populated
python recon.py https://www.<domain>/<path>     # URL normalizes
python recon.py <private-company-domain>        # private-company message
python recon.py <nonexistent-domain>            # "no record found" report
python recon.py "not a domain"; echo $?         # error, exit 2
python recon.py <domain> --skip sec             # Wikidata-only financials
```
