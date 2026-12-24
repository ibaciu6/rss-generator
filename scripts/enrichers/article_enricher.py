"""Article content enrichment for blog and news feeds."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html import escape, unescape
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from core.feed import (
    BODY_CACHE_TAG,
    DC_NS,
    MEDIA_NS,
    absolutise_html_urls,
    body_cache_ttl,
    finalise_item,
    sanitise_article_html,
    write_feed_tree,
)
from core.logging_utils import get_logger
from core.url_safety import MAX_RESPONSE_BYTES, url_is_public
from scripts.enrichers.ad_remover import (
    extract_featured_image,
    extract_main_content,
    remove_ads_and_boilerplate,
    remove_placeholder_svgs,
    truncate_content,
)
from scripts.enrichers.removal_modules import apply_modules

# Image tag regex for finding/replacing images in descriptions
IMG_TAG_RE = re.compile(r'<img\s[^>]*>', re.IGNORECASE)

# WordPress derives thumbnails as `-{width}x{height}` before the extension, so a
# featured image is often a smaller copy of a photo the article already contains.
_WP_SIZE_RE = re.compile(r"-\d+x\d+(?=\.[a-z0-9]+$)", re.IGNORECASE)
_IMG_SRC_RE = re.compile(r"""<img[^>]+src\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_EMBED_RE = re.compile(r"<(iframe|video|object|embed)\b", re.IGNORECASE)

# A Jetpack image CDN serves the origin site as a *path* segment of its own URL:
# `i0.wp.com/nwradu.ro/wp-content/uploads/x.jpg?ssl=1` is
# `nwradu.ro/wp-content/uploads/x.jpg`. Stripping the CDN host therefore leaves
# `nwradu.ro/wp-content/...` where the direct URL leaves `wp-content/...`, the two
# keys never match, and the featured image gets prepended to a body that already
# shows the photo -- the lead image renders twice. The trailing alphabetic label
# is what makes this a hostname and not a directory like `2026.09`.
_CDN_ORIGIN_HOST_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}/", re.IGNORECASE)


def _image_key(url: str) -> str:
    """Normalise an image URL so the same photo compares equal across CDN
    mirrors, size suffixes and query strings.

    `photo.jpg`, `photo-560x276.jpg`, `i0.wp.com/site.com/photo.jpg?ssl=1` and
    `www.site.com/photo.jpg` are all the same image.
    """
    # Strip the scheme, host and query string -- only the path matters.
    path = url.split("://", 1)[-1].split("/", 1)[-1].split("?", 1)[0]
    # ...then the origin host an image CDN left behind as the first segment.
    while True:
        stripped = _CDN_ORIGIN_HOST_RE.sub("", path, count=1)
        if stripped == path:
            break
        path = stripped
    return _WP_SIZE_RE.sub("", path)


def body_contains_image(body_html: str, img_url: str) -> bool:
    """True if the body already shows the same photo as `img_url`.

    The featured image is prepended to the body, so without this a WordPress
    article renders its lead photo twice: once as the prepended thumbnail and
    again at full size in the content.
    """
    key = _image_key(img_url)
    return any(_image_key(src) == key for src in _IMG_SRC_RE.findall(body_html))

# Maximum description length to prevent massive content from breaking readers
MAX_DESCRIPTION_LENGTH = 50_000

# Minimum visible text before an extraction is trusted. A page can fetch fine
# and still yield nothing: JS-only shells, paywalls, bot interstitials, and
# pages whose markup every selector strips. extract_main_content() then falls
# back to "clean the whole page", which is still a non-empty `<html>` shell, so
# a truthiness check accepts it and overwrites a perfectly good RSS excerpt with
# an empty document. Require real text, and keep the feed's own description when
# there isn't any.
logger = get_logger(__name__)

