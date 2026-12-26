import asyncio
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.config import Config, SiteConfig
from core.engine import STALE_FEED_MAX_AGE_DAYS, GenerationEngine
from scraper.parser import ParsedItem


def _recent_wp_date() -> str:
    """A wp-json ``date_gmt`` one day ago.

    Hardcoding a calendar date here is a time bomb: the engine drops a
    feed whose newest item is older than STALE_FEED_MAX_AGE_DAYS (90),
    so a fixed fixture date silently turns these fallback tests red
    ~90 days later -- exactly what stalled the hourly publish on
    2026-12-26, when the 2026-09-26 fixture crossed the threshold.
    """
    return (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")


class _FailingFetcher:
    async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
        raise RuntimeError("challenge page")

    async def close(self) -> None:
        """run() closes the fetcher in a finally block."""


class _FallbackFetcher:
    async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
        if url == "https://sitefilme.com/":
            raise RuntimeError("challenge page")
        if "wp-json/wp/v2/posts" in url:
            return type(
                "FetchResult",
                (),
                {
                    "url": url,
                    "content": (
                        f'[{{"date_gmt":"{_recent_wp_date()}","link":"https://sitefilme.com/post-a/",'
                        '"title":{"rendered":"Recovered Post"},"excerpt":{"rendered":"<p>Recovered</p>"}}]'
                    ),
                    "status_code": 200,
                },
            )()
        raise RuntimeError(f"unexpected url {url}")


class _HtmlRetryFetcher:
    """One chain call per URL: strategy escalation happens inside
    Fetcher.fetch, so the engine sees the recovered page directly."""

    def __init__(self) -> None:
        self.calls = 0

    async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
        if "wp-json/wp/v2/posts" in url or url.endswith("/feed/"):
            raise RuntimeError("unexpected fallback source")
        self.calls += 1
        return type(
            "FetchResult",
            (),
            {
                "url": url,
                "content": (
                    '<html><body><article class="item">'
                    "<h2>Recovered From Alternate HTML</h2>"
                    '<a href="https://example.com/recovered">Read more</a>'
                    "</article></body></html>"
                ),
                "status_code": 200,
            },
        )()


class _FallbackUrlFetcher:
    async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
        if url == "https://sitefilme.com/":
            result = type(
                "FetchResult",
                (),
                {
                    "url": "https://www.56.com/",
                    "content": "<html><body>redirected elsewhere</body></html>",
                    "status_code": 200,
                },
            )()
        elif url == "https://www.sitefilme.com/":
            result = type(
                "FetchResult",
                (),
                {
                    "url": "https://sitefilme.com/",
                    "content": (
                        '<html><body><article class="item">'
                        '<h2>Recovered From Fallback URL</h2>'
                        '<a href="https://example.com/fallback-url">Read more</a>'
                        "</article></body></html>"
                    ),
                    "status_code": 200,
                },
            )()
        else:
            raise RuntimeError(f"unexpected url {url}")

        if validator is not None:
            validator(result)
        return result


def test_deduplicate_items_by_link(tmp_path: Path) -> None:
    site = SiteConfig(
        name="sitefilme",
        url="https://sitefilme.com/",
        method="playwright",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        feed_file="sitefilme.xml",
        category="movies",
        kind="movie",
    )
    engine = GenerationEngine(Config(sites=[site]), tmp_path / "feeds")

    items = engine._deduplicate_items(
        [
            ParsedItem(title="A", link="https://example.com/a", description=None, pub_date=None),
            ParsedItem(title="A 2", link="https://example.com/a", description=None, pub_date=None),
            ParsedItem(title="B", link="https://example.com/b", description=None, pub_date=None),
        ]
    )

    assert [item.link for item in items] == ["https://example.com/a", "https://example.com/b"]


def _future_item(title: str, published: date | datetime | None) -> ParsedItem:
    return ParsedItem(
        title=title,
        link=f"https://example.com/{title.lower()}",
        description=None,
        pub_date=published,  # type: ignore[arg-type]  # bare dates come from all-day iCal events
    )


def _future_filter_site(tmp_path: Path, enabled: bool) -> tuple[GenerationEngine, SiteConfig]:
    site = SiteConfig(
        name="tvmaze-followed-ical",
        url="https://api.tvmaze.com/ical/followed",
        method="http",
        item_selector="",
        title_selector="",
        link_selector="",
        feed_file="tvmaze-followed-ical.xml",
        category="movies",
        kind="movie",
        json_parser="ical",
        exclude_future_items=enabled,
    )
    return GenerationEngine(Config(sites=[site]), tmp_path / "feeds"), site


def test_exclude_future_items_drops_future_dates_only(tmp_path: Path) -> None:
    """Today counts as old enough; an undated item has no evidence of being future."""
    engine, site = _future_filter_site(tmp_path, enabled=True)
    today = datetime.now(UTC).date()
    items = [
        _future_item("Future", datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)),
        _future_item("Today", datetime.combine(today, datetime.min.time(), UTC)),
        _future_item("Older", datetime.combine(today - timedelta(days=1), datetime.min.time(), UTC)),
        _future_item("Undated", None),
    ]

    assert [item.title for item in engine._drop_future_items(items, site)] == [
        "Today",
        "Older",
        "Undated",
    ]


def test_exclude_future_items_is_opt_in(tmp_path: Path) -> None:
    engine, site = _future_filter_site(tmp_path, enabled=False)
    today = datetime.now(UTC).date()
    items = [
        _future_item("Future", datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)),
        _future_item("Older", datetime.combine(today - timedelta(days=1), datetime.min.time(), UTC)),
    ]

    assert [item.title for item in engine._drop_future_items(items, site)] == ["Future", "Older"]


def test_exclude_future_items_compares_in_utc(tmp_path: Path) -> None:
    """A +12:00 timestamp on tomorrow's local date is still today in UTC."""
    engine, site = _future_filter_site(tmp_path, enabled=True)
    today = datetime.now(UTC).date()
    items = [
        _future_item(
            "LocalTomorrowUtcToday",
            datetime.combine(today + timedelta(days=1), datetime.min.time(), timezone(timedelta(hours=12))),
        ),
        _future_item(
            "UtcTomorrow",
            datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC),
        ),
    ]

    assert [item.title for item in engine._drop_future_items(items, site)] == [
        "LocalTomorrowUtcToday"
    ]


def test_exclude_future_items_accepts_all_day_ical_dates(tmp_path: Path) -> None:
    """An all-day iCal DTSTART is a bare ``date``, not a ``datetime``."""
    engine, site = _future_filter_site(tmp_path, enabled=True)
    today = datetime.now(UTC).date()
    items = [
        _future_item("FutureAllDay", today + timedelta(days=1)),
        _future_item("TodayAllDay", today),
    ]

    assert [item.title for item in engine._drop_future_items(items, site)] == ["TodayAllDay"]


