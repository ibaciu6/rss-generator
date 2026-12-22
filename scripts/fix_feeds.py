#!/usr/bin/env python3
"""Post-process RSS feeds to fix common quality issues."""
from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import format_datetime
from html import escape, unescape
from pathlib import Path
from urllib.parse import unquote

from core.config import load_config, resolve_feed_files
from core.feed import (
    downscale_image_src,
    feed_xml_error,
    finalise_item,
    poster_style_for,
    sanitise_article_html,
    strip_xml_illegal_chars,
    write_feed_tree,
)
from core.profiles import ResolvedProfile
from scripts.enrichers.content_modules import compose_description, secondary_button_style
from scripts.enrichers.postprocess_steps import step_enabled

FEEDS_DIR = Path(__file__).resolve().parent.parent / "feeds"
SITES_CONFIG = Path(__file__).resolve().parent.parent / "config" / "sites.yaml"

NEXT_IMAGE_RE = re.compile(r'/_next/image\?url=([^&"\' >]+)')
STREAM_PREFIX_RE = re.compile(r'^\s*Stream\s+', re.IGNORECASE)
DUBLAT_IN_ROMANA_RE = re.compile(r'\s+dublat\s*în\s*română\s*$', re.IGNORECASE)

# Feeds whose titles carry a "Stream " prefix the reader should not see.
STREAM_PREFIX_FEEDS = {"hydrahd-movies.xml"}
YEAR_AT_END_RE = re.compile(r"\b(\d{4})\s*$")

def fix_next_image_url(url: str) -> str:
    m = NEXT_IMAGE_RE.search(url)
    if not m:
        return url
    encoded = m.group(1)
    decoded = unquote(encoded)
    decoded = unescape(decoded)
    return url.replace(m.group(0), decoded)

IMG_TAG_RE = re.compile(r'<img\s[^>]*>')
IMG_WIDTH_RE = re.compile(r'\s(width="[^"]*")')
IMG_SRC_RE = re.compile(r'\ssrc="[^"]*"')


def _site_maps() -> tuple[
    dict[str, ResolvedProfile],
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
    dict[str, str],
]:
    """Per-feed profile/removals/modules/steps, resolved once from config.

    Only feeds named in the config get an entry: an unknown file in
    ``feeds/`` keeps the historical defaults (poster-pinned, every
    postprocess step) rather than being guessed at.
    """
    try:
        config = load_config(SITES_CONFIG)
    except Exception:
        return {}, {}, {}, {}, {}
    profiles: dict[str, ResolvedProfile] = {}
    removals: dict[str, tuple[str, ...]] = {}
    modules: dict[str, tuple[str, ...]] = {}
    steps: dict[str, tuple[str, ...]] = {}
    display_names: dict[str, str] = {}
    for site in config.sites:
        profile = site.profile
        profiles[site.feed_file] = profile
        if site.removals:
            removals[site.feed_file] = tuple(site.removals)
        modules[site.feed_file] = profile.content_modules
        steps[site.feed_file] = profile.postprocess
        if site.display_name:
            display_names[site.feed_file] = site.display_name
    return profiles, removals, modules, steps, display_names


(
    FEED_PROFILES,
    FEED_REMOVALS,
    FEED_CONTENT_MODULES,
    FEED_POSTPROCESS,
    FEED_DISPLAY_NAMES,
) = _site_maps()


def strip_configured_chrome(desc: str, removals: tuple[str, ...]) -> str:
    """Re-apply a site's removal modules to a description already in the feed.

    Enrichment applies the modules as part of fetching the article page, so an
    item only gets cleaned on a run where its page was reachable. This pass is
    the safety net for anything that reached the feed another way. It needs no
    network: the description is already HTML, so the same modules apply
    directly.

    The modules only ever delete, so running one over an already-clean
    description is a no-op.
    """
    from scripts.enrichers.removal_modules import apply_modules  # local: keeps core import-light

    try:
        return apply_modules(desc, list(removals))
    except Exception as e:  # never let a cosmetic pass break the build
        print(f"  chrome strip failed: {e}")
        return desc