MIN_BODY_TEXT = 200

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def visible_text_length(html: str) -> int:
    """Approximate how much content a reader would see. Used only for the
    emptiness check - not a substitute for the extracted markup.

    An embed (iframe/video/object) counts as a full ``MIN_BODY_TEXT`` worth of
    content: an article that is mostly a video has little surrounding text but
    is still a real article, while a page whose only survivor is a stray
    tracking iframe is not.
    """
    text_len = len(_WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", html))).strip())
    return text_len + len(_EMBED_RE.findall(html)) * MIN_BODY_TEXT


# The elements a page's furniture is built from. Their subtrees are removed
# before the question is asked, so a menu nested deep inside a div counts for
# what it is.
_CHROME_TAGS = ("header", "nav", "footer", "aside", "form", "button", "select")

# What is left that a reader came for. A fragment holding one of these is an
# article even when its text is short -- for a photograph or a video the caption
# can be a sentence and the item is still the story.
_CONTENT_TAGS = (
    "img", "picture", "source", "video", "audio",
    "iframe", "object", "embed",
)

# Media that renders nothing. `visible_text_length` gives every embed the
# benefit of the doubt so a video article is not judged empty, which is right;
# but a tracking pixel is not content, and the two are told apart by whether
# anything is drawn. `style="display:none"` is how the consent/analytics frames
# on naked-security's fragment mark themselves, alongside width="0".
_HIDDEN_STYLE_RE = re.compile(r"(?:display|visibility)\s*:\s*none", re.IGNORECASE)


def _renders_something(tag) -> bool:
    """True when the element is not a hidden placeholder."""
    if tag.has_attr("hidden") or _HIDDEN_STYLE_RE.search(tag.get("style") or ""):
        return False
    return not any(
        (tag.get(dim) or "").strip() in ("0", "0px", "0%")
        for dim in ("width", "height")
    )


def is_chrome_only(html: str) -> bool:
    """True when the fragment is page furniture and nothing else.

    ``visible_text_length`` counts characters, and a site navigation is made of
    characters: naked-security's ``<header>`` holds 2,417 of them, comfortably
    over ``MIN_BODY_TEXT``, so the emptiness check passed a menu and published it
    as the article body -- 47 KB of nav on all 9 of its items, which the run
    reported as ``rich=9``. The page is a client-side-rendering bailout, so the
    prose is not in the markup at all: no selector and no filter can recover it,
    and the only correct outcome is to keep the excerpt the site shipped.

    The furniture is removed first and the length floor is then applied to what
    is left, which is the same question ``MIN_BODY_TEXT`` already asks of the
    whole fragment -- asked of the part of it that is not the menu. Three details
    earn their place here:

    * Removing the furniture, rather than asking whether every top-level element
      is furniture. naked-security's fragment opens with a tracking iframe, a
      "Skip to Content" link and several client-side-rendering templates, so its
      top-level elements are not furniture and the question would be answered
      "no" -- the menu would keep being published. What is left after the
      furniture goes is the skip link and one promo banner, 173 characters.
    * Asking for text, a picture or an embed rather than for prose tags. Sophos'
      banner *is* a ``<p>``, so a prose-tag test passes it; a photograph-only or
      video-only article has no prose at all and must not be thrown away over
      it, since for those the media is the whole item -- the same reasoning
      ``visible_text_length`` already applies when it counts an embed as a full
      ``MIN_BODY_TEXT``.
    * Asking whether that media draws anything. The tracking iframe at the top
      of the fragment is otherwise indistinguishable from the video embed of a
      real article, and counting it would hand the menu a pass.

    Matching on element names rather than on site-specific classes is the point:
    this is a general defect, and a per-site rule would leave the next one.
    """
    if not html or not html.strip():
        return False
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(_CHROME_TAGS):
        tag.decompose()
    if any(_renders_something(tag) for tag in soup.find_all(_CONTENT_TAGS)):
        return False
    remaining = str(soup)
    # Text only, not visible_text_length: the embeds that gave it a boost have
    # already been weighed above.
    return len(_WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", remaining))).strip()) < MIN_BODY_TEXT


# Bot-challenge interstitials. Deliberately high-confidence phrases only.
#
# The obvious keywords are traps: security feeds publish articles *about*
# CAPTCHAs and malware families with stages called "loader", so a bare
# `captcha` or `loader` test flags 11 perfectly good articles (schneier,
# securityaffairs, thehackernews, malwarebytes, torrentfreak, recorder, ...).
# Each phrase below is boilerplate that only ever appears on a challenge page.
_CHALLENGE_RES = (
    re.compile(r"one\s+moment,?\s*please", re.IGNORECASE),
    re.compile(r"just\s+a\s+moment\b", re.IGNORECASE),
    re.compile(r"attention\s+required\s*[|!\s]+\s*cloudflare", re.IGNORECASE),
    re.compile(r"checking\s+your\s+browser\s+before\s+accessing", re.IGNORECASE),
    re.compile(r"enable\s+javascript\s+and\s+cookies\s+to\s+continue", re.IGNORECASE),
    re.compile(r"ddos\s+protection\s+by\b", re.IGNORECASE),
    re.compile(r"please\s+wait\s+while\s+your\s+request\s+is\s+being\s+verified", re.IGNORECASE),
    re.compile(r"you\s+have\s+been\s+blocked|ray\s+id:\s*[0-9a-f]{6,}", re.IGNORECASE),
    # The Register's interstitial: a bare "Are we human?" <title> beside a
    # <div class="wicketkeeper" data-input-name="solution"> that renders nothing
    # without JavaScript. It carried neither of the phrases above, so 25 of its
    # 30 items were published as this 1.2 KB of challenge markup: a feed item
    # whose entire content is a robot check, and a 13-char "excerpt" once the
    # tags are counted. Matched on the two markers that make it recognisable.
    re.compile(r'class="wicketkeeper"', re.IGNORECASE),
    re.compile(r"<title>\s*are\s+we\s+human\s*\?*\s*</title>", re.IGNORECASE),
)


def looks_like_challenge(html: str) -> bool:
    """True when the response is a bot-challenge page rather than the article.

    Matched against the raw page rather than the extracted body: the
    interstitial's distinctive copy often sits in ``<noscript>`` or ``<title>``,
    which the removal modules would delete before any later check ran.
    """
    if not html:
        return False
    return any(rx.search(html) for rx in _CHALLENGE_RES)


@dataclass
class ArticleEnrichConfig:
    """Configuration for article feed enrichment."""

    # Selectors to find main article content
    content_selectors: list[str] = field(default_factory=list)

    # Additional selectors to remove (ads, sidebars, etc.)
    ad_selectors: list[str] = field(default_factory=list)

    # Maximum content length to extract (0 = no limit, 50000 = 50KB)
    max_content_length: int = 50_000

    # Whether to replace summary with full content or prepend to it
    replace_summary: bool = True

    # Add featured image to the description
    add_featured_image: bool = True

    # Fetch timeout in seconds
    fetch_timeout: float = 15.0

    # How to fetch the article page. "http" is the plain httpx client every
    # feed used before; "cloudscraper" sends the request through a
    # browser-imitating session for hosts behind a Cloudflare interstitial.
    # Mirrors the site's `detail_method`.
    fetch_method: str = "http"

    # Aggressive ad removal (removes sidebars, nav, etc.)
    aggressive_mode: bool = True

    # Named removal modules to apply after ad removal, in order. Each is
    # implemented once in removal_modules.py and shared across feeds.
    removals: list[str] = field(default_factory=list)

    # Where the body comes from: "article" (fetch new/changed items,
    # reuse the carried-forward body for the rest), "syndicated" (the
    # source feed already carries full text; no body fetch -- the meta
    # fallback below may still fetch for a missing image/byline), or
    # "excerpt"
    # (keep the site's excerpt; article pages refuse this network).
    # Counted separately, never as fetch failures, so the run summary
    # does not flag a deliberate skip as a problem.
    body_mode: str = "article"

    # Legacy spelling of body_mode="excerpt", kept for existing callers.
    excerpt_only: bool = False

    # Primary body source when fetching: None = the article page;
    # "wp-rest" = the publisher's WordPress REST API first (see
    # core.config.BODY_SOURCES), article page as fallback.
    body_source: str | None = None

    # The site's own origin, sent as Referer on article fetches (the
    # way following a link from the listing would) and used as the
    # WP REST base. None derives it from each item link.
    site_origin: str | None = None

    # Shared unified fetcher (generate's Fetcher chain: browser
    # headers, pacing/jitter, retry, cloudscraper -> Playwright
    # fallback, one session for the run). enrich_feeds supplies one
    # for the whole run; None keeps the legacy bare-client path for
    # direct callers and tests.
    article_fetcher: object | None = None

    # Cap on Playwright article fetches per feed. The browser is the
    # expensive strategy and a challenged host will challenge every
    # item; three rendered pages prove the route, the rest keep the
    # excerpt until the next run instead of burning the CI budget.
    playwright_budget: int = 3

    # Meta fallback: syndicated/reused items are not fetched for
    # their body, but an item with no image and/or no byline (audit
    # #8/#9: malwarebytes 13/20 imageless, the-register 30/30 authorless)
    # still gets one article-page fetch for og:image/author only. The
    # result persists -- generation carries the previous thumbnail and
    # byline forward -- so a filled item is never refetched for meta.
    # ``meta_fallback_budget`` caps the fetches per feed per run, for
    # hosts that never yield either. A site opts out with
    # ``meta_fallback: false`` in config/sites.yaml.
    meta_fallback: bool = True
    meta_fallback_budget: int = 30

    def __post_init__(self) -> None:
        if self.excerpt_only and self.body_mode == "article":
            self.body_mode = "excerpt"
        elif self.body_mode == "excerpt":
            self.excerpt_only = True


# An optional proxy for article fetches, from the same environment variable the
# scraper uses. This exists because article pages and feed URLs are not treated
# the same way by bot protection: hackread serves its *feed* over the bare host
# with a 200 and answers the same host's article pages with 403 from a
# datacenter address, so the feed generates and then every item is a stub. The
# scraper's fetcher has always read this variable; article enrichment did not,
# so even setting the secret only helped half the pipeline.
#
# Unset is the normal case and the correct one for a local run -- there is no
# reason to route a residential fetch through a proxy. It is read per call
# rather than at import so a test can set it.
def _proxy_kwargs() -> dict:
    proxy = (os.environ.get("RSS_GENERATOR_PROXY_URL") or "").strip()
    return {"proxy": proxy} if proxy else {}


def _cap_output(html: str, cap: int) -> str:
    """Cut `html` to at most `cap` characters, never mid-tag.

    `truncate_content` bounds the visible text, which is not the same thing as
    bounding the string: markup sits on top of prose, so a text-bounded body
    still came back at 50,005 bytes against a 50,000 cap. This is the second
    half of enforcing the cap -- on the output, by cutting rather than by
    refusing to publish.

    The cut lands just before the last `<` inside the cap so no tag is left
    half-written. Unclosed elements are not a problem: the body is HTML
    embedded in a feed item and the reader closes them at the end of the block.
    """
    if len(html) <= cap:
        return html
    head = html[:cap]
    last_open = head.rfind("<")
    # Only retreat if doing so still leaves most of the budget, otherwise a
    # pathological run of markup would cut the prose away entirely.
    return head[:last_open] if last_open > cap * 0.9 else head


def _shrink_stale_description(
    item: ET.Element, cap: int = MAX_DESCRIPTION_LENGTH
) -> bool:
    """Cap a description an earlier run left in the item, in place.

    Returns True when the description was over ``MAX_DESCRIPTION_LENGTH`` and
    had to be cut. The keep-the-excerpt paths leave the existing description
    untouched by design -- the site's own excerpt beats an empty shell -- but
    that also preserves a full body a *previous* run wrote when the article
    link still resolved. When the link later 404s, the stale body can never be
    re-capped by extraction, so it has to be clamped here.
    """
    # Cap body and summary independently: description is a plain summary
    # now, so copying it over content:encoded would delete the article.
    changed = False
    for tag in ("description", "{http://purl.org/rss/1.0/modules/content/}encoded"):
        el = item.find(tag)
        if el is not None and el.text and len(el.text) > cap:
            el.text = _cap_output(el.text, cap)
            changed = True
    return changed


def _sanitise_existing_description(item: ET.Element) -> bool:
    """Sanitise the description an item already carries, in place.

    The keep-the-excerpt paths below leave the existing description alone by
    design, but "alone" must not mean "with its event handlers": an excerpt
    written before sanitisation existed (or by a stage that does not
    sanitise) would otherwise keep its ``onclick`` forever, because every
    run that fails to fetch the article preserves it. Sanitising is a no-op
    on clean HTML, so this costs nothing on the common path. Returns True
    when something was removed.
    """
    changed = False
    for tag in ("description", "{http://purl.org/rss/1.0/modules/content/}encoded"):
        el = item.find(tag)
        if el is not None and el.text:
            cleaned = sanitise_article_html(el.text)
            if cleaned != el.text:
                el.text = cleaned
                changed = True
    return changed


# ---------------------------------------------------------------------------
# Unified article fetching (Phase 3)
#
# Article enrichment used to fetch with a bare httpx client: no browser
# headers, no pacing, no retry, no session, and cloudscraper only when a
# site declared detail_method (none did). Generation had the real chain
# all along (scraper.fetcher.Fetcher). The measured cost: razvanbb,
# hoinaru and computerblog fetched 200 in CI and still enriched 0 items
# -- the page a bare python-httpx client gets from a datacenter address
# is not the article. ArticleFetcher is the one shared instance enrich
# runs with: same chain, same headers/pacing/retry/session as generate,
# a Referer from the site's own origin, and a per-feed cap on the
# Playwright strategy. A challenge page is rejected by the validator so
# the chain escalates; if every strategy is challenged the item keeps
# its excerpt -- nothing here solves a CAPTCHA or crosses a paywall.
# ---------------------------------------------------------------------------

# Minimum gap between article fetches to one host, on top of the
# Fetcher's own per-strategy jitter.
_HOST_PACING_SECONDS = 1.0


class ArticleFetcher:
    """Generate's Fetcher chain, shared across one enrich run.

    Playwright is capped twice: per feed by the caller
    (``playwright_budget``) and per run here, so a fleet of challenged
    hosts cannot spend the whole CI budget launching browsers. A
    failed fetch with the browser allowed also spends from the cap:
    the chain only fails after the browser strategy ran (or was
    unavailable), and a challenged host challenges every item.
    """

    def __init__(
        self, fetcher=None, *, timeout: float = 20.0,
        playwright_total_budget: int = 12,
    ):
        if fetcher is None:
            from scraper.fetcher import Fetcher

            fetcher = Fetcher(timeout=timeout)
        self._fetcher = fetcher
        self._last_fetch_at: dict[str, float] = {}
        self._playwright_left = max(0, playwright_total_budget)

    async def close(self) -> None:
        await self._fetcher.close()

    async def fetch(
        self,
        url: str,
        *,
        method: str = "http",
        referer: str | None = None,
        allow_playwright: bool = True,
    ) -> tuple[str, str] | None:
        """(content, strategy) or None when every strategy failed.

        A bot-challenge 200 is a failure here, not a page: the
        validator raises so the next strategy runs, and a challenge
        from the last strategy returns None (keep the excerpt).
        """
        host = urlsplit(url).netloc.lower()
        wait = self._last_fetch_at.get(host, 0.0) + _HOST_PACING_SECONDS - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait + random.uniform(0, 0.5))

        def _validator(result) -> None:
            if looks_like_challenge(result.content):
                raise ValueError("bot-challenge interstitial")

        browser_allowed = allow_playwright and self._playwright_left > 0
        try:
            result = await self._fetcher.fetch(
                url,
                method=method if method in {"http", "cloudscraper", "playwright"} else "http",
                validator=_validator,
                referer=referer,
                allow_playwright=browser_allowed,
            )
        except Exception as exc:
            if browser_allowed:
                self._playwright_left -= 1
            logger.warning(
                "enrich.fetch_failed", url=url[:120], reason=_reason(exc)
            )
            return None
        finally:
            self._last_fetch_at[host] = time.monotonic()
        if browser_allowed and result.strategy == "playwright":
            self._playwright_left -= 1
        if result.status_code != 200 or not result.content:
            logger.warning(
                "enrich.fetch_status", url=url[:120], status=result.status_code
            )
            return None
        return result.content, result.strategy or method


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/" if parts.scheme and parts.netloc else ""


def _wp_rest_url(site_origin: str, article_url: str) -> str | None:
    """The WP REST slug lookup for an article URL, or None.

    The slug is the last path segment (``.../claudia-vs-gemini/`` and
    ``.../dan/epson-....html`` both reduce to it). A root URL has no
    slug and no post to look up.
    """
    slug = urlsplit(article_url).path.rstrip("/").rsplit("/", 1)[-1]
    slug = unquote(slug).removesuffix(".html").removesuffix(".htm")
    if not slug or not site_origin:
        return None
    base = site_origin if site_origin.endswith("/") else site_origin + "/"
    return (
        f"{base}wp-json/wp/v2/posts?slug={quote(slug)}"
        "&_embed=wp:featuredmedia"
        "&_fields=link,content,_links"
    )


def _same_article(rest_link: str, article_url: str) -> bool:
    """True when the REST post is the item's article, not a slug twin.

    Host may differ by a leading ``www.`` (feedburner-fronted sites
    link the bare host, REST answers with www); the path must match.
    """
    a, b = urlsplit(rest_link), urlsplit(article_url)
    host_a = a.netloc.lower().removeprefix("www.")
    host_b = b.netloc.lower().removeprefix("www.")
    return host_a == host_b and a.path.rstrip("/") == b.path.rstrip("/")


def parse_wp_rest_body(payload: str, article_url: str) -> tuple[str, str | None] | None:
    """(body_html, featured_image) from a WP REST slug response.

    None when the payload is not a post list, the post is not this
    article, the content is password-protected, or the body is empty.
    The body still goes through removals/sanitiser/cap downstream,
    exactly like an extracted one.
    """
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return None
    post = data[0]
    if not _same_article(str(post.get("link") or ""), article_url):
        return None
    content = post.get("content") or {}
    if content.get("protected"):
        return None
    body = content.get("rendered") or ""
    if not body.strip():
        return None
    featured = None
    embedded = (post.get("_embedded") or {}).get("wp:featuredmedia") or []
    if embedded and isinstance(embedded[0], dict):
        featured = embedded[0].get("source_url") or None
    return body, featured


# Lazy video embeds that ship as a button plus the real iframe escaped
# into a data attribute (gabriel-ursan's `.incorporare`): without JS
# the reader gets a dead "load this content" button and no video.
_LAZY_EMBED_ATTRS = ("data-incorporare", "data-embed", "data-lazy-embed")
_LAZY_IFRAME_SRC_RE = re.compile(
    r'<iframe[^>]+src=["\'](https://(?:www\.)?youtube(?:-nocookie)?\.com/embed/[^"\']+)',
    re.IGNORECASE,
)


def unwrap_lazy_embeds(html: str) -> str:
    """Replace lazy-embed placeholders with the iframe they carry.

    Only a YouTube embed URL is unwrapped, and the result still passes
    the sanitiser (which sandboxes iframes and allowlists hosts), so
    this cannot smuggle arbitrary markup into the feed.
    """
    if "data-" not in html:
        return html
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for attr in _LAZY_EMBED_ATTRS:
        for el in soup.select(f"[{attr}]"):
            match = _LAZY_IFRAME_SRC_RE.search(unescape(el.get(attr) or ""))
            if not match:
                continue
            iframe = soup.new_tag(
                "iframe", src=match.group(1), title="YouTube video",
                loading="lazy", allowfullscreen="",
            )
            el.replace_with(iframe)
            changed = True
    return str(soup) if changed else html


async def _fetch_with_cloudscraper(
    url: str, timeout: float, referer: str | None = None
) -> str | None:
    """Fetch an article page through cloudscraper.

    Some article hosts sit behind a Cloudflare interstitial that answers the
    plain httpx client with a challenge or a 403. The scraper's
    ``Fetcher`` has always had a cloudscraper mode, but article enrichment only
    ever used httpx, so a site configured ``detail_method: cloudscraper``
    generated its feed and then kept the RSS excerpt for every item. Runs in a
    thread because cloudscraper is synchronous.
    """
    if not url_is_public(url):
        logger.warning("enrich.fetch_refused", url=url[:120])
        return None

    def _run():
        import cloudscraper

        session = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False}
        )
        # No ambient proxy environment; the configured proxy is the only one.
        session.trust_env = False
        proxy = (os.environ.get("RSS_GENERATOR_PROXY_URL") or "").strip()
        if proxy:
            session.proxies = {"http": proxy, "https": proxy}
        from scraper.fetcher import Fetcher

        for key, value in Fetcher._headers_for(url, referer).items():
            session.headers[key] = value
        resp = session.get(url, timeout=timeout, stream=True)
        if not url_is_public(resp.url):
            raise ValueError(f"refusing redirect to {resp.url}")
        body = bytearray()
        for chunk in resp.iter_content(chunk_size=65536):
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("response exceeds size cap")
        resp._content = bytes(body)  # _page_or_report reads resp.text
        return resp

    try:
        resp = await asyncio.to_thread(_run)
    except Exception as exc:
        logger.warning("enrich.fetch_failed", url=url[:120], reason=_reason(exc))
        return None
    return _page_or_report(resp, url)


