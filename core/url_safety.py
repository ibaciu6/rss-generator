"""Literal-host SSRF guard shared by every fetcher.

Article/detail URLs are untrusted feed content: a poisoned item linking
``169.254.169.254`` or localhost must not be fetched in CI and possibly
published. Hostnames are not resolved here (that would be its own
TOCTOU); literal IPs and localhost names are the cheap, exact part --
the same rule the favicon fetcher started with, now reused everywhere.
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

# One hostile/broken response must not OOM the run. 5 MB is far above
# any legitimate listing/article/feed page this pipeline parses.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024


def host_is_public(host: str) -> bool:
    """Reject literal private/loopback/link-local hosts and localhost."""
    host = (host or "").strip("[]").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # a name, not a literal address
    return ip.is_global


def url_is_public(url: str) -> bool:
    """True for an http(s) URL whose literal host is public."""
    parsed = urlparse(url or "")
    return parsed.scheme in ("http", "https") and host_is_public(
        parsed.hostname or ""
    )
