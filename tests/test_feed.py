import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import pytest

from core.feed import generate_rss
from scraper.parser import ParsedItem


def test_generate_rss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RSS_FEED_PUBLIC_BASE", raising=False)
    items = [
        ParsedItem(
            title="Item 1",
            link="https://example.com/1",
            description="Desc 1",
            pub_date=datetime(2024, 1, 1, tzinfo=UTC),
        )
    ]
    output = tmp_path / "feed.xml"

    generate_rss(
        items,
        site_name="example",
        site_url="https://example.com/",
        category="test",
        output_path=output,
    )

    root = ET.parse(output).getroot()
    channel = root.find("channel")

    assert output.exists()
    assert channel is not None
    assert channel.findtext("title") == "example"
    assert channel.findtext("link") == "https://example.com/"
    assert channel.findtext("ttl") == "60"
    assert channel.findtext("pubDate")
    assert channel.findtext("{http://purl.org/rss/1.0/modules/syndication/}updatePeriod") == "hourly"
    assert channel.findtext("{http://purl.org/rss/1.0/modules/syndication/}updateFrequency") == "1"
    atom_links = channel.findall("{http://www.w3.org/2005/Atom}link")
    self_link = next((lk for lk in atom_links if lk.attrib.get("rel") == "self"), None)
    hub_link = next((lk for lk in atom_links if lk.attrib.get("rel") == "hub"), None)
    assert self_link is not None
    assert self_link.attrib["href"] == "feed.xml"
    assert hub_link is not None
    assert hub_link.attrib["href"] == "https://pubsubhubbub.appspot.com/"
    assert channel.findtext("item/title") == "Item 1"


def test_generate_rss_source_url_overrides_the_channel_link(tmp_path: Path) -> None:
    """A feed fetched from an endpoint still advertises the real source site.

    ``site_url`` stays the base for relative item links, but the channel <link>
    (what a reader opens for "the website") is source_url when provided.
    """
    items = [
        ParsedItem(
            title="Item 1",
            link="/movie/1",
            description="Desc",
            pub_date=datetime(2024, 1, 1, tzinfo=UTC),
        )
    ]
    output = tmp_path / "feed.xml"

    generate_rss(
        items,
        site_name="example",
        site_url="https://feeds.example.com/",
        source_url="https://example.com/",
        category="test",
        output_path=output,
    )

    channel = ET.parse(output).getroot().find("channel")
    assert channel is not None
    assert channel.findtext("link") == "https://example.com/"
    # Relative item links are still resolved against the fetch URL, not source_url.
    assert channel.findtext("item/link") == "https://feeds.example.com/movie/1"


def test_generate_rss_enforces_poster_img_bounds_and_tmdb_size(tmp_path: Path) -> None:
    """Poster images get a responsive 260px-capped width and capped height; TMDB paths are downscaled to w342."""
    desc = (
        '<img src="https://image.tmdb.org/t/p/w780/foo.jpg" width="800" height="1200" '
        'style="max-width:999px;">'
        '<br><a href="https://example.com">link</a>'
    )
    out = tmp_path / "feed.xml"
    generate_rss(
        [
            ParsedItem(
                title="T",
                link="https://example.com/p",
                description=desc,
                pub_date=None,
            )
        ],
        site_name="example",
        site_url="https://example.com/",
        category=None,
        output_path=out,
    )
    item_desc = out.read_text(encoding="utf-8")
    assert "w342/foo.jpg" in item_desc
    assert "w780" not in item_desc
    # Fixed rendered width: both inline CSS and HTML attr so readers that strip
    # styles still render every poster at 260px wide.
    assert "width:min(260px,100%)" in item_desc
    assert 'width="260"' in item_desc
    assert "max-height:390px" in item_desc
    assert "height:auto" in item_desc
    # Source dimensions must not leak through.
    assert 'width="800"' not in item_desc
    assert 'height="1200"' not in item_desc
    assert "999px" not in item_desc
    assert "object-fit:contain" in item_desc


def test_generate_rss_profile_poster_width_posts_smaller_posters(tmp_path: Path) -> None:
    """A profile poster_width below the default pins a narrower column."""
    desc = '<img src="https://image.tmdb.org/t/p/w780/foo.jpg" width="800">'
    out = tmp_path / "cinema.xml"
    generate_rss(
        [
            ParsedItem(
                title="T",
                link="https://example.com/p",
                description=desc,
                pub_date=None,
            )
        ],
        site_name="cinema",
        site_url="https://example.com/",
        category="movies",
        output_path=out,
        poster_width=150,
    )
    item_desc = out.read_text(encoding="utf-8")
    assert "width:min(150px,100%)" in item_desc
    assert 'width="150"' in item_desc
    assert "max-height:225px" in item_desc
    assert "width:300px" not in item_desc
    # Source bytes are downscaled too: TMDB w780 -> w185 for a 150px column.
    assert "w185/foo.jpg" in item_desc
    assert "w780" not in item_desc
    # No media:content duplicate: the body poster is the w185 downscale
    # and media:thumbnail carries the card image.
    assert "w500" not in item_desc
    assert "media:content" not in item_desc
    assert "media:thumbnail" in item_desc


