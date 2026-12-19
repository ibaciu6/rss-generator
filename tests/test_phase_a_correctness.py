"""Phase A correctness fixes (2026-12-19 full review).

One regression test per fix: SW navigation scope/cache bounds, folder
section reset + nav generation, body-cache TTL jitter/short/future,
SSR min_items fall-through + one chain per URL, status-aware retries,
SSRF guard + size cap, PreDB stable GUID, absolutised URLs, featured
image, loopback bind, article class stripping, keyboard quick wins.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from core.config import Config, SiteConfig, load_config
from core.engine import GenerationEngine
from core.feed import (
    BODY_CACHE_SHORT_TTL,
    _body_cache_decision,
    _PreviousItem,
    absolutise_html_urls,
    body_cache_ttl,
    generate_rss,
    sanitise_article_html,
    source_fingerprint,
)
from core.url_safety import MAX_RESPONSE_BYTES, host_is_public, url_is_public
from scraper.fetcher import Fetcher, FetchError, FetchResult, _is_retryable
from scraper.parser import ParsedItem, Parser
from scripts import local_reader as lr
from scripts.enrichers.article_enricher import (
    _build_featured_image_tag,
    _fetch_article_page,
)
from scripts.reader_pwa import sw_source

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestServiceWorker:
    def test_navigation_scope_is_reader_only(self):
        sw = sw_source("v1")
        assert r"/\/(reader\.html|reader)$/.test(url.pathname)" in sw
        # Non-reader navigations return before respondWith.
        nav = sw.index("req.mode === 'navigate'")
        guard = sw.index("reader\\.html|reader", nav)
        respond = sw.index("event.respondWith", nav)
        assert guard < respond

    def test_cache_deletion_is_prefix_scoped(self):
        sw = sw_source("v1")
        assert "name.indexOf('reader-') === 0" in sw

    def test_data_cache_is_bounded(self):
        sw = sw_source("v1")
        assert "DATA_CACHE_MAX = 160" in sw
        assert "trimDataCache" in sw


class TestReaderNavigation:
    def test_folder_resets_section_and_open(self):
        page = lr.HTML_PAGE
        folder = page[page.index("async function selectFolder"):]
        folder = folder[: folder.index("async function selectSection")]
        assert "STATE.section = 'newsfeed'" in folder
        assert "STATE.open = null" in folder
        assert "++STATE.navGen" in folder
        assert "gen !== STATE.navGen" in folder

    def test_feed_and_section_have_generation_tokens(self):
        page = lr.HTML_PAGE
        for fn in ("selectFeed", "selectSection"):
            chunk = page[page.index(f"async function {fn}"):]
            chunk = chunk[:2000]
            assert "++STATE.navGen" in chunk, fn
            assert "gen !== STATE.navGen" in chunk, fn
            assert "STATE.open = null" in chunk, fn

    def test_refresh_clears_body_cache(self):
        assert "ADAPTER.clearBodyCache()" in lr.HTML_PAGE

    def test_keyboard_quick_wins(self):
        page = lr.HTML_PAGE
        # Ctrl+M must not fire while typing; typing returns first.
        assert page.index("if (typing) return;") < page.index("e.ctrlKey && (e.key === 'm'")
        # Modal dialogs own the keyboard.
        assert "document.querySelector('dialog[open]')" in page
        # Space on a focused row opens it (row handler), not advance.
        assert "closest('button, a, .art')" in page

    def test_article_class_stripped_in_reader(self):
        page = lr.HTML_PAGE
        assert "'class'," in page  # in DROP_ATTRS
        assert "feed-links" in page  # generated markers survive

    def test_local_reader_binds_loopback_by_default(self):
        import inspect

        src = inspect.getsource(lr.main)
        assert '"--host", default="127.0.0.1"' in src
        assert "0.0.0.0" not in src


def _previous(body: str, fetched: datetime, fingerprint: str) -> _PreviousItem:
    return _PreviousItem(
        title="Title", pub_date=None, body=body, author=None,
        stamp_state="cached", stamp_fetched=fetched, stamp_source=fingerprint,
    )


class TestBodyCache:
    def test_ttl_jitter_spreads_and_is_deterministic(self):
        ttls = {body_cache_ttl(f"https://x.test/{i}", 5000) for i in range(50)}
        assert len(ttls) > 20  # not one herd expiry
        assert all(timedelta(days=5) <= t <= timedelta(days=9) for t in ttls)
        assert body_cache_ttl("k", 5000) == body_cache_ttl("k", 5000)

    def test_short_body_short_ttl(self):
        assert body_cache_ttl("k", 560) == BODY_CACHE_SHORT_TTL
        assert body_cache_ttl("k", 999) == timedelta(days=1)
        assert body_cache_ttl("k", 1000) > timedelta(days=1)

    def test_future_stamp_clamped_not_immortal(self):
        now = datetime(2026, 12, 19, tzinfo=UTC)
        body = "<p>" + "word " * 400 + "</p>"
        fp = source_fingerprint("Title", None, "excerpt")
        prev = _previous(body, now + timedelta(days=365), fp)
        state, fetched, reason = _body_cache_decision(
            prev, title="Title", pub_date=None, description="excerpt",
            fingerprint=fp, now=now, key="https://x.test/a",
        )
        assert state == "reused"
        assert fetched == now  # clamped: ages from now, not next year
        assert reason == "future-clamped"

    def test_refresh_reasons(self):
        now = datetime(2026, 12, 19, tzinfo=UTC)
        fp = source_fingerprint("Title", None, "excerpt")
        long_body = "<p>" + "word " * 400 + "</p>"
        short_body = "<p>" + "word " * 100 + "</p>"  # ~500 visible chars
        old = now - timedelta(days=30)
        for body, fingerprint, expected in (
            (long_body, fp, "ttl"),
            (short_body, fp, "short"),
            (long_body, "different", "changed"),
        ):
            state, _fetched, reason = _body_cache_decision(
                _previous(body, old, fingerprint), title="Title",
                pub_date=None, description="excerpt", fingerprint=fp,
                now=now, key="https://x.test/a",
            )
            assert (state, reason) == ("refresh", expected)

    def test_short_body_refreshes_after_a_day(self):
        now = datetime(2026, 12, 19, tzinfo=UTC)
        fp = source_fingerprint("Title", None, "excerpt")
        short_body = "<p>" + "word " * 100 + "</p>"
        state, _f, reason = _body_cache_decision(
            _previous(short_body, now - timedelta(days=2), fp),
            title="Title", pub_date=None, description="excerpt",
            fingerprint=fp, now=now, key="https://x.test/a",
        )
        assert (state, reason) == ("refresh", "short")


class _CountingFetcher:
    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.calls: list[str] = []

    async def fetch(self, url, method="http", validator=None, **kwargs):
        self.calls.append(url)
        if url not in self.pages:
            raise RuntimeError(f"unexpected {url}")
        result = FetchResult(url=url, content=self.pages[url], status_code=200)
        if validator is not None:
            validator(result)
        return result


def _listing(n: int) -> str:
    cards = "".join(
        f'<article class="item"><h2>Movie {i}</h2>'
        f'<a href="https://example.com/{i}">x</a></article>'
        for i in range(n)
    )
    return f"<html><body>{cards}</body></html>"


class TestSsrMinItems:
    def _site(self, **kw) -> SiteConfig:
        return SiteConfig(
            name="ssr-site", url="https://example.com/filme/",
            fallback_urls=["https://example.com/fallback/"],
            method="http", fetch="ssr",
            item_selector="//article[contains(@class,'item')]",
            title_selector=".//h2/text()", link_selector=".//a/@href",
            feed_file="ssr.xml", category="movies", kind="movie",
            min_items=10, **kw,
        )

    def test_below_min_falls_through_to_next_url_one_chain_each(self, tmp_path):
        site = self._site()
        engine = GenerationEngine(Config(sites=[site]), tmp_path)
        fetcher = _CountingFetcher({
            "https://example.com/filme/": _listing(3),   # degraded SSR
            "https://example.com/fallback/": _listing(12),
        })
        items = asyncio.run(engine._extract_html_items(site, fetcher))
        assert len(items) == 12
        # Exactly one chain call per URL (no methods x markers loop).
        assert fetcher.calls == [
            "https://example.com/filme/", "https://example.com/fallback/",
        ]

    def test_all_below_min_raises_for_fallbacks(self, tmp_path):
        site = self._site()
        engine = GenerationEngine(Config(sites=[site]), tmp_path)
        fetcher = _CountingFetcher({
            "https://example.com/filme/": _listing(3),
            "https://example.com/fallback/": _listing(2),
        })
        with pytest.raises(RuntimeError, match="only 3 items"):
            asyncio.run(engine._extract_html_items(site, fetcher))

    def test_ssr_sites_declare_min_items(self):
        sites = load_config(REPO_ROOT / "config" / "sites.yaml").sites
        ssr = [s for s in sites if s.profile.fetch_profile == "ssr"]
        assert len(ssr) == 7
        assert all(s.min_items == 10 for s in ssr)


class TestRetriesAndSsrf:
    def test_status_aware_retries(self):
        def http_error(status):
            request = httpx.Request("GET", "https://example.com")
            response = httpx.Response(status, request=request)
            return httpx.HTTPStatusError("x", request=request, response=response)

        assert not _is_retryable(http_error(404))
        assert not _is_retryable(http_error(403))
        assert _is_retryable(http_error(429))
        assert _is_retryable(http_error(503))
        assert _is_retryable(httpx.ConnectError("down"))

    def test_guard_rejects_private_hosts(self):
        for url in (
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:8080/",
            "http://[::1]/",
            "http://10.0.0.5/",
            "http://192.168.1.1/",
            "http://localhost/admin",
            "file:///etc/passwd",
        ):
            assert not url_is_public(url), url
        assert url_is_public("https://example.com/article")
        assert host_is_public("example.com")
        assert not host_is_public("printer.local")

    def test_fetcher_refuses_private_url_without_strategy(self):
        fetcher = Fetcher.__new__(Fetcher)
        with pytest.raises(FetchError, match="non-public"):
            asyncio.run(fetcher.fetch("http://169.254.169.254/"))

    def test_fetcher_refuses_private_final_url_and_oversize(self):
        class RedirectFetcher(Fetcher):
            def __init__(self, result):
                self._result = result

            def _build_strategy_chain(self, *a, **kw):
                async def strategy(url):
                    return self._result
                strategy.strategy_name = "http"
                return [strategy]

        private = RedirectFetcher(FetchResult(
            url="http://127.0.0.1/admin", content="x", status_code=200))
        with pytest.raises(FetchError, match="non-public"):
            asyncio.run(private.fetch("https://example.com/"))

        big = RedirectFetcher(FetchResult(
            url="https://example.com/", content="x" * (MAX_RESPONSE_BYTES + 1),
            status_code=200))
        with pytest.raises(FetchError, match="exceeds"):
            asyncio.run(big.fetch("https://example.com/"))

    def test_article_fetch_refuses_private_url(self):
        assert asyncio.run(_fetch_article_page("http://127.0.0.1/x")) is None


class TestPredbGuid:
    def _payload(self, rows):
        return json.dumps({"status": "success", "results": len(rows), "data": rows})

    def _row(self, release, pretime=1000):
        return {"release": release, "section": "X265", "status": 0,
                "pretime": pretime, "group": "GRP", "size": 0,
                "url": f"/rls/{release}"}

    def test_guid_stable_across_representative_change(self):
        first = Parser().parse_predb(self._payload([
            self._row("Miami.Vice.2006.1080p.WEB-DL.x264-AAA")]))[0]
        second = Parser().parse_predb(self._payload([
            self._row("Miami.Vice.2006.2160p.UHD.BluRay.H265-BBB")]))[0]
        assert first.link != second.link
        assert first.guid == second.guid
        assert first.guid.startswith("predb:")

    def test_guid_distinct_per_title_and_episode(self):
        items = Parser().parse_predb(self._payload([
            self._row("Show.S01E01.1080p.WEB.H264-AAA"),
            self._row("Show.S01E02.1080p.WEB.H264-AAA"),
            self._row("Other.2025.1080p.WEB-DL.x264-AAA"),
        ]))
        assert len({i.guid for i in items}) == 3

    def test_generate_rss_writes_declared_guid(self, tmp_path):
        out = tmp_path / "predb.xml"
        item = ParsedItem(
            title="Miami.Vice.2006.2160p", link="https://predb.net/rls/x",
            description="X265", pub_date=datetime(2026, 12, 19, tzinfo=UTC),
            guid=Parser.predb_guid("Miami.Vice.2006.2160p.UHD.BluRay.H265-BBB"),
        )
        generate_rss([item], "Releases", "https://predb.net/", "torrents", out)
        text = out.read_text()
        assert item.guid in text
        assert "<link>https://predb.net/rls/x</link>" in text


class TestAbsolutiseAndClass:
    def test_relative_urls_absolutised(self):
        html = (
            '<p><a href="/post/2">next</a> <a href="sibling">sib</a> '
            '<img src="/img/x.jpg" srcset="/img/x.jpg 1x, /img/y.jpg 2x"> '
            '<a href="https://other.test/a">abs</a> '
            '<a href="#frag">frag</a> <a href="mailto:a@b.test">mail</a></p>'
        )
        out = absolutise_html_urls(html, "https://blog.test/post/1/")
        assert 'href="https://blog.test/post/2"' in out
        assert 'href="https://blog.test/post/1/sibling"' in out
        assert 'src="https://blog.test/img/x.jpg"' in out
        assert "https://blog.test/img/y.jpg 2x" in out
        assert 'href="https://other.test/a"' in out
        assert 'href="#frag"' in out
        assert 'href="mailto:a@b.test"' in out

    def test_no_relative_urls_unchanged(self):
        html = '<p><a href="https://x.test/a">a</a></p>'
        assert absolutise_html_urls(html, "https://blog.test/") == html

    def test_featured_image_relative_resolved_never_example_com(self):
        tag = _build_featured_image_tag("/uploads/x.jpg", "https://blog.test/post/")
        assert 'src="https://blog.test/uploads/x.jpg"' in tag
        assert "example.com" not in tag
        assert _build_featured_image_tag("/uploads/x.jpg") == ""
        assert "example.com" not in _build_featured_image_tag("x.jpg", None)

    def test_article_class_stripped_generated_kept(self):
        out = sanitise_article_html(
            '<div class="panel open"><p class="feed-links">links</p>'
            '<p class="article-body">text</p></div>'
        )
        assert 'class="panel' not in out
        assert 'class="article-body"' not in out
        assert 'class="feed-links"' in out


class TestDocsHygiene:
    def test_agents_describes_pr_process(self):
        agents = (REPO_ROOT / "AGENTS.md").read_text()
        assert "Push directly to `main`" not in agents
        assert "pull request" in agents.lower()

    def test_pre_push_hook_exists_and_checks_trailer(self):
        hook = REPO_ROOT / ".githooks" / "pre-push"
        assert hook.is_file()
        text = hook.read_text()
        assert "Reviewed-by: talos-code-reviewer" in text
        assert "pre-push-feeds" in text
