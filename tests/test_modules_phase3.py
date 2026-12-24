"""Modules Phase 3: SSR fetch profile, unified article fetcher,
WP REST bodies, and the reddit-scenereleases disable.

Evidence (2026-12-19 probe, one listing/article per site): the seven
SSR listings parse complete from a plain GET (fsonline 30+30 items,
filmehd/serialeonline 40 each, hydrahd 24, all with posters); the
five broken article feeds' selectors are mostly right and their HTML
pages are the part that fails from CI, while WP REST answers for
razvanbb/hoinaru/computerblog/schneier; reddit .rss is 404 and its
robots.txt disallows everything.
"""
from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.config import SiteConfig, load_config
from core.engine import GenerationEngine
from core.profiles import resolve_profile
from scraper.fetcher import Fetcher, FetchResult
from scripts import enrich_feeds as ef
from scripts.enrichers import article_enricher as ae
from scripts.enrichers.ad_remover import extract_main_content

REPO_ROOT = Path(__file__).resolve().parent.parent

SSR_SITES = {
    "fsonline-episodes", "fsonline-movies",
    "filmehd-movies", "filmehd-episodes",
    "serialeonline-movies", "serialeonline-episodes",
    "hydrahd-movies",
}
WP_REST_SITES = {"razvanbb", "hoinaru", "computerblog", "schneier-on-security"}


def _sites() -> dict[str, SiteConfig]:
    cfg = load_config(REPO_ROOT / "config" / "sites.yaml")
    return {s.name: s for s in cfg.sites}


class TestSsrFetchProfile:
    def test_the_seven_proven_listings_are_ssr_http_first(self):
        sites = _sites()
        assert {n for n, s in sites.items() if s.fetch == "ssr"} == SSR_SITES
        for name in SSR_SITES:
            site = sites[name]
            assert site.method == "http", name
            assert site.profile.fetch_profile == "ssr", name
            assert site.profile.fetch_method == "http", name
            # Chain, not a hard switch: Playwright stays as fallback.
            assert GenerationEngine._candidate_fetch_methods(site) == [
                "http", "cloudscraper", "playwright",
            ], name

    def test_browser_sites_stay_browser_first(self):
        sites = _sites()
        for name in ("cinejoy-movies", "pontv-movies", "seriale-online-movies"):
            assert sites[name].profile.fetch_profile == "browser", name
            assert GenerationEngine._candidate_fetch_methods(sites[name])[0] == "playwright"

    def test_ssr_with_playwright_method_is_a_config_error(self):
        with pytest.raises(ValueError, match="contradicts"):
            resolve_profile(category="movies", kind="movie",
                            fetch="ssr", method="playwright")
        with pytest.raises(ValueError, match="fetch must be one of"):
            resolve_profile(category="movies", kind="movie", fetch="telepathy")

    def test_fetcher_chain_strips_playwright_when_capped(self):
        fetcher = Fetcher.__new__(Fetcher)
        fetcher._playwright_available = True
        chain = fetcher._build_strategy_chain("http", allow_playwright=False)
        assert [s.strategy_name for s in chain] == ["http", "cloudscraper"]
        chain = fetcher._build_strategy_chain("http")
        assert [s.strategy_name for s in chain] == [
            "http", "cloudscraper", "playwright",
        ]

    def test_referer_header_and_fetch_site(self):
        headers = Fetcher._headers_for(
            "https://example.com/post", "https://example.com/"
        )
        assert headers["Referer"] == "https://example.com/"
        assert headers["Sec-Fetch-Site"] == "same-origin"
        headers = Fetcher._headers_for(
            "https://example.com/post", "https://other.example/"
        )
        assert headers["Sec-Fetch-Site"] == "cross-site"


