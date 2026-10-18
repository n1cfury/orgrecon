# company-recon

Give it a company domain. It writes a standalone HTML report with three
sections:

- **Business info**: name, type, industry, company size, founding date,
  HQ, key people, and a table of likely regulations.
- **Financials** (public companies only): trading symbol, revenue,
  operating income, employee count, and the quarterly earnings trend.
  Private companies get "Private company, limited information is
  available."
- **InfoSec centric**:
  - Registrar and WHOIS: registrar, registrant (usually redacted),
    created/expires/updated dates, status codes, DNSSEC, abuse contact.
    A domain expiring within 60 days is flagged.
  - DNS: A, AAAA, www, NS, MX, CAA.
  - Email security: mail platform, SPF `all` policy, DMARC policy.
  - SaaS verification tokens found in TXT records.
  - ASN for each resolved IP, with CDN/cloud providers flagged.

See [TODO.md](TODO.md) for what's next, including Shodan.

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
| `--skip <source>` | none | Skip a source. Repeatable. Values: `wikidata`, `sec`, `rdap`, `dns`, `asn` |

| Exit | Meaning |
|---|---|
| 0 | Report written, even if some sources failed or found nothing |
| 2 | Invalid domain input |
| 3 | Every attempted source failed. No report is written. |

Environment variables: `RECON_CONTACT` (User-Agent contact) and
`RECON_DOH_URL` (DNS-over-HTTPS resolver; Cloudflare by default).

## Data sources

| Source | Hosts | Used for |
|---|---|---|
| Wikidata SPARQL | `query.wikidata.org` | Identity, business fields, ticker, CIK, employee count, fallback financials |
| SEC EDGAR XBRL | `data.sec.gov`, `www.sec.gov` | Latest fiscal-year revenue and operating income, quarterly net income |
| RDAP | `data.iana.org`, plus the TLD registry's RDAP server | Registrar and WHOIS data |
| DNS over HTTPS | `$RECON_DOH_URL` (default `cloudflare-dns.com`) | DNS records, email posture |
| Team Cymru IP-to-ASN | queried as DNS through the same DoH resolver | IP-to-ASN mapping |

- **Every source is optional.** A source that's blocked, failing, or
  skipped turns into a warning in the report and on stderr, and the rest
  of the report still renders. The InfoSec section depends only on the
  domain, so it still runs when Wikidata has no match or is down. ASN
  lookups need the IPs from DNS, so they're skipped when DNS fails.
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

- **RDAP vs. WHOIS:** RDAP is the JSON-over-HTTPS replacement for port-43
  WHOIS. A few ccTLDs don't publish an RDAP server; for those the report
  shows "No RDAP service published". If you pass a subdomain, the lookup
  walks up the labels until the registry recognizes the name.
- **OPSEC:** the DoH resolver sees every name the tool looks up, including
  the Team Cymru queries, which embed the target's IPs. To keep lookups
  off third-party infrastructure, point `RECON_DOH_URL` at a resolver you
  control. Every source is passive, and nothing touches the target's own
  hosts.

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
recon/collectors/wikidata.py  identity, business, fallback financials
recon/collectors/edgar.py     SEC financials
recon/collectors/rdap.py      registrar / WHOIS
recon/collectors/dns.py       DoH resolver, records, email posture
recon/collectors/asn.py       IP -> ASN via Team Cymru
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
- **ASN results for CDN-fronted sites** (flagged "CDN/cloud") describe
  the CDN, not the company's own network.
- Only the first 6 resolved IPs are mapped to ASNs.
- Email platform detection only recognizes the providers listed in
  `MAIL_PROVIDERS` in `dns.py`.
- No caching.

## Manual checks

```bash
python recon.py <large-public-company-domain>   # both sections populated
python recon.py https://www.<domain>/<path>     # URL normalizes
python recon.py <private-company-domain>        # private-company message
python recon.py <nonexistent-domain>            # "no record found" report
python recon.py "not a domain"; echo $?         # error, exit 2
python recon.py <domain> --skip sec             # Wikidata-only financials
python recon.py <domain> --skip wikidata        # InfoSec section only
```