def test_exclude_future_items_runs_before_max_items(tmp_path: Path) -> None:
    """A future item must not consume the only ``max_items`` slot.

    Calling the helper directly would not catch the call site moving below the
    truncation, so drive ``_process_site`` and inspect the published feed.
    """
    today = datetime.now(UTC).date()
    future = _future_item(
        "Future", datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)
    )
    aired = _future_item(
        "Aired", datetime.combine(today - timedelta(days=1), datetime.min.time(), UTC)
    )

    class _StubbedEngine(GenerationEngine):
        async def _extract_items(self, site, fetcher):
            return [future, aired]

    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    site = SiteConfig(
        name="tvmaze-followed-ical",
        url="https://api.tvmaze.com/ical/followed",
        method="http",
        item_selector="",
        title_selector="",
        link_selector="",
        feed_file="tvmaze-followed-ical.xml",
        category="movies",
        kind="movie",
        json_parser="ical",
        exclude_future_items=True,
        max_items=1,
    )
    engine = _StubbedEngine(Config(sites=[site]), feeds_dir)

    result = asyncio.run(engine._process_site(site, None))  # type: ignore[arg-type]

    assert result.kind == "ok"
    root = ET.parse(feeds_dir / site.feed_file).getroot()
    assert [item.findtext("title") for item in root.findall(".//item")] == ["Aired"]


def test_wordpress_fallback_skips_html_listing_markers_on_json(tmp_path: Path) -> None:
    """wp-json bodies never contain HTML listing markers; do not reject valid API payloads."""

    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()

    class _Fetcher:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            if url == "https://wp-marker-mismatch.example/":
                raise RuntimeError("html failed")
            if "wp-json/wp/v2/posts" in url:
                result = type(
                    "FetchResult",
                    (),
                    {
                        "url": url,
                        "content": (
                            f'[{{"date_gmt":"{_recent_wp_date()}",'
                            '"link":"https://wp-marker-mismatch.example/hello/",'
                            '"title":{"rendered":"From API"}}]'
                        ),
                        "status_code": 200,
                    },
                )()
                if validator is not None:
                    validator(result)
                return result
            raise RuntimeError(f"unexpected url {url!r}")

    site = SiteConfig(
        name="wplisting",
        url="https://wp-marker-mismatch.example/",
        method="http",
        required_content_marker_groups=(("__only_expected_in_html__",),),
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        feed_file="wplisting.xml",
        category="movies",
        kind="movie",
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)

    asyncio.run(engine._process_site(site, _Fetcher()))

    root = ET.parse(feeds_dir / "wplisting.xml").getroot()
    channel = root.find("channel")
    assert channel is not None
    assert channel.findtext("title") == "wplisting"
    assert channel.findtext("item/title") == "From API"


def test_json_fallback_url_injects_api_key_from_env_but_the_feed_does_not(
    tmp_path, monkeypatch
) -> None:
    """``site.api_key_env`` injects the key into the *request* URL only.

    The config URL stays keyless (no api_key parameter at all), and site.url --
    what the channel link and, via generate_index, the OPML Source link are
    built from -- never receives the key either.
    """
    monkeypatch.setenv("TEST_API_KEY", "s3cr3t-value")
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()

    class _Fetcher:
        seen: list[str] = []

        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            _Fetcher.seen.append(url)
            if "api.example" not in url:
                raise RuntimeError("the website is HTML, not JSON")
            recent = datetime.now(UTC).date().isoformat()
            content = f'{{"results": [{{"id": 42, "title": "A Film", "release_date": "{recent}"}}]}}'
            result = type(
                "FetchResult",
                (),
                {
                    "url": url,
                    "content": content,
                    "status_code": 200,
                },
            )()
            if validator is not None:
                validator(result)
            return result

    site = SiteConfig(
        name="jsonfeed",
        url="https://example.com/",
        method="http",
        item_selector="",
        title_selector="",
        link_selector="",
        json_item_path="results",
        json_title_field="title",
        json_link_field="id",
        json_date_field="release_date",
        fallback_urls=["https://api.example/v1?x=1"],
        api_key_env="TEST_API_KEY",
        feed_file="jsonfeed.xml",
        category="movies",
        kind="movie",
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)

    asyncio.run(engine._process_site(site, _Fetcher()))

    assert "https://api.example/v1?x=1&api_key=s3cr3t-value" in _Fetcher.seen
    # Both the config and the output stay keyless.
    assert all("api_key=" not in url for url in [site.url, *site.fallback_urls])
    assert site.url == "https://example.com/"
    root = ET.parse(feeds_dir / "jsonfeed.xml").getroot()
    assert root.findtext("channel/link") == "https://example.com/"


def test_process_site_uses_wordpress_fallback_when_html_fails(tmp_path: Path) -> None:
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    rss_path = feeds_dir / "sitefilme.xml"

    site = SiteConfig(
        name="sitefilme",
        display_name="SiteFilme",
        url="https://sitefilme.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        feed_file="sitefilme.xml",
        category="movies",
        kind="movie",
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)

    asyncio.run(engine._process_site(site, _FallbackFetcher()))

    root = ET.parse(rss_path).getroot()
    channel = root.find("channel")

    assert channel is not None
    assert channel.findtext("title") == "SiteFilme"
    assert channel.findtext("item/title") == "Recovered Post"
    assert channel.findtext("item/link") == "https://sitefilme.com/post-a/"


def test_process_site_retries_html_with_alternate_method_before_source_fallbacks(
    tmp_path: Path,
) -> None:
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    rss_path = feeds_dir / "sitefilme.xml"

    site = SiteConfig(
        name="sitefilme",
        display_name="SiteFilme",
        url="https://sitefilme.com/",
        method="http",
        item_selector="//article[contains(@class,'item')]",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        feed_file="sitefilme.xml",
        category="movies",
        kind="movie",
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)

    asyncio.run(engine._process_site(site, _HtmlRetryFetcher()))

    root = ET.parse(rss_path).getroot()
    channel = root.find("channel")

    assert channel is not None
    assert channel.findtext("title") == "SiteFilme"
    assert channel.findtext("item/title") == "Recovered From Alternate HTML"
    assert channel.findtext("item/link") == "https://example.com/recovered"


def test_process_site_tries_fallback_url_when_primary_final_host_is_unexpected(
    tmp_path: Path,
) -> None:
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    rss_path = feeds_dir / "sitefilme.xml"

    site = SiteConfig(
        name="sitefilme",
        display_name="SiteFilme",
        url="https://sitefilme.com/",
        method="http",
        item_selector="//article[contains(@class,'item')]",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        feed_file="sitefilme.xml",
        category="movies",
        kind="movie",
        fallback_urls=["https://www.sitefilme.com/"],
        allowed_final_hosts=["sitefilme.com", "www.sitefilme.com"],
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)

    asyncio.run(engine._process_site(site, _FallbackUrlFetcher()))

    root = ET.parse(rss_path).getroot()
    channel = root.find("channel")

    assert channel is not None
    assert channel.findtext("title") == "SiteFilme"
    assert channel.findtext("item/title") == "Recovered From Fallback URL"
    assert channel.findtext("item/link") == "https://example.com/fallback-url"


def test_validate_fetch_result_requires_content_markers(tmp_path: Path) -> None:
    site = SiteConfig(
        name="demo",
        url="https://example.com/",
        method="http",
        item_selector="//a",
        title_selector="text()",
        link_selector="@href",
        feed_file="demo.xml",
        category="movies",
        kind="movie",
        required_content_markers=["listing-grid"],
    )
    engine = GenerationEngine(Config(sites=[site]), tmp_path / "feeds")
    engine._validate_fetch_result(site, "https://example.com/", "<div id='listing-grid'></div>")
    try:
        engine._validate_fetch_result(site, "https://example.com/", "<html></html>")
    except ValueError as exc:
        assert "no group matched" in str(exc) or "Required content marker" in str(exc)
    else:
        raise AssertionError("expected ValueError when required marker absent")