# Feed-specific label cleanup. The selectors in config/sites.yaml no longer emit
# these fields; the strip here is a safety net that also cleans feeds generated
# before that change, so it can be dropped once no such feeds remain.
# (uflix-episodes was removed from the config: both uflix.cc and uflix.to
# return 522 from CI and there is no feed left for it to clean.)
STRIP_FIELD_SETS = {
    "uindex-movies.xml": {"Uploaded", "Seeds", "Leechers"},
    "uindex-tv.xml": {"Uploaded", "Seeds", "Leechers"},
}

def strip_label_fields(desc: str, feed_name: str) -> str:
    """Drop the listed ``<strong>Label:</strong>`` fields (with any value) for a feed."""
    labels = STRIP_FIELD_SETS.get(feed_name)
    if not labels:
        return desc
    pattern = re.compile(
        r'<br/?>\s*<strong>(' + '|'.join(sorted(re.escape(label) for label in labels)) + r'):</strong>[^<]*(?=<br/?>|<a|$)'
    )
    return pattern.sub("", desc)

def _is_poster_feed(feed_name: str) -> bool:
    """Whether this feed's images should be pinned to the poster width.

    The profile decides (core/profiles.py ``poster_feed``): poster
    feeds show uniform cards, article illustrations keep their own
    sizing. An unknown feed name keeps the old pinned behaviour rather
    than silently switching to article sizing.
    """
    profile = FEED_PROFILES.get(feed_name)
    return True if profile is None else profile.poster_feed


def fix_poster_style(desc: str, feed_name: str = "") -> str:
    """Normalize <img> tags: poster sizing for poster feeds, plain scaling for articles.

    Every image still gets the src downscale, the border radius, lazy loading and
    `max-width: 100%` styling. The hard `width`/`width=` attribute is only forced
    on poster feeds; on an article feed it is left alone, because it was pinning
    illustrations to a size chosen for movie cards.
    """
    poster_feed = _is_poster_feed(feed_name)
    profile = FEED_PROFILES.get(feed_name)
    width = profile.poster_width if profile is not None else 300
    if poster_feed:
        poster_style = f'style="{poster_style_for(width)}" width="{width}" loading="lazy"'
    else:
        poster_style = (
            'style="width:auto;height:auto;max-width:100%;max-height:450px;'
            'object-fit:contain;display:block;border-radius:4px;" loading="lazy"'
        )

    def _replace(m):
        tag = m.group(0)
        # Backdrop/still banners are wide images, not posters: full column
        # width, no 300px pin, and the w780 source stays (downscaling to
        # poster width would blur the banner it exists to be).
        banner = 'class="feed-backdrop"' in tag or 'class="feed-episode-still"' in tag
        # Downscale the source URL so readers fetch small poster bytes, not the
        # full-resolution originals the sources stamp into descriptions.
        src_m = IMG_SRC_RE.search(tag)
        if src_m and not banner:
            old_src = src_m.group(0)[6:-1]
            new_src = downscale_image_src(old_src, width)
            tag = tag.replace(src_m.group(0), f' src="{new_src}"')
        # Remove any existing style attribute
        tag = re.sub(r'\sstyle="[^"]*"', '', tag)
        if poster_feed or banner:
            # Only posters are re-pinned to a fixed width; an article feed keeps
            # whatever width the site chose, minus the attribute we just set.
            tag = IMG_WIDTH_RE.sub('', tag)
        tag = re.sub(r'\sloading="[^"]*"', '', tag)
        # Insert our standard style before the closing >.
        #
        # rstrip before appending: `tag[:-2]` removes "/>" but leaves the space
        # in front of it, and poster_style already starts with a space, so each
        # pass added one more and every <img> in the feed grew a byte per run.
        # fix_feeds re-runs on every deploy, so this compounded silently.
        chosen_style = (
            'style="width:100%;max-width:780px;height:auto;display:block;'
            'border-radius:4px;" loading="lazy"'
            if banner
            else poster_style
        )
        tag = tag.rstrip()
        closing = " />" if tag.endswith("/>") else ">"
        tag = tag[: -len(closing.strip())].rstrip() + f" {chosen_style}{closing}"
        return tag
    return IMG_TAG_RE.sub(_replace, desc)

