"""A source title that already carries (YYYY) must not lose it on enrichment.

CinemaCity's RSS ships "Josephine (2026)". The canonical-title replacement
writes TMDb's bare "Josephine", and the year re-append used a stale "has year"
flag read from the pre-replacement title -- so the published feed ended up with
bare names, unlike every other movie feed. These tests pin the round trip: the
source year survives whether or not the title needed rewriting.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from unittest.mock import patch

from core.tmdb import MovieInfo
from scripts.enrichers import streaming_enricher as se


def _write_feed(path, title: str, link: str) -> None:
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    item = ET.SubElement(channel, "item")
    ET.SubElement(item, "title").text = title
    ET.SubElement(item, "link").text = link
    ET.SubElement(item, "description").text = "<p>summary</p>"
    ET.ElementTree(root).write(path, encoding="UTF-8", xml_declaration=True)


def _cinemacity_info() -> MovieInfo:
    return MovieInfo(
        poster_url="https://image.tmdb.org/t/p/w500/josephine.jpg",
        title="Josephine",
        year="2026",
        tmdb_id=1299329,
        media_type="movie",
        imdb_id="tt32321285",
        # This file pins title behaviour only; keep the synopsis module idle.
        overview=None,
    )


def _enrich(feed, info: MovieInfo):
    """Run one item through stage 2 with the network lookups stubbed out."""
    with (
        patch.object(se, "_lookup_link", return_value=None),
        patch.object(se, "movie_lookup", return_value=None),
        patch.object(se, "tv_lookup", return_value=None),
        patch.object(se, "find_by_imdb", return_value=None),
        patch.object(se, "_fallback_lookup", return_value=None),
        patch.object(se, "search_movie", return_value=info) as search_movie,
        patch.object(se, "search_tv", return_value=None),
    ):
        changed, stats = se.process_feed(feed, epguides_mapping={}, is_series_feed=False)
    return changed, stats, search_movie


class TestTitlelessItem:
    def test_a_resolvable_item_without_a_title_does_not_abort_the_feed(self, tmp_path):
        """A TMDb-id link resolves even with no <title>; enrichment must not crash."""
        feed = tmp_path / "moviedb-movies.xml"
        root = ET.Element("rss", version="2.0")
        channel = ET.SubElement(root, "channel")
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "link").text = (
            "https://www.themoviedb.org/movie/1299329-josephine"
        )
        ET.SubElement(item, "description").text = "<p>summary</p>"
        ET.ElementTree(root).write(feed, encoding="UTF-8", xml_declaration=True)

        with (
            patch.object(se, "_lookup_link", return_value=_cinemacity_info()),
            patch.object(se, "movie_lookup", return_value=None),
            patch.object(se, "tv_lookup", return_value=None),
            patch.object(se, "find_by_imdb", return_value=None),
            patch.object(se, "_fallback_lookup", return_value=None),
            patch.object(se, "search_movie", return_value=None),
            patch.object(se, "search_tv", return_value=None),
        ):
            _, stats = se.process_feed(feed, epguides_mapping={}, is_series_feed=False)

        assert stats["items"] == 1
        assert ET.parse(feed).getroot().findtext("channel/item/link")


class TestSourceYearSurvivesEnrichment:
    def test_year_kept_when_canonical_title_drops_it(self, tmp_path):
        """CinemaCity ships "Josephine (2026)"; TMDb's title is "Josephine"."""
        feed = tmp_path / "cinemacity-movies.xml"
        _write_feed(feed, "Josephine (2026)", "https://cinemacity.cc/movies/4237-josephine-2026.html")

        _enrich(feed, _cinemacity_info())

        item = ET.parse(feed).getroot().find("channel/item")
        assert item.findtext("title") == "Josephine (2026)"

    def test_year_still_added_to_a_bare_source_title(self, tmp_path):
        """The ordinary case must keep working: bare name in, (year) out."""
        feed = tmp_path / "moviedb-movies.xml"
        _write_feed(feed, "Josephine", "https://www.moviedb.wiki/home/movie/1299329-josephine")

        _, stats, _ = _enrich(feed, _cinemacity_info())

        item = ET.parse(feed).getroot().find("channel/item")
        assert item.findtext("title") == "Josephine (2026)"
        assert stats["years"] == 1

    def test_second_run_is_a_no_op(self, tmp_path):
        """The fixed title must read as already-yeared on the next hourly run."""
        feed = tmp_path / "cinemacity-movies.xml"
        _write_feed(feed, "Josephine (2026)", "https://cinemacity.cc/movies/4237-josephine-2026.html")

        _enrich(feed, _cinemacity_info())
        assert ET.parse(feed).getroot().findtext("channel/item/title") == "Josephine (2026)"

        changed, _, _ = _enrich(feed, _cinemacity_info())
        assert changed is False
        assert ET.parse(feed).getroot().findtext("channel/item/title") == "Josephine (2026)"