def test_validate_fetch_result_or_groups(tmp_path: Path) -> None:
    site = SiteConfig(
        name="demo",
        url="https://example.com/",
        method="http",
        item_selector="//a",
        title_selector="text()",
        link_selector="@href",
        feed_file="demo.xml",
        category="movies",
        kind="movie",
        required_content_marker_groups=(("alpha", "beta"), ("gamma",)),
    )
    engine = GenerationEngine(Config(sites=[site]), tmp_path / "feeds")
    engine._validate_fetch_result(site, "https://example.com/", "<html>GAMMA only</html>")
    try:
        engine._validate_fetch_result(site, "https://example.com/", "<html>none</html>")
    except ValueError as exc:
        assert "no group matched" in str(exc)
    else:
        raise AssertionError("expected ValueError")


class _AtomRssFetcher:
    async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
        assert method == "http"
        recent = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        result = type(
            "FetchResult",
            (),
            {
                "url": url,
                "content": (
                    '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                    "<title>Movie.2026.1080p.WEB-DL</title>"
                    '<link href="https://www.reddit.com/r/SceneReleases/comments/1abc/movie/"/>'
                    f"<published>{recent}</published>"
                    f"<updated>{recent}</updated>"
                    "<id>t3_1abc</id>"
                    "</entry></feed>"
                ),
                "status_code": 200,
            },
        )()
        if validator is not None:
            validator(result)
        return result


def test_process_site_fetches_native_rss_for_rss_method(tmp_path: Path) -> None:
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    rss_path = feeds_dir / "scenereleases.xml"

    site = SiteConfig(
        name="scenereleases",
        display_name="r/SceneReleases",
        url="https://www.reddit.com/r/SceneReleases/.rss",
        method="rss",
        item_selector="",
        title_selector="",
        link_selector="",
        feed_file="scenereleases.xml",
        category="torrents",
        max_items=25,
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)

    asyncio.run(engine._process_site(site, _AtomRssFetcher()))

    root = ET.parse(rss_path).getroot()
    channel = root.find("channel")
    assert channel is not None
    assert channel.findtext("title") == "r/SceneReleases"
    assert channel.findtext("item/title") == "Movie.2026.1080p.WEB-DL"
    assert channel.findtext("item/link") == "https://www.reddit.com/r/SceneReleases/comments/1abc/movie/"


def test_process_site_rss_fallback_url_when_primary_is_empty(tmp_path: Path) -> None:
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    rss_path = feeds_dir / "scenereleases-fallback.xml"

    class _FailingPrimaryThenFallback:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            from urllib.parse import urlsplit
            if urlsplit(url).hostname == "old.reddit.com":
                recent = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
                result = type(
                    "FetchResult",
                    (),
                    {
                        "url": url,
                        "content": (
                            '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                            "<title>Fallback.Movie.2026</title>"
                            '<link href="https://www.reddit.com/r/SceneReleases/comments/1xyz/fallback/"/>'
                            f"<updated>{recent}</updated>"
                            "<id>t3_1xyz</id>"
                            "</entry></feed>"
                        ),
                        "status_code": 200,
                    },
                )()
                if validator is not None:
                    validator(result)
                return result
            raise RuntimeError("rate limited (429)")

    site = SiteConfig(
        name="scenereleases-fallback",
        url="https://www.reddit.com/r/SceneReleases/.rss",
        fallback_urls=["https://old.reddit.com/r/SceneReleases/.rss"],
        method="rss",
        item_selector="",
        title_selector="",
        link_selector="",
        feed_file="scenereleases-fallback.xml",
        category="torrents",
        max_items=25,
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)

    asyncio.run(engine._process_site(site, _FailingPrimaryThenFallback()))

    root = ET.parse(rss_path).getroot()
    channel = root.find("channel")
    assert channel is not None
    assert channel.findtext("item/title") == "Fallback.Movie.2026"


def test_process_site_rss_falls_back_when_http_returns_challenge_html(tmp_path: Path) -> None:
    """An HTTP 200 HTML challenge (e.g. Substack bot wall) must fail validation
    so the fetcher retries the next strategy instead of publishing a failure feed."""
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    rss_path = feeds_dir / "ddosecrets.xml"

    class _ChallengeThenPlaywrightFetcher:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            strategies = [
                "<html><body>Just a moment...</body></html>",
                "<html><body>Enable JavaScript to continue</body></html>",
                (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<rss version="2.0"><channel><title>Distributed Email of Secrets</title>'
                    "<item><title>Recovered item</title>"
                    "<link>https://ddosecrets.substack.com/p/recovered</link>"
                    "<description>d</description></item></channel></rss>"
                ),
            ]
            for content in strategies:
                result = type(
                    "FetchResult",
                    (),
                    {"url": url, "content": content, "status_code": 200},
                )()
                if validator is None:
                    return result
                try:
                    validator(result)
                    return result
                except Exception:
                    continue
            raise RuntimeError("all strategies returned challenge HTML")

    site = SiteConfig(
        name="ddosecrets",
        display_name="Distributed Email of Secrets",
        url="https://ddosecrets.substack.com/feed",
        method="rss",
        item_selector="",
        title_selector="",
        link_selector="",
        feed_file="ddosecrets.xml",
        category="cyber",
        max_items=30,
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)

    asyncio.run(engine._process_site(site, _ChallengeThenPlaywrightFetcher()))

    root = ET.parse(rss_path).getroot()
    channel = root.find("channel")
    assert channel is not None
    assert channel.findtext("title") == "Distributed Email of Secrets"
    assert channel.findtext("item/title") == "Recovered item"


def test_candidate_rss_urls_prefers_listing_feed(tmp_path: Path) -> None:
    """Listing-specific feeds (e.g. /filme/feed/) come before the root /feed/."""

    site = SiteConfig(
        name="demo",
        url="https://example.com/filme/",
        method="http",
        item_selector="//a",
        title_selector="text()",
        link_selector="@href",
        feed_file="demo.xml",
        category="movies",
        kind="movie",
        fallback_urls=["https://www.example.com/filme/"],
    )
    urls = GenerationEngine._candidate_rss_urls(site)
    assert urls[0] == "https://example.com/filme/feed/"
    assert urls[1] == "https://www.example.com/filme/feed/"
    # Root feed stays in the list for sites that only publish /feed/ at root.
    assert "https://example.com/feed/" in urls
    assert "https://www.example.com/feed/" in urls


def test_filmflix_config_has_listing_marker() -> None:
    from core.config import load_config

    cfg = load_config(Path(__file__).resolve().parents[1] / "config" / "sites.yaml")
    filmflix = next(s for s in cfg.sites if s.name == "filmehd-movies")
    groups = filmflix.required_content_marker_groups
    assert groups
    flat = {m.lower() for g in groups for m in g}
    assert "film-name" in flat