def fix_search_links(desc: str, title: str) -> str:
    """Add a missing title year to YouTube trailer and IMDb search links."""
    m = YEAR_IN_TITLE_RE.search(title)
    if not m:
        return desc
    year = m.group(1)
    year_enc = f"%20({year})"

    def append_year(match: re.Match[str]) -> str:
        query = match.group("query")
        # The query may already include the year in a readable or encoded form.
        decoded_query = unescape(unquote(query)).replace("+", " ")
        if re.search(rf"\b{year}\b", decoded_query):
            return match.group(0)
        return match.group("prefix") + query + year_enc + match.group("suffix")

    desc = re.sub(
        r"(?P<prefix>search_query=)(?P<query>[^+&\"']+)(?P<suffix>\+preview|&)",
        append_year,
        desc,
    )
    desc = re.sub(
        r"(?P<prefix>q=)(?P<query>[^&\"']+)(?P<suffix>&amp;?s=tt)",
        append_year,
        desc,
    )
    return desc

def dedupe_search_links(desc: str) -> str:
    """Collapse a repeated Trailer or IMDb anchor to a single one.

    The Romanian cinema sites write their own Trailer and IMDb anchors in the
    XPath ``description_selector``. The streaming enricher then wrote a second
    pair in front of them, because the guard that decided whether a link was
    already there recognised only the exact spelling it emits
    (``imdb.com/find?``) and the sites write ``imdb.com/find/?q=...&ttype=ft``.
    57 items across the 9 cinema feeds shipped with both pairs -- the "trailer
    and IMDb links twice" report.

    The enricher no longer adds a second pair, but this stage is still needed:
    an item whose own description already carries both pairs still ships with
    the duplicate, so the repair runs within the same pass.

    The first occurrence is kept, which is the enricher's: it sits directly under
    the poster with the other generated links, and its query is built from the
    TMDb title that was matched against the feed's own. The ``<br>`` before a
    dropped anchor goes with it, so removing a duplicate never leaves a double
    line break behind.
    """
    for label in ("Trailer", "IMDb"):
        pattern = re.compile(
            r'(?:<br\s*/?>\s*)?(<a\s[^>]*>\s*<b[^>]*>\s*'
            + label
            + r'\s*</b>\s*</a>)',
            re.IGNORECASE,
        )
        seen = False

        def keep_first(match: re.Match[str]) -> str:
            nonlocal seen
            if not seen:
                seen = True
                return match.group(0)
            return ""

        desc = pattern.sub(keep_first, desc or "")
    return desc


# An EpGuides anchor whose href was built by turning the item title's spaces into
# "+": EpGuides pages are space-free CamelCase slugs, so that link opens a 404.
_FABRICATED_EPGUIDES_HREF_RE = re.compile(
    r'https?://(?:www\.)?epguides\.com/[^"]*\+', re.IGNORECASE
)
_EPGUIDES_ANCHOR_RE = re.compile(
    r'(?:<br\s*/?>\s*)?<a\s[^>]*>\s*<b[^>]*>\s*EpGuides\s*</b>\s*</a>',
    re.IGNORECASE,
)


def dedupe_epguides_links(desc: str) -> str:
    """Leave one EpGuides anchor, and only ever the one that resolves.

    The streaming enricher used to write a EpGuides link guessed from the title
    next to the link built from the resolved slug, so every TV item shipped with
    two -- one of them a 404. The guess is gone from the enricher, but items
    published while it was in use still carry both, and a re-run adds nothing
    (the slug link is already there), so the repair happens here.

    Unlike ``dedupe_search_links`` the keeper is decided by the href, not by
    position: the fabricated link can come first. Re-application is a no-op --
    one canonical anchor stays one canonical anchor.
    """
    seen = False

    def keep_canonical(match: re.Match[str]) -> str:
        nonlocal seen
        if seen or _FABRICATED_EPGUIDES_HREF_RE.search(match.group(0)):
            return ""
        seen = True
        return match.group(0)

    return _EPGUIDES_ANCHOR_RE.sub(keep_canonical, desc or "")


