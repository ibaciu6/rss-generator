"""The synopsis module publishes TMDb's overview in every item description.

Other movie feeds used to ship a poster and links with no plot text, while
CinemaCity's source RSS already carried its synopsis. The module is on by
default for streaming feeds (movies and episodes alike), can be switched off
per site, and must never publish the same plot twice or turn external overview
text into markup.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from unittest.mock import patch

from core.tmdb import MovieInfo
from scripts.enrichers import streaming_enricher as se
from scripts.enrichers.content_modules import default_modules, resolve_modules

OVERVIEW = (
    "After eight-year-old Josephine witnesses a brutal assault, she begins "
    "acting out violently to protect herself while her parents search for justice."
)


def _write_feed(path, title: str, link: str, description: str = "<p>summary</p>") -> None:
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    item = ET.SubElement(channel, "item")
    ET.SubElement(item, "title").text = title
    ET.SubElement(item, "link").text = link
    ET.SubElement(item, "description").text = description
    ET.ElementTree(root).write(path, encoding="UTF-8", xml_declaration=True)


def _info(*, overview: str | None = OVERVIEW, media_type: str = "movie") -> MovieInfo:
    return MovieInfo(
        poster_url="https://image.tmdb.org/t/p/w500/josephine.jpg",
        title="Josephine",
        year="2026",
        tmdb_id=1299329,
        media_type=media_type,
        imdb_id="tt32321285",
        overview=overview,
    )


def _enrich(feed, info: MovieInfo, *, is_series: bool = False, modules=None):
    with (
        patch.object(se, "_lookup_link", return_value=None),
        patch.object(se, "movie_lookup", return_value=None),
        patch.object(se, "tv_lookup", return_value=None),
        patch.object(se, "find_by_imdb", return_value=None),
        patch.object(se, "_fallback_lookup", return_value=None),
        patch.object(se, "search_movie", return_value=None if is_series else info),
        patch.object(se, "search_tv", return_value=info if is_series else None),
    ):
        kwargs = {"content_modules": modules} if modules is not None else {}
        return se.process_feed(
            feed, epguides_mapping={}, is_series_feed=is_series, **kwargs
        )


class TestSynopsisGeneration:
    def test_movie_gets_the_plot_after_the_poster(self, tmp_path):
        feed = tmp_path / "moviedb-movies.xml"
        _write_feed(feed, "Josephine", "https://www.moviedb.wiki/home/movie/1299329-josephine")

        _enrich(feed, _info())

        desc = ET.parse(feed).getroot().findtext("channel/item/{http://purl.org/rss/1.0/modules/content/}encoded")
        assert OVERVIEW in desc
        # Play/Trailer buttons sit directly under the poster, plot after them.
        assert desc.index("image.tmdb.org") < desc.index("▶ Play") < desc.index("feed-synopsis")

    def test_episode_item_uses_the_series_overview(self, tmp_path):
        feed = tmp_path / "showrss.xml"
        _write_feed(feed, "Josephine", "https://showrss.info/1")

        _enrich(feed, _info(media_type="tv"), is_series=True)

        desc = ET.parse(feed).getroot().findtext("channel/item/{http://purl.org/rss/1.0/modules/content/}encoded")
        assert '<p class="feed-synopsis">' in desc
        assert OVERVIEW in desc

    def test_overview_is_escaped_before_it_becomes_html(self, tmp_path):
        """A negative case for the interpolation: external text is not markup."""
        feed = tmp_path / "moviedb-movies.xml"
        _write_feed(feed, "Josephine", "https://www.moviedb.wiki/home/movie/1299329-josephine")
        hostile = '<script>alert("x")</script> & a sequel'

        _enrich(feed, _info(overview=hostile))

        desc = ET.parse(feed).getroot().findtext("channel/item/{http://purl.org/rss/1.0/modules/content/}encoded")
        assert "<script>" not in desc
        assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; a sequel" in desc

    def test_second_run_is_a_no_op(self, tmp_path):
        feed = tmp_path / "moviedb-movies.xml"
        _write_feed(feed, "Josephine", "https://www.moviedb.wiki/home/movie/1299329-josephine")

        _enrich(feed, _info())
        first = ET.parse(feed).getroot().findtext("channel/item/{http://purl.org/rss/1.0/modules/content/}encoded")
        changed, _ = _enrich(feed, _info())
        second = ET.parse(feed).getroot().findtext("channel/item/{http://purl.org/rss/1.0/modules/content/}encoded")

        assert changed is False
        assert second == first

    def test_a_source_that_already_has_a_plot_is_not_duplicated(self, tmp_path):
        """CinemaCity ships its own synopsis; TMDb's must not be added beside it."""
        feed = tmp_path / "cinemacity-movies.xml"
        _write_feed(
            feed,
            "Josephine (2026)",
            "https://cinemacity.cc/movies/4237-josephine-2026.html",
            f"<p>summary</p><br>{OVERVIEW}",
        )

        _enrich(feed, _info())

        desc = ET.parse(feed).getroot().findtext("channel/item/{http://purl.org/rss/1.0/modules/content/}encoded")
        assert desc.count(OVERVIEW) == 1
        assert "feed-synopsis" not in desc


class TestSynopsisSwitch:
    def test_disabled_module_publishes_no_synopsis(self, tmp_path):
        feed = tmp_path / "moviedb-movies.xml"
        _write_feed(feed, "Josephine", "https://www.moviedb.wiki/home/movie/1299329-josephine")
        without = ("poster", "play", "trailer", "imdb", "tmdb", "epguides")

        _enrich(feed, _info(), modules=without)

        desc = ET.parse(feed).getroot().findtext("channel/item/{http://purl.org/rss/1.0/modules/content/}encoded")
        assert OVERVIEW not in desc

    def test_streaming_feeds_enable_it_by_default(self):
        assert "synopsis" in default_modules(category="movies")
        assert "synopsis" in default_modules(category="episodes")
        assert "synopsis" in default_modules(kind="series", category="series")

    def test_an_explicit_site_list_can_leave_it_out(self):
        modules = ("poster", "play", "trailer", "imdb", "tmdb", "epguides")
        assert "synopsis" not in resolve_modules(modules, category="movies")


class TestOverviewCacheRoundTrip:
    def test_overview_survives_the_disk_cache_shape(self):
        info = _info()
        assert MovieInfo._from_dict(info._as_dict()).overview == OVERVIEW
