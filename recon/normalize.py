"""Domain cleanup and validation.

Accepts bare domains, www-prefixed hosts, or full URLs and returns a
lowercase registrable-looking hostname with no scheme, path, port or
leading "www.". Raises InvalidDomainError for anything else.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_LABEL_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")


class InvalidDomainError(ValueError):
    """Raised when input can't be turned into a valid domain."""


def normalize_domain(raw: str) -> str:
    if raw is None:
        raise InvalidDomainError("No domain given.")
    text = raw.strip()
    if not text:
        raise InvalidDomainError("No domain given.")
    if any(ch.isspace() for ch in text):
        raise InvalidDomainError(f"'{raw}' is not a valid domain (contains whitespace).")

    # urlsplit only finds the host when there's a scheme or leading '//'.
    if "://" not in text:
        text = "//" + text.lstrip("/")
    try:
        parts = urlsplit(text)
        host = parts.hostname  # lowercases, drops userinfo and port
    except ValueError as exc:
        raise InvalidDomainError(f"'{raw}' is not a valid domain ({exc}).") from None
    if not host:
        raise InvalidDomainError(f"'{raw}' is not a valid domain (no hostname found).")

    host = host.rstrip(".")
    if host.startswith("www."):
        host = host[4:]

    # Internationalized names -> punycode so validation and Wikidata
    # matching work on one canonical form.
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise InvalidDomainError(f"'{raw}' is not a valid domain (bad IDN).") from None

    if len(host) > 253:
        raise InvalidDomainError(f"'{raw}' is not a valid domain (too long).")
    labels = host.split(".")
    if len(labels) < 2:
        raise InvalidDomainError(f"'{raw}' is not a valid domain (needs a TLD, e.g. dell.com).")
    if not all(_LABEL_RE.match(label) for label in labels):
        raise InvalidDomainError(f"'{raw}' is not a valid domain (bad characters).")
    if not _TLD_RE.match(labels[-1]):
        # Also rejects bare IPv4 addresses (numeric "TLD").
        raise InvalidDomainError(f"'{raw}' is not a valid domain (bad TLD).")
    return host


def url_variants(domain: str) -> list[str]:
    """http/https x with/without www x with/without trailing slash."""
    out = []
    for scheme in ("https", "http"):
        for host in (domain, f"www.{domain}"):
            for slash in ("/", ""):
                out.append(f"{scheme}://{host}{slash}")
    return out