async def _get_capped(client, url, headers, timeout):
    """(status, final_url, text) with SSRF guard + streamed 5 MB cap."""
    async with client.stream(
        "GET", url, timeout=timeout, follow_redirects=True, headers=headers
    ) as resp:
        if not url_is_public(str(resp.url)):
            raise ValueError(f"refusing redirect to {resp.url}")
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("response exceeds size cap")
        text = bytes(body).decode(resp.encoding or "utf-8", "replace")
        return resp.status_code, str(resp.url), text


async def _fetch_article_page(
    url: str,
    client: httpx.AsyncClient | None = None,
    timeout: float = 15.0,
    method: str = "http",
    referer: str | None = None,
) -> str | None:
    """Fetch an article page and return the HTML content.

    Args:
        url: The URL to fetch
        client: Optional shared httpx client
        timeout: Request timeout in seconds
        method: ``"http"`` for the httpx client, ``"cloudscraper"`` for a
            browser-imitating session

    Returns:
        HTML content string or None if fetch failed
    """
    if not url_is_public(url):
        logger.warning("enrich.fetch_refused", url=url[:120])
        return None
    if method == "cloudscraper":
        return await _fetch_with_cloudscraper(url, timeout, referer=referer)

    if client is None:
        # `httpx.get` is synchronous: awaiting it raises TypeError, which the
        # except below swallowed into a plain "fetch failed". Every call
        # without a shared client therefore returned None and reported itself
        # as a network error. The enrich loop always passes a client, which is
        # why production never showed it -- a caller that does not, gets
        # nothing and is told the network is at fault.
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=True,
                trust_env=False,
                **_proxy_kwargs(),
            ) as one_shot:
                from scraper.fetcher import Fetcher

                status, _final, text = await _get_capped(
                    one_shot, url, Fetcher._headers_for(url, referer), timeout
                )
                return _page_or_report(
                    type("R", (), {"status_code": status, "text": text})(), url
                )
        except Exception as exc:
            logger.warning(
                "enrich.fetch_failed", url=url[:120], reason=_reason(exc)
            )
            return None

    try:
        from scraper.fetcher import Fetcher

        status, _final, text = await _get_capped(
            client, url, Fetcher._headers_for(url, referer), timeout
        )
    except Exception as exc:
        logger.warning("enrich.fetch_failed", url=url[:120], reason=_reason(exc))
        return None
    return _page_or_report(
        type("R", (), {"status_code": status, "text": text})(), url
    )