class _FakeChainFetcher:
    """Stands in for scraper.fetcher.Fetcher inside ArticleFetcher."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def fetch(self, url, method="http", validator=None,
                    referer=None, allow_playwright=True):
        self.calls.append({
            "url": url, "method": method, "referer": referer,
            "allow_playwright": allow_playwright,
        })
        content, strategy = self.results.pop(0)
        if strategy == "playwright" and not allow_playwright:
            strategy = "http"  # the real chain strips the browser
        result = FetchResult(url=url, content=content, status_code=200,
                             strategy=strategy)
        if validator is not None:
            validator(result)
        return result

    async def close(self):
        return None


class TestUnifiedArticleFetcher:
    def test_challenge_is_rejected_not_returned(self):
        fake = _FakeChainFetcher([
            ("<title>One moment, please...</title>", "playwright"),
        ])
        fetcher = ae.ArticleFetcher(fake)
        out = asyncio.run(fetcher.fetch("https://x.test/a"))
        assert out is None

    def test_strategy_and_referer_pass_through(self):
        fake = _FakeChainFetcher([("<p>body</p>", "cloudscraper")])
        fetcher = ae.ArticleFetcher(fake)
        out = asyncio.run(fetcher.fetch(
            "https://x.test/a", referer="https://x.test/",
            allow_playwright=False,
        ))
        assert out == ("<p>body</p>", "cloudscraper")
        assert fake.calls[0]["referer"] == "https://x.test/"
        assert fake.calls[0]["allow_playwright"] is False


def _feed(tmp_path: Path, link: str = "https://blog.example/un-articol/") -> Path:
    path = tmp_path / "blog.xml"
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>t</title>'
        f"<item><title>Un articol</title><link>{link}</link>"
        f"<guid>{link}</guid><description>Excerpt scurt.</description></item>"
        "</channel></rss>",
        encoding="utf-8",
    )
    return path


def _body(path: Path) -> str:
    item = ET.parse(path).getroot().find("channel/item")
    return (
        item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
        or item.findtext("description") or ""
    )


REST_BODY = "<p>" + ("Corp din REST, fara chrome de tema. " * 12) + "</p>"
PAGE_HTML = (
    "<html><body><div class='post-content'><p>"
    + ("Corp din pagina articolului, cu selector. " * 12)
    + "</p></div></body></html>"
)


def _rest_payload(link="https://blog.example/un-articol/", body=REST_BODY):
    return json.dumps([{
        "link": link,
        "content": {"rendered": body, "protected": False},
        "_embedded": {"wp:featuredmedia": [
            {"source_url": "https://blog.example/cover.jpg"},
        ]},
    }])


class TestWpRestBodySource:
    def test_the_four_measured_sites_declare_it(self):
        sites = _sites()
        assert {n for n, s in sites.items() if s.body_source == "wp-rest"} == WP_REST_SITES
        # computerblog also gained the selector it never had.
        assert sites["computerblog"].detail_article_selector == ".post-content"

    def test_rest_url_from_slug_variants(self):
        assert ae._wp_rest_url(
            "https://razvanbb.ro/", "https://razvanbb.ro/claudia-vs-gemini/"
        ).startswith(
            "https://razvanbb.ro/wp-json/wp/v2/posts?slug=claudia-vs-gemini"
        )
        assert "slug=epson-test" in ae._wp_rest_url(
            "https://www.computerblog.ro/",
            "https://www.computerblog.ro/dan/epson-test.html",
        )
        assert ae._wp_rest_url("https://x.test/", "https://x.test/") is None

    def test_parse_rejects_slug_twins_and_protected(self):
        assert ae.parse_wp_rest_body(
            _rest_payload(), "https://www.blog.example/un-articol/"
        )[0] == REST_BODY
        assert ae.parse_wp_rest_body(
            _rest_payload(link="https://blog.example/alt-articol/"),
            "https://blog.example/un-articol/",
        ) is None
        protected = json.dumps([{
            "link": "https://blog.example/un-articol/",
            "content": {"rendered": "x", "protected": True},
        }])
        assert ae.parse_wp_rest_body(
            protected, "https://blog.example/un-articol/"
        ) is None
        assert ae.parse_wp_rest_body("not json", "https://x.test/a") is None
        assert ae.parse_wp_rest_body("[]", "https://x.test/a") is None

    def test_rest_body_wins_and_page_is_not_fetched(self, tmp_path, monkeypatch):
        seen = []

        async def fake_fetch(url, client=None, timeout=0, method="http", **_kw):
            seen.append(url)
            return _rest_payload() if "wp-json" in url else PAGE_HTML

        monkeypatch.setattr(ae, "_fetch_article_page", fake_fetch)
        path = _feed(tmp_path)
        _changed, stats = asyncio.run(ae.enrich_article_feed(
            path,
            config=ae.ArticleEnrichConfig(
                body_source="wp-rest", site_origin="https://blog.example/",
            ),
        ))
        assert stats["wp_rest_success"] == 1
        assert stats["enriched"] == 1
        assert len(seen) == 1 and "wp-json" in seen[0]
        assert "Corp din REST" in _body(path)
        assert "cover.jpg" in _body(path)

    def test_rest_failure_falls_back_to_the_article_page(self, tmp_path, monkeypatch):
        async def fake_fetch(url, client=None, timeout=0, method="http", **_kw):
            return None if "wp-json" in url else PAGE_HTML

        monkeypatch.setattr(ae, "_fetch_article_page", fake_fetch)
        path = _feed(tmp_path)
        _changed, stats = asyncio.run(ae.enrich_article_feed(
            path,
            config=ae.ArticleEnrichConfig(
                body_source="wp-rest", site_origin="https://blog.example/",
                content_selectors=[".post-content"],
            ),
        ))
        assert stats["wp_rest_success"] == 0
        assert stats["enriched"] == 1
        assert "Corp din pagina" in _body(path)

    def test_playwright_budget_caps_browser_fetches_per_feed(self, tmp_path):
        items = "".join(
            f"<item><title>A{i}</title><link>https://x.test/a{i}</link>"
            f"<guid>https://x.test/a{i}</guid>"
            f"<description>Excerpt {i}.</description></item>"
            for i in range(5)
        )
        path = tmp_path / "b.xml"
        path.write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
            + items + "</channel></rss>",
            encoding="utf-8",
        )
        page = "<html><body><article><p>" + ("Proza reala. " * 40) + "</p></article></body></html>"
        fake = _FakeChainFetcher([(page, "playwright")] * 5)
        _changed, stats = asyncio.run(ae.enrich_article_feed(
            path,
            config=ae.ArticleEnrichConfig(
                article_fetcher=ae.ArticleFetcher(fake), playwright_budget=2,
            ),
        ))
        assert stats["fetch_playwright"] == 2
        assert [c["allow_playwright"] for c in fake.calls] == [
            True, True, False, False, False,
        ]


class TestExtractionFixes:
    def test_rotted_selector_falls_back_to_generic_ladder(self):
        html = (
            "<html><body><nav>menu</nav>"
            "<div class='entry-content'><p>"
            + ("Articolul real, dupa redesign. " * 10)
            + "</p></div></body></html>"
        )
        out = extract_main_content(html, [".selector-care-nu-mai-exista"])
        assert "Articolul real" in out

    def test_matching_short_selector_is_still_trusted(self):
        # schneier shape: a short post whose comments outweigh it.
        html = (
            "<html><body><div id='content'>"
            "<article class='post'><p>Post scurt, dar real.</p></article>"
            "<article class='comment'><p>" + ("Comentariu lung. " * 30)
            + "</p></article></div></body></html>"
        )
        out = extract_main_content(html, ["article.post"])
        assert "Post scurt" in out and "Comentariu" not in out

    def test_gabriel_lazy_video_embed_is_unwrapped(self):
        html = (
            "<div class='articol-continut'><p>Text.</p>"
            "<div class='video-invelis'><div class='incorporare' "
            "data-incorporare='&lt;iframe src=&quot;https://www.youtube-nocookie.com/embed/abc123&quot; "
            "title=&quot;Clip&quot; allowfullscreen&gt;&lt;/iframe&gt;'>"
            "<button type='button'>Incarca acest continut de pe YouTube</button>"
            "</div></div></div>"
        )
        out = ae.unwrap_lazy_embeds(html)
        assert 'src="https://www.youtube-nocookie.com/embed/abc123"' in out
        assert "Incarca acest continut" not in out

    def test_lazy_embed_unwrap_refuses_other_hosts(self):
        html = (
            "<div data-embed='&lt;iframe src=&quot;https://evil.example/x&quot;&gt;"
            "&lt;/iframe&gt;'><button>load</button></div>"
        )
        assert ae.unwrap_lazy_embeds(html) == html


class TestRedditDisabled:
    def test_config_replaced_by_predb(self):
        # Reddit stayed disabled only until the PreDB.net source landed
        # the same day; site key and feed file both renamed (Ionut
        # updates his reader subscription himself).
        sites = _sites()
        assert "reddit-scenereleases" not in sites
        # Split into movies/episodes 2026-12-24.
        assert "predb-releases" not in sites
        for name in ("predb-movies", "predb-episodes"):
            site = sites[name]
            assert site.enabled is True
            assert site.json_parser == "predb"
            assert site.feed_file == f"{name}.xml"

    def test_enrich_full_sweep_skips_the_stale_file(self, tmp_path):
        for name in ("blog.xml", "reddit-scenereleases.xml"):
            (tmp_path / name).write_text(
                '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
                "<item><title>i</title><link>https://x.test/1</link></item>"
                "</channel></rss>",
                encoding="utf-8",
            )
        sites = [
            SiteConfig(name="blog", url="https://x.test/feed", method="rss",
                       item_selector="", title_selector="", link_selector="",
                       feed_file="blog.xml", category="blogs", kind="article"),
            SiteConfig(name="reddit-scenereleases",
                       url="https://www.reddit.com/r/SceneReleases/.rss",
                       method="rss", item_selector="", title_selector="",
                       link_selector="", feed_file="reddit-scenereleases.xml",
                       category="releases", kind="release", enabled=False),
        ]
        article_calls = []

        async def fake_article(path, **kw):
            article_calls.append(path.name)
            return True, {"items": 1, "enriched": 1}

        with (
            patch.object(ef, "FEEDS_DIR", tmp_path),
            patch.object(ef, "REPO_ROOT", tmp_path),
            patch.object(ef, "load_config", return_value=SimpleNamespace(sites=sites)),
            patch.object(ef, "_feed_kinds", return_value={}),
            patch.object(ef, "process_streaming_feed") as streaming,
            patch.object(ef, "enrich_article_feed", side_effect=fake_article),
            patch.dict("os.environ", {"TMDB_API_KEY": "k"}),
        ):
            assert asyncio.run(ef.main()) == 0
            # Targeting the disabled site is an error, not a polish.
            assert asyncio.run(ef.main(["--site", "reddit-scenereleases"])) == 1
        assert article_calls == ["blog.xml"]
        streaming.assert_not_called()

    def test_reader_manifest_excludes_disabled(self, tmp_path, monkeypatch):
        from scripts import generate_reader as gr

        (tmp_path / "orphaned-disabled.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel><title>r</title>'
            "<item><title>i</title><link>https://x.test/1</link>"
            "<guid>g1</guid></item></channel></rss>",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            gr, "_disabled_feed_files", lambda: {"orphaned-disabled.xml"}
        )
        manifest = gr.build_manifest(tmp_path)
        files = [f["file"] for g in manifest["folders"] for f in g["feeds"]]
        assert "orphaned-disabled.xml" not in files
