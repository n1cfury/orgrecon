"""DNS collector over DNS-over-HTTPS (JSON API). Optional source.

DoH keeps the dependency list at requests+jinja2 and behaves the same on a
laptop, in Docker, or behind a proxy. OPSEC note: the DoH provider sees
every name you look up. Point RECON_DOH_URL at a resolver you trust (any
endpoint that speaks the application/dns-json API: Cloudflare, Google,
NextDNS, or your own).
"""
from __future__ import annotations

import ipaddress
import os
import re
from datetime import datetime, timezone
from typing import Any

import requests

from recon.collectors import CollectorError
from recon.http import get_json, user_agent

SOURCE_NAME = "DNS (DoH)"
DEFAULT_DOH_URL = "https://cloudflare-dns.com/dns-query"
TYPES = {"A": 1, "NS": 2, "CNAME": 5, "SOA": 6, "MX": 15, "TXT": 16, "AAAA": 28, "CAA": 257}

# MX host suffix -> mail platform. Extend as needed.
MAIL_PROVIDERS = [
    ("google.com", "Google Workspace"), ("googlemail.com", "Google Workspace"),
    ("protection.outlook.com", "Microsoft 365"), ("pphosted.com", "Proofpoint"),
    ("ppe-hosted.com", "Proofpoint Essentials"), ("mimecast.com", "Mimecast"),
    ("barracudanetworks.com", "Barracuda"), ("iphmx.com", "Cisco Secure Email"),
    ("messagelabs.com", "Broadcom Email Security"), ("zoho.com", "Zoho Mail"),
    ("secureserver.net", "GoDaddy"), ("trendmicro.com", "Trend Micro"),
    ("sophos.com", "Sophos"), ("amazonaws.com", "Amazon SES/WorkMail"),
]


def doh_url() -> str:
    return os.environ.get("RECON_DOH_URL") or DEFAULT_DOH_URL


class Resolver:
    """Tiny DoH client. resolve() returns record data strings for one type."""

    def __init__(self, session: requests.Session, contact: str | None = None,
                 url: str | None = None):
        self.session, self.url, self.ua = session, url or doh_url(), user_agent(contact)

    def resolve(self, name: str, rtype: str) -> list[str]:
        data = get_json(self.session, self.url, ua=self.ua, source=SOURCE_NAME,
                        params={"name": name, "type": rtype},
                        accept="application/dns-json")
        status = data.get("Status")
        if status == 3:          # NXDOMAIN
            return []
        if status not in (0, None):
            raise CollectorError(f"{SOURCE_NAME}: resolver returned RCODE {status} for {name}")
        want = TYPES[rtype]
        return [str(a.get("data", "")) for a in data.get("Answer") or []
                if a.get("type") == want and a.get("data") is not None]


def _txt(s: str) -> str:
    """'"v=spf1 a" "-all"' -> 'v=spf1 a -all' (TXT strings are chunked)."""
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', s)
    return "".join(parts) if parts else s


def _host(s: str) -> str:
    return s.strip().rstrip(".").lower()


def _ips(values: list[str], version: int) -> list[str]:
    out = []
    for v in values:
        try:
            ip = ipaddress.ip_address(v.strip())
        except ValueError:
            continue   # untrusted resolver data: keep only real IPs
        if ip.version == version and str(ip) not in out:
            out.append(str(ip))
    return out


