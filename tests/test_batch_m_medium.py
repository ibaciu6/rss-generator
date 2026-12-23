"""Batch M of the 2026-12-19 feed-items audit (medium).

#3 Register paragraphs + author + drop ®, #8 og:image thumbnail
fallback, #9 author extraction/placeholder drop, #5 empty-body
fallback. GUIDs untouched throughout.
"""
from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from bs4 import BeautifulSoup

from core.feed import finalise_item, generate_rss, sanitise_article_html
from scraper.parser import ParsedItem, Parser, clean_author
from scripts.enrichers.article_enricher import (
    ArticleEnrichConfig,
    enrich_article_feed,
    extract_author,
)
from scripts.enrichers.removal_modules import apply_modules
from scripts.fix_feeds import clean_item_author

ENC = "{http://purl.org/rss/1.0/modules/content/}encoded"
DC = "{http://purl.org/dc/elements/1.1/}creator"
MEDIA = "{http://search.yahoo.com/mrss/}"


def _item(body: str, title: str = "Some Title Here",
          link: str = "https://x.ro/a", extra: str = "") -> ET.Element:
    return ET.fromstring(
        f"<item><title>{title}</title><link>{link}</link>{extra}"
        f"<description>{title}</description>"
        f'<content:encoded xmlns:content='
        f'"http://purl.org/rss/1.0/modules/content/">'
        f"<![CDATA[{body}]]></content:encoded></item>"
    )


# ---- #3: Register paragraphs ----------------------------------------------


def test_text_paragraphs_splits_wall_and_drops_registered_mark():
    sentences = " ".join(
        f"Sentence number {i} carries a reasonable amount of prose "
        f"for the reader to follow along with here."
        for i in range(12)
    )
    html = f'<img src="https://image.theregister.com/x.jpg"/>{sentences} ®'
    out = apply_modules(html, ["text-paragraphs"])
    soup = BeautifulSoup(out, "html.parser")
    assert len(soup.find_all("p")) >= 3
    assert len(soup.find_all("img")) == 1
    assert "®" not in soup.get_text()
    # Every word ships, in order -- layout repair, not an edit.
    assert soup.get_text(" ", strip=True).split() == sentences.split()
    assert apply_modules(out, ["text-paragraphs"]) == out


def test_text_paragraphs_leaves_structured_and_short_bodies_alone():
    structured = "<p>One.</p><p>Two.</p>"
    assert apply_modules(structured, ["text-paragraphs"]) == structured
    short = "Just a short plain-text note. Nothing more here."
    assert apply_modules(short, ["text-paragraphs"]) == short
    # Abbreviations and decimals are not sentence boundaries.
    text = " ".join(
        ["Dr. Smith said the value rose 3.5 percent, e.g. in June."] * 10
    )
    out = apply_modules(text, ["text-paragraphs"])
    assert "Dr. Smith said the value rose 3.5 percent, e.g. in June." in (
        BeautifulSoup(out, "html.parser").get_text(" ", strip=True)
    )


# ---- #9: author extraction / placeholder drop ------------------------------


def test_clean_author_placeholders_and_usernames():
    assert clean_author("Author") is None
    assert clean_author("admin") is None
    assert clean_author("BrianKrebs") == "Brian Krebs"
    assert clean_author("daniel.tomoni") == "Daniel Tomoni"
    assert clean_author("CyberNewswire") == "CyberNewswire"  # brand, not login
    assert clean_author("hoinaru") == "hoinaru"  # handle kept, not invented
    assert clean_author("Arthur Kay") == "Arthur Kay"


def test_parser_author_fallback_tags():
    rss = """<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
    <channel><item><title>T</title><link>https://x.ro/a</link>
    <itunes:author>Ion Pop</itunes:author>
    <description>Body text here.</description></item></channel></rss>"""
    items = Parser().parse_rss_items(rss)
    assert items[0].author == "Ion Pop"


def test_extract_author_sources():
    assert extract_author('<meta name="author" content="Ion Pop">') == "Ion Pop"
    assert extract_author(
        '<meta property="article:author" content="https://x.ro/autor/ion">'
    ) is None
    assert extract_author(
        '<script type="application/ld+json">'
        '{"@graph":[{"author":[{"@type":"Person","name":"Ana Maria"}]}]}'
        "</script>"
    ) == "Ana Maria"
    assert extract_author('<a rel="author" href="/a">By Elena Ionescu</a>') == (
        "Elena Ionescu"
    )
    assert extract_author(
        '<div class="author-name">Author</div>'
        '<div class="byline-author">Real Name</div>'
    ) == "Real Name"
    assert extract_author('<meta name="twitter:creator" content="@handle">') is None