# TMDB poster URLs are `<base>/t/p/<size>/<file>`. A selector that dropped the
# slash between size and file (`.../t/p/w500abc.jpg`) shipped a URL that 404s,
# so the reader showed a broken image. bingebang's page is not always reachable
# from CI, and a bad URL that reached a feed would otherwise ship as-is, so
# repair it here rather than wait for the next successful fetch.
BROKEN_TMDB_SRC_RE = re.compile(
    r"(https?://image\.tmdb\.org/t/p/(?:w\d{2,4}|h\d{2,4}|original))(?![0-9])(?=[A-Za-z0-9])"
)


def fix_poster_url(desc: str) -> str:
    """Re-insert the `/` a selector dropped between the TMDB size and the file."""
    return BROKEN_TMDB_SRC_RE.sub(r"\1/", desc or "")


# A site's article extractor can leave the separator that sat between footer
# links behind once the links themselves are removed: computerblog's post ends
# `</div>\n\n | \n\n`, so every item closed with a stray " | ". The dangling
# separator is never content, so drop a run of separators at the very end.
TRAILING_SEPARATOR_RE = re.compile(r"(?:[ \t\n\r]*[|·•])+[ \t\n\r]*$")


def strip_trailing_separators(desc: str) -> str:
    return TRAILING_SEPARATOR_RE.sub("", desc).rstrip()


# Torrent feeds can publish the magnet URI as the item's own <link> instead of a
# page (showRSS's personal feed, fetched with `magnets=true`). The item title is
# then the only anchor the reader has, and it looks like any other article link:
# nothing says "this starts the download", and the magnet itself -- the one
# string the reader's torrent client needs -- is never shown.
MAGNET_LINK_RE = re.compile(r"^\s*magnet:", re.IGNORECASE)
# Quoted or bare: an unquoted `href=magnet:…` is valid HTML and must count as the
# feed's own magnet link, or the button would be added a second time beside it.
DESC_MAGNET_RE = re.compile(r"""href\s*=\s*["']?\s*magnet:""", re.IGNORECASE)
MAGNET_LABEL = "Magnet"


def fix_magnet_download_link(desc: str, link: str) -> str:
    """Add a Download anchor for an item whose own link is a magnet URI.

    The anchor goes directly under the poster, so the description opens with a
    labelled button instead of a bare ``magnet:…`` string, and it stays a normal
    anchor: the reader (or any other RSS client) hands the URI to the torrent
    client the system registered.

    Idempotent, which is what lets the fixed-point loop in ``process_feed``
    converge: an item whose description already carries a magnet href is left
    alone, so a feed that writes its own magnet link never gets a second one.
    The link is only ever read from ``<link>``, never sniffed out of prose: a
    magnet mentioned in the body text is not the item's download.

    The URI is HTML-escaped into the fragment (``&`` becomes ``&amp;``), like
    every other anchor the pipeline generates: the description is HTML, not XML,
    and a reader decodes ``&amp;`` back to ``&`` before handing it to the client.

    Only a description that already exists is rewritten: an item with a magnet
    link and no description has nothing to put the button in, and inventing one
    would be fabricating content for a feed that never had any.
    """
    if not desc or not link or not MAGNET_LINK_RE.match(link):
        return desc
    if DESC_MAGNET_RE.search(desc):
        return desc
    # The description is an HTML fragment, so the URI goes in HTML-escaped: `&`
    # as `&amp;`, exactly as the enricher writes its own anchors. ElementTree
    # escapes the fragment again when it writes the XML, and a reader decodes
    # both layers back to the original URI. Escaping is also what keeps a quote
    # in a malformed magnet from closing the attribute and injecting markup --
    # the URI is data, not code.
    href = escape(link, quote=True)
    # Same small-button style the composer gives the secondary row, so the
    # anchor already reads as a button on feeds whose modules never claim it.
    anchor = (
        f'<a href="{href}" target="_blank" rel="noopener noreferrer" '
        f'style="{secondary_button_style("magnet")}">'
        f'<b>{MAGNET_LABEL}</b></a>'
    )
    # Under the poster when there is one -- the composer leaves the poster at the
    # head of an enabled poster module -- so this slot survives the layout pass
    # around it.
    img_m = IMG_TAG_RE.search(desc)
    if img_m:
        end = img_m.end()
        # The poster may be wrapped in the player link; the button goes
        # after the wrap, not inside the anchor.
        if desc[end:end + 4].lower() == "</a>":
            end += 4
        return desc[:end] + "<br>" + anchor + desc[end:]
    return anchor + "<br>" + desc


