"""PreDB.net source replacing reddit-scenereleases (2026-12-19).

Mocked API payloads only -- hermetic like the rest of the suite.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse

import pytest

from core.config import SiteConfig, load_config
from core.engine import GenerationEngine
from scraper.fetcher import FetchResult
from scraper.parser import Parser, ParserError

REPO_ROOT = Path(__file__).resolve().parent.parent


def _row(release, *, section="X265-HD", status=0, pretime=1797693428,
         group="GRP", size=0, url=None):
    return {
        "id": 1, "pretime": pretime, "release": release,
        "section": section, "files": 0, "size": size, "status": status,
        "reason": "", "group": group, "genre": "",
        "url": url if url is not None else f"/rls/{release}",
    }


def _payload(rows):
    return json.dumps({"status": "success", "results": len(rows),
                       "data": rows, "page": 1})


class TestParsePredb:
    def test_maps_metadata_and_info_link(self):
        items = Parser().parse_predb(_payload([
            _row("Movie.2026.2160p.WEB-DL.H.265-GRP", size=15360),
        ]))
        assert len(items) == 1
        item = items[0]
        assert item.title == "Movie.2026.2160p.WEB-DL.H.265-GRP"
        assert item.link == (
            "https://predb.net/rls/Movie.2026.2160p.WEB-DL.H.265-GRP"
        )
        assert item.description == "X265-HD · GRP · 15.0 GB"
        assert item.categories == ["X265-HD"]
        assert item.pub_date == datetime.fromtimestamp(1797693428, tz=UTC)

    def test_drops_nuked_internal_and_bad_links(self):
        items = Parser().parse_predb(_payload([
            _row("Good.2026.1080p.WEB-DL.x264-GRP"),
            _row("Nuked.2026.1080p.WEB-DL.x264-GRP", status=1),
            _row("Inner.2026.1080p.WEB-DL.x264.INTERNAL-GRP"),
            _row("Fix.2026.1080p.WEB-DL.x264.READNFO-GRP"),
            _row("Evil.2026.1080p.WEB-DL.x264-GRP",
                 url="https://evil.example/download"),
            _row("Evil2.2026.1080p.WEB-DL.x264-GRP",
                 url='/rls/x" onclick="alert(1)'),
        ]))
        assert [i.title for i in items] == ["Good.2026.1080p.WEB-DL.x264-GRP"]

    def test_empty_section_is_not_an_error(self):
        payload = json.dumps({"status": "error", "results": 0,
                              "message": "No results found."})
        assert Parser().parse_predb(payload) == []

    def test_api_error_raises(self):
        with pytest.raises(ParserError):
            Parser().parse_predb('{"status":"error","message":"boom"}')
        with pytest.raises(ParserError):
            Parser().parse_predb("not json")


class TestCuratePredb:
    def _items(self, rows):
        return Parser().parse_predb(_payload(rows))

    def test_dedupe_title_year_keeps_best_quality(self):
        items = self._items([
            _row("Miami.Vice.2006.1080p.WEB-DL.x264-AAA", pretime=300),
            _row("Miami.Vice.2006.2160p.UHD.BluRay.H265-BBB", pretime=200),
            _row("Miami.Vice.2006.720p.WEBRip.x264-CCC", pretime=400),
            _row("Other.2025.1080p.WEB-DL.x264-AAA", pretime=100),
        ])
        curated = Parser.curate_predb_items(items, cap=25)
        titles = [i.title for i in curated]
        assert titles == [
            "Miami.Vice.2006.2160p.UHD.BluRay.H265-BBB",
            "Other.2025.1080p.WEB-DL.x264-AAA",
        ]

    def test_episodes_are_distinct_but_dupes_collapse(self):
        items = self._items([
            _row("Show.S01E01.1080p.WEB.H264-AAA", section="TV-X264"),
            _row("Show.S01E01.2160p.WEB.H265-BBB", section="TV-X264"),
            _row("Show.S01E02.1080p.WEB.H264-AAA", section="TV-X264"),
            _row("Show.S01.1080p.WEB.H264-AAA", section="TV-X264"),
        ])
        curated = Parser.curate_predb_items(items, cap=25)
        assert {i.title for i in curated} == {
            "Show.S01E01.2160p.WEB.H265-BBB",
            "Show.S01E02.1080p.WEB.H264-AAA",
            "Show.S01.1080p.WEB.H264-AAA",
        }

    def test_kind_split_filters_before_cap(self):
        # Movies/episodes split (2026-12-24): filter runs before
        # dedupe/cap so each feed fills its own cap. Edge cases: an
        # x265 TV pack in the movie section (marker wins) and a
        # date-based special without a marker (section wins).
        items = self._items([
            _row("Movie.2026.1080p.WEB-DL.x264-GRP", pretime=500),
            _row("Show.S01E01.1080p.WEB.H264-GRP", section="TV-X264",
                 pretime=400),
            _row("Pack.S02.2160p.WEB.H265-GRP", section="X265-HD",
                 pretime=300),
            _row("Special.2026.12.24.1080p.WEB.H264-GRP",
                 section="TV-HD", pretime=200),
        ])
        movies = Parser.curate_predb_items(items, cap=90, kind="movie")
        episodes = Parser.curate_predb_items(
            items, cap=90, kind="series")
        assert [i.title for i in movies] == [
            "Movie.2026.1080p.WEB-DL.x264-GRP"]
        assert {i.title for i in episodes} == {
            "Show.S01E01.1080p.WEB.H264-GRP",
            "Pack.S02.2160p.WEB.H265-GRP",
            "Special.2026.12.24.1080p.WEB.H264-GRP",
        }
        # No kind keeps the combined behaviour.
        assert len(Parser.curate_predb_items(items, cap=90)) == 4

    def test_cap_and_newest_first(self):
        rows = [
            _row(f"Movie{i}.2026.1080p.WEB-DL.x264-GRP", pretime=1000 + i)
            for i in range(40)
        ]
        curated = Parser.curate_predb_items(self._items(rows), cap=25)
        assert len(curated) == 25
        assert curated[0].title.startswith("Movie39.")


def _site() -> SiteConfig:
    return SiteConfig(
        name="predb-releases",
        url="https://api.predb.net/?section=X265",
        fallback_urls=["https://api.predb.net/?section=TV-X264",
                       "https://api.predb.net/?section=TV-HD"],
        method="http", item_selector="", title_selector="",
        link_selector="", json_parser="predb",
        feed_file="reddit-scenereleases.xml",
        category="releases", kind="release", max_items=25,
        keep_titles=True,
    )


class TestEnginePredb:
    def test_fetches_all_sections_and_merges(self):
        engine = GenerationEngine.__new__(GenerationEngine)
        engine._parser = Parser()
        payloads = {
            "X265": _payload([_row("Movie.2026.2160p.WEB-DL.H.265-GRP")]),
            "TV-X264": _payload([
                _row("Show.S01E01.1080p.WEB.H264-GRP", section="TV-X264"),
            ]),
            "TV-HD": _payload([]),
        }

        async def fake_fetch(url, **kwargs):
            assert kwargs["allow_playwright"] is False
            assert "rss-generator" in kwargs["user_agent"]
            section = url.split("section=")[1]
            return FetchResult(url=url, content=payloads[section],
                               status_code=200)

        fetcher = MagicMock()
        fetcher.fetch = AsyncMock(side_effect=fake_fetch)
        items = asyncio.run(engine._extract_predb_items(_site(), fetcher))
        assert fetcher.fetch.await_count == 3
        assert {i.title for i in items} == {
            "Movie.2026.2160p.WEB-DL.H.265-GRP",
            "Show.S01E01.1080p.WEB.H264-GRP",
        }

    def test_one_section_down_raises_for_keep_previous(self):
        # Phase B: publishing the surviving sections would silently
        # truncate the feed (every TV item vanishes, then reappears
        # unread). Any section failure keeps the last good copy whole.
        engine = GenerationEngine.__new__(GenerationEngine)
        engine._parser = Parser()

        async def fake_fetch(url, **kwargs):
            if "TV" in url:
                raise RuntimeError("HTTP 503")
            return FetchResult(
                url=url, status_code=200,
                content=_payload([_row("Movie.2026.2160p.WEB-DL.H.265-GRP")]),
            )

        fetcher = MagicMock()
        fetcher.fetch = AsyncMock(side_effect=fake_fetch)
        with pytest.raises(RuntimeError, match="PreDB section failed"):
            asyncio.run(engine._extract_predb_items(_site(), fetcher))

    def test_all_sections_down_raises_for_keep_previous(self):
        engine = GenerationEngine.__new__(GenerationEngine)
        engine._parser = Parser()
        fetcher = MagicMock()
        fetcher.fetch = AsyncMock(side_effect=RuntimeError("HTTP 503"))
        with pytest.raises(RuntimeError):
            asyncio.run(engine._extract_predb_items(_site(), fetcher))


def test_config_site_shape():
    cfg = load_config(REPO_ROOT / "config" / "sites.yaml")
    sites = {s.name: s for s in cfg.sites}
    assert "reddit-scenereleases" not in sites
    # Split 2026-12-24: movies and episodes no longer compete for
    # one cap; both fetch all sections and filter by kind.
    assert "predb-releases" not in sites
    for name, feed_file, display, kind, cap in (
        ("predb-movies", "predb-movies.xml", "PreDB Movies", "movie",
         90),
        ("predb-episodes", "predb-episodes.xml", "PreDB Episodes",
         "series", 200),
    ):
        site = sites[name]
        assert site.enabled and site.json_parser == "predb"
        assert site.feed_file == feed_file
        assert site.display_name == display
        assert site.kind == kind and site.category == "releases"
        assert site.source_link() == "https://predb.net/"
        assert len(site.fallback_urls) == 4
        # Exact section names only: section=TV-WEB-HD returns 0 rows
        # live (2026-12-28), it does not prefix-match the codecs.
        for section in ("TV-WEB-HD-X264", "TV-WEB-HD-X265",
                        "TV-HD-X264"):
            assert any(f"section={section}&" in u
                       for u in site.fallback_urls)
        assert not any("section=TV-WEB-HD&" in u
                       for u in site.fallback_urls)
        assert all(urlparse(u).netloc == "api.predb.net"
                   for u in [site.url, *site.fallback_urls])
        assert all("tag=-foreign" in u
                   for u in [site.url, *site.fallback_urls])
        # Omission headroom (measured 2026-12-19): ~73 curated/day
        # combined and scheduled-run gaps up to ~20h, so the API
        # window and cap must cover well over a day per feed or
        # items fall out unpublished.
        assert all("limit=100" in u
                   for u in [site.url, *site.fallback_urls])
        assert site.max_items == cap