def test_fix_stage_drops_placeholder_and_site_name_bylines():
    def author_of(feed: str, author: str):
        item = ET.fromstring(
            f'<item><dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"{author}</dc:creator></item>"
        )
        clean_item_author(item, feed)
        element = item.find(DC)
        return element.text if element is not None else None

    assert author_of("thehackernews.xml", "The Hacker News") is None
    assert author_of("hackingpassion.xml", "Author") is None
    assert author_of("krebs-on-security.xml", "BrianKrebs") == "Brian Krebs"
    # Blog named for its author: the byline is real.
    assert author_of("gabriel-ursan.xml", "Gabriel Ursan") == "Gabriel Ursan"
    assert author_of("ghacks.xml", "Arthur Kay") == "Arthur Kay"


# ---- #8: og:image thumbnail fallback ---------------------------------------


def test_finalise_uses_declared_media_and_enclosure():
    item = _item(
        "<p>Real prose that is easily long enough to be an article.</p>",
        extra='<enclosure url="https://x.ro/enc.jpg" type="image/jpeg"/>',
    )
    finalise_item(item)
    thumb = item.find(f"{MEDIA}thumbnail")
    assert thumb is not None and thumb.get("url") == "https://x.ro/enc.jpg"
    assert not finalise_item(item)  # idempotent


def _write_feed(path: Path, items_xml: str) -> None:
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:content='
        '"http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:media="http://search.yahoo.com/mrss/">'
        f"<channel><title>F</title><link>https://x.ro/</link>"
        f"{items_xml}</channel></rss>",
        encoding="utf-8",
    )


class _FakeFetcher:
    def __init__(self, html: str):
        self.html = html
        self.calls: list[str] = []

    async def fetch(self, url, *, method, referer, allow_playwright):
        self.calls.append(url)
        return self.html, "http"


def test_meta_fallback_fills_syndicated_image_and_author(tmp_path):
    feed = tmp_path / "feed.xml"
    _write_feed(feed, (
        "<item><title>Story</title><link>https://x.ro/a</link>"
        "<guid>https://x.ro/a</guid><description>Summary.</description>"
        "<content:encoded><![CDATA[<p>Full syndicated text with no "
        "image and no byline at all in it.</p>]]></content:encoded></item>"
        "<item><title>Complete</title><link>https://x.ro/b</link>"
        "<guid>https://x.ro/b</guid><description>Summary.</description>"
        "<dc:creator>Ana Maria</dc:creator>"
        "<content:encoded><![CDATA[<p>Text.</p>"
        '<img src="https://x.ro/b.jpg"/>]]></content:encoded></item>'
    ))
    fetcher = _FakeFetcher(
        '<html><head><meta property="og:image" '
        'content="https://x.ro/og.jpg">'
        '<meta name="author" content="Ion Pop"></head>'
        "<body>page</body></html>"
    )
    config = ArticleEnrichConfig(
        body_mode="syndicated", article_fetcher=fetcher
    )
    changed, stats = asyncio.run(enrich_article_feed(feed, config=config))
    assert changed
    assert stats["meta_attempts"] == 1  # complete item never fetched
    assert stats["meta_filled"] == 1
    root = ET.parse(feed).getroot()
    first = root.findall(".//item")[0]
    thumb = first.find(f"{MEDIA}thumbnail")
    assert thumb is not None and thumb.get("url") == "https://x.ro/og.jpg"
    assert first.findtext(DC) == "Ion Pop"
    # Body untouched by the meta fetch.
    assert "Full syndicated text" in (first.findtext(ENC) or "")


def test_meta_fallback_opt_out_and_budget(tmp_path):
    feed = tmp_path / "feed.xml"
    _write_feed(feed, (
        "<item><title>Story</title><link>https://x.ro/a</link>"
        "<guid>https://x.ro/a</guid><description>S.</description>"
        "<content:encoded><![CDATA[<p>Text without image.</p>]]>"
        "</content:encoded></item>"
    ))
    fetcher = _FakeFetcher('<meta property="og:image" content="https://x.ro/o.jpg">')
    config = ArticleEnrichConfig(
        body_mode="syndicated", article_fetcher=fetcher, meta_fallback=False
    )
    _changed, stats = asyncio.run(enrich_article_feed(feed, config=config))
    assert stats["meta_attempts"] == 0
    assert fetcher.calls == []