def fix_description_html(
    desc: str,
    feed_name: str,
    pub_date: str | None = None,
    *,
    steps: tuple[str, ...] | None = None,
) -> str:
    """One pass of the description repairs this feed enables.

    ``steps`` overrides the feed's configured list (``None`` reads it from the
    config, and an unknown feed runs every step). ``()`` disables the pass
    entirely, which is what a feed whose descriptions already ship canonical
    uses to keep the stage a no-op -- and what the analyzer measures.
    """
    enabled = FEED_POSTPROCESS.get(feed_name) if steps is None else steps

    if step_enabled(enabled, "images"):
        desc = fix_poster_url(desc)
        desc = fix_next_image_url(desc)
        desc = fix_poster_style(desc, feed_name)
    if step_enabled(enabled, "labels"):
        desc = strip_label_fields(desc, feed_name)
    if step_enabled(enabled, "links"):
        desc = dedupe_search_links(desc)
        desc = dedupe_epguides_links(desc)
    if step_enabled(enabled, "layout"):
        # One placement pass for every feed that enables a module: it claims the
        # poster, the air date and the generated links back from wherever the
        # source put them and lays them out in the feed's canonical order. A feed
        # with no modules (`content_modules: []`, article feeds by default) is
        # untouched, so its illustrations and the site's own links stay in the
        # prose.
        desc = compose_description(
            desc, FEED_CONTENT_MODULES.get(feed_name), pub_date=pub_date
        )
    if step_enabled(enabled, "separators"):
        desc = strip_trailing_separators(desc)
    return desc


def apply_description_passes(
    text: str,
    feed_name: str,
    *,
    title: str = "",
    link: str = "",
    pub_date: str | None = None,
    steps: tuple[str, ...] | None = None,
) -> str:
    """Run the enabled description repairs on one item to a fixed point.

    The passes are each idempotent alone but not in sequence: the chrome pass
    removes markup, which changes what the poster and link passes see next, so a
    single pass left a feed that moved again on the following run. Bounded
    because a genuine non-convergence must not hang the build.
    """
    enabled = FEED_POSTPROCESS.get(feed_name) if steps is None else steps
    removals = FEED_REMOVALS.get(feed_name)

    for _ in range(MAX_PASSES):
        nxt = fix_description_html(text, feed_name, pub_date, steps=enabled)
        if step_enabled(enabled, "links"):
            nxt = fix_search_links(nxt, title)
        if removals and step_enabled(enabled, "chrome"):
            nxt = strip_configured_chrome(nxt, removals)
        # Last: the anchor is placed against the layout the passes above just
        # settled, and it is what the next iteration's convergence check sees as
        # "already done".
        if step_enabled(enabled, "magnet"):
            nxt = fix_magnet_download_link(nxt, link)
        if nxt == text:
            break
        text = nxt
    return text


# Kinds whose titles carry a release year worth normalising. Article
# titles must never gain one: the year at the end of a headline is prose
# ("…support until at least 2035", "…lurking since 2002", "Top 10 …
# 12/14/2026"), and wrapping/appending it mangled 233/501 article items
# in the 2026-12-19 audit -- the most visible defect in list view.
# GUIDs are links, not titles, so gating this reshuffles nothing.
_TITLE_YEAR_KINDS = frozenset({"movie", "series", "release"})


def _title_year_allowed(feed_name: str) -> bool:
    profile = FEED_PROFILES.get(feed_name)
    # An unknown feed keeps the historical behaviour, as elsewhere in
    # this stage; every configured article feed is gated by its kind.
    return profile is None or profile.kind in _TITLE_YEAR_KINDS


