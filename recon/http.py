"""Shared HTTP helper: GET JSON with one retry on 429/5xx/connection errors."""
from __future__ import annotations

import sys
import time
from urllib.parse import urlsplit

import requests

from recon import __version__
from recon.collectors import CollectorError

TIMEOUT = 15


def user_agent(contact: str | None) -> str:
    if contact:
        return (f"company-recon/{__version__} (OSINT company lookup; contact: {contact}) "
                f"python-requests/{requests.__version__}")
    return (f"company-recon/{__version__} (OSINT company lookup; no contact configured) "
            f"python-requests/{requests.__version__}")


_warned = False


def warn_no_contact(contact: str | None) -> None:
    global _warned
    if not contact and not _warned:
        _warned = True
        print("warning: no contact set (RECON_CONTACT or --contact); using a generic "
              "User-Agent. Wikimedia and SEC ask for contact info and may throttle or "
              "block you.", file=sys.stderr)


def get_json(session: requests.Session, url: str, *, ua: str, source: str,
             params: dict | None = None, accept: str = "application/json") -> dict:
    host = urlsplit(url).hostname
    headers = {"User-Agent": ua, "Accept": accept}
    last_err = "unknown error"
    for attempt in range(2):  # initial try + one retry
        try:
            resp = session.get(url, params=params, headers=headers, timeout=TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as exc:
            # str(exc) embeds the full URL (incl. query); keep the message readable
            last_err = f"{type(exc).__name__} connecting to {host}"
            if attempt == 0:
                time.sleep(2)
                continue
            break
        if resp.status_code == 429 or resp.status_code >= 500:
            last_err = f"HTTP {resp.status_code}"
            if attempt == 0:
                time.sleep(_retry_after(resp))
                continue
            break
        if resp.status_code == 404:
            raise CollectorError(f"{source}: not found (HTTP 404)")
        if resp.status_code != 200:
            raise CollectorError(f"{source} query failed: HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise CollectorError(f"{source} returned a non-JSON response") from None
    raise CollectorError(f"{source} query failed after retry: {last_err}")


def _retry_after(resp) -> float:
    try:
        return min(max(float(resp.headers.get("Retry-After", 2)), 1.0), 10.0)
    except (TypeError, ValueError):
        return 2.0
