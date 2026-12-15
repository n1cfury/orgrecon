<p align="center"><img src="logo.svg" alt="orgrecon logo: a pixel-art covered wagon titled Org Recon" width="480"></p>

# orgrecon

Give it a company domain. It writes a standalone HTML report with three
sections:

- **Business info**: name, type, industry (including the SEC SIC code),
  company size, founding date, HQ, SEC registration, key people, a
  table of likely regulations, and up to 3 potential competitors.
- **Financials** (public companies only): trading symbol, revenue,
  operating income, employee count, and the quarterly earnings trend.
  Private companies get "Private company, limited information is
  available."
- **InfoSec centric**:
  - Breach history, color coded:

    | Badge | Meaning |
    |---|---|
    | Green | No known breach in the last 10 years. Shows the year of an older breach, if there is one |
    | Yellow | Breached within the last 10 years, with the year(s) |
    | Red | Breach disclosed in the last 12 months, so likely still under investigation |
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
python orgrecon.py <domain>
# -> <domain>.html, next to orgrecon.py
python orgrecon.py <domain> --light        # Wikipedia instead of SEC: 1 request, not ~30
python orgrecon.py <domain> --active       # also read the company's live newsroom (contacts it)
python orgrecon.py --history               # last 20 runs from the request history
```

The domain can be a bare domain, a `www.` host, or a full URL. The scheme,
path, port, and leading `www.` are stripped.

| Option | Default | Purpose |
|---|---|---|
| `--contact` | `$RECON_CONTACT` | Contact info for the User-Agent string |
| `--out-dir` | `OUTPUT_DIR` in `orgrecon.py` | Where reports are written for this run. Overrides the setting below |
| `--light` | off | Use the Wikipedia infobox instead of SEC EDGAR, to stay well clear of SEC rate limits. You lose the SIC code, Forms 3/4 officers, 10-K headcount evidence, and the quarterly trend; you get Wikipedia's key people, headcount, and annual figures with a year-over-year trend instead |
| `--active` | off | Read the company's live website for press releases instead of its Wayback Machine copy. The only option that contacts the target: its web logs see your IP and the User-Agent (with your contact address). The history records the run as `full+active` / `light+active` |
| `--no-audit` | off | Don't record this run in the request history |
| `--history [N]` | 20 | Print the last N runs from the request history and exit |
| `--skip <source>` | none | Skip a source. Repeatable. Values: `wikidata`, `sec`, `wikipedia`, `competitors`, `wayback`, `press`, `leadership`, `breach`, `rdap`, `dns`, `asn` |

| Exit | Meaning |
|---|---|
| 0 | Report written, even if some sources failed or found nothing |
| 2 | Invalid domain input |
| 3 | Every attempted source failed. No report is written. |

Environment variables: `RECON_CONTACT` (User-Agent contact) and
`RECON_DOH_URL` (DNS-over-HTTPS resolver; Cloudflare by default).

## Docker (optional)

Native use above is unchanged; Docker is an alternative that needs
nothing but Docker Desktop. Everything lives in `docker/`:

```bash
docker/run.sh scan target.com             # run a lookup (builds the image the first time)
docker/run.sh scan target.com --light     # any orgrecon.py option works after the domain
docker/run.sh serve                       # view reports in a browser; asks which port
docker/run.sh serve --port 9090           # or name the port (also: ORGRECON_PORT=9090)
docker/run.sh history 10                  # last 10 runs
docker/run.sh build                       # rebuild the image after code changes
```

- **Same reports, same history.** The repo folder is mounted into the
  container, so Docker runs write `<domain>.html` and the request history
  in the same place as native runs. Container runs are flagged
  "container" on the history page. `--data DIR` uses another folder.
- **Port.** A scan opens no port; only `serve` does. The port comes from
  `--port`, else `ORGRECON_PORT`, else a prompt (suggested: 8765, not
  8080). Before starting, `run.sh` checks the port is free and says what's
  using it if not.
- **Private by default.** The viewer listens on 127.0.0.1, so only this
  machine can open it; `--public` opens it to your network. It serves only
  report pages: code, `recon-history.jsonl`, `.env` and subfolders are
  never served.
- **Ownership.** The container runs as your UID/GID, so reports stay
  owner-only (0600) and owned by you.
- `RECON_CONTACT` and `RECON_DOH_URL` are passed into the container.
- Prefer Compose? `ORGRECON_PORT=9090 docker compose -f docker/compose.yaml up`
  serves the viewer, and `docker compose -f docker/compose.yaml run --rm
  orgrecon scan target.com` runs a lookup. Compose skips run.sh's
  port-in-use check.

The viewer also runs without Docker: `python docker/serve.py --port 9090`
(standard library only) serves the reports next to `orgrecon.py`.

## Report location

Reports are written next to `orgrecon.py` by default. To change that, edit
the settings block at the top of `orgrecon.py`:

```python
OUTPUT_DIR = ""                   # default: next to orgrecon.py
OUTPUT_DIR = "~/recon-reports"    # absolute, or ~
OUTPUT_DIR = "reports"            # relative to orgrecon.py's folder
```

`--out-dir` overrides the setting for one run. Reports are never
committed: `.gitignore` excludes every `.html` file in this folder except
the template, plus `out/` and `reports/`. If a report lands somewhere in a
git repo that isn't ignored, the CLI prints a warning so you don't commit
it by accident.

Reports are written owner-only (0600): they can list staff names and
email addresses.

## Request history (audit)

Every run is recorded, including failed ones (bad input, every source
down), in two files beside the reports:

- `recon-history.jsonl`: the audit log. Append-only, one JSON object per
  run: `generated_at` (UTC, the same timestamp as the report footer),
  `queried` (input as typed), `domain` (normalized), `company`, `mode`,
  `skipped`, `status` (`ok`, `bad_input`, `all_failed`, `error`),
  `exit_code`, `report` (filename), `sources`, `warnings` (count),
  `duration_s`, `user`, `host`, `container`, and `version`.
- `recon-history.html`: rebuilt from the log after each run. It shows
  totals, domains queried, and every run newest first, each linked to its
  report. Every report's footer links to it.

Both files are created owner-only (0600) because they record who queried
what. Both are gitignored. Appends take a file lock, so concurrent runs
can't interleave lines. If the log can't be written (e.g. a read-only
volume), the run still succeeds with a warning.

`container` is true when the tool runs in Docker or Podman (`/.dockerenv`,
`/run/.containerenv`, or a container cgroup). To keep history across
container restarts, mount a volume at the report folder; the log lives
with the reports. In a container, `host` is the container ID unless you
set `--hostname`.

Turn it off for one run with `--no-audit`, or for good with
`AUDIT = False` in the settings block at the top of `orgrecon.py`.

## Data sources

| Source | Hosts | Used for |
|---|---|---|
| Wikidata SPARQL | `query.wikidata.org` | Identity, business fields, ticker, CIK, employee count, fallback financials |
| SEC EDGAR | `data.sec.gov`, `www.sec.gov` | US public companies: SIC industry, HQ, listings, filer details, current officers/directors, headcount, revenue, operating income, quarterly net income |
| Wikipedia | `en.wikipedia.org` | Infobox of the article Wikidata links: key people, industry, products, HQ, listings, revenue, operating income, net income, headcount. Light mode, and the fallback for non-US companies |
| Wikidata SPARQL (competitors) | `query.wikidata.org` | One more query: companies in the same industries, for the potential competitors list |
| Wayback Machine | `web.archive.org` | The company's homepage as last archived: schema.org business data (legal name, type, phone, address, services, area served), and public email addresses on the domain. The business source for small private companies Wikidata doesn't know |
| Company newsroom | `web.archive.org` (default), the company's own site (`--active`) | Press releases: the newsroom page or RSS/Atom feed linked from the homepage |
| Google News RSS | `news.google.com` | Press releases from PR Newswire, Business Wire, GlobeNewswire and the company's domain, when the website has none from the last year (1 request); plus 1 request for leadership headlines |
| SEC 8-K Item 5.02 | `data.sec.gov` + `www.sec.gov` (full mode), `efts.sec.gov` (light mode, or when the filing index doesn't reach back 3 years) | Director and officer departures and appointments; up to 8 filings read |
| Have I Been Pwned | `haveibeenpwned.com` | Breaches of accounts from this domain (free breach list, no key) |
| California AG | `oag.ca.gov` | Every data-breach notice filed with California since 2012 (one CSV request). Covers private companies of any size |
| SEC 8-K Item 1.05 | `data.sec.gov` (full mode, no extra request), `efts.sec.gov` (light mode, one request) | Material cybersecurity incidents disclosed by public companies (required since Dec 2023) |
| RDAP | `data.iana.org`, plus the TLD registry's RDAP server | Registrar and WHOIS data |
| DNS over HTTPS | `$RECON_DOH_URL` (default `cloudflare-dns.com`) | DNS records, email posture |
| Team Cymru IP-to-ASN | queried as DNS through the same DoH resolver | IP-to-ASN mapping |

- **Every source is optional.** A source that's blocked, failing, or
  skipped turns into a warning in the report and on stderr, and the rest
  of the report still renders. The InfoSec section depends only on the
  domain, so it still runs when Wikidata has no match or is down. ASN
  lookups need the IPs from DNS, so they're skipped when DNS fails.
- **Wikidata matching:** an item matches when its official website (P856)
  is on the domain: either exactly (8 URL variants), or found by a
  full-text search for the domain's name whose P856 host is the domain.
  The second path catches companies listed under a locale path, like Sony
  Group's `https://www.sony.com/en/`. Root and locale paths (`/`, `/en/`,
  `/en-us/`, `/global/`) count; deep links such as a product page or an
  executive's bio don't. Matches are ranked by Wikipedia sitelink count, so
  a heavily linked parent beats a stray item that lists the bare domain.
  A second query, run only for the matched item, fetches the dated facts.
