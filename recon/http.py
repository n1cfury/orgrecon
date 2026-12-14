"""Shared HTTP helper: GET JSON with one retry on 429/5xx/connection errors."""
from __future__ import annotations

import sys
import time
from urllib.parse import urlsplit

import requests

from recon import __version__
from recon.collectors import CollectorError

TIMEOUT = 15
MAX_TEXT_BYTES = 20 * 1024 * 1024   # cap for HTML documents (10-K filings can be large)

# Minimum seconds between requests per host. SEC's fair-access policy is
# 10 req/s; stay under it. Tests set this to {} to run fast.
MIN_INTERVAL = {"data.sec.gov": 0.15, "www.sec.gov": 0.15}
_last_request: dict[str, float] = {}


def user_agent(contact: str | None) -> str:
    if contact:
        return (f"orgrecon/{__version__} (OSINT company lookup; contact: {contact}) "
                f"python-requests/{requests.__version__}")
    return (f"orgrecon/{__version__} (OSINT company lookup; no contact configured) "
            f"python-requests/{requests.__version__}")


_warned = False


def warn_no_contact(contact: str | None) -> None:
    global _warned
    if not contact and not _warned:
        _warned = True
        print("warning: no contact set (RECON_CONTACT or --contact); using a generic "
              "User-Agent. Wikimedia and SEC ask for contact info and may throttle or "
              "block you.", file=sys.stderr)


def _throttle(host: str | None) -> None:
    gap = MIN_INTERVAL.get(host or "")
    if not gap:
        return
    wait = _last_request.get(host, 0.0) + gap - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_request[host] = time.monotonic()


def get_json(session: requests.Session, url: str, *, ua: str, source: str,
             params: dict | None = None, accept: str = "application/json") -> dict:
    resp = _get(session, url, ua=ua, source=source, params=params, accept=accept)
    try:
        return resp.json()
    except ValueError:
        raise CollectorError(f"{source} returned a non-JSON response") from None


def get_text(session: requests.Session, url: str, *, ua: str, source: str,
             accept: str = "text/html,application/xml,text/xml,*/*",
             params: dict | None = None) -> str:
    """GET a document as text, refusing anything over MAX_TEXT_BYTES."""
    resp = _get(session, url, ua=ua, source=source, params=params, accept=accept)
    content = getattr(resp, "content", None)
    if content is None:
        content = (resp.text or "").encode("utf-8")
    if len(content) > MAX_TEXT_BYTES:
        raise CollectorError(f"{source}: document too large ({len(content) // 1_048_576} MB)")
    return content.decode(getattr(resp, "encoding", None) or "utf-8", errors="replace")


def _get(session: requests.Session, url: str, *, ua: str, source: str,
         params: dict | None = None, accept: str = "application/json"):
    host = urlsplit(url).hostname
    headers = {"User-Agent": ua, "Accept": accept}
    last_err = "unknown error"
    for attempt in range(2):  # initial try + one retry
        _throttle(host)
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
        return resp
    raise CollectorError(f"{source} query failed after retry: {last_err}")


def _retry_after(resp) -> float:
    try:
        return min(max(float(resp.headers.get("Retry-After", 2)), 1.0), 10.0)
    except (TypeError, ValueError):
        return 2.0