def _site(name: str = "gone") -> SiteConfig:
    return SiteConfig(
        name=name,
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        feed_file=f"{name}.xml",
        category="movies",
        kind="movie",
    )


def _one_item() -> list[ParsedItem]:
    return [
        ParsedItem(
            title="Recovered",
            link="https://example.com/1",
            description="d",
            pub_date=None,
        )
    ]


def _run_engine(engine: GenerationEngine, extract, monkeypatch) -> None:
    """Drive engine.run() with the retry pause removed and a stubbed extract.

    The outcome of a failure is decided in run(), not _process_site, so the
    tests that care about it have to go through run().
    """
    monkeypatch.setattr("core.engine.RETRY_PASS_DELAY_SECONDS", 0)
    monkeypatch.setattr("core.engine.Fetcher", lambda: _FailingFetcher())
    monkeypatch.setattr(engine, "_extract_items", extract)
    asyncio.run(engine.run())


async def _always_fails(site, fetcher):
    # A source that says it is finished, not one having a bad run. These tests
    # are about the deletion path; see TestTransientVsGone for the other half.
    raise RuntimeError("native RSS fetch failed: HTTP 404 Not Found")


async def _always_challenged(site, fetcher):
    """A 200 that is a bot wall rather than the article. Transient."""
    raise RuntimeError("challenge page")


async def _always_times_out(site, fetcher):
    """Six cinema malls timing out at 240s in the same pass. Transient."""
    from core.engine import SiteResult

    return SiteResult(
        site=site.name, kind="failed", detail="Site timed out after 240s"
    )


def test_run_deletes_the_feed_when_a_site_fails_every_pass(tmp_path, monkeypatch) -> None:
    """A source that is genuinely gone leaves no file, not a placeholder.

    Deletion is now reserved for that. A site having one bad run -- a timeout,
    a bot wall, a rate limit -- keeps whatever the last good run published; see
    TestTransientVsGone, and the reason in core.engine._source_is_gone.
    """
    from core.feed import generate_rss

    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    rss_path = feeds_dir / "gone.xml"
    generate_rss(
        [ParsedItem(title="Old Item", link="https://example.com/old", description="", pub_date=None)],
        site_name="Gone",
        site_url="https://example.com/",
        category="blogs",
        output_path=rss_path,
    )
    assert rss_path.exists()

    engine = GenerationEngine(Config(sites=[_site()]), feeds_dir)
    _run_engine(engine, _always_fails, monkeypatch)

    assert not rss_path.exists(), "a failed site must leave no feed file behind"


def test_run_retries_a_site_that_fails_once(tmp_path, monkeypatch) -> None:
    """A transient blip must not cost a feed."""
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    engine = GenerationEngine(
        Config(sites=[_site("flaky")]), feeds_dir
    )

    calls = {"n": 0}

    async def flaky(site, fetcher):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("challenge page")
        return _one_item()

    _run_engine(engine, flaky, monkeypatch)

    assert (feeds_dir / "flaky.xml").exists(), "a site that recovers on retry keeps its feed"
    assert calls["n"] == 2, "the failed site must be retried once"


def test_run_does_not_retry_a_site_that_succeeded(tmp_path, monkeypatch) -> None:
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    engine = GenerationEngine(
        Config(sites=[_site("fine")]), feeds_dir
    )

    calls = {"n": 0}

    async def ok(site, fetcher):
        calls["n"] += 1
        return _one_item()

    _run_engine(engine, ok, monkeypatch)

    assert calls["n"] == 1, "a successful site must not be fetched again"
    assert (feeds_dir / "fine.xml").exists()


def test_run_removes_legacy_sidecars_for_a_dropped_feed(tmp_path, monkeypatch) -> None:
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    rss_path = feeds_dir / "gone.xml"
    atom_path = rss_path.with_suffix(".atom.xml")
    rss_path.write_text("stale rss", encoding="utf-8")
    atom_path.write_text("stale atom", encoding="utf-8")

    engine = GenerationEngine(Config(sites=[_site()]), feeds_dir)
    _run_engine(engine, _always_fails, monkeypatch)

    assert not rss_path.exists()
    assert not atom_path.exists()


def _dated_item(days_old: int) -> ParsedItem:
    when = datetime.now(UTC) - timedelta(days=days_old)
    return ParsedItem(
        title=f"Post {days_old}d",
        link=f"https://example.com/{days_old}d",
        description="d",
        pub_date=when,
    )


class TestStalenessRule:
    """A source that answers but has gone quiet is removed too."""

    def _engine(self, tmp_path: Path) -> GenerationEngine:
        feeds_dir = tmp_path / "feeds"
        feeds_dir.mkdir()
        site = _site("dormant")
        return GenerationEngine(
            Config(sites=[site]), feeds_dir
        )

    def test_age_is_none_when_no_item_is_dated(self):
        """The 20 streaming and cinema feeds carry no pubDate at all.

        Their only date signal is a release year in the title, so treating
        "no date" as "infinitely old" would delete every one of them while they
        serve fresh daily listings.
        """
        undated = [
            ParsedItem(title="Star Wars (2015)", link="https://x/1", description=None, pub_date=None)
        ]
        assert GenerationEngine._staleness_days(undated) is None

    def test_age_uses_the_newest_item_not_the_oldest(self):
        items = [_dated_item(400), _dated_item(3), _dated_item(90)]
        age = GenerationEngine._staleness_days(items)
        assert age is not None and age <= 3

    def test_mixed_dated_and_undated_uses_the_dated_ones(self):
        items = [_dated_item(2), ParsedItem(title="x", link="https://x/2", description=None, pub_date=None)]
        age = GenerationEngine._staleness_days(items)
        assert age is not None and age <= 2

    def test_a_fresh_feed_is_written(self, tmp_path, monkeypatch) -> None:
        engine = self._engine(tmp_path)

        async def extract(site, fetcher):
            return [_dated_item(1)]

        _run_engine(engine, extract, monkeypatch)
        assert (tmp_path / "feeds" / "dormant.xml").exists()

    def test_a_stale_feed_is_removed(self, tmp_path, monkeypatch) -> None:
        """Unreachable is not the only way to deserve deletion."""
        engine = self._engine(tmp_path)
        feeds_dir = tmp_path / "feeds"
        (feeds_dir / "dormant.xml").write_text("previous run", encoding="utf-8")

        async def extract(site, fetcher):
            return [_dated_item(STALE_FEED_MAX_AGE_DAYS + 100)]

        _run_engine(engine, extract, monkeypatch)
        assert not (feeds_dir / "dormant.xml").exists()

    def test_just_inside_the_threshold_is_kept(self, tmp_path, monkeypatch) -> None:
        feeds_dir = tmp_path / "feeds"
        engine = self._engine(tmp_path)

        async def extract(site, fetcher):
            return [_dated_item(STALE_FEED_MAX_AGE_DAYS - 5)]

        _run_engine(engine, extract, monkeypatch)
        assert (feeds_dir / "dormant.xml").exists()

    def test_just_past_the_threshold_is_removed(self, tmp_path, monkeypatch) -> None:
        feeds_dir = tmp_path / "feeds"
        engine = self._engine(tmp_path)

        async def extract(site, fetcher):
            return [_dated_item(STALE_FEED_MAX_AGE_DAYS + 5)]

        _run_engine(engine, extract, monkeypatch)
        assert not (feeds_dir / "dormant.xml").exists()

    def test_threshold_is_90_days(self) -> None:
        """Pinned deliberately, not by accident.

        At 30 days this rule deleted vedem-just (63 days quiet) and doublepulsar
        (59) — both sites alive, returning 200, publishing irregularly. Small
        sources post when they have news, not on a schedule, so a threshold tuned
        to the news blogs punishes exactly the small blogs in the list.
        """
        assert STALE_FEED_MAX_AGE_DAYS == 90

    def test_a_silent_but_reachable_source_is_kept(self, tmp_path, monkeypatch) -> None:
        """The real vedem-just case: site up, nothing published for two months."""
        feeds_dir = tmp_path / "feeds"
        engine = self._engine(tmp_path)

        async def extract(site, fetcher):
            return [_dated_item(63)]

        _run_engine(engine, extract, monkeypatch)
        assert (feeds_dir / "dormant.xml").exists()

    def test_a_stale_site_is_not_retried(self, tmp_path, monkeypatch) -> None:
        """Only a *failed* fetch is worth a second attempt. A quiet source will
        still be quiet 45 s later, and retrying it doubles the run's wall time
        for nothing."""
        engine = self._engine(tmp_path)
        calls = {"n": 0}

        async def extract(site, fetcher):
            calls["n"] += 1
            return [_dated_item(STALE_FEED_MAX_AGE_DAYS + 100)]

        _run_engine(engine, extract, monkeypatch)
        assert calls["n"] == 1