def _reason(exc: Exception) -> str:
    """A short, useful name for a transport failure.

    The class name alone is not enough to act on: `ConnectError` covers a
    refused connection, a DNS failure and a TLS error, and the three lead to
    different conclusions -- the first is the site down, the last two are a
    network that cannot reach it. `str(exc)` carries the detail; the type is
    the part worth grouping on.
    """
    if isinstance(exc, httpx.ConnectTimeout):
        return "connect timeout"
    if isinstance(exc, httpx.ReadTimeout):
        return "read timeout"
    if isinstance(exc, httpx.ConnectError):
        return f"connect error: {str(exc)[:90]}"
    if isinstance(exc, httpx.RemoteProtocolError):
        return f"protocol error: {str(exc)[:90]}"
    return f"{type(exc).__name__}: {str(exc)[:90]}"


def _page_or_report(resp, url: str) -> str | None:
    """The page body, or None with the reason logged.

    A non-200 was previously indistinguishable from a dead network, so 100 items
    came out of a run as `ON-EXCERPT=100(fetch 100)` -- one figure describing
    403s, timeouts and refused connections, and no way to tell which. The
    distinction is the whole diagnosis: a 403 is the address being refused, a
    connect timeout is the network, and neither is a broken feed.
    """
    if resp.status_code == 200:
        return resp.text
    logger.warning(
        "enrich.fetch_status",
        url=url[:120],
        status=resp.status_code,
        bytes=len(resp.text or ""),
    )
    return None


