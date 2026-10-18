"""IP -> ASN via Team Cymru's DNS interface. Optional source.

Queries go through the same DoH resolver as the DNS collector, so no extra
service or dependency is needed:
  <reversed-ip>.origin.asn.cymru.com  TXT  "ASN | prefix | CC | RIR | date"
  AS<n>.asn.cymru.com                 TXT  "ASN | CC | RIR | date | name"
"""
from __future__ import annotations

import ipaddress
import re
from datetime import datetime, timezone
from typing import Any

from recon.collectors.dns import Resolver, _txt

SOURCE_NAME = "Team Cymru IP-to-ASN"
MAX_IPS = 6

# ASN-name keywords that mean "this IP is a CDN/cloud edge, not the
# company's own network". Extend as needed.
SHARED_INFRA = ["CLOUDFLARE", "AKAMAI", "FASTLY", "AMAZON", "AWS", "GOOGLE", "MICROSOFT",
                "EDGECAST", "EDGIO", "INCAPSULA", "IMPERVA", "LIMELIGHT", "STACKPATH",
                "SUCURI", "AZURE", "ORACLE", "DIGITALOCEAN", "LINODE", "AKAMAI",
                "OVH", "HETZNER", "SALESFORCE", "SHOPIFY", "AUTOMATTIC", "SQUARESPACE",
                "WIX", "VERCEL", "NETLIFY", "GITHUB"]
_SHARED_RX = re.compile(r"\b(" + "|".join(sorted(set(SHARED_INFRA))) + r")", re.I)


def origin_name(ip: str) -> str:
    addr = ipaddress.ip_address(ip)
    rev = addr.reverse_pointer  # 4.3.2.1.in-addr.arpa / nibbles.ip6.arpa
    if addr.version == 4:
        return rev.replace(".in-addr.arpa", ".origin.asn.cymru.com")
    return rev.replace(".ip6.arpa", ".origin6.asn.cymru.com")


def _fields(s: str) -> list[str]:
    return [f.strip() for f in _txt(s).split("|")]


def collect(ips: list[str], resolver: Resolver) -> dict[str, Any]:
    by_asn: dict[str, dict] = {}
    unmapped = []
    for ip in ips[:MAX_IPS]:
        answers = resolver.resolve(origin_name(ip), "TXT")
        if not answers:
            unmapped.append(ip)
            continue
        f = _fields(answers[0])
        if len(f) < 3:
            unmapped.append(ip)
            continue
        for asn in f[0].split():          # MOAS: several origin ASNs
            if not asn.isdigit():
                continue
            entry = by_asn.setdefault(asn, {"asn": int(asn), "name": None, "prefixes": [],
                                            "country": f[2] or None,
                                            "registry": f[3] if len(f) > 3 else None,
                                            "ips": []})
            if f[1] not in entry["prefixes"]:
                entry["prefixes"].append(f[1])
            if ip not in entry["ips"]:
                entry["ips"].append(ip)
    for asn, entry in by_asn.items():
        names = resolver.resolve(f"AS{asn}.asn.cymru.com", "TXT")
        if names:
            f = _fields(names[0])
            entry["name"] = f[4] if len(f) > 4 and f[4] else None
        entry["shared_infra"] = bool(entry["name"] and _SHARED_RX.search(entry["name"]))
    return {
        "source": {"name": SOURCE_NAME, "url": "https://www.team-cymru.com/ip-asn-mapping",
                   "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "asns": sorted(by_asn.values(), key=lambda e: e["asn"]),
        "unmapped": unmapped,
        "truncated": max(0, len(ips) - MAX_IPS),
    }