- **Wikipedia infobox:** one request for the rendered lead section of the
  English article Wikidata links. It's fetched in `--light` mode, or when
  SEC is missing current revenue, officers, or headcount. That covers
  non-US companies with no EDGAR data, and foreign filers, which file
  20-F instead of 10-K and are exempt from Forms 3/4. Precedence:

  | Field | Order |
  |---|---|
  | Revenue, operating income | Newest fiscal year among SEC, Wikipedia, Wikidata. SEC wins ties |
  | Headcount | SEC, then the newer of Wikipedia and Wikidata |
  | Key people | SEC officers, then Wikipedia key people. Founders from Wikidata and Wikipedia are always kept |
  | HQ | SEC, then Wikipedia, then Wikidata |
  | Earnings trend | SEC quarterly net income, else Wikipedia annual net income and its year-over-year arrow |

  Industry and products from the infobox also feed the regulations table.
- **Archived homepage (Wayback Machine):** two requests, no key. The CDX
  index gives the newest capture of the home page that wasn't an error;
  a captured redirect (e.g. to `/en/`) is followed inside the archive.
  The page's schema.org JSON-LD, which most CMS SEO plugins emit, holds
  the legal name, business type, phone, address, services, and area
  served. Without JSON-LD the `<title>` and meta description are used.
  - No Wikidata match: the business card is built from this, with
    ownership "Private/Unknown" and regulations matched on the schema.org
    business type only (marketing copy is too noisy).
  - Wikidata match: it only fills gaps (HQ, founding date, contact).
  - Either way, addresses on the company's domain go to the InfoSec
    section. Each mailbox is matched to people named on the page to work
    out the address format (e.g. `flast`, `first.last`). A capture older
    than two years is flagged when the business card depends on it.
