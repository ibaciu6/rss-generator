from pathlib import Path
from urllib.parse import urlparse

import pytest

from core.config import (
    Config,
    SiteConfig,
    _parse_content_modules,
    _parse_player_servers,
    _parse_postprocess,
    load_config,
    resolve_feed_files,
)


def test_load_config_example(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  sitefilme:
    url: "https://sitefilme.com/"
    method: "playwright"
    item_selector: "//article"
    title_selector: ".//h2/a/text()"
    link_selector: ".//h2/a/@href"
    description_selector: ".//p/text()"
    feed_file: "sitefilme.xml"
    category: "blogs"
    kind: "article"
    fallback_urls:
      - "https://www.sitefilme.com/"
    blocked_final_hosts:
      - "56.com"
    allowed_final_hosts:
      - "sitefilme.com"
    allow_empty_title: true
    detail_method: "http"
    detail_title_selector: "//h1/text()"
    detail_description_selector: "//meta[@name='description']/@content"
    max_items: 24
""",
        encoding="utf-8",
    )

    cfg: Config = load_config(cfg_path)
    assert len(cfg.sites) == 1
    site = cfg.sites[0]
    assert site.name == "sitefilme"
    assert site.url == "https://sitefilme.com/"
    assert site.method == "playwright"
    assert site.feed_file == "sitefilme.xml"
    assert site.fallback_urls == ["https://www.sitefilme.com/"]
    assert site.blocked_final_hosts == ["56.com"]
    assert site.allowed_final_hosts == ["sitefilme.com"]
    assert site.allow_empty_title is True
    assert site.detail_method == "http"
    assert site.detail_title_selector == "//h1/text()"
    assert site.detail_description_selector == "//meta[@name='description']/@content"
    assert site.max_items == 24


def test_keep_titles_is_read_from_the_site_config(tmp_path: Path) -> None:
    """uindex publishes the torrent name exactly as the tracker writes it
    ("Crooked Miles (2026) [720p] [WEBRip]"). `load_config` builds SiteConfig
    from explicit kwargs rather than `**cfg`, so a field that is never passed
    silently reads as its default -- the flag must actually reach the site."""
    base = """
sites:
  uindex:
    url: "https://uindex.org/"
    method: "http"
    item_selector: "//tr"
    title_selector: ".//a/text()"
    link_selector: ".//a/@href"
    feed_file: "uindex.xml"
    category: "blogs"
    kind: "article"
"""
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(base, encoding="utf-8")
    assert load_config(cfg_path).sites[0].keep_titles is False
    cfg_path.write_text(base + "    keep_titles: true\n", encoding="utf-8")
    assert load_config(cfg_path).sites[0].keep_titles is True


def test_exclude_future_items_is_read_from_the_site_config(tmp_path: Path) -> None:
    """The flag reaches SiteConfig via load_config's explicit kwargs, not its default."""
    base = """
sites:
  tvmaze:
    url: "https://api.tvmaze.com/ical/followed"
    method: "http"
    item_selector: ""
    title_selector: ""
    link_selector: ""
    feed_file: "tvmaze.xml"
    category: "blogs"
    kind: "article"
    json_parser: "ical"
"""
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(base, encoding="utf-8")
    assert load_config(cfg_path).sites[0].exclude_future_items is False
    cfg_path.write_text(base + "    exclude_future_items: true\n", encoding="utf-8")
    assert load_config(cfg_path).sites[0].exclude_future_items is True


def test_excerpt_only_is_read_from_the_site_config(tmp_path: Path) -> None:
    """Default off; the flag reaches SiteConfig via load_config's explicit
    kwargs. A field never passed would silently read as False and the
    blocked sites would keep fetching into a 403 wall every run."""
    base = """
sites:
  ghacks:
    url: "https://www.ghacks.net/feed/"
    method: "rss"
    feed_file: "ghacks.xml"
    category: "blogs"
    kind: "article"
"""
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(base, encoding="utf-8")
    assert load_config(cfg_path).sites[0].excerpt_only is False
    cfg_path.write_text(base + "    excerpt_only: true\n", encoding="utf-8")
    assert load_config(cfg_path).sites[0].excerpt_only is True


def test_load_config_required_content_marker_groups(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  demo:
    url: "https://example.com/"
    method: "http"
    item_selector: "//a"
    title_selector: "text()"
    link_selector: "@href"
    category: "blogs"
    kind: "article"
    required_content_marker_groups:
      - ["a", "b"]
      - ["c"]
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    site = cfg.sites[0]
    assert site.required_content_marker_groups == (("a", "b"), ("c",))


def test_load_config_normalizes_httpx_method(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  hackernews:
    url: "https://news.ycombinator.com/"
    method: "httpx"
    item_selector: "//tr"
    title_selector: ".//a/text()"
    link_selector: ".//a/@href"
    category: "blogs"
    kind: "article"
""",
        encoding="utf-8",
    )

    cfg = load_config(cfg_path)

    assert cfg.sites[0].method == "http"


def test_load_config_accepts_rss_method_without_xpath_selectors(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  scenereleases:
    url: "https://www.reddit.com/r/SceneReleases/.rss"
    method: "rss"
    feed_file: "scenereleases.xml"
    category: "torrents"
    kind: "series"
    language: "en"
    max_items: 25
""",
        encoding="utf-8",
    )

    cfg = load_config(cfg_path)

    assert len(cfg.sites) == 1
    site = cfg.sites[0]
    assert site.method == "rss"
    assert site.feed_file == "scenereleases.xml"
    assert site.max_items == 25


def test_load_config_rejects_unknown_method(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  demo:
    url: "https://example.com/"
    method: "requests"
    item_selector: "//article"
    title_selector: ".//h2/text()"
    link_selector: ".//a/@href"
    category: "blogs"
    kind: "article"
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Invalid method: requests"):
        load_config(cfg_path)


def test_load_config_rejects_unknown_key(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  demo:
    url: "https://example.com/"
    method: "http"
    item_selector: "//article"
    title_selector: ".//h2/text()"
    link_selector: ".//a/@href"
    category: "blogs"
    kind: "article"
    max_itemz: 24
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Unknown configuration key"):
        load_config(cfg_path)


def test_load_config_rejects_duplicate_feed_file(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  first:
    url: "https://first.example/"
    method: "http"
    item_selector: "//article"
    title_selector: ".//h2/text()"
    link_selector: ".//a/@href"
    feed_file: "shared.xml"
    category: "blogs"
    kind: "article"
  second:
    url: "https://second.example/"
    method: "http"
    item_selector: "//article"
    title_selector: ".//h2/text()"
    link_selector: ".//a/@href"
    feed_file: "shared.xml"
    category: "blogs"
    kind: "article"
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Duplicate feed_file"):
        load_config(cfg_path)


def test_production_sites_yaml_has_trailer_and_imdb_without_quoted_youtube_query() -> None:

    cfg = load_config(Path("config/sites.yaml"))
    for site in cfg.sites:
        # Native RSS/Atom feeds carry their own descriptions; no XPath selectors.
        # JSON API feeds (TMDB, etc.) have trailer/IMDb links added in the parser,
        # not in the XPath selectors.
        if site.method == "rss" or site.json_item_path:
            continue
        blob = f"{site.description_selector or ''} {site.detail_description_selector or ''}"
        if not blob.strip():
            # Streaming feeds (watchtv, pontv) ship no description selector at
            # all: the streaming enricher builds the poster and the trailer/
            # IMDb links itself, with the year in the query. Article feeds can
            # be selector-less too: the feed URL is an RSS document,
            # so generation reads the site excerpt and the article enricher
            # fetches the body. Either way a selector-less site must be one the
            # enricher covers, never an oversight.
            assert site.profile.enrich_mode in ("streaming", "article"), site.name
            continue
        assert "youtube.com/results" in blob, site.name
        assert "imdb.com/find" in blob, site.name
        assert "search_query=%22" not in blob, f"{site.name}: drop literal quotes around title in YouTube search_query"


# ── Validation tests ────────────────────────────────────────────


def test_production_sources_fetch_a_url_that_serves_that_format() -> None:
    """Regressions that silently dropped feeds from the published set.

    ``d0e5f421`` set hackread to ``method: rss`` while ``url`` stayed on the
    homepage, so the engine parsed HTML as RSS and hackread vanished; ``e65b4343``
    replaced atlantic-movies' TMDb API endpoint with the website to silence
    gitleaks, so the JSON fetch had no JSON to read. Neither raises anything a
    reader would notice -- the feed is simply absent from the OPML.
    """
    cfg = load_config(Path("config/sites.yaml"))
    sites = {site.name: site for site in cfg.sites}

    hackread = sites["hackread"]
    assert hackread.method == "rss"
    assert hackread.url.endswith("/feed/"), hackread.url

    # No URL in config may carry an api_key parameter -- literal or placeholder:
    # that text is what gitleaks flags, and when it sits on site.url it is what
    # the OPML/index write as the Source link. Keys are injected at request time
    # from api_key_env instead.
    for site in cfg.sites:
        for url in [site.url, *site.fallback_urls]:
            assert "api_key=" not in url, f"{site.name}: {url}"

    for name, site_url, key_env in [
        ("atlantic-movies", "https://www.themoviedb.org/", "TMDB_API_KEY"),
    ]:
        site = sites[name]
        # site.url is the fetch-first candidate (the TMDb main site), but the
        # public OPML/index Source link must be the real streaming site.
        assert site.url == site_url, site.url
        assert site.source_link() == "https://atlantic.st/", site.source_link()
        assert site.api_key_env == key_env, site.api_key_env
        fetch_urls = [site.url, *site.fallback_urls]
        # A website URL cannot be parsed as JSON, so the API endpoint must be
        # reachable from somewhere in the site's fetch URLs.
        assert any("api.themoviedb.org/3/" in url for url in fetch_urls), fetch_urls

    # Sources that were removed outright (no longer published).
    for name in (
        "bingebang-movies",
        "bingebang-tv",
        "noctratv-movies",
        "noctratv-tv",
        "cinejoy-tv",
        "atlantic-tv",
        "moviedb-tv",
        "pontv-tv",
        "watchtv-series",
    ):
        assert name not in sites, name


def test_every_source_link_is_a_homepage_on_the_real_site() -> None:
    """The OPML/index Source link must be the site's home, never a fetch endpoint.

    ``site.url`` is the fetch URL and is often an RSS/API endpoint
    (``.../feed/``, ``feeds.feedburner.com/...``, ``api.theregister.com/...``).
    ``source_link()`` is what a reader clicks, so it is the scheme+host home --
    unless a feed explicitly overrides ``source_url`` to name the real site a
    proxy/API fetch URL no longer reveals.
    """
    cfg = load_config(Path("config/sites.yaml"))
    by_name = {site.name: site for site in cfg.sites}

    for site in cfg.sites:
        link = site.source_link()
        # A derived link is always the bare home; an explicit one is the site's
        # own choice and may keep a path.
        if site.source_url is None:
            assert urlparse(link).path in ("", "/"), f"{site.name}: {link}"

    # Proxy/API feeds must point at the real site, not the endpoint they fetch.
    for name, expected in {
        "torrentfreak": "https://torrentfreak.com/",
        "manafu": "https://www.manafu.ro/",
        "printesa-urbana": "https://www.printesaurbana.ro/",
        "hoinaru": "https://www.hoinaru.ro/",
        "nwradu": "https://www.nwradu.ro/",
        "razvanbb": "https://razvanbb.ro/",
        "the-register-security": "https://www.theregister.com/",
        "atlantic-movies": "https://atlantic.st/",
    }.items():
        assert by_name[name].source_link() == expected, name


def test_moviedb_movies_titles_come_from_the_card_not_the_slug() -> None:
    """MovieDB's card carries the real title; the slug's tail is not one.

    The old selector did ``substring-after(substring-after(@href,'/movie/'),'-')``,
    so before enrichment an item read as ``the-uprising`` instead of
    ``The Uprising``. The listing is the same ``poster-card`` markup the TV
    listing used to use, so read ``@data-title`` directly.
    """
    cfg = load_config(Path("config/sites.yaml"))
    site = {site.name: site for site in cfg.sites}["moviedb-movies"]
    assert "poster-card" in site.item_selector
    assert "@data-type='movie'" in site.item_selector
    assert site.title_selector == "normalize-space(@data-title)"
    assert "substring-after" not in (site.description_selector or "")


def test_site_config_validates_empty_name() -> None:
    with pytest.raises(ValueError, match="Site name cannot be empty"):
        SiteConfig(
            name="  ",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
        )


def test_site_config_validates_empty_url() -> None:
    with pytest.raises(ValueError, match="cannot be empty"):
        SiteConfig(
            name="example",
            url="",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
        )


def test_site_config_validates_url_format() -> None:
    with pytest.raises(ValueError, match="Must start with http"):
        SiteConfig(
            name="example",
            url="ftp://bad.example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
        )


def test_site_config_validates_empty_selectors() -> None:
    with pytest.raises(ValueError, match="Item selector cannot be empty"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
        )


def test_site_config_rejects_unsafe_feed_file() -> None:
    with pytest.raises(ValueError, match=r"simple \.xml filename"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            feed_file="nested/feed.xml",
        )


def test_site_config_validates_negative_max_items() -> None:
    with pytest.raises(ValueError, match="max_items must be positive"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            max_items=-5,
        )


def test_site_config_validates_invalid_language() -> None:
    with pytest.raises(ValueError, match="Invalid language format"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            language="english",
        )


def test_site_config_validates_invalid_title_transform() -> None:
    with pytest.raises(ValueError, match="title_transform must be None or"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            title_transform="invalid_style",
        )


def test_site_config_validates_invalid_pages() -> None:
    with pytest.raises(ValueError, match="pages must be at least 1"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            pages=0,
        )


def test_high_volume_streaming_windows_cover_publish_gaps() -> None:
    """fsonline/hydrahd caps must outlast publish gaps + reader lag.

    Cap 24 on a single listing page spanned ~0-20h (2026-12-22
    health check) while publish gaps run up to ~16h, so items could
    fall off the listing before ever being published. The widened
    window needs both halves: pages>1 fetches older listing pages
    and max_items keeps them; either alone still truncates at 24.
    Backups match their primaries so failover keeps the same window.
    """
    config = load_config(Path(__file__).parent.parent / "config" / "sites.yaml")
    by_name = {site.name: site for site in config.sites}
    for name in (
        "fsonline-episodes",
        "fsonline-movies",
        "hydrahd-movies",
        "seriale-online-episodes",
        "seriale-online-movies",
        "filmehd-movies",
        "serialeonline-movies",
    ):
        site = by_name[name]
        assert site.pages >= 3, name
        assert site.max_items is not None and site.max_items >= 72, name


def test_load_config_empty_yaml_returns_empty_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text("", encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.sites == []


def test_load_config_no_sites_key_returns_empty_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text("other_key: value", encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.sites == []


def test_parse_player_servers_blank_entry_is_an_error() -> None:
    # A blank entry ("player_servers: [cinesrc, \"\"]", or a null in the YAML)
    # is a typo; without this guard it would collapse the whole list to () and
    # silently disable every player server instead of erroring out.
    with pytest.raises(ValueError, match="empty server id"):
        _parse_player_servers(["cinesrc", ""])


def test_parse_player_servers_absent_means_use_the_category_default() -> None:
    assert _parse_player_servers(None) is None


def test_parse_player_servers_empty_list_disables_players() -> None:
    # () is distinct from None: the enricher treats it as "no players".
    assert _parse_player_servers([]) == ()


def test_player_servers_absent_means_use_the_category_default() -> None:
    # load_config runs _parse_player_servers, so this is the path a real config takes.
    assert SiteConfig(
        name="example",
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        player_servers=None,
    ).player_servers is None


def test_player_servers_empty_list_disables_players() -> None:
    # () is the "explicitly disabled" sentinel and is distinct from None,
    # which means "use the category default". A direct SiteConfig() call
    # with a list is normalized too.
    assert SiteConfig(
        name="example",
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        player_servers=[],
    ).player_servers == ()


def test_player_servers_unknown_id_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown player_server"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            player_servers=["nosuchserver"],
        )


def test_player_servers_blank_entry_is_an_error() -> None:
    # A blank entry is a typo, not an intent to disable servers.
    with pytest.raises(ValueError, match="empty server id"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            player_servers=["cinesrc", ""],
        )


def test_player_servers_non_list_is_an_error() -> None:
    with pytest.raises(ValueError, match="must be a list of server ids"):
        _parse_player_servers("cinesrc")


# ---- content_modules --------------------------------------------------------
# The per-site ordered allowlist of item-body modules. Absent means "derive from
# kind/category"; an explicit [] means "run none".


def test_parse_content_modules_absent_means_defaults() -> None:
    assert _parse_content_modules(None) is None


def test_parse_content_modules_empty_list_means_none() -> None:
    assert _parse_content_modules([]) == ()


def test_parse_content_modules_keeps_the_configured_order() -> None:
    assert _parse_content_modules(["poster", "play", "trailer"]) == (
        "poster",
        "play",
        "trailer",
    )


def test_parse_content_modules_non_list_is_an_error() -> None:
    with pytest.raises(ValueError, match="must be a list of module names"):
        _parse_content_modules("poster")


def test_parse_content_modules_blank_entry_is_an_error() -> None:
    with pytest.raises(ValueError, match="empty module name"):
        _parse_content_modules(["poster", ""])


def test_content_modules_absent_uses_the_category_defaults() -> None:
    site = SiteConfig(
        name="example",
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        category="movies",
    )
    assert site.content_modules is None
    assert site.enabled_content_modules == (
        "air-date",
        "poster",
        "synopsis",
        "play",
        "trailer",
        "magnet",
        "imdb",
        "tmdb",
        "epguides",
    )


def test_content_modules_empty_list_runs_nothing() -> None:
    site = SiteConfig(
        name="example",
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        category="movies",
        content_modules=[],
    )
    assert site.content_modules == ()
    assert site.enabled_content_modules == ()


def test_content_modules_explicit_list_is_used_as_given() -> None:
    site = SiteConfig(
        name="example",
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        category="movies",
        content_modules=["poster", "play"],
    )
    assert site.enabled_content_modules == ("poster", "play")


def test_content_modules_unknown_name_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown content module"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            content_modules=["poster", "nosuchmodule"],
        )


def test_load_config_reads_content_modules(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  example:
    url: "https://example.com/"
    method: "http"
    item_selector: "//article"
    title_selector: ".//h2/text()"
    link_selector: ".//a/@href"
    category: "movies"
    kind: "movie"
    content_modules: [poster, play]
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.sites[0].content_modules == ("poster", "play")
    assert cfg.sites[0].enabled_content_modules == ("poster", "play")


# ---- postprocess ------------------------------------------------------------
# The fix stage's per-feed step switches. Absent means "run every step"; an
# explicit [] means "run none".


def test_parse_postprocess_absent_means_every_step() -> None:
    assert _parse_postprocess(None) is None


def test_parse_postprocess_empty_list_means_none() -> None:
    assert _parse_postprocess([]) == ()


def test_parse_postprocess_keeps_the_configured_names() -> None:
    assert _parse_postprocess(["layout", "images"]) == ("layout", "images")


def test_parse_postprocess_non_list_is_an_error() -> None:
    with pytest.raises(ValueError, match="must be a list of step names"):
        _parse_postprocess("layout")


def test_parse_postprocess_blank_entry_is_an_error() -> None:
    with pytest.raises(ValueError, match="empty step name"):
        _parse_postprocess(["layout", ""])


def test_postprocess_absent_runs_every_step() -> None:
    site = SiteConfig(
        name="example",
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        category="blogs",
        kind="article",
    )
    assert site.postprocess is None
    assert site.enabled_postprocess_steps == (
        "titles",
        "images",
        "labels",
        "links",
        "layout",
        "chrome",
        "magnet",
        "separators",
    )


def test_postprocess_empty_list_runs_nothing() -> None:
    site = SiteConfig(
        name="example",
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        category="blogs",
        kind="article",
        postprocess=[],
    )
    assert site.postprocess == ()
    assert site.enabled_postprocess_steps == ()


def test_postprocess_normalizes_to_run_order() -> None:
    site = SiteConfig(
        name="example",
        url="https://example.com/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        category="blogs",
        kind="article",
        postprocess=["layout", "images"],
    )
    assert site.enabled_postprocess_steps == ("images", "layout")


def test_postprocess_unknown_step_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown postprocess step"):
        SiteConfig(
            name="example",
            url="https://example.com/",
            method="http",
            item_selector="//article",
            title_selector=".//h2/text()",
            link_selector=".//a/@href",
            postprocess=["layout", "nosuchstep"],
        )


def test_load_config_reads_postprocess(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sites.yaml"
    cfg_path.write_text(
        """
sites:
  example:
    url: "https://example.com/"
    method: "http"
    item_selector: "//article"
    title_selector: ".//h2/text()"
    link_selector: ".//a/@href"
    category: "blogs"
    kind: "article"
    postprocess: [images, layout]
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.sites[0].postprocess == ("images", "layout")
    assert cfg.sites[0].enabled_postprocess_steps == ("images", "layout")


# ---- resolve_feed_files -----------------------------------------------------
# Shared by the post-generation stages (enrich, fix) so `--site` accepts the
# same inputs the generator already does.

def _two_site_config() -> Config:
    return Config(
        sites=[
            SiteConfig(
                name="ghacks",
                url="https://www.ghacks.com/",
                method="rss",
                item_selector="//item",
                title_selector="./title",
                link_selector="./link",
                feed_file="ghacks.xml",
            ),
            SiteConfig(
                name="showrss",
                url="https://showrss.info/",
                method="rss",
                item_selector="//item",
                title_selector="./title",
                link_selector="./link",
                feed_file="custom-showrss-name.xml",
            ),
        ]
    )


def test_resolve_feed_files_no_filter_returns_every_feed() -> None:
    matched, unmatched = resolve_feed_files(_two_site_config(), None)
    assert matched == {"ghacks.xml", "custom-showrss-name.xml"}
    assert unmatched == []


def test_resolve_feed_files_empty_filter_returns_every_feed() -> None:
    """An empty --site list is the same as passing none: a full sweep."""
    matched, unmatched = resolve_feed_files(_two_site_config(), [])
    assert matched == {"ghacks.xml", "custom-showrss-name.xml"}
    assert unmatched == []


def test_resolve_feed_files_matches_site_name() -> None:
    matched, unmatched = resolve_feed_files(_two_site_config(), ["ghacks"])
    assert matched == {"ghacks.xml"}
    assert unmatched == []


def test_resolve_feed_files_matches_feed_file_with_xml_suffix() -> None:
    """`--site ghacks.xml` must work, not be reported as a typo."""
    matched, unmatched = resolve_feed_files(_two_site_config(), ["ghacks.xml"])
    assert matched == {"ghacks.xml"}
    assert unmatched == []


def test_resolve_feed_files_matches_feed_file_that_differs_from_name() -> None:
    """A site may be targeted by name even when feed_file was renamed."""
    matched, unmatched = resolve_feed_files(_two_site_config(), ["showrss"])
    assert matched == {"custom-showrss-name.xml"}
    assert unmatched == []


def test_resolve_feed_files_matches_feed_file_stem() -> None:
    matched, unmatched = resolve_feed_files(_two_site_config(), ["custom-showrss-name"])
    assert matched == {"custom-showrss-name.xml"}
    assert unmatched == []


def test_resolve_feed_files_multiple_sites_accumulate() -> None:
    matched, unmatched = resolve_feed_files(_two_site_config(), ["ghacks", "showrss"])
    assert matched == {"ghacks.xml", "custom-showrss-name.xml"}
    assert unmatched == []


def test_resolve_feed_files_reports_unmatched_request() -> None:
    """A typo must be distinguishable from a disabled site, not silently empty."""
    matched, unmatched = resolve_feed_files(_two_site_config(), ["ghacks", "typo"])
    assert matched == {"ghacks.xml"}
    assert unmatched == ["typo"]


def test_resolve_feed_files_unmatched_when_nothing_known() -> None:
    matched, unmatched = resolve_feed_files(_two_site_config(), ["nope"])
    assert matched == set()
    assert unmatched == ["nope"]


def test_resolve_feed_files_ignores_blank_requests() -> None:
    """`--site ''` must not narrow the run to nothing."""
    matched, unmatched = resolve_feed_files(_two_site_config(), ["", "  "])
    assert matched == {"ghacks.xml", "custom-showrss-name.xml"}
    assert unmatched == []


def test_resolve_feed_files_deduplicates_repeated_requests() -> None:
    matched, _ = resolve_feed_files(_two_site_config(), ["ghacks", "ghacks.xml"])
    assert matched == {"ghacks.xml"}


class TestDuplicateKeysAreRejected:
    """`yaml.safe_load` keeps the last of two identical keys and says nothing.

    Two sites in config/sites.yaml carried a second `removals:` block left over
    from an edit, so `dedupe-images` and `head-meta` were silently dropped for
    hackread and darknet-the-darkside. The file parsed cleanly, the pipeline
    ran, and two removal modules simply never fired.
    """

    def test_a_duplicate_key_is_an_error_not_a_silent_override(self, tmp_path):
        cfg = tmp_path / "sites.yaml"
        cfg.write_text(
            "sites:\n"
            "  a:\n"
            "    url: https://example.com/\n"
            "    feed_file: a.xml\n"
            "    removals:\n"
            "    - cosmetic-filters\n"
            "    removals:\n"
            "    - two\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="duplicate key 'removals'"):
            load_config(cfg)

    def test_the_error_names_the_line(self, tmp_path):
        cfg = tmp_path / "sites.yaml"
        cfg.write_text(
            "sites:\n  a:\n    removals: [x]\n    removals: [y]\n", encoding="utf-8"
        )
        with pytest.raises(ValueError, match=r"sites\.yaml:4"):
            load_config(cfg)

    def test_the_shipped_config_has_no_duplicate_keys(self):
        cfg = Path(__file__).resolve().parent.parent / "config" / "sites.yaml"
        if not cfg.is_file():
            pytest.skip("config/sites.yaml not present")
        load_config(cfg)  # raises on any duplicate

    def test_distinct_keys_are_unaffected(self, tmp_path):
        cfg = tmp_path / "sites.yaml"
        cfg.write_text(
            "sites:\n"
            "  a:\n"
            "    url: https://example.com/\n"
            "    feed_file: a.xml\n"
            "    method: rss\n"
            "    category: blogs\n"
            "    kind: article\n"
            "    removals:\n"
            "    - cosmetic-filters\n"
            "    max_items: 5\n",
            encoding="utf-8",
        )
        assert load_config(cfg).sites[0].removals == ["cosmetic-filters"]
        assert load_config(cfg).sites[0].max_items == 5


def test_merge_listing_requires_rss_and_selectors() -> None:
    base = dict(
        name="merge-cfg",
        url="https://example.com/feed/",
        feed_file="merge-cfg.xml",
        category="blogs",
        kind="article",
    )
    with pytest.raises(ValueError, match="merge_listing_urls needs"):
        SiteConfig(
            **base, method="rss", item_selector="", title_selector="",
            link_selector="",
            merge_listing_urls=["https://example.com/category/x/"],
        )
    with pytest.raises(ValueError, match="only merges into an rss"):
        SiteConfig(
            **base, method="http", item_selector="//article",
            title_selector=".//h2", link_selector=".//a/@href",
            merge_listing_urls=["https://example.com/category/x/"],
        )
    with pytest.raises(ValueError, match="no effect without"):
        SiteConfig(
            **base, method="rss", item_selector="", title_selector="",
            link_selector="", merge_listing_pages=3,
        )