class TestFailureReportFields:
    """The CI step that builds logs/failed_feeds.txt parses feed_generation.log
    for event=="site.error" and reads payload["error"]. A renamed field turns
    the whole report into "<site>: None" without failing anything."""

    def _events(self, monkeypatch) -> list[dict]:

        captured: list[dict] = []

        class _Capture:
            def __init__(self, name, level="info"):
                pass

            def __getattr__(self, _name):
                def _log(event, **fields):
                    captured.append({"event": event, **fields})

                return _log

        import core.engine as engine_mod

        class _Logger:
            def __getattr__(self, _name):
                def _log(event, **fields):
                    captured.append({"event": event, **fields})

                return _log

        monkeypatch.setattr(engine_mod, "logger", _Logger())
        return captured

    def test_site_error_carries_an_error_field(self, tmp_path, monkeypatch) -> None:
        captured = self._events(monkeypatch)
        engine = GenerationEngine(
            Config(sites=[_site("boom")]), tmp_path / "feeds"
        )
        (tmp_path / "feeds").mkdir(exist_ok=True)
        _run_engine(engine, _always_fails, monkeypatch)

        errors = [e for e in captured if e["event"] == "site.error"]
        assert errors, "a failed site must emit site.error"
        for e in errors:
            assert e.get("error"), f"site.error has no 'error' field: {e}"
            assert e["error"]

    def test_stale_uses_its_own_field_and_does_not_emit_site_error(
        self, tmp_path, monkeypatch
    ) -> None:
        captured = self._events(monkeypatch)
        feeds_dir = tmp_path / "feeds"
        feeds_dir.mkdir()
        engine = GenerationEngine(
            Config(sites=[_site("quiet")]), feeds_dir
        )

        async def extract(site, fetcher):
            return [_dated_item(STALE_FEED_MAX_AGE_DAYS + 200)]

        _run_engine(engine, extract, monkeypatch)

        assert not [e for e in captured if e["event"] == "site.error"], (
            "a stale feed is not a generation failure and must stay out of "
            "failed_feeds.txt"
        )
        stale = [e for e in captured if e["event"] == "site.feed_stale"]
        # One event when staleness is detected, one when the file is removed.
        assert stale
        assert any(e.get("reason") for e in stale), stale


class TestTransientVsGone:
    """Whether a failed feed's published file gets unlinked is the one
    irreversible thing the pipeline does, and it used to hang on a single bad
    run. A 240s timeout is the definition of transient; deleting on it removed
    six healthy cinema feeds in one pass, and four established blogs whose
    "failed to parse RSS XML" was a bot challenge served to the datacenter
    address. All seven were back an hour later.
    """

    @pytest.mark.parametrize(
        "detail",
        [
            "Site timed out after 240s",
            "Page.goto: net::ERR_CONNECTION_REFUSED at https://www.revoblog.ro/feed/",
            "net::ERR_NAME_NOT_RESOLVED",
            "Failed to fetch 'https://www.computerblog.ro/feed': Failed to parse RSS XML",
            "HTTP 429 Too Many Requests",
            "net::ERR_CONNECTION_RESET",
            "Temporary failure in name resolution",
            "Just a moment... checking your browser before accessing",
            "net::ERR_HTTP_RESPONSE_CODE_FAILURE",
            "HTTP 403 Forbidden",
            "HTTP 500 Internal Server Error",
            "HTTP 503 Service Unavailable",
        ],
    )
    def test_a_bad_run_keeps_the_previous_feed(self, detail):
        from core.engine import _source_is_gone

        assert _source_is_gone(detail) is False, detail

    @pytest.mark.parametrize(
        "detail",
        [
            "native RSS fetch failed (https://x/feed): HTTP 404 Not Found",
            "Feed not found (404)",
            "HTTP 410 Gone",
            "the feed has been removed by the publisher",
        ],
    )
    def test_a_source_that_says_it_is_gone_is_still_dropped(self, detail):
        from core.engine import _source_is_gone

        assert _source_is_gone(detail) is True, detail

    def test_an_unrecognised_failure_is_treated_as_transient(self):
        """One-sided on purpose: being wrong this way leaves a stale feed for a
        run, and being wrong the other way deletes a healthy source."""
        from core.engine import _source_is_gone

        assert _source_is_gone("something nobody has seen before") is False
        assert _source_is_gone("") is False

    def test_a_404_inside_a_bot_wall_message_is_not_misread(self):
        """The transient patterns are checked first, so a challenge page that
        happens to mention a 404 keeps the feed."""
        from core.engine import _source_is_gone

        assert _source_is_gone("challenge page returned 404 for the asset") is False

    def test_the_engine_does_not_delete_on_a_transient_failure(self, tmp_path, monkeypatch):
        """End to end through the real loop: a timed-out site must leave its
        published file in place."""

        from core.engine import GenerationEngine

        feeds = tmp_path / "feeds"
        feeds.mkdir()
        published = feeds / "cinema.xml"
        published.write_text(
            '<?xml version="1.0"?><rss><channel><title>keep me</title>'
            "<item><title>yesterday</title></item></channel></rss>",
            encoding="utf-8",
        )
        engine = GenerationEngine(
            Config(sites=[_site("cinema")]), feeds
        )
        _run_engine(engine, _always_times_out, monkeypatch)

        assert published.exists(), "a transient failure deleted a published feed"

    def test_the_engine_keeps_the_feed_when_every_pass_is_challenged(
        self, tmp_path, monkeypatch
    ):
        """The exact case from a real run: four established blogs were dropped
        for "failed to parse RSS XML" while serving valid RSS to a residential
        IP, because the datacenter address was handed a bot wall."""
        from core.feed import generate_rss

        feeds = tmp_path / "feeds"
        feeds.mkdir()
        rss = feeds / "cinema.xml"
        generate_rss(
            [ParsedItem(title="Old", link="https://example.com/old", description="", pub_date=None)],
            site_name="Cinema",
            site_url="https://example.com/",
            category="movies",
            output_path=rss,
        )
        engine = GenerationEngine(
            Config(sites=[_site("cinema")]), feeds
        )
        _run_engine(engine, _always_challenged, monkeypatch)
        assert rss.exists(), "a bot wall deleted a published feed"