def test_generate_rss_downscales_cinemagia_webservice_poster(tmp_path: Path) -> None:
    """orange.ro/cinemagia poster URLs get their server-side width param lowered."""
    desc = (
        '<img src="https://aplicatii.orange.ro/cinemagia_webservice/image?'
        'path=VSLiveImg/cinemagia/x.jpg&amp;width=300&amp;src=https%3A%2F%2Fstatic.cinemagia.ro%2Fp.jpg">'
    )
    out = tmp_path / "cinema.xml"
    generate_rss(
        [
            ParsedItem(
                title="T",
                link="https://example.com/p",
                description=desc,
                pub_date=None,
            )
        ],
        site_name="cinema",
        site_url="https://example.com/",
        category="movies",
        output_path=out,
        poster_width=150,
    )
    item_desc = out.read_text(encoding="utf-8")
    assert "width=150" in item_desc
    assert "width=300" not in item_desc
    assert 'width="150"' in item_desc


def test_generate_rss_self_link_absolute_when_public_base_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    out = feeds / "x.xml"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RSS_FEED_PUBLIC_BASE", "https://example.com/site")

    generate_rss(
        [
            ParsedItem(
                title="One",
                link="/p/1",
                description=None,
                pub_date=None,
            )
        ],
        site_name="example",
        site_url="https://example.com/",
        category=None,
        output_path=out,
    )

    channel = ET.parse(out).getroot().find("channel")
    assert channel is not None
    atom_link = channel.find("{http://www.w3.org/2005/Atom}link")
    assert atom_link is not None
    assert atom_link.attrib["href"] == "https://example.com/site/feeds/x.xml"



def test_generate_rss_strips_xml_illegal_chars_and_event_handlers(
    tmp_path: Path,
) -> None:
    """Regression (audit H1/M1): a vertical tab in a scraped description
    made the published feed unparseable, and onclick handlers reached the
    reader's innerHTML."""
    out = tmp_path / "feed.xml"
    generate_rss(
        [
            ParsedItem(
                title="Item\x0b1",
                link="https://example.com/1",
                description='<p onclick="x()">body\x0btext</p>',
                pub_date=None,
            )
        ],
        site_name="example",
        site_url="https://example.com/",
        category="news",
        output_path=out,
    )
    root = ET.parse(out).getroot()
    assert root.findtext("channel/item/title") == "Item 1"
    desc = root.findtext("channel/item/description") or ""
    assert "body text" in desc
    assert "onclick" not in desc


def test_wrap_dotted_title_gives_phone_readers_break_points() -> None:
    from core.feed import wrap_dotted_title

    title = "Untold.Chess.Mates.2026.DV.2160p.WEB.h265-EDITH"
    wrapped = wrap_dotted_title(title)
    assert wrapped.replace("\u200b", "") == title
    assert "Untold.\u200bChess.\u200bMates." in wrapped
    assert wrap_dotted_title(wrapped) == wrapped  # idempotent
    # Ordinary titles and short dotted tokens are untouched.
    assert wrap_dotted_title("A normal title. With sentences.") == (
        "A normal title. With sentences."
    )
    assert wrap_dotted_title("example.com news") == "example.com news"


def test_finalise_item_wraps_dotted_title_alt_and_generated_paragraphs() -> None:
    from core.feed import finalise_item

    item = ET.fromstring(
        "<item><title>Untold.Chess.Mates.2026.DV.2160p.WEB.h265-EDITH</title>"
        "<link>https://example.com/1</link><guid>predb:abc</guid>"
        "<description>&lt;p id=\"feed-day\"&gt;&lt;strong&gt;Air date:&lt;/strong&gt; "
        "2026-04-07&lt;/p&gt;"
        "&lt;img src=\"https://image.tmdb.org/t/p/w342/x.jpg\" "
        "alt=\"Untold.Chess.Mates.2026.DV.2160p.WEB.h265-EDITH poster\"&gt;"
        "&lt;p class=\"feed-meta\"&gt;★ 7.7 · 2026&lt;/p&gt;"
        "&lt;p&gt;Synopsis text here.&lt;/p&gt;</description></item>"
    )
    assert finalise_item(item)
    assert "Untold.\u200bChess." in (item.findtext("title") or "")
    assert item.findtext("guid") == "predb:abc"  # GUID untouched
    body = item.findtext(
        "{http://purl.org/rss/1.0/modules/content/}encoded"
    ) or ""
    assert 'alt="Untold.\u200bChess.' in body
    assert body.count("overflow-wrap:anywhere") == 2
    assert not finalise_item(item)  # idempotent