def _build_featured_image_tag(img_url: str, base_url: str | None = None) -> str:
    """Build an HTML img tag for a featured image.

    A relative featured URL resolves against the article URL; with no
    base to resolve against it is dropped, never rewritten onto a
    placeholder host (the old example.com behaviour published a broken
    image on every such item).
    """
    if not img_url:
        return ""
    if not img_url.startswith(("http://", "https://")):
        if not base_url:
            return ""
        img_url = urljoin(base_url, img_url)
        if not img_url.startswith(("http://", "https://")):
            return ""
    return (
        f'<img src="{escape(img_url, quote=True)}" '
        f'style="max-width:min(300px,100%);max-height:450px;width:auto;'
        f'height:auto;object-fit:contain;display:block;border-radius:4px;" '
        f'width="300"/>'
    )


def _byline_candidate(value: str | None) -> str | None:
    """A person's name from a byline-ish string, else None.

    Rejects profile URLs, @handles and theme placeholders, strips a
    leading "By"/"De" credit word, and caps the length. Shared by
    every extract_author source so they all vet alike.
    """
    from scraper.parser import clean_author

    text = re.sub(r"\s+", " ", value or "").strip()
    text = re.sub(r"^(?:by|de|autor)\s*[:\-]?\s+", "", text, flags=re.IGNORECASE)
    if text.startswith("@"):
        return None
    return clean_author(text)


def extract_author(html: str) -> str | None:
    """Byline from meta tags, JSON-LD, or byline markup, else None.

    The reader already displays dc:creator; it was always blank because no
    stage wrote it. Only a person's name is accepted -- article:author is
    often a profile URL, which is not a byline. Sources, in order: meta
    tags (author / article:author / dc.creator / parsely-author /
    twitter:creator), JSON-LD author (dict, list, or string, anywhere
    in the graph), rel=author link, schema.org itemprop, and the
    byline class names themes actually ship.
    """
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    for attrs in ({"name": "author"}, {"property": "article:author"},
                  {"name": "dc.creator"}, {"name": "parsely-author"},
                  {"name": "twitter:creator"}):
        tag = soup.find("meta", attrs=attrs)
        value = _byline_candidate(tag.get("content") if tag else None)
        if value:
            return value
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                author = node.get("author")
                candidates = author if isinstance(author, list) else [author]
                for candidate in candidates:
                    if isinstance(candidate, dict):
                        value = _byline_candidate(str(candidate.get("name") or ""))
                    elif isinstance(candidate, str):
                        value = _byline_candidate(candidate)
                    else:
                        value = None
                    if value:
                        return value
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    link = soup.find("a", attrs={"rel": "author"})
    if link:
        value = _byline_candidate(link.get_text(" ", strip=True))
        if value:
            return value
    for selector in (
        '[itemprop="author"] [itemprop="name"]',
        '[itemprop="author"]',
        ".author-name", ".byline-author", ".entry-author",
        "a.author", ".author a",
    ):
        for element in soup.select(selector):
            value = _byline_candidate(element.get_text(" ", strip=True))
            # A byline element holding a paragraph is a bio box, not a
            # name; names are short.
            if value and len(value) <= 60:
                return value
    return None


_CONTENT_TAG = "{http://purl.org/rss/1.0/modules/content/}encoded"


def _item_body(item: ET.Element) -> str:
    """The item's body: content:encoded, never the summary (gotcha 39)."""
    encoded = item.find(_CONTENT_TAG)
    if encoded is not None and encoded.text:
        return encoded.text
    desc = item.find("description")
    return desc.text if desc is not None and desc.text else ""


def _set_item_body(item: ET.Element, body: str) -> None:
    encoded = item.find(_CONTENT_TAG)
    if encoded is None:
        encoded = ET.SubElement(item, _CONTENT_TAG)
    encoded.text = body


def _stamp(item: ET.Element) -> ET.Element | None:
    return item.find(BODY_CACHE_TAG)


def _set_stamp(
    item: ET.Element,
    state: str,
    *,
    fetched: datetime | None = None,
    source: str | None = None,
) -> None:
    element = _stamp(item)
    if element is None:
        element = ET.SubElement(item, BODY_CACHE_TAG)
    attrs = {"state": state}
    if fetched is not None:
        attrs["fetched"] = fetched.astimezone(UTC).isoformat(timespec="seconds")
    elif element.get("fetched"):
        attrs["fetched"] = element.get("fetched") or ""
    if source:
        attrs["source"] = source
    elif element.get("source"):
        attrs["source"] = element.get("source") or ""
    element.attrib.clear()
    element.attrib.update(attrs)


def _drop_stamp(item: ET.Element) -> None:
    element = _stamp(item)
    if element is not None:
        item.remove(element)


def _clean_existing_body(item: ET.Element, config: ArticleEnrichConfig) -> bool:
    """Removal modules + sanitiser over the body already in the item.

    For syndicated and reused bodies there is no fetch to clean, but the
    body still has to pass the same gates a fetched one does -- and a
    removal module added since the body was fetched should land without
    waiting for the cache TTL. Reads and writes the body element only.
    """
    body = _item_body(item)
    if not body:
        return False
    cleaned = body
    # The site's ad_selectors apply to bodies already in the item too
    # (syndicated text, reused cache, and -- via the excerpt branch --
    # the excerpt itself). They used to run only on fetched bodies, so
    # start-up's 23 selectors were dead config until a proxy flipped
    # the mode and they suddenly activated.
    if config.ad_selectors:
        cleaned = remove_ads_and_boilerplate(
            cleaned, extra_selectors=config.ad_selectors, aggressive=False
        )
    if config.removals:
        cleaned = apply_modules(cleaned, config.removals)
    link = (item.findtext("link") or "").strip()
    cleaned = absolutise_html_urls(cleaned, link)
    cleaned = sanitise_article_html(cleaned)
    if len(cleaned) > config.max_content_length:
        cleaned = _cap_output(cleaned, config.max_content_length)
    if cleaned != body:
        _set_item_body(item, cleaned)
        return True
    return False


def _keep_carried_body(item: ET.Element, stats: dict) -> bool:
    """A failed refresh keeps the carried body instead of the excerpt.

    The stamp goes back to ``cached`` with the fetch time rewound so the
    next refresh attempt is a day away, not an hour (a host that just
    refused will refuse again) and not a full TTL away either.
    """
    stamp = _stamp(item)
    if stamp is None or stamp.get("state") != "refresh":
        return False
    if visible_text_length(_item_body(item)) < MIN_BODY_TEXT:
        return False
    guid = (item.findtext("guid") or item.findtext("link") or "").strip()
    ttl = body_cache_ttl(guid, visible_text_length(_item_body(item)))
    retry_at = datetime.now(UTC) - (ttl - timedelta(days=1))
    _set_stamp(item, "cached", fetched=retry_at)
    stats["reused"] += 1
    return True