def fix_title(
    title: str,
    feed_name: str,
    link: str = "",
    *,
    steps: tuple[str, ...] | None = None,
) -> str:
    """Apply the enabled title repairs to one item title."""
    enabled = FEED_POSTPROCESS.get(feed_name) if steps is None else steps
    if not step_enabled(enabled, "titles"):
        return title

    t = title
    if feed_name in STREAM_PREFIX_FEEDS:
        t = STREAM_PREFIX_RE.sub("", t).strip()
    if not _title_year_allowed(feed_name):
        return t
    t = fix_title_year(t)
    return add_year_from_url(t, link)

def fix_title_year(title: str) -> str:
    m = YEAR_AT_END_RE.search(title)
    if m and f"({m.group(1)})" not in title:
        title = YEAR_AT_END_RE.sub(f"({m.group(1)})", title)
    return title

def add_year_from_url(title: str, link: str) -> str:
    if "(" in title and ")" in title:
        return title
    for pat in [r'-(\d{4})-', r'-(\d{4})/', r'/(\d{4})/', r'-(\d{4})$', r'/(\d{4})$']:
        m = re.search(pat, link)
        if m:
            year = m.group(1)
            if 1900 <= int(year) <= 2099:
                return f"{title} ({year})"
    return title

YEAR_IN_TITLE_RE = re.compile(r'\((\d{4})\)')


DC_CREATOR_TAG = "{http://purl.org/dc/elements/1.1/}creator"


def clean_item_author(item: ET.Element, feed_name: str) -> bool:
    """Drop placeholder/site-name bylines; humanise username bylines.

    The parser vets new items (scraper.parser.clean_author), but a
    kept-last-good feed can carry "Author" (apador/hackingpassion) or
    the site's own name as author (thehackernews "The Hacker News" on
    30/30) forever. The site name is not a byline -- the channel title
    already says it. Returns True when the item changed.
    """
    from scraper.parser import clean_author

    changed = False
    display = (FEED_DISPLAY_NAMES.get(feed_name) or "").strip().lower()
    for element in list(item.findall(DC_CREATOR_TAG)):
        raw = (element.text or "").strip()
        cleaned = clean_author(raw)
        if cleaned is not None and display and cleaned.lower() == display:
            # The site's name as author is junk ("The Hacker News",
            # a bare blog handle) -- unless it is person-shaped, when
            # the blog is named for its author ("Gabriel Ursan",
            # "Printesa Urbana") and the byline is real.
            words = cleaned.split()
            person_shaped = len(words) == 2 and all(
                word[:1].isupper() for word in words
            )
            if not person_shaped:
                cleaned = None
        if cleaned is None:
            item.remove(element)
            changed = True
        elif cleaned != raw:
            element.text = cleaned
            changed = True
    return changed


def prune_categories(item: ET.Element, feed_name: str) -> bool:
    """Cap an item's published categories; True when any were dropped.

    Generation already publishes section + a few real categories and
    the streaming enricher caps genres, so this is the safety net for
    a kept-last-good feed written before the cap (or by a stage that
    re-added terms): eleven tag-categories must not ship forever just
    because generation is failing. Article items keep section + 3;
    streaming items keep room for source terms + 3 genres + season.
    First occurrence wins, matching publication order (section first).
    """
    profile = FEED_PROFILES.get(feed_name)
    limit = 4 if profile is not None and profile.kind == "article" else 7
    seen: set[str] = set()
    kept = 0
    changed = False
    for el in list(item.findall("category")):
        term = (el.text or "").strip()
        if not term or term.lower() in seen or kept >= limit:
            item.remove(el)
            changed = True
            continue
        seen.add(term.lower())
        kept += 1
        if el.text != term:
            el.text = term
            changed = True
    return changed



# How many times the description stages may be re-run on one item before the
# result is written. Three is above the two the real feeds need; the cap exists
# so a stage that never settles fails loudly-ish instead of looping forever.
MAX_PASSES = 4


def process_feed(path: Path) -> bool:
    """Fix one feed in place; True when the file changed."""
    changed, _error = _process_feed(path)
    return changed