def collect(domain: str, contact: str | None = None,
            session: requests.Session | None = None,
            resolver: Resolver | None = None) -> dict[str, Any]:
    r = resolver or Resolver(session or requests.Session(), contact)
    a = _ips(r.resolve(domain, "A"), 4)
    aaaa = _ips(r.resolve(domain, "AAAA"), 6)
    mx = []
    for v in r.resolve(domain, "MX"):
        parts = v.split()
        if len(parts) == 2 and parts[0].isdigit():
            mx.append({"pref": int(parts[0]), "host": _host(parts[1])})
    mx.sort(key=lambda m: (m["pref"], m["host"]))
    ns = sorted({_host(v) for v in r.resolve(domain, "NS")})
    txt = [_txt(v) for v in r.resolve(domain, "TXT")]
    caa = r.resolve(domain, "CAA")
    dmarc_txt = [_txt(v) for v in r.resolve(f"_dmarc.{domain}", "TXT")]
    www_cname = [_host(v) for v in r.resolve(f"www.{domain}", "CNAME")]
    www_a = _ips(r.resolve(f"www.{domain}", "A"), 4) if not a else []

    return {
        "source": {"name": SOURCE_NAME, "url": r.url,
                   "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "records": {"A": a, "AAAA": aaaa, "MX": mx, "NS": ns, "CAA": caa,
                    "www_CNAME": www_cname, "www_A": www_a},
        "email": email_posture(mx, txt, dmarc_txt),
        "verification_tokens": verification_tokens(txt),
        # IPs for ASN lookup: apex first, fall back to www if apex has none
        "ips": (a + aaaa) or www_a,
    }


def email_posture(mx: list[dict], txt: list[str], dmarc_txt: list[str]) -> dict[str, Any]:
    spf = next((t for t in txt if t.lower().startswith("v=spf1")), None)
    spf_all = None
    if spf:
        m = re.search(r"([~+?-]?)all\b", spf, re.I)
        spf_all = {"-": "-all (hard fail)", "~": "~all (soft fail)", "?": "?all (neutral)",
                   "+": "+all (allow any!)", "": "all (allow any!)"}[m.group(1)] if m else \
            "no 'all' (open-ended)"
    dmarc = next((t for t in dmarc_txt if t.lower().startswith("v=dmarc1")), None)
    policy = None
    if dmarc:
        m = re.search(r"\bp\s*=\s*(\w+)", dmarc, re.I)
        policy = m.group(1).lower() if m else None
    providers = []
    for m in mx:
        for suffix, name in MAIL_PROVIDERS:
            if (m["host"] == suffix or m["host"].endswith("." + suffix)) and name not in providers:
                providers.append(name)
    null_mx = len(mx) == 1 and mx[0]["host"] in ("", ".")
    return {"spf": spf, "spf_all": spf_all, "dmarc": dmarc, "dmarc_policy": policy,
            "mail_providers": providers, "accepts_mail": bool(mx) and not null_mx}


# TXT verification tokens reveal SaaS in use: handy for recon.
_TOKENS = [
    (r"^google-site-verification=", "Google"), (r"^MS=ms\d+", "Microsoft 365"),
    (r"^atlassian-domain-verification=", "Atlassian"), (r"^docusign=", "DocuSign"),
    (r"^facebook-domain-verification=", "Meta"), (r"^apple-domain-verification=", "Apple"),
    (r"^adobe-idp-site-verification=", "Adobe"), (r"^slack-domain-verification=", "Slack"),
    (r"^zoom-domain-verification", "Zoom"), (r"^stripe-verification=", "Stripe"),
    (r"^okta-verification=", "Okta"), (r"^onetrust-domain-verification=", "OneTrust"),
    (r"^hubspot-developer-verification=", "HubSpot"), (r"^dropbox-domain-verification=", "Dropbox"),
    (r"^knowbe4-site-verification=", "KnowBe4"), (r"^miro-verification=", "Miro"),
    (r"^cisco-ci-domain-verification=", "Cisco Webex"), (r"^webexdomainverification", "Cisco Webex"),
    (r"^amazonses:", "Amazon SES"), (r"^_?github-challenge", "GitHub"),
    (r"^openai-domain-verification=", "OpenAI"), (r"^anthropic-domain-verification", "Anthropic"),
]
_TOKENS_RX = [(re.compile(p, re.I), n) for p, n in _TOKENS]


def verification_tokens(txt: list[str]) -> list[str]:
    out = []
    for t in txt:
        for rx, name in _TOKENS_RX:
            if rx.search(t) and name not in out:
                out.append(name)
    return out