class TestSeededFeedsSurviveTransientFailures:
    """The engine keeps a published feed through a *transient* failure.

    `feeds/*.xml` is gitignored, so a CI checkout would normally start empty and
    "keep the last good feed on a transient failure" would have nothing to keep;
    `_published_age_days()` -- the valve that drops a source which is dead *and*
    answers 5xx -- would always read None. Five healthy feeds were once deleted
    in one run for "Failed to parse RSS XML" and "ERR_CONNECTION_REFUSED": the
    two canonical transient errors the rule exists to survive.

    These seed the directory directly and pin the engine's behaviour: a transient
    failure keeps the feed, a persistent one deletes it, and a stale feed is
    dropped even on a transient failure. The commit-back model means CI exercises
    the same path: a checkout carries the previous run's feeds, so the transient
    carry-forward has state to read there too.
    """

    @staticmethod
    def _engine(tmp_path, name, *, with_feed=True, days=1):

        from datetime import UTC, datetime, timedelta
        from email.utils import format_datetime

        from core.config import Config
        from core.engine import GenerationEngine

        feeds = tmp_path / "feeds"
        feeds.mkdir()
        if with_feed:
            when = format_datetime(datetime.now(UTC) - timedelta(days=days), usegmt=True)
            (feeds / f"{name}.xml").write_text(
                '<?xml version="1.0"?><rss><channel><title>t</title>'
                f"<item><title>x</title><pubDate>{when}</pubDate></item>"
                "</channel></rss>",
                encoding="utf-8",
            )
        return GenerationEngine(
            Config(sites=[_site(name)]), feeds
        )

    @pytest.mark.parametrize(
        "detail",
        [
            "Failed to parse RSS XML",
            "net::ERR_CONNECTION_REFUSED",
            "timed out after 240s",
            "HTTP 500 Internal Server Error",
            "rate limited",
        ],
    )
    def test_a_transient_failure_keeps_the_seeded_feed(
        self, tmp_path, detail, monkeypatch
    ):
        from core.engine import SiteResult

        # The retry pass sleeps between attempts; without this the outcome is
        # right and the suite takes four minutes longer.
        monkeypatch.setattr("core.engine.RETRY_PASS_DELAY_SECONDS", 0)
        engine = self._engine(tmp_path, "s")
        before = (tmp_path / "feeds" / "s.xml").read_bytes()

        async def _pass(sites, fetcher):
            return [
                SiteResult(site=s.name, kind="failed", detail=detail) for s in sites
            ]

        engine._run_pass = _pass
        asyncio.run(engine.run())
        assert (tmp_path / "feeds" / "s.xml").read_bytes() == before, (
            f"a transient failure ({detail!r}) discarded a healthy feed"
        )

    def test_a_persistent_failure_still_deletes_the_seeded_feed(
        self, tmp_path, monkeypatch
    ):
        from core.engine import SiteResult

        monkeypatch.setattr("core.engine.RETRY_PASS_DELAY_SECONDS", 0)
        engine = self._engine(tmp_path, "s")

        async def _pass(sites, fetcher):
            return [
                SiteResult(site=s.name, kind="failed", detail="HTTP 404 Not Found")
                for s in sites
            ]

        engine._run_pass = _pass
        asyncio.run(engine.run())
        assert not (tmp_path / "feeds" / "s.xml").exists(), (
            "seeding turned into a way to keep a dead feed alive"
        )

    def test_a_transient_failure_still_drops_a_long_dead_seeded_feed(
        self, tmp_path, monkeypatch
    ):
        """The valve that reads the published file's age has a file to read
        because the seed supplies one; without it the valve always read None."""
        from core.engine import SiteResult

        monkeypatch.setattr("core.engine.RETRY_PASS_DELAY_SECONDS", 0)
        engine = self._engine(tmp_path, "s", days=200)

        async def _pass(sites, fetcher):
            return [
                SiteResult(site=s.name, kind="failed", detail="HTTP 500")
                for s in sites
            ]

        engine._run_pass = _pass
        asyncio.run(engine.run())
        assert not (tmp_path / "feeds" / "s.xml").exists(), (
            "a seeded feed nobody has refreshed in 200 days was kept"
        )


def test_min_items_refuses_a_half_rendered_listing(tmp_path: Path) -> None:
    """A bot-challenged or half-hydrated page renders one card instead of the
    listing: pontv shipped a feed whose single item was "1 (2026)" linking to
    /movies/1. Publishing that replaces a healthy feed with junk, so the site
    must fail -- and a transient failure keeps the last good copy instead of
    dropping the feed."""
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()

    class _OneCardFetcher:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            result = type(
                "FetchResult",
                (),
                {
                    "url": url,
                    "content": (
                        '<html><body><a href="/movies/1"><div class="c">'
                        "<h3>1</h3></div></a></body></html>"
                    ),
                    "status_code": 200,
                },
            )()
            if validator is not None:
                validator(result)
            return result

    def _site(name: str, min_items: int) -> SiteConfig:
        return SiteConfig(
            name=name,
            url="https://pontv.to/movies",
            method="http",
            item_selector="//a[contains(@href, '/movies/')]",
            title_selector="normalize-space(.//h3)",
            link_selector="concat('https://pontv.to', @href)",
            feed_file=f"{name}.xml",
            category="movies",
            kind="movie",
            min_items=min_items,
        )

    guarded = _site("pontv-guarded", 10)
    engine = GenerationEngine(
        Config(sites=[guarded]), feeds_dir
    )
    result = asyncio.run(engine._process_site(guarded, _OneCardFetcher()))
    assert result.kind == "failed"
    assert "10 required" in (result.detail or "")
    assert not (feeds_dir / "pontv-guarded.xml").exists()

    # The same one-card page publishes fine without the guard -- it is the
    # guard, not the fetch, that rejects it.
    unguarded = _site("pontv-unguarded", 0)
    engine2 = GenerationEngine(
        Config(sites=[unguarded]), feeds_dir
    )
    result2 = asyncio.run(engine2._process_site(unguarded, _OneCardFetcher()))
    assert result2.kind == "ok"
    assert (feeds_dir / "pontv-unguarded.xml").exists()


class TestInvalidXmlFailureIsTransient:
    def test_generated_invalid_xml_keeps_the_last_good_feed(self):
        """The validity gate in core.feed raises instead of replacing the
        previous feed; the engine must classify that as transient, never as
        a source that is gone (which would unlink the last good copy)."""
        from core.engine import _source_is_gone

        detail = (
            "generated feed for rapid7 is not valid XML: "
            "not well-formed (invalid token): line 18, column 0"
        )
        assert _source_is_gone(detail) is False


