"""RDAP collector: registrar + registration ("WHOIS") data. Optional source.

RDAP is the structured, HTTPS replacement for port-43 WHOIS. The IANA
bootstrap file maps each TLD to its registry's RDAP server. A few ccTLDs
have no RDAP service; those return available=False rather than an error.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import requests

from recon.collectors import CollectorError
from recon.http import get_json, user_agent, warn_no_contact

SOURCE_NAME = "RDAP"
BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"
EXPIRY_WARN_DAYS = 60


def collect(domain: str, contact: str | None = None,
            session: requests.Session | None = None, today: date | None = None) -> dict[str, Any]:
    warn_no_contact(contact)
    session = session or requests.Session()
    ua = user_agent(contact)
    labels = domain.split(".")
    base = _rdap_base(get_json(session, BOOTSTRAP_URL, ua=ua, source="IANA RDAP bootstrap"),
                      labels[-1])
    src = {"name": SOURCE_NAME, "url": base or BOOTSTRAP_URL,
           "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if not base:
        return {"source": src, "available": False, "domain": domain, "whois": None,
                "reason": f"No RDAP service published for .{labels[-1]}"}

    # No public-suffix list: if a subdomain was given, walk up until the
    # registry knows the name (www/sub labels are 404 at the registry).
    data, queried = None, None
    for i in range(0, max(1, len(labels) - 1)):
        name = ".".join(labels[i:])
        try:
            data = get_json(session, f"{base.rstrip('/')}/domain/{name}", ua=ua,
                            source=SOURCE_NAME, accept="application/rdap+json")
            queried = name
            break
        except CollectorError as exc:
            if "404" not in str(exc):
                raise
    if data is None:
        return {"source": src, "available": True, "domain": domain, "whois": None,
                "reason": "Registry has no record for this domain"}
    return {"source": src, "available": True, "domain": queried,
            "whois": parse_rdap(data, today=today)}


def _rdap_base(bootstrap: dict, tld: str) -> str | None:
    for tlds, urls in bootstrap.get("services") or []:
        if tld.lower() in [t.lower() for t in tlds]:
            https = [u for u in urls if u.startswith("https://")]
            return (https or [None])[0]
    return None


# ---------------------------------------------------------------- parsing --

def _vcard(entity: dict, field: str) -> str | None:
    arr = entity.get("vcardArray")
    if not (isinstance(arr, list) and len(arr) == 2 and isinstance(arr[1], list)):
        return None
    for prop in arr[1]:
        if isinstance(prop, list) and len(prop) >= 4 and prop[0] == field:
            val = prop[3]
            if isinstance(val, list):
                val = " ".join(str(v) for v in val if v)
            val = str(val).strip()
            return val or None
    return None


def _entities(obj: dict, role: str) -> list[dict]:
    return [e for e in obj.get("entities") or [] if role in (e.get("roles") or [])]


def _redacted(v: str | None) -> str | None:
    if not v:
        return None
    low = v.lower()
    if "redacted" in low or "privacy" in low or "not disclosed" in low:
        return "Redacted"
    return v


def _date(s: Any) -> str | None:
    if not isinstance(s, str) or len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        return None


def parse_rdap(data: dict, today: date | None = None) -> dict[str, Any]:
    today = today or datetime.now(timezone.utc).date()
    events = {e.get("eventAction"): _date(e.get("eventDate"))
              for e in data.get("events") or [] if isinstance(e, dict)}

    registrar = None
    abuse = None
    regs = _entities(data, "registrar")
    if regs:
        r = regs[0]
        iana_id = next((p.get("identifier") for p in r.get("publicIds") or []
                        if "iana" in str(p.get("type", "")).lower()), None)
        registrar = {"name": _vcard(r, "fn") or r.get("handle"), "iana_id": iana_id}
        for a in _entities(r, "abuse"):
            tel = _vcard(a, "tel")
            if tel and tel.lower().startswith("tel:"):
                tel = tel[4:]
            abuse = {"email": _vcard(a, "email"), "phone": tel}
            break

    registrant = None
    for e in _entities(data, "registrant"):
        registrant = {"org": _redacted(_vcard(e, "org") or _vcard(e, "fn")),
                      "country": _redacted(_country(e))}
        break

    created, expires = events.get("registration"), events.get("expiration")
    age_years = days_to_expiry = None
    if created:
        age_years = round((today - date.fromisoformat(created)).days / 365.25, 1)
    if expires:
        days_to_expiry = (date.fromisoformat(expires) - today).days

    secure = data.get("secureDNS") or {}
    return {
        "registrar": registrar,
        "abuse_contact": abuse,
        "registrant": registrant,
        "created": created,
        "updated": events.get("last changed"),
        "expires": expires,
        "age_years": age_years,
        "days_to_expiry": days_to_expiry,
        "expiring_soon": days_to_expiry is not None and days_to_expiry <= EXPIRY_WARN_DAYS,
        "status": sorted({s for s in data.get("status") or [] if isinstance(s, str)}),
        "nameservers": sorted({str(n.get("ldhName", "")).lower().rstrip(".")
                               for n in data.get("nameservers") or []
                               if isinstance(n, dict) and n.get("ldhName")}),
        "dnssec": bool(secure.get("delegationSigned")) if "delegationSigned" in secure else None,
    }


def _country(entity: dict) -> str | None:
    arr = entity.get("vcardArray")
    if not (isinstance(arr, list) and len(arr) == 2):
        return None
    for prop in arr[1]:
        if isinstance(prop, list) and len(prop) >= 4 and prop[0] == "adr":
            params = prop[1] if isinstance(prop[1], dict) else {}
            if params.get("cc"):
                return str(params["cc"])
            if isinstance(prop[3], list) and prop[3] and prop[3][-1]:
                return str(prop[3][-1])
    return None