def _item_missing_meta(item: ET.Element) -> tuple[bool, bool]:
    """(missing image, missing byline) for the meta fallback.

    An image counts as present when the body shows one or a media tag /
    image enclosure already declares one -- the reader thumbnail comes
    from either. A byline counts when dc:creator states one.
    """
    body = _item_body(item)
    has_image = bool(_IMG_SRC_RE.search(body))
    if not has_image:
        for tag in ("thumbnail", "content"):
            element = item.find(f"{{{MEDIA_NS}}}{tag}")
            if element is not None and (element.get("url") or "").startswith(
                ("http://", "https://")
            ):
                has_image = True
                break
    if not has_image:
        for element in item.findall("enclosure"):
            if (element.get("type") or "").lower().startswith("image/") and (
                element.get("url") or ""
            ).startswith(("http://", "https://")):
                has_image = True
                break
    creator = item.find(f"{{{DC_NS}}}creator")
    has_author = bool(creator is not None and (creator.text or "").strip())
    return not has_image, not has_author


def _apply_page_meta(item: ET.Element, html: str, url: str) -> bool:
    """Fill a missing thumbnail/byline from the article page's meta.

    og:image (or the featured/first-image fallback) goes into
    media:thumbnail + media:content only -- the body is not touched,
    so a syndicated full text stays byte-stable. Returns True when
    anything was filled.
    """
    missing_image, missing_author = _item_missing_meta(item)
    changed = False
    if missing_image:
        image = extract_featured_image(html)
        if image:
            image = urljoin(url, image)
        if image and image.startswith(("http://", "https://")):
            for tag in ("thumbnail", "content"):
                element = item.find(f"{{{MEDIA_NS}}}{tag}")
                if element is None:
                    element = ET.SubElement(item, f"{{{MEDIA_NS}}}{tag}")
                element.set("url", image)
                if tag == "content":
                    element.set("medium", "image")
            changed = True
    if missing_author:
        author = extract_author(html)
        if author:
            creator = item.find(f"{{{DC_NS}}}creator")
            if creator is None:
                creator = ET.SubElement(item, f"{{{DC_NS}}}creator")
            creator.text = author
            changed = True
    return changed