def test_rss_merge_listing_items_merged_sorted_deduped(tmp_path: Path) -> None:
    """A category excluded from the native feed merges in from its
    archive listing: date-sorted, deduped by link (GUID = link, so the
    shared item keeps its identity), relative links resolved."""
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()
    # Relative dates: hardcoded Dec 2026 fixtures would cross the
    # 90-day stale-feed threshold in Mar 2027 (same bomb as #151).
    from email.utils import format_datetime

    months = [
        "ianuarie", "februarie", "martie", "aprilie", "mai", "iunie",
        "iulie", "august", "septembrie", "octombrie", "noiembrie",
        "decembrie",
    ]
    now = datetime.now(UTC)

    def ro_title(days_ago: int) -> str:
        day = now - timedelta(days=days_ago)
        return f"Cafeaua, {day.day} {months[day.month - 1]} {day.year}"

    def rfc(days_ago: int) -> str:
        return format_datetime(now - timedelta(days=days_ago))

    class _MergeFetcher:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            if url.endswith("/feed/"):
                content = (
                    '<?xml version="1.0"?><rss version="2.0"><channel>'
                    "<title>Blog</title>"
                    "<item><title>Regular</title>"
                    "<link>https://example.com/regular/</link>"
                    f"<pubDate>{rfc(2)}</pubDate></item>"
                    "<item><title>Shared</title>"
                    "<link>https://example.com/cafeaua-18/</link>"
                    f"<pubDate>{rfc(4)}</pubDate></item>"
                    "</channel></rss>"
                )
            elif url.endswith("/page/2/"):
                content = (
                    "<html><body><article><h2>"
                    f'<a href="/cafeaua-15/">{ro_title(7)}</a>'
                    "</h2></article></body></html>"
                )
            else:
                content = (
                    "<html><body>"
                    "<article><h2>"
                    f'<a href="/cafeaua-22/">{ro_title(0)}</a>'
                    "</h2><p>excerpt</p></article>"
                    "<article><h2>"
                    '<a href="https://example.com/cafeaua-18/">'
                    f"{ro_title(4)}</a>"
                    "</h2></article>"
                    "</body></html>"
                )
            result = type(
                "FetchResult", (), {"url": url, "content": content, "status_code": 200}
            )()
            if validator is not None:
                validator(result)
            return result

    site = SiteConfig(
        name="merge-demo",
        url="https://example.com/feed/",
        method="rss",
        item_selector="//h2[a[contains(@href,'cafeaua-')]]/..",
        title_selector="normalize-space(.//h2/a)",
        link_selector="normalize-space(.//h2/a/@href)",
        date_selector="normalize-space((.//time)[1])",
        merge_listing_urls=["https://example.com/category/cafeaua/"],
        merge_listing_pages=2,
        feed_file="merge-demo.xml",
        category="blogs",
        kind="article",
        max_items=40,
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)
    asyncio.run(engine._process_site(site, _MergeFetcher()))

    root = ET.parse(feeds_dir / "merge-demo.xml").getroot()
    items = root.findall("./channel/item")
    titles = [i.findtext("title") for i in items]
    assert sorted(titles) == sorted(
        [ro_title(7), ro_title(0), "Regular", "Shared"]
    )
    guids = [i.findtext("guid") for i in items]
    assert "https://example.com/cafeaua-22/" in guids
    assert guids.count("https://example.com/cafeaua-18/") == 1


def test_rss_merge_listing_failure_raises(tmp_path: Path) -> None:
    """A dead merge source must fail the site (keep-last-good), not
    publish the native feed alone and drop the category silently."""
    feeds_dir = tmp_path / "feeds"
    feeds_dir.mkdir()

    class _DeadArchiveFetcher:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            if url.endswith("/feed/"):
                content = (
                    '<?xml version="1.0"?><rss version="2.0"><channel>'
                    "<title>Blog</title><item><title>Regular</title>"
                    "<link>https://example.com/regular/</link></item>"
                    "</channel></rss>"
                )
                result = type(
                    "FetchResult",
                    (),
                    {"url": url, "content": content, "status_code": 200},
                )()
                if validator is not None:
                    validator(result)
                return result
            raise RuntimeError("archive 503")

    site = SiteConfig(
        name="merge-dead",
        url="https://example.com/feed/",
        method="rss",
        item_selector="//article[.//h2/a]",
        title_selector="normalize-space(.//h2/a)",
        link_selector="normalize-space(.//h2/a/@href)",
        merge_listing_urls=["https://example.com/category/cafeaua/"],
        feed_file="merge-dead.xml",
        category="blogs",
        kind="article",
    )
    engine = GenerationEngine(Config(sites=[site]), feeds_dir)
    try:
        asyncio.run(engine._extract_items(site, _DeadArchiveFetcher()))
    except RuntimeError as exc:
        assert "archive 503" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_gabriel_ursan_merges_cafeaua_archive() -> None:
    from core.config import load_config

    cfg = load_config(Path(__file__).resolve().parents[1] / "config" / "sites.yaml")
    site = next(s for s in cfg.sites if s.name == "gabriel-ursan")
    assert site.max_items == 40
    assert site.merge_listing_urls == [
        "https://gabrielursan.ro/category/cafeaua-cu-stiri/"
    ]
    assert site.merge_listing_pages == 4


def test_romanian_month_dates_parse() -> None:
    from scraper.parser import Parser

    parsed = Parser._try_parse_date("22 decembrie 2026")
    assert parsed is not None
    assert (parsed.year, parsed.month, parsed.day) == (2026, 12, 22)


def _listing_html(*slugs: str) -> str:
    cards = "".join(
        f'<article><h2>{slug}</h2><a href="https://example.com/{slug}">x</a></article>'
        for slug in slugs
    )
    return f"<html><body>{cards}</body></html>"


def _paged_site() -> SiteConfig:
    return SiteConfig(
        name="paged-demo",
        url="https://example.com/movies",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        feed_file="paged-demo.xml",
        category="movies",
        kind="movie",
        max_items=72,
        pages=3,
        min_items=2,
    )


def test_extra_pages_fall_back_to_query_pagination(tmp_path: Path) -> None:
    """hydrahd shape: /page/N/ redirects to page 1 (duplicates only),
    ?page=N carries the older items. The distinct-item acceptance
    must reject the duplicate page and take the query page, then
    prefer the query shape for page 3 without re-trying the path."""
    calls: list[str] = []

    class _Fetcher:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            calls.append(url)
            if url.endswith("?page=2"):
                content = _listing_html("c", "d")
            elif url.endswith("?page=3"):
                content = _listing_html("e", "f")
            else:  # page 1 and the /page/N/ duplicates of it
                content = _listing_html("a", "b")
            result = type(
                "FetchResult", (), {"url": url, "content": content, "status_code": 200}
            )()
            if validator is not None:
                validator(result)
            return result

    site = _paged_site()
    engine = GenerationEngine(Config(sites=[site]), tmp_path)
    items = asyncio.run(engine._extract_items(site, _Fetcher()))
    assert [i.link.rsplit("/", 1)[-1] for i in items] == ["a", "b", "c", "d", "e", "f"]
    assert "https://example.com/movies/page/2/" in calls
    assert "https://example.com/movies?page=2" in calls
    # Winning shape first: page 3 never re-tries the path form.
    assert "https://example.com/movies/page/3/" not in calls