- **SEC lookup:** the CIK comes from Wikidata P5531. If that's missing, the
  US ticker is resolved through SEC's ticker list. Only US SEC filers have
  EDGAR data. For those companies SEC takes priority over Wikidata, because
  filings are mandatory and current:

  | Field | SEC source | Fallback |
  |---|---|---|
  | Industry | SIC code from the submissions index | Wikidata industry tags (shown alongside) |
  | HQ | Business address on file | Wikidata |
  | Key people | Forms 3/4 from the last 18 months: officer titles and director flags | Wikidata founders are always kept; its CEO/chair entries are dropped when SEC has officers |
  | Headcount | XBRL `dei:EntityNumberOfEmployees` if tagged, else a pattern match in the latest 10-K's Human Capital section. The matched sentence is shown as evidence | Wikidata |

  Each SEC step fails independently. Losing the 10-K or the insider
  filings doesn't cost you the financials. Requests are throttled to stay
  under SEC's 10 requests/second limit; a full run is about 30 SEC calls
  and takes a few seconds.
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
- **OPSEC:** the target's own website is never fetched; the Wayback
  Machine serves its archived copy, so archive.org (not the target) sees
  the lookup. The DoH resolver sees every name the tool looks up, including
  the Team Cymru queries, which embed the target's IPs. To keep lookups
  off third-party infrastructure, point `RECON_DOH_URL` at a resolver you
  control. Every source is passive, and nothing touches the target's own
  hosts, unless you pass `--active`: then the homepage and newsroom are
  fetched from the live site (the report and history say so).