async def enrich_article_feed(
    path: Path,
    *,
    client: httpx.AsyncClient | None = None,
    config: ArticleEnrichConfig | None = None,
    base_url: str | None = None,
) -> tuple[bool, dict]:
    """Enrich an article/blog feed with full content and media.

    Fetches only new/changed items (generation stamps unchanged ones
    ``reused`` with the previous body carried forward; syndicated and
    excerpt feeds fetch nothing), extracts the main article content,
    removes ads/boilerplate, and updates the body.

    Args:
        path: Path to the RSS feed XML file
        client: Optional shared httpx client for fetching
        config: Enrichment configuration
        base_url: Base URL for resolving relative links

    Returns:
        Tuple of (changed, stats) where stats contains:
        - items: total items processed
        - enriched: items with content added
        - errors: fetch errors
        - skipped: items without links or content
    """
    if config is None:
        config = ArticleEnrichConfig()

    # `kept_excerpt` is the number that matters to a reader: items that still
    # hold only the two-paragraph excerpt the site shipped in its own RSS,
    # because the fetch failed, a bot wall answered, or extraction came back
    # with less text than the excerpt we already had. It was folded into
    # `skipped`, which is never surfaced, so a feed could be "enriched"
    # successfully while every single item stayed a stub.
    stats: dict = {
        "items": 0,
        "enriched": 0,
        "errors": 0,
        "skipped": 0,
        "kept_excerpt": 0,
        "fetch_failed": 0,
        # Items deliberately left on the excerpt by config (`excerpt_only`),
        # as opposed to kept_excerpt, where a fetch was attempted and failed.
        "excerpt_only": 0,
        # Body-cache counters, published in feeds/feed-stats.json:
        # attempts/success are article-page fetches this run, reused is
        # bodies carried forward without a fetch (including a failed
        # refresh that kept the carried body), syndicated_skipped is
        # full-text source items that needed no fetch at all.
        "fetch_attempts": 0,
        "fetch_success": 0,
        "reused": 0,
        "syndicated_skipped": 0,
        "challenge": 0,
        # Extraction returned something long enough to pass the length gate and
        # made of nothing but page furniture. Distinct from the other three
        # causes because it is the one a reader would have to see the defect to
        # notice: the item is not a stub, it is the wrong content.
        "chrome_only": 0,
        # Phase 3 fetch provenance: browser-strategy fetches spent
        # (capped per feed) and bodies read from WP REST instead of
        # the article page. Published in feed-stats.json so the SSR/
        # unified-fetcher A/B is visible per feed in CI.
        "fetch_playwright": 0,
        # WP REST provenance with miss reasons: success alone cannot
        # distinguish "REST never attempted" from "attempted and the
        # payload never parsed" -- and success counts only bodies that
        # survive the publish gate below, not raw parses.
        "wp_rest_attempts": 0,
        "wp_rest_success": 0,
        "wp_rest_miss_no_url": 0,
        "wp_rest_miss_fetch": 0,
        "wp_rest_miss_parse": 0,
        "wp_rest_miss_short": 0,
        "wp_rest_miss_gate": 0,
        # Why bodies refreshed this run (generation stamps the reason):
        # ttl expiry vs source change vs short-stub short TTL.
        "refresh_ttl": 0,
        "refresh_changed": 0,
        "refresh_short": 0,
        # Meta-fallback fetches (og:image/byline for items whose body
        # needed no fetch): attempts vs items actually filled.
        "meta_attempts": 0,
        "meta_filled": 0,
    }
    changed = False

    try:
        tree = ET.parse(path)
    except ET.ParseError:
        stats["errors"] = 1
        return False, stats

    root = tree.getroot()
    channel = root.find("channel")
    if channel is None:
        stats["errors"] = 1
        return False, stats

    playwright_left = [max(0, config.playwright_budget)]

    async def fetch_one(
        target: str, *, referer: str | None, allow_playwright: bool = True
    ) -> str | None:
        """One fetch through the unified chain when enrich supplied
        it, else the legacy client path. Playwright spends from the
        per-feed budget only when the browser strategy actually ran."""
        if config.article_fetcher is not None:
            result = await config.article_fetcher.fetch(  # type: ignore[attr-defined]
                target,
                method=config.fetch_method,
                referer=referer,
                allow_playwright=allow_playwright and playwright_left[0] > 0,
            )
            if result is None:
                if allow_playwright and playwright_left[0] > 0:
                    # The chain failed with the browser allowed, so
                    # the browser strategy ran (or was unavailable):
                    # spend the budget either way, or a challenged
                    # host launches a browser for every item.
                    playwright_left[0] -= 1
                    stats["fetch_playwright"] += 1
                return None
            content, strategy = result
            if strategy == "playwright":
                playwright_left[0] -= 1
                stats["fetch_playwright"] += 1
            return content
        return await _fetch_article_page(
            target,
            client=client,
            timeout=config.fetch_timeout,
            method=config.fetch_method,
            referer=referer,
        )

    meta_left = [max(0, config.meta_fallback_budget)]

    async def meta_fallback(item: ET.Element) -> bool:
        """One meta-only fetch for an item missing image and/or byline.

        Never spends the Playwright budget -- a bot-walled page simply
        stays imageless/bylineless until a later run, exactly as it
        published before this existed. Filled values persist through
        generation's thumbnail/byline carry-forward, so the fetch is
        once per item, not once per run.
        """
        if not config.meta_fallback or meta_left[0] <= 0:
            return False
        missing_image, missing_author = _item_missing_meta(item)
        if not (missing_image or missing_author):
            return False
        link = (item.findtext("link") or "").strip()
        if not link.startswith(("http://", "https://")):
            return False
        meta_left[0] -= 1
        stats["meta_attempts"] += 1
        html = await fetch_one(
            link, referer=config.site_origin or _origin_of(link),
            allow_playwright=False,
        )
        if not html or looks_like_challenge(html):
            return False
        if _apply_page_meta(item, html, link):
            stats["meta_filled"] += 1
            return True
        return False

    for item in channel.findall("item"):
        stats["items"] += 1

        # An earlier run may already have written a full body into this item.
        # Its link can later move or 404, so this run cannot re-extract it and
        # the old body would outlive the cap forever: rapid7's September Patch
        # Tuesday item is 471 KB and its article URL now answers 404, so the
        # keep-the-excerpt paths below would leave it over the limit. Clamp it
        # first; a successful re-fetch replaces it anyway and capping is
        # idempotent.
        if _sanitise_existing_description(item):
            changed = True
        if _shrink_stale_description(item, config.max_content_length):
            changed = True

        if config.body_mode == "syndicated":
            # The source feed already syndicates the full text; fetching
            # the article page would only re-download what we have. The
            # body still goes through removals + sanitiser, exactly as a
            # fetched one does.
            if _clean_existing_body(item, config):
                changed = True
            if await meta_fallback(item):
                changed = True
            _drop_stamp(item)
            stats["syndicated_skipped"] += 1
            continue

        if config.body_mode == "excerpt":
            # Deliberate skip: the host refuses this network's address, so
            # the fetch would only log a 403 per item. The excerpt the site
            # shipped is what publishes -- but cleaned like any other
            # body: the site's ad_selectors/removals were declared for
            # this text, not only for a hypothetical fetched one.
            if _clean_existing_body(item, config):
                changed = True
            _drop_stamp(item)
            stats["excerpt_only"] += 1
            continue

        stamp = _stamp(item)
        if stamp is not None and stamp.get("state") == "reused":
            # Generation carried the previous enriched body forward and
            # the source item is unchanged within TTL: no fetch. A
            # standalone enrich run sees state="cached" instead and
            # refetches, which is how a selector fix is applied on demand.
            if _clean_existing_body(item, config):
                changed = True
            if await meta_fallback(item):
                changed = True
            _set_stamp(item, "cached")
            stats["reused"] += 1
            changed = True
            continue

        # Clean the body already in the item before fetching. When the
        # fetch then fails (hoinaru's article page challenged CI while
        # its excerpt carried the WordPress "The post ... appeared
        # first on hoinaru.ro" footer), the kept excerpt must still
        # pass the site's removals -- boilerplate stripping used to
        # run only on fetched/reused/syndicated bodies, so a failed
        # fetch published the raw syndication footer verbatim. A
        # successful fetch replaces this body either way.
        if _clean_existing_body(item, config):
            changed = True

        # Preservation snapshot: the image the source itself shipped.
        # If extraction produces a body with no image at all, this one
        # is carried rather than publishing an imageless article.
        _source_img = _IMG_SRC_RE.search(_item_body(item))
        source_image = _source_img.group(1) if _source_img else None

        link_el = item.find("link")
        if link_el is None or not link_el.text:
            stats["skipped"] += 1
            continue

        url = link_el.text.strip()
        if not url.startswith(("http://", "https://")):
            if base_url:
                url = urljoin(base_url, url)
            else:
                stats["skipped"] += 1
                continue

        # Fetch the body. WP REST first where the site declares it
        # (body_source: wp-rest): content.rendered is the article
        # without theme chrome, and the API path is not the page that
        # challenges the CI address. The article page -- unified
        # Fetcher chain, or the legacy client for direct callers -- is
        # the fallback either way. fetch_attempts counts items that
        # needed a fetch, not individual requests.
        stats["fetch_attempts"] += 1
        if stamp is not None and stamp.get("state") == "refresh":
            reason = stamp.get("reason") or "ttl"
            key = f"refresh_{reason}"
            if key in stats:
                stats[key] += 1
        origin = config.site_origin or _origin_of(url)
        html: str | None = None
        article_html: str | None = None
        rest_featured: str | None = None
        from_rest = False
        if config.body_source == "wp-rest":
            stats["wp_rest_attempts"] += 1
            rest_url = _wp_rest_url(origin, url)
            if not rest_url:
                stats["wp_rest_miss_no_url"] += 1
            else:
                payload = await fetch_one(
                    rest_url, referer=origin, allow_playwright=False
                )
                if not payload:
                    stats["wp_rest_miss_fetch"] += 1
                else:
                    parsed = parse_wp_rest_body(payload, url)
                    if not parsed:
                        stats["wp_rest_miss_parse"] += 1
                    elif visible_text_length(parsed[0]) < MIN_BODY_TEXT:
                        stats["wp_rest_miss_short"] += 1
                    else:
                        article_html, rest_featured = parsed
                        from_rest = True
        if article_html is None:
            html = await fetch_one(url, referer=origin)
            if not html:
                stats["skipped"] += 1
                stats["fetch_failed"] += 1
                if _keep_carried_body(item, stats):
                    changed = True
                else:
                    _set_stamp(item, "fetch")
                    stats["kept_excerpt"] += 1
                continue
            # A bot-challenge page is a 200-OK response that is not
            # the article. MIN_BODY_TEXT cannot catch it: the
            # Cloudflare interstitial carries a spinner, keyframes and
            # several sentences, so it sails past the emptiness check
            # and overwrites a perfectly good RSS excerpt (hoinaru and
            # razvanbb served nothing but "One moment, please..." for
            # 15 items). The unified fetcher already rejects these in
            # its validator; this guards the legacy client path.
            if looks_like_challenge(html):
                stats["skipped"] += 1
                stats["challenge"] += 1
                if _keep_carried_body(item, stats):
                    changed = True
                else:
                    _set_stamp(item, "fetch")
                    stats["kept_excerpt"] += 1
                continue
            # Extract main content with ad removal
            article_html = extract_main_content(
                html,
                article_selectors=config.content_selectors or None,
                max_length=config.max_content_length,
            )
        stats["fetch_success"] += 1

        # Apply ad removal
        cleaned_html = remove_ads_and_boilerplate(
            article_html,
            extra_selectors=config.ad_selectors,
            aggressive=config.aggressive_mode,
        )

        # Truncate if still too long
        if len(cleaned_html) > config.max_content_length:
            cleaned_html = truncate_content(cleaned_html, config.max_content_length)

        # Remove placeholder SVGs
        cleaned_html = remove_placeholder_svgs(cleaned_html)

        # Lazy video placeholders (button + escaped iframe in a data
        # attribute) become the iframe itself; sanitiser sandboxes it.
        cleaned_html = unwrap_lazy_embeds(cleaned_html)

        # Apply the named removal modules. These target chrome that CSS
        # selectors cannot: comment sections, the Akismet notice, sponsor
        # blocks with hashed Tailwind classes, emoji images.
        if config.removals:
            cleaned_html = apply_modules(cleaned_html, config.removals)

        # Allowlist-sanitise before embedding: removal modules strip
        # <script>/<style>, but event handlers, javascript: URLs, srcdoc
        # and forms survived into the reader's innerHTML. This also strips
        # XML-illegal characters from the article body, which is how a
        # vertical tab in scraped text made a published feed unparseable.
        cleaned_html = absolutise_html_urls(cleaned_html, url)
        cleaned_html = sanitise_article_html(cleaned_html)

        # Cap again, after every transform rather than only before them, and this
        # time enforce it on the output rather than discarding the body.
        #
        # `remove_ads_and_boilerplate` and the removal modules both *add* bytes
        # as well as removing them, so a body already truncated to the cap can
        # end up back over it. The final gate used to require the body to be
        # under the cap as a condition of being published at all, so a body that
        # finished 21 bytes over lost everything: buletin-de-bucuresti was
        # measured at 50,021 bytes carrying 48,493 characters of article, and
        # all ten of its items shipped as their site excerpt. Nothing said the
        # cap was the reason -- the item looked like an extraction failure.
        #
        # `truncate_content` bounds the *visible text*; the gate was comparing
        # the *string length*, and markup is the difference between the two --
        # a text-bounded body came back at 50,005 bytes. So the bound has to be
        # applied to the output as well, and the only way to do that without
        # throwing the article away is to cut it.
        if len(cleaned_html) > config.max_content_length:
            cleaned_html = _cap_output(cleaned_html, config.max_content_length)

        # Build new description
        new_parts = []

        # Add featured image if configured
        if config.add_featured_image:
            featured_img = rest_featured or (
                extract_featured_image(html) if html else None
            )
            if featured_img and not body_contains_image(cleaned_html, featured_img):
                new_parts.append(_build_featured_image_tag(featured_img, url))

        # Length is no longer a gate: the body was capped immediately above, so
        # anything still over the limit has been truncated to it rather than
        # discarded. What remains is the question that actually matters -- is
        # there an article in here, or is this the page's chrome?
        if (
            cleaned_html
            and visible_text_length(cleaned_html) >= MIN_BODY_TEXT
            # A navigation is long. Length alone cannot tell a menu from an
            # article, and publishing one as the other is the defect this
            # catches; see is_chrome_only.
            and not is_chrome_only(cleaned_html)
        ):
            if config.replace_summary:
                new_parts.append(cleaned_html)
            else:
                # Prepend new content to old description
                desc_el = item.find("description")
                old_desc = desc_el.text.strip() if desc_el is not None and desc_el.text else ""
                if old_desc:
                    new_parts.insert(0, old_desc)
                new_parts.append(cleaned_html)

            # Sanitise the assembled description, not only the article body:
            # the featured-image tag and any retained excerpt are joined here,
            # and the reader renders the joined string.
            full_description = sanitise_article_html("".join(new_parts))
            if source_image and not _IMG_SRC_RE.search(full_description):
                # Sanitised again with the carried tag: the source URL
                # is third-party text interpolated into markup.
                full_description = sanitise_article_html(
                    _build_featured_image_tag(source_image, url) + full_description
                )
            # The cap binds the description the reader actually loads, which is
            # the assembled string, not `cleaned_html`. The featured image and
            # any retained excerpt are added after the body was capped, and
            # together they put it back over: buletin-de-bucuresti measured
            # 50,253 bytes against a 50,000 cap with a 253-byte featured image
            # on the front. Capping the body and then declaring the item
            # in-bounds measures the wrong string.
            if len(full_description) > config.max_content_length:
                full_description = _cap_output(full_description, config.max_content_length)

            # No "Read more at source" trailer, and no source link in the reader
            # panel either: the full body is already inline, and there is
            # deliberately nothing left to follow.

            # Update description elements
            desc_el = item.find("description")
            if desc_el is None:
                desc_el = ET.SubElement(item, "description")
            desc_el.text = full_description

            # Also update encoded content if present (for feeds that use it)
            encoded_el = item.find("{http://purl.org/rss/1.0/modules/content/}encoded")
            if encoded_el is not None:
                encoded_el.text = full_description

            # Preservation: a byline the source stated is never
            # overwritten by the article page's guess; extraction only
            # fills a missing one.
            creator = item.find(f"{{{DC_NS}}}creator")
            if creator is None or not (creator.text or "").strip():
                author = extract_author(html) if html else None
                if author:
                    if creator is None:
                        creator = ET.SubElement(item, f"{{{DC_NS}}}creator")
                    creator.text = author
            # The body-cache stamp: generation compares `source` against
            # the next run's source fingerprint to decide reuse. The
            # fingerprint itself was computed by generation (it saw the
            # excerpt; here description is already the summary), so it is
            # carried through untouched.
            _set_stamp(item, "cached", fetched=datetime.now(UTC))
            stats["enriched"] += 1
            if from_rest:
                # Counted here, after the gate: a REST body that parsed
                # but cleaned down to chrome never published, and
                # counting it as success hid exactly that failure.
                stats["wp_rest_success"] += 1
            changed = True
        else:
            # Nothing usable came back. Leave the feed's own description alone -
            # an excerpt written by the site is always better than an empty
            # document shell. See MIN_BODY_TEXT. Counted separately because
            # from a reader's side this is indistinguishable from a full
            # article: the item is a stub, and nothing else says so. A
            # carried refresh body is the exception: it is a full article,
            # so it stays and does not count as kept excerpt.
            stats["skipped"] += 1
            if from_rest:
                stats["wp_rest_miss_gate"] += 1
            if _keep_carried_body(item, stats):
                changed = True
            else:
                _set_stamp(item, "fetch")
                stats["kept_excerpt"] += 1
            if cleaned_html and is_chrome_only(cleaned_html):
                stats["chrome_only"] = stats.get("chrome_only", 0) + 1

    for item in channel.findall("item"):
        if finalise_item(item):
            changed = True
        # finalise stamps alt text/media after the cap was applied; re-cap
        # the body so the published item still respects it, then re-derive
        # the summary from the capped body.
        if _shrink_stale_description(item, config.max_content_length):
            finalise_item(item)
            changed = True

    if changed:
        try:
            # Validated, atomic write: an invalid result leaves the previous
            # feed in place instead of publishing XML no reader can parse.
            write_feed_tree(tree, path)
        except (ValueError, OSError) as exc:
            logger.warning("enrich.write_failed", path=str(path), error=str(exc)[:160])
            stats["errors"] += 1
            return False, stats

    return changed, stats