def test_extra_pages_path_pagination_still_preferred(tmp_path: Path) -> None:
    """fsonline shape: /page/N/ yields distinct items, so the query
    shape is never requested."""
    calls: list[str] = []

    class _Fetcher:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            calls.append(url)
            if url.endswith("/page/2/"):
                content = _listing_html("c", "d")
            elif url.endswith("/page/3/"):
                content = _listing_html("e", "f")
            else:
                content = _listing_html("a", "b")
            result = type(
                "FetchResult", (), {"url": url, "content": content, "status_code": 200}
            )()
            if validator is not None:
                validator(result)
            return result

    site = _paged_site()
    engine = GenerationEngine(Config(sites=[site]), tmp_path)
    items = asyncio.run(engine._extract_items(site, _Fetcher()))
    assert len(items) == 6
    assert not any("?page=" in url for url in calls)


def test_extra_pages_no_distinct_items_keeps_first_page_only(tmp_path: Path) -> None:
    """Both shapes duplicate page 1: publish page 1 exactly once --
    duplicates must not inflate the item list toward the cap."""
    class _Fetcher:
        async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
            result = type(
                "FetchResult",
                (),
                {"url": url, "content": _listing_html("a", "b"), "status_code": 200},
            )()
            if validator is not None:
                validator(result)
            return result

    site = _paged_site()
    engine = GenerationEngine(Config(sites=[site]), tmp_path)
    items = asyncio.run(engine._extract_items(site, _Fetcher()))
    assert [i.link.rsplit("/", 1)[-1] for i in items] == ["a", "b"]


def _previous_feed(tmp_path: Path, slugs: list[str]) -> None:
    items = "".join(
        "<item>"
        f"<title>{slug} (2026)</title>"
        f"<link>https://example.com/{slug}</link>"
        f"<guid>https://example.com/{slug}</guid>"
        "<pubDate>Tue, 22 Dec 2026 12:38:56 +0000</pubDate>"
        "<category>movies</category>"
        f"<content:encoded><![CDATA[<p>Enriched {slug}</p>]]></content:encoded>"
        "</item>"
        for slug in slugs
    )
    (tmp_path / "paged-demo.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        f"<channel><title>Demo</title>{items}</channel></rss>",
        encoding="utf-8",
    )


class _FirstPageOnlyFetcher:
    """Pagination yields no distinct items, the hydrahd production shape."""

    async def fetch(self, url: str, method: str = "http", validator=None, **kwargs):
        result = type(
            "FetchResult",
            (),
            {"url": url, "content": _listing_html("a", "b"), "status_code": 200},
        )()
        if validator is not None:
            validator(result)
        return result


def test_paged_site_retains_previous_items_below_cap(tmp_path: Path) -> None:
    """Extra pages yield nothing: items that fell off page 1 are
    retained from the previous publish so the window accumulates
    toward the cap instead of resetting to one listing page.
    Fresh items win duplicates; retained keep body/GUID/date."""
    _previous_feed(tmp_path, ["b", "c", "d"])
    site = _paged_site()
    engine = GenerationEngine(Config(sites=[site]), tmp_path)
    items = asyncio.run(engine._collect_items(site, _FirstPageOnlyFetcher()))
    assert [i.link.rsplit("/", 1)[-1] for i in items] == ["a", "b", "c", "d"]
    retained = items[2]
    assert retained.guid == "https://example.com/c"
    assert retained.description == "<p>Enriched c</p>"
    assert retained.pub_date is not None
    assert retained.categories == ["movies"]


def test_mirror_site_retains_previous_items_by_identity(
    tmp_path: Path,
) -> None:
    """Mirror shape: retention reads the primary's published feed
    (the backup's own feed_file is never published) and dedupes by
    identity GUID, since the same item's link differs by host. A
    legacy link GUID must not resurrect a duplicate of a fresh
    item; retained items keep their published GUID, and a missing
    GUID is filled with the identity GUID."""
    (tmp_path / "paged-demo.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        "<channel><title>Demo</title>"
        "<item><title>b</title>"
        "<link>https://mirror.example/b</link>"
        "<guid>https://mirror.example/b</guid>"
        "<pubDate>Tue, 22 Dec 2026 12:38:56 +0000</pubDate>"
        "<content:encoded><![CDATA[<p>Old b</p>]]></content:encoded>"
        "</item>"
        "<item><title>c</title>"
        "<link>https://mirror.example/c</link>"
        "<guid>urn:rss-generator:paged-demo:movie:c:no-year</guid>"
        "<pubDate>Tue, 22 Dec 2026 12:38:56 +0000</pubDate>"
        "<content:encoded><![CDATA[<p>Enriched c</p>]]></content:encoded>"
        "</item>"
        "<item><title>d</title>"
        "<link>https://mirror.example/d</link>"
        "<pubDate>Tue, 22 Dec 2026 12:38:56 +0000</pubDate>"
        "</item>"
        "</channel></rss>",
        encoding="utf-8",
    )
    site = _paged_site()
    site = SiteConfig(**{**site.__dict__, "feed_file": "backup-demo.xml"})
    engine = GenerationEngine(Config(sites=[site]), tmp_path)
    items = asyncio.run(
        engine._collect_items(
            site,
            _FirstPageOnlyFetcher(),
            identity_namespace="paged-demo",
            previous_feed_file="paged-demo.xml",
        )
    )
    assert [i.title for i in items] == ["a", "b", "c", "d"]
    assert items[2].link == "https://mirror.example/c"
    assert items[2].guid == "urn:rss-generator:paged-demo:movie:c:no-year"
    assert items[2].description == "<p>Enriched c</p>"
    assert items[3].guid == "urn:rss-generator:paged-demo:movie:d:no-year"


def test_retention_respects_cap(tmp_path: Path) -> None:
    _previous_feed(tmp_path, [f"old{n}" for n in range(100)])
    site = _paged_site()
    engine = GenerationEngine(Config(sites=[site]), tmp_path)
    items = asyncio.run(engine._collect_items(site, _FirstPageOnlyFetcher()))
    assert len(items) == 72
    assert items[0].link.endswith("/a")


def test_no_retention_when_pagination_fills_cap(tmp_path: Path) -> None:
    """fsonline shape: pagination reaches the cap, previous items
    that fell off are not resurrected."""
    _previous_feed(tmp_path, ["stale"])
    site = _paged_site()
    site = SiteConfig(**{**site.__dict__, "max_items": 2})
    engine = GenerationEngine(Config(sites=[site]), tmp_path)
    items = asyncio.run(engine._collect_items(site, _FirstPageOnlyFetcher()))
    assert [i.link.rsplit("/", 1)[-1] for i in items] == ["a", "b"]


def test_no_retention_for_unpaged_site(tmp_path: Path) -> None:
    _previous_feed(tmp_path, ["stale"])
    site = _paged_site()
    site = SiteConfig(**{**site.__dict__, "pages": 1})
    engine = GenerationEngine(Config(sites=[site]), tmp_path)
    items = asyncio.run(engine._collect_items(site, _FirstPageOnlyFetcher()))
    assert [i.link.rsplit("/", 1)[-1] for i in items] == ["a", "b"]