def _process_feed(path: Path) -> tuple[bool, str | None]:
    """Fix one feed; returns (changed, error).

    ``error`` is set when the feed is still not valid XML after the repair
    attempt below, which is what makes the stage usable as a publish gate:
    ``main`` exits non-zero rather than letting an unparseable feed ship.
    """
    repaired = False
    try:
        tree = ET.parse(path)
    except ET.ParseError as e:
        # The known cause is XML-1.0-illegal characters from scraped article
        # text (a vertical tab made the published Rapid7 feed unparseable).
        # They are illegal everywhere in the document, so replacing them in
        # the raw text and re-parsing is a safe repair; anything still
        # unparseable after that is a real defect and is reported, with the
        # file left exactly as it was.
        try:
            raw = path.read_bytes().decode("utf-8")
            tree = ET.ElementTree(ET.fromstring(strip_xml_illegal_chars(raw)))
            repaired = True
            print(f"  Repaired invalid XML in {path.name}: {e}")
        except (OSError, UnicodeDecodeError, ET.ParseError) as repair_error:
            print(f"  Parse error in {path.name}: {e} (repair failed: {repair_error})")
            return False, str(e)

    root = tree.getroot()
    channel = root.find("channel")
    if channel is None:
        return False, "no channel element"

    feed_name = path.name
    changed = repaired

    for item in channel.findall("item"):
        title_el = item.find("title")
        link_el = item.find("link")
        # Read the item's own link once: the title pass needs it for
        # `add_year_from_url` and the description pass below needs it to know
        # whether this item *is* a magnet download (see fix_magnet_download_link).
        link = link_el.text if link_el is not None and link_el.text else ""

        current_title = ""
        if title_el is not None and title_el.text:
            old = title_el.text
            t = strip_xml_illegal_chars(fix_title(old, feed_name, link))
            title_el.text = t
            current_title = title_el.text
            if title_el.text != old:
                changed = True

        # Collapse duplicate description elements before processing them.
        #
        # The streaming enricher's "create one" fallback named a <description>
        # on each of its two loop iterations, so an item carrying neither
        # `description` nor `content:encoded` -- native RSS/Atom feeds like
        # Reddit -- ended up with two. Only the first was ever reached, because
        # `item.find()` returns one, so the duplicate kept its raw
        # full-resolution poster while the first was downscaled and styled.
        # Readers disagree about which description to render, and the poster
        # size differed per item: exactly the "inconsistent poster sizes"
        # symptom. Keep the fullest and drop the rest; `max` keeps the first of
        # any tie. Still needed after the enricher is fixed, because an item can
        # still carry both pairs in the one description.
        for tag in ("description", "{http://purl.org/rss/1.0/modules/content/}encoded"):
            found = item.findall(tag)
            if len(found) > 1:
                keep = max(found, key=lambda el: len(el.text or ""))
                for extra in found:
                    if extra is not keep:
                        item.remove(extra)
                changed = True

        # The body lives in content:encoded; description is its plain
        # summary and is re-derived by finalise_item below. Running the
        # HTML passes over the summary would re-inject poster/links into it.
        body_el = item.find("{http://purl.org/rss/1.0/modules/content/}encoded")
        if body_el is None or not body_el.text:
            body_el = item.find("description")
        for el in [body_el]:
            if el is not None and el.text:
                old = el.text
                # Run the enabled repairs to a fixed point before writing.
                # Unconditional, and not a postprocess step a site can opt
                # out of: this stage is the safety net for any description
                # that reached the feed without passing through enrichment
                # sanitisation, and the reader renders it with innerHTML.
                # Sanitise first, then let the passes settle: sanitising
                # after them re-serialises through BeautifulSoup (attribute
                # order changes), which the poster-style pass then moves
                # again on the next run -- two runs to converge instead of
                # one. The passes themselves only generate safe markup
                # (poster styles, escaped magnet anchors, link repairs).
                # Clean HTML is returned byte for byte, so the fixed-point
                # property of the passes is preserved.
                text = apply_description_passes(
                    sanitise_article_html(old),
                    feed_name,
                    title=current_title,
                    link=link,
                    # pubDate is first-seen, not the air date; the air-date
                    # paragraph is written from the scraped/TMDb date by
                    # generation/enrichment, never rebuilt from pubDate.
                    pub_date=None,
                )
                el.text = text
                if el.text != old:
                    changed = True
        if prune_categories(item, feed_name):
            changed = True
        if clean_item_author(item, feed_name):
            changed = True
        if finalise_item(item):
            changed = True
        # Generation stamps first-seen pubDates; a kept-last-good feed from
        # before that (or a native feed) can still be dateless. Stamp it
        # once here -- the next generation reads it back as first-seen, so
        # it stays stable instead of refreshing hourly.
        if not (item.findtext("pubDate") or "").strip():
            pub_el = item.find("pubDate")
            if pub_el is None:
                pub_el = ET.SubElement(item, "pubDate")
            pub_el.text = format_datetime(datetime.now(UTC))
            changed = True

    if changed:
        try:
            # Validated, atomic write: never replace a parseable feed with
            # one that is not.
            write_feed_tree(tree, path)
        except (ValueError, OSError) as e:
            print(f"  Write failed for {feed_name}: {e}")
            return False, str(e)
        print(f"  Fixed: {feed_name}")
        return True, None
    return False, feed_xml_error(path)

