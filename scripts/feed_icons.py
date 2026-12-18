#!/usr/bin/env python3
"""Build-time favicon cache for the reader sidebar.

Icons are fetched once at generation time and inlined into
``feeds/manifest.json`` as ``data:`` URIs, so the published reader never
hotlinks a third-party favicon service (privacy: the reader's IP and feed
list would leak to it; reliability: it is one more thing that can 403).
A feed whose icon cannot be fetched -- several sites 403 the CI address --
simply carries no icon and the reader draws its letter tile instead.

The manifest itself is the cache: ``generate_reader`` reuses the previous
manifest's icons for a week, so the hourly publish does not re-fetch 57
homepages, and a failed refresh keeps the last good icon.
"""
from __future__ import annotations

import base64
import ipaddress
import re
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

# An icon is a few KB; anything bigger is not an icon. The cap also bounds
# what a hostile or broken origin can make the manifest carry.
MAX_ICON_BYTES = 32 * 1024
FETCH_TIMEOUT = 6
USER_AGENT = "rss-generator reader icon fetch (+https://github.com/ibaciu6/rss-generator)"

# Magic-byte sniffing, not Content-Type trust: an origin that answers
# /favicon.ico with an HTML error page must not get that page inlined as
# an "image". SVG is text, so it is matched on its root element instead.
_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"\x00\x00\x01\x00", "image/x-icon"),
    (b"\x00\x00\x02\x00", "image/x-icon"),
)


def sniff_image_type(data: bytes) -> str | None:
    """MIME type from the bytes themselves, or None if not a known image."""
    for magic, mime in _MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    head = data[:512].lstrip().lower()
    if (head.startswith(b"<?xml") or head.startswith(b"<svg")) and b"<svg" in head:
        return "image/svg+xml"
    return None


def data_uri(data: bytes) -> str:
    """``data:`` URI for icon bytes, or "" when they are not an image."""
    mime = sniff_image_type(data)
    if mime is None or len(data) > MAX_ICON_BYTES:
        return ""
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def origin_of(url: str) -> str:
    """``scheme://host`` for an http(s) URL, else ""."""
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def _host_is_public(host: str) -> bool:
    """Reject literal private/loopback hosts.

    Icon URLs come from our own config and the sites' own markup, but a
    redirect or a declared icon href could still point the CI fetcher at
    an internal address. Hostnames are not resolved here (that would be
    its own TOCTOU); literal IPs and localhost are the cheap, exact part.
    """
    host = (host or "").strip("[]").lower()
    if not host or host == "localhost" or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # a name, not a literal address
    return ip.is_global


class _GuardedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme not in ("http", "https") or not _host_is_public(
            parsed.hostname or ""
        ):
            raise urllib.error.URLError(f"refusing redirect to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(url: str, opener) -> bytes:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not _host_is_public(
        parsed.hostname or ""
    ):
        return b""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(req, timeout=FETCH_TIMEOUT) as resp:
            return resp.read(MAX_ICON_BYTES + 1)
    except Exception:
        return b""


_ICON_LINK = re.compile(
    r"<link\b[^>]*\brel\s*=\s*[\"'][^\"']*icon[^\"']*[\"'][^>]*>", re.I
)
_HREF = re.compile(r"\bhref\s*=\s*[\"']([^\"']+)[\"']", re.I)


def declared_icon_url(html_text: str, page_url: str) -> str:
    """First <link rel="...icon..."> href, resolved against the page."""
    for tag in _ICON_LINK.findall(html_text or ""):
        m = _HREF.search(tag)
        if m:
            return urljoin(page_url, m.group(1).strip())
    return ""


def fetch_icon(site_url: str, opener=None) -> str:
    """Data URI for a site's favicon, or "" (letter tile) on any failure.

    Tries the conventional /favicon.ico first (one small request), then
    the homepage's declared icon link. Never raises: icons are decoration.
    """
    origin = origin_of(site_url)
    if not origin:
        return ""
    opener = opener or urllib.request.build_opener(_GuardedRedirects())
    uri = data_uri(_fetch(origin + "/favicon.ico", opener))
    if uri:
        return uri
    try:
        page = _fetch(site_url, opener).decode("utf-8", "ignore")
    except Exception:
        return ""
    declared = declared_icon_url(page, site_url)
    if declared:
        return data_uri(_fetch(declared, opener))
    return ""


def site_urls(config_file: Path) -> dict[str, str]:
    """feed_file -> site url, from sites.yaml (the declarative source)."""
    try:
        import yaml

        data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, str] = {}
    for site in ((data or {}).get("sites") or {}).values():
        feed_file, url = site.get("feed_file"), site.get("url")
        if feed_file and url:
            out[feed_file] = url
    return out