def test_generation_carries_thumbnail_forward(tmp_path):
    out = tmp_path / "feed.xml"
    _write_feed(out, (
        "<item><title>Story</title><link>https://x.ro/a</link>"
        "<guid>https://x.ro/a</guid>"
        "<pubDate>Sat, 19 Dec 2026 10:00:00 GMT</pubDate>"
        "<description>Summary.</description>"
        '<media:thumbnail url="https://x.ro/og.jpg"/>'
        "<content:encoded><![CDATA[<p>Full text, still no image in "
        "the body itself at all.</p>]]></content:encoded></item>"
    ))
    generate_rss(
        [ParsedItem(
            title="Story", link="https://x.ro/a",
            description="<p>Full text, still no image in the body "
                        "itself at all.</p>",
            pub_date=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
        )],
        "Feed", "https://x.ro/", "cyber", out, body_mode="syndicated",
    )
    item = ET.parse(out).getroot().find(".//item")
    thumb = item.find(f"{MEDIA}thumbnail")
    assert thumb is not None and thumb.get("url") == "https://x.ro/og.jpg"


# ---- #5: empty-body fallback ------------------------------------------------


def test_finalise_empty_body_fallback():
    for body in (
        '<img src="https://x.ro/a.jpg"/>',
        '<img src="https://x.ro/a.jpg"/><p class="feed-links">'
        '<a href="https://y.ro">Trailer</a> · '
        '<a href="https://z.ro">IMDb</a></p>',
        "",
    ):
        item = _item(body)
        finalise_item(item)
        assert 'class="feed-fallback"' in (item.findtext(ENC) or "")
        assert "Read at the source" in (item.findtext("description") or "")
        assert not finalise_item(item)  # idempotent
    # Real prose, however short, is not replaced.
    item = _item("<p>A short but real excerpt sentence from the site.</p>")
    finalise_item(item)
    assert "feed-fallback" not in (item.findtext(ENC) or "")
    # Magnet items keep their shape: no http link to read at.
    item = _item("<p>Magnet</p>", link="magnet:?xt=urn:btih:abc")
    finalise_item(item)
    assert "feed-fallback" not in (item.findtext(ENC) or "")


def test_finalise_strips_stale_fallback_once_content_arrives():
    fallback_classed = (
        '<p class="feed-fallback">No summary was provided by the source. '
        '<a href="https://x.ro/a">Read at the source</a>.</p>'
    )
    fallback_classless = fallback_classed.replace(' class="feed-fallback"', "")
    # Synopsis/meta/player arrived after the fallback was stamped at
    # generate time: the line is stale in both its shipped shapes.
    for fallback in (fallback_classed, fallback_classless):
        for body in (
            '<p class="feed-synopsis">A real synopsis.</p>' + fallback,
            '<p class="feed-meta">★ 8.0 · 2026</p>' + fallback,
            '<p>A real excerpt sentence from the site.</p>' + fallback,
        ):
            item = _item(body)
            finalise_item(item)
            assert "No summary was provided" not in (item.findtext(ENC) or "")
            assert "No summary was provided" not in (
                item.findtext("description") or ""
            )
            assert not finalise_item(item)  # idempotent
    # Still truly empty (image only): the fallback stays, normalised
    # to the classed marker, and the class survives sanitising.
    item = _item('<img src="https://x.ro/a.jpg"/>' + fallback_classless)
    finalise_item(item)
    assert 'class="feed-fallback"' in (item.findtext(ENC) or "")
    assert not finalise_item(item)
    assert 'class="feed-fallback"' in sanitise_article_html(fallback_classed)


def test_generation_keeps_last_good_body_when_fresh_is_empty(tmp_path):
    out = tmp_path / "feed.xml"
    good = (
        "<p>" + "The full article text that published yesterday. " * 8 + "</p>"
    )
    _write_feed(out, (
        "<item><title>Story</title><link>https://x.ro/a</link>"
        "<guid>https://x.ro/a</guid>"
        "<pubDate>Sat, 19 Dec 2026 10:00:00 GMT</pubDate>"
        "<description>Summary.</description>"
        f"<content:encoded><![CDATA[{good}]]></content:encoded></item>"
    ))
    generate_rss(
        [ParsedItem(
            title="Story", link="https://x.ro/a",
            description='<img src="https://x.ro/a.jpg"/>',
            pub_date=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
        )],
        "Feed", "https://x.ro/", "cyber", out, body_mode="syndicated",
    )
    item = ET.parse(out).getroot().find(".//item")
    assert "full article text" in (item.findtext(ENC) or "")