def main(argv: list[str] | None = None) -> int:
    """Post-process feeds, optionally restricted to specific sites.

    Args:
        argv: CLI arguments. ``--site NAME`` restricts the run to those feeds
            (repeatable, accepts a site name or a ``.xml`` filename). Omit it to
            process every feed in ``feeds/``.

    Returns:
        Process exit code: 0 on success, 1 if a requested site matched nothing.
    """
    parser = argparse.ArgumentParser(
        prog="fix_feeds",
        description="Post-process RSS feeds: year format, poster styling, link fixes.",
    )
    parser.add_argument(
        "--site",
        dest="sites",
        action="append",
        metavar="NAME",
        help=(
            "Only fix this feed (matches the site `name` or the feed_file, with or "
            "without .xml). Repeatable. Defaults to every feed in feeds/."
        ),
    )
    # argv or [] rather than argv: a programmatic main() call must never pick up
    # the *process* arguments, which is what argparse's None default would do.
    args = parser.parse_args(argv or [])

    # This script already loads sites.yaml for the per-category poster width, so
    # reuse that config to resolve --site instead of parsing the XML filenames.
    config = load_config(SITES_CONFIG)
    wanted, unmatched = resolve_feed_files(config, args.sites)
    for name in unmatched:
        print(f"ERROR unknown site: {name}", file=sys.stderr)
    if args.sites and not wanted:
        return 1

    disabled_files = {site.feed_file for site in config.sites if not site.enabled}
    if args.sites and wanted & disabled_files:
        for feed_file in sorted(wanted & disabled_files):
            print(f"ERROR site is disabled in config: {feed_file}", file=sys.stderr)
        return 1
    # Disabled sites are not post-processed in a full sweep either:
    # their stale file is removed by the publish orphan sweep.
    xml_files = [
        p for p in sorted(FEEDS_DIR.glob("*.xml"))
        if (not args.sites or p.name in wanted) and p.name not in disabled_files
    ]
    if args.sites:
        missing = sorted(wanted - {p.name for p in xml_files})
        for feed_file in missing:
            print(f"ERROR no such feed file: {FEEDS_DIR / feed_file} (run generate for it first)", file=sys.stderr)
        if missing:
            return 1

    print(f"Processing {len(xml_files)} feeds in {FEEDS_DIR}...")
    fixed = 0
    invalid: list[str] = []
    for path in xml_files:
        changed, error = _process_feed(path)
        if changed:
            fixed += 1
        if error is not None:
            invalid.append(path.name)
    print(f"Fixed {fixed}/{len(xml_files)} feeds.")
    if invalid:
        # The publish gate: a feed that is still not valid XML after repair
        # must fail the stage loudly instead of shipping to readers.
        print(
            f"ERROR {len(invalid)} feed(s) still not valid XML: "
            + ", ".join(invalid),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