## Breach history

Up to three sources, combined by `recon/collectors/breach.py`:

| Source | Matched on | Notes |
|---|---|---|
| Have I Been Pwned | Domain | Credential dumps only. Spam lists and fabricated breaches are dropped |
| California AG notices | Company names | Searches the Wikidata name, SEC registrant name, the Wikipedia infobox's legal name, and the website's schema.org legal and alternate names. Aliases in the notice ("d/b/a", "/") count |
| SEC 8-K Item 1.05 | CIK | Full mode reads the filing index EDGAR already fetched. Light mode makes one full-text search request, unless `--skip sec` |

Rules (dates are the breach date, or the disclosure date if the breach date isn't given):

- **Red:** a breach disclosed in the last 12 months (`RECENT_DAYS`).
  There's no free feed of "open investigations", so a recent
  disclosure stands in for one; an 8-K/A update to an Item 1.05 filing
  means the assessment is ongoing. Only exact matches (domain, CIK,
  the same legal name) can set red.
- **Yellow:** any breach within the last 10 years (`WINDOW_YEARS`).
- **Green:** none within 10 years. The year of an older breach is shown.
- **Gray:** no breach source could be checked.

Name matching is exact after normalizing case, punctuation, and
suffixes (Inc, LLC, LLP, Corp, Group…). A notice whose name starts with a
multi-word company name ("Kaiser Permanente Health Plan") is shown as a
related entity: it counts toward yellow but never red. One-word names
("Apple", "Target") only match exactly, because prefix matching would
pull in Apple Valley Unified School District and Target Marketing.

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

## Potential competitors

Up to 3 companies that Wikidata lists in the same industries (P452) as
the company, in one SPARQL request. Candidates are ranked by industries
shared × sitelinks (Wikipedia articles in how many languages), so an
established peer beats a one-line stub that shares a broad industry like
"retail". Dissolved companies, the company's parents and its
subsidiaries are left out. Each entry shows the website, country,
description, and the industries it shares. Examples: target.com →
Walmart, Amazon, IKEA; microsoft.com → Apple, Google, Adobe; tesla.com →
Toyota, Volkswagen, Mercedes-Benz. Change the count with `LIMIT` in
`recon/collectors/competitors.py`; skip it with `--skip competitors`.

## Press releases

The newest 3 releases, with headline, date, link and where each came from,
under Business info. The company's own website comes first: the newsroom
or RSS/Atom feed linked from its homepage (same domain or a subdomain),
read from the Wayback Machine (or live with `--active`). Feeds are
preferred; a newsroom page counts when it has schema.org articles or
same-site headlines with a date next to them. Many corporate newsrooms
build their list with JavaScript, so their archived page has no headlines.

When the website has nothing from the last year, one Google News RSS
request (no key) adds wire-service releases: PR Newswire, Business Wire,
GlobeNewswire, and pages on the company's own domain. Only headlines that
start with the company's name are kept, since "Acme Announces Deal With
Verizon" is Acme's release, not Verizon's. Google links go through a
news.google.com redirect.

## Leadership Changes

The section heading shows the month of the newest change, colored by age:

| Color | Meaning |
|---|---|
| Red (white text) | A change within the last 12 months |
| Yellow (black text) | Newest change 12–36 months ago |
| Green (yellow text) | No change in 36 months, and at least one source was checked |
| Gray | Not enough data: no SEC filings and no press releases to check |

Changes come only from two places:

- **SEC Form 8-K Item 5.02** (public companies): the required disclosure
  for director and officer departures, elections and appointments. Item
  5.02 also covers executive pay, so each filing's Item 5.02 text is read
  and kept only if a sentence names an appointment, election,
  resignation, retirement or departure together with a role (CEO, CFO,
  director, board, …). Sentences about agreements or pay need a clear
  appointment/departure verb. 8-K/A amendments are skipped; they usually
  just add committee assignments. Full mode reads the filing list EDGAR
  already returned; up to 8 filings are read, newest first.
- **Press-release headlines** that pair a change verb (appoints, names,
  resigns, retires, steps down, promotes, …) with a role, from the
  releases above plus one Google News query with leadership terms.

The heading gives the newest change's month; below it the 3 newest
changes are listed with their date, the filing or headline sentence, and
a link to the source.

## Report

The report is one HTML file with inline CSS. It has no JS and loads no
external assets, so it renders offline. A restrictive CSP is set in a meta
tag. All fetched data goes through Jinja2 with autoescape on, and links are
emitted only for `https://` URLs.

## Layout

```
orgrecon.py                   CLI
recon/normalize.py            domain cleanup/validation
recon/http.py                 shared GET+retry, User-Agent
recon/collectors/wikidata.py  identity, business, fallback financials
recon/collectors/edgar.py     SEC financials
recon/collectors/edgar_profile.py  SEC profile, Forms 3/4 officers, 10-K headcount
recon/collectors/wikipedia.py infobox: light mode + non-US fallback
recon/collectors/rdap.py      registrar / WHOIS
recon/collectors/dns.py       DoH resolver, records, email posture
recon/collectors/asn.py       IP -> ASN via Team Cymru
recon/collectors/competitors.py  same-industry companies (Wikidata)
recon/collectors/press.py     press releases: newsroom/feed, Google News wire search
recon/collectors/leadership.py  leadership changes: 8-K Item 5.02 + release headlines
recon/regulations.py          regulation rules + size bands (offline)
recon/audit.py                request history: audit log records, read, summary
recon/pipeline.py             runs collectors, merges into the report dict
recon/render.py               report dict -> HTML
recon/templates/report.html   report page
recon/templates/history.html  request-history page
recon/templates/_style.html   CSS shared by both pages
tests/test_recon.py           offline tests (mocked HTTP)
docker/run.sh                 Docker helper: scan, serve (port option), history, build
docker/serve.py               read-only report viewer (stdlib; works without Docker)
docker/Dockerfile, entrypoint.sh, compose.yaml  image and Compose setup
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

- **Leadership changes are a keyword match.** A 5.02 filing that words an
  appointment unusually can be missed, and a headline like "Acme Names New
  Board Committee" can count. The summary sentence is shown so you can
  judge. Private companies depend on press releases; a firm that never
  issues them shows gray.
- **Press releases from Google News** can lag or miss releases, and the
  "starts with the company's name" filter drops releases titled with a
  product name.

- **Exact website match only.** If Wikidata lists a regional or path URL
  as the official website, or a different brand domain, the bare domain
  won't match. Subdomains are queried as-is.
- **Public/Private is a heuristic.** "Public" means Wikidata lists a stock
  exchange.
- **Headcount from 10-K text is a pattern match.** Check the quoted
  evidence; an odd phrasing can pick up the wrong number or nothing.
- **Insider list = people who filed Forms 3/4 recently.** An officer who
  hasn't traded or filed in 18 months won't appear, and someone who left
  recently may still show. Names are converted from EDGAR's
  "LAST FIRST MIDDLE" format, which can misorder multi-word surnames.
- **Non-US public companies** don't have SEC data. They use the Wikipedia
  infobox and Wikidata, so they get an annual trend, not a quarterly one.
- **Wikipedia infobox values are editor-maintained free text.** Parsing
  covers common currency formats (`US$`, `¥`, `€`, `CHF 89.5 billion`,
  `crore`) and layouts, but an unusual one is skipped rather than guessed.
  Each value shows its fiscal year.
- **A wrong Wikidata website can't be fixed by matching.** For example,
  toyota.co.jp matches the "WiLL" brand, because Toyota itself lists
  `global.toyota`. Query the domain the company lists, or check
  "Other matches".
- **Wikidata figures can be stale or missing**, especially for smaller
  companies. Each value shows its "as of" date and source.
- Regulation matching only sees the industry labels Wikidata has.
- **ASN results for CDN-fronted sites** (flagged "CDN/cloud") describe
  the CDN, not the company's own network.
- Only the first 6 resolved IPs are mapped to ASNs.
- Email platform detection only recognizes the providers listed in
  `MAIL_PROVIDERS` in `dns.py`.
- **Website data is only as current as the last archive capture,** and
  only the home page is read. Staff lists, founders, and email addresses
  on other pages (/team, /contact) aren't seen. Small sites may never have
  been archived; those still get the "No Wikidata record" card.
- **Email format is a best fit, not a rule.** It's the convention that
  matches the most mailboxes to names on the page; shared mailboxes
  (info@, hr@) are left out of the count.
- **Breach history only sees public disclosures.** Most breaches are
  never disclosed, HIBP only lists credential dumps, and the AG list only
  has breaches that affected California residents. Green means "none
  found", not "never breached".
- **Brand vs. legal name.** AG notices use the legal entity. A brand
  whose notices are filed under other legal entities is missed. For
  example, Kaiser Permanente's 2024 notices are under "Kaiser Foundation
  Health Plan" and "Kaiser Foundation Hospitals". Check the names listed
  under the badge.
- **Competitors are an industry match, not market research.** They come
  from whichever industries Wikidata lists. Sony's are electronics, so
  it gets Apple, Siemens and Philips rather than Nintendo. Companies with
  no Wikidata record or no industry on it (small private firms such as
  dmablaw.com) get none.
- No caching.

## Manual checks

```bash
python orgrecon.py <large-public-company-domain>   # both sections populated
python orgrecon.py https://www.<domain>/<path>     # URL normalizes
python orgrecon.py <private-company-domain>        # private-company message
python orgrecon.py <nonexistent-domain>            # "no record found" report
python orgrecon.py "not a domain"; echo $?         # error, exit 2
python orgrecon.py <domain> --skip sec --skip wikipedia  # Wikidata-only financials
python orgrecon.py <domain> --light                # Wikipedia instead of SEC
python orgrecon.py sony.com                        # non-US: locale-path match, Wikipedia fallback
python orgrecon.py <domain> --skip wikidata        # InfoSec section only
```

## License

MIT. See [LICENSE](LICENSE).
