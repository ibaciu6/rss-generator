"""Feed-item shape: metadata, episode facts, media tags, summary/body split,
first-seen dates, real categories, direct trailers, bylines, language.

The review behind this is the 2026-12-18 feed-items review: items carried a
poster, a synopsis and a vertical coloured link stack duplicated into both
description and content:encoded, with no rating/genres, no media tags, no
episode identity, and 467 items with no pubDate at all.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from core.feed import finalise_item, generate_rss, summary_from_html
from core.tmdb import EpisodeInfo, MovieInfo
from scraper.parser import ParsedItem
from scripts.enrichers import streaming_enricher as se
from scripts.enrichers.article_enricher import extract_author

ENC = "{http://purl.org/rss/1.0/modules/content/}encoded"
MEDIA = "{http://search.yahoo.com/mrss/}"
DC = "{http://purl.org/dc/elements/1.1/}"


def _info(**overrides) -> MovieInfo:
    base = dict(
        poster_url="https://image.tmdb.org/t/p/w500/poster.jpg",
        title="The Show",
        year="2026",
        release_date="2026-10-31",
        tmdb_id=12345,
        media_type="movie",
        overview="A plot worth reading about.",
        imdb_id="tt1010101",
        vote_average=7.8,
        vote_count=1200,
        runtime_minutes=107,
        genres=["Horror", "Thriller"],
        cast=["Ada Lovelace", "Alan Turing"],
        director="Grace Hopper",
        backdrop_url="https://image.tmdb.org/t/p/w780/back.jpg",
        trailer_url="https://www.youtube.com/watch?v=abc123XYZ_-",
    )
    base.update(overrides)
    return MovieInfo(**base)


def _feed(path: Path, title: str, link: str, description: str = "") -> None:
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    item = ET.SubElement(channel, "item")
    ET.SubElement(item, "title").text = title
    ET.SubElement(item, "link").text = link
    ET.SubElement(item, "guid").text = link
    ET.SubElement(item, "description").text = description
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _item(path: Path) -> ET.Element:
    return ET.parse(path).getroot().find("channel/item")


def test_movie_item_gets_metadata_media_categories_and_direct_trailer(tmp_path):
    feed = tmp_path / "movie.xml"
    _feed(feed, "The Show", "https://example.test/movie/12345")
    with (
        patch.object(se, "_lookup_link", return_value=_info()),
        patch.object(se, "_epguides_map", return_value={}),
    ):
        se.process_feed(feed, epguides_mapping={}, is_series_feed=False)

    item = _item(feed)
    body = item.findtext(ENC) or ""
    summary = item.findtext("description") or ""
    # 1: metadata line with cast/director.
    assert "★ 7.8" in body and "1h 47m" in body and "Horror, Thriller" in body
    assert "Cast: Ada Lovelace, Alan Turing" in body
    assert "Director: Grace Hopper" in body
    # One single poster: no backdrop banner beside it.
    assert "feed-backdrop" not in body and "back.jpg" not in body
    assert body.count("image.tmdb.org") == 1  # one poster; buttons are PNGs
    # 6: Play/Trailer are large buttons under the poster; the secondary
    # links keep the small colour-free row after the body.
    assert '<p class="feed-links"' in body
    assert "buttons/play.png" in body and "buttons/trailer.png" in body
    assert body.index("▶ Play") < body.index("Trailer") < body.index("IMDb")
    assert 'alt="The Show (2026) poster"' in body
    # 8: direct trailer, not a search.
    assert "youtube.com/watch?v=abc123XYZ_-" in body
    assert "youtube.com/results" not in body
    # 4: summary is plain text, body only in content:encoded.
    assert "<" not in summary
    assert summary.startswith("★ 7.8")
    assert "A plot worth reading" in summary
    # 3: media tags, no enclosure.
    thumb = item.find(f"{MEDIA}thumbnail")
    content = item.find(f"{MEDIA}content")
    assert thumb is not None and thumb.get("url").endswith("/w342/poster.jpg")
    # No media:content: the body already shows the poster, and readers
    # render media:content as an attachment duplicate of it.
    assert content is None
    assert item.find("enclosure") is None
    # 7: genre categories beside the feed's own.
    categories = [el.text for el in item.findall("category")]
    assert "Horror" in categories and "Thriller" in categories
    # 5: release date is dc:date, not pubDate.
    assert item.findtext(f"{DC}date") == "2026-10-31"

    # Idempotent: a second run changes nothing.
    before = feed.read_text(encoding="utf-8")
    with (
        patch.object(se, "_lookup_link", return_value=_info()),
        patch.object(se, "_epguides_map", return_value={}),
    ):
        changed, _stats = se.process_feed(
            feed, epguides_mapping={}, is_series_feed=False
        )
    assert changed is False
    assert feed.read_text(encoding="utf-8") == before


def test_episode_item_gets_episode_name_overview_and_still(tmp_path):
    feed = tmp_path / "tv.xml"
    _feed(feed, "The Show - 1x3", "https://example.test/tv/999")
    info = _info(media_type="tv", director="Show Creator")
    episode = EpisodeInfo(
        name="The Turning",
        overview="The episode where everything turns.",
        air_date="2026-12-14",
        runtime_minutes=42,
        vote_average=8.1,
        still_url="https://image.tmdb.org/t/p/w780/still.jpg",
    )
    with (
        patch.object(se, "_lookup_link", return_value=info),
        patch.object(se, "episode_lookup", return_value=episode),
        patch.object(se, "_epguides_map", return_value={}),
    ):
        se.process_feed(feed, epguides_mapping={}, is_series_feed=True)

    item = _item(feed)
    body = item.findtext(ENC) or ""
    assert item.findtext("title") == 'The Show (2026) - 1x3 "The Turning"'
    assert "The episode where everything turns." in body
    assert "A plot worth reading" not in body  # not the series overview
    assert "feed-episode-still" not in body and "still.jpg" not in body
    assert "S1 E3" in body and "aired 2026-12-14" in body and "42m" in body
    assert "S01" in [el.text for el in item.findall("category")]
    assert item.findtext(f"{DC}date") == "2026-12-14"
    assert "Air date:</strong> 2026-12-14" in body


def test_summary_strips_generated_furniture():
    body = (
        '<p id="feed-day"><strong>Air date:</strong> 2026-10-31</p>'
        '<img src="https://image.tmdb.org/t/p/w342/x.jpg">'
        '<p class="feed-synopsis">Hundreds of years before.</p>'
        '<p class="feed-links"><a href="https://x.test/player/?tmdb=1">'
        "<b>▶ Play</b></a> · <a href=\"https://youtube.test\"><b>Trailer</b></a></p>"
    )
    summary = summary_from_html(body)
    assert summary == "Hundreds of years before."


def test_finalise_item_is_idempotent_and_never_encloses():
    item = ET.Element("item")
    ET.SubElement(item, "title").text = "Film (2026)"
    ET.SubElement(item, "description").text = (
        '<img src="https://image.tmdb.org/t/p/w500/x.jpg">'
        '<p class="feed-synopsis">Plot.</p>'
    )
    assert finalise_item(item) is True
    assert finalise_item(item) is False
    assert item.find("enclosure") is None
    assert item.findtext("description") == "Plot."


def test_finalise_keeps_one_poster_stripping_banner_and_attachment():
    # Published shape: poster + classless backdrop (sanitiser ate the
    # class) + media:content duplicate of the poster.
    item = ET.Element("item")
    ET.SubElement(item, "title").text = "Film (2026)"
    ET.SubElement(item, "description").text = (
        '<img src="https://image.tmdb.org/t/p/w342/poster.jpg" '
        'alt="Film (2026) poster">'
        '<p><img src="https://image.tmdb.org/t/p/w780/back.jpg" '
        'alt="Grey\'s Film (2026) backdrop" loading="lazy"></p>'
        '<p class="feed-synopsis">Plot.</p>'
    )
    content = ET.SubElement(item, f"{MEDIA}content")
    content.set("url", "https://image.tmdb.org/t/p/w500/poster.jpg")
    assert finalise_item(item) is True
    body = item.findtext(ENC) or ""
    assert body.count("image.tmdb.org") == 1  # one poster; buttons are PNGs
    assert "poster.jpg" in body and "back.jpg" not in body
    assert item.find(f"{MEDIA}content") is None
    thumb = item.find(f"{MEDIA}thumbnail")
    assert thumb is not None and thumb.get("url").endswith("/w342/poster.jpg")
    assert finalise_item(item) is False


def test_finalise_strips_classed_still_but_keeps_blog_images():
    item = ET.Element("item")
    ET.SubElement(item, "title").text = "Show - 1x3"
    ET.SubElement(item, "description").text = (
        '<img src="https://image.tmdb.org/t/p/w342/poster.jpg">'
        '<p class="feed-episode"><img class="feed-episode-still" '
        'src="https://image.tmdb.org/t/p/w780/still.jpg" '
        'alt="Show still"></p>'
        # A blog's own image is article content, alt wording included.
        '<p><img src="https://blog.example/backdrop.jpg" '
        'alt="Stage backdrop"></p>'
        "<p>Text.</p>"
    )
    finalise_item(item)
    body = item.findtext(ENC) or ""
    assert "still.jpg" not in body
    assert "blog.example/backdrop.jpg" in body
    assert item.find(f"{MEDIA}content") is None


def test_finalise_keeps_media_content_when_body_has_no_image():
    # The 37 body-imageless items: media:content is their only visible
    # image, so it stays (with the thumbnail normalised from it).
    item = ET.Element("item")
    ET.SubElement(item, "title").text = "Article"
    ET.SubElement(item, "description").text = "<p>Text only.</p>"
    content = ET.SubElement(item, f"{MEDIA}content")
    content.set("url", "https://blog.example/lead.jpg")
    finalise_item(item)
    kept = item.find(f"{MEDIA}content")
    assert kept is not None and kept.get("url") == "https://blog.example/lead.jpg"
    assert item.find(f"{MEDIA}thumbnail") is not None
    assert finalise_item(item) is False


def _generate(path: Path, items, **kwargs) -> ET.Element:
    generate_rss(
        items,
        site_name="Site",
        site_url="https://example.test/",
        category=kwargs.pop("category", "movies"),
        output_path=path,
        **kwargs,
    )
    return ET.parse(path).getroot()


def test_first_seen_pubdate_is_stable_and_release_date_is_dc_date(tmp_path):
    out = tmp_path / "movies.xml"
    # Relative: a fixed future year becomes the current year on Jan 1
    # and the first-seen pubDate then contains it (broke 2027-01-01).
    release = datetime.now(UTC) + timedelta(days=400)
    item = ParsedItem(
        title="Future Film",
        link="https://example.test/film",
        description="<p>Plot.</p>",
        pub_date=release,
        categories=["Horror"],
    )
    root = _generate(out, [item], pub_date_policy="first-seen", language="ro")
    first = root.find("channel/item")
    pub = first.findtext("pubDate")
    assert str(release.year) not in pub  # not the release date
    assert first.findtext(f"{DC}date") == release.date().isoformat()
    assert root.findtext("channel/language") == "ro"
    assert [el.text for el in first.findall("category")] == ["movies", "Horror"]
    assert first.findtext("guid") == "https://example.test/film"

    # Next hourly run over the published file keeps the same pubDate.
    root = _generate(out, [item], pub_date_policy="first-seen", language="ro")
    assert root.find("channel/item").findtext("pubDate") == pub


def test_dateless_article_item_gets_a_pubdate(tmp_path):
    out = tmp_path / "news.xml"
    item = ParsedItem(
        title="Story",
        link="https://example.test/story",
        description="<p>Body text here.</p>",
        pub_date=None,
    )
    root = _generate(out, [item], category="news")
    assert root.find("channel/item").findtext("pubDate")


def test_future_article_date_is_clamped_to_first_seen(tmp_path):
    out = tmp_path / "news.xml"
    item = ParsedItem(
        title="Scheduled",
        link="https://example.test/scheduled",
        description="<p>Body.</p>",
        pub_date=datetime.now(UTC) + timedelta(days=30),
    )
    root = _generate(out, [item], category="news")
    pub = root.find("channel/item").findtext("pubDate")
    assert str(datetime.now(UTC).year) in pub


def test_extract_author_from_meta_and_json_ld():
    assert extract_author('<meta name="author" content="Ion Popescu">') == "Ion Popescu"
    assert (
        extract_author(
            '<script type="application/ld+json">'
            '{"author": {"@type": "Person", "name": "Maria Ionescu"}}</script>'
        )
        == "Maria Ionescu"
    )
    # A profile URL is not a byline.
    assert extract_author('<meta property="article:author" content="https://x.test/u">') is None
    assert extract_author("<p>No byline.</p>") is None


def test_tmdb_details_parse_metadata_and_trailer(monkeypatch):
    import core.tmdb as tmdb

    payload = {
        "title": "The Show",
        "release_date": "2026-10-31",
        "poster_path": "/poster.jpg",
        "backdrop_path": "/back.jpg",
        "overview": "Plot.",
        "imdb_id": "tt1010101",
        "vote_average": 7.8,
        "vote_count": 1200,
        "runtime": 107,
        "genres": [{"name": "Horror"}, {"name": "Thriller"}],
        "credits": {
            "cast": [{"name": "Ada"}, {"name": "Alan"}, {"name": "Edsger"}, {"name": "Extra"}],
            "crew": [{"name": "Grace", "job": "Director"}],
        },
        "videos": {"results": [
            {"site": "YouTube", "type": "Teaser", "official": True, "key": "teaserKey1"},
            {"site": "YouTube", "type": "Trailer", "official": True, "key": "trailerKey1"},
            {"site": "Vimeo", "type": "Trailer", "official": True, "key": "vimeoKey12"},
        ]},
    }

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return payload

    monkeypatch.setenv("TMDB_API_KEY", "test")
    monkeypatch.setattr(tmdb, "_api_get", lambda path, params: Resp())
    info = tmdb._fetch("movie", 12345)
    assert info.vote_average == 7.8 and info.runtime_minutes == 107
    assert info.genres == ["Horror", "Thriller"]
    assert info.cast == ["Ada", "Alan", "Edsger"]
    assert info.director == "Grace"
    assert info.backdrop_url.endswith("/w780/back.jpg")
    assert info.trailer_url == "https://www.youtube.com/watch?v=trailerKey1"
