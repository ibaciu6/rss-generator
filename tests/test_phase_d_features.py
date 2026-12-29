"""Phase D (features) regression tests.

Feed-side first (Ionut reads in Inoreader; the reader is a fallback):
player registry single-source + per-site lists, FeedBurner->origin,
trimming caps, start-up egress mode agreement, index/OPML honesty.
Reader: hash routing, global search/saved/mutes, custom
folders/rename/hide synced via the library snapshot.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import pytest

from core.config import SiteConfig, effective_body_mode, load_config
from scripts import local_reader as lr
from scripts.enrichers.article_enricher import ArticleEnrichConfig, enrich_article_feed
from scripts.enrichers.player_servers import (
    EMBED_SERVERS,
    PLAYER_DEFAULT_SERVERS,
    PLAYER_SERVERS,
    build_player_link,
    build_player_page_url,
)
from scripts.generate_index import _get_feed_info, _write_opml
from scripts.generate_player import regenerate

ROOT = Path(__file__).resolve().parent.parent
requires_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _reader_js() -> str:
    page = lr.HTML_PAGE
    start = page.index("<script>\nconst STATE")
    end = page.index("</script>", start)
    return page[start + len("<script>\n"):end]


class TestPlayerRegistrySingleSource:
    def test_page_registry_matches_python(self):
        page = (ROOT / "player" / "index.html").read_text(encoding="utf-8")
        assert regenerate(page) == page, (
            "player/index.html drifted; run scripts/generate_player.py"
        )

    def test_every_default_server_is_an_embed_server(self):
        assert set(PLAYER_DEFAULT_SERVERS) <= set(EMBED_SERVERS)
        assert len(PLAYER_DEFAULT_SERVERS) == len(EMBED_SERVERS)

    def test_needs_imdb_servers_publish_no_phantom(self):
        for sid, server in EMBED_SERVERS.items():
            if server.needs_imdb:
                assert build_player_link(sid, 12345, None, "movie") is None, sid
        # The drift that started this: vidsrc/vidapi are IMDb-only.
        assert PLAYER_SERVERS["vidsrc"].needs_imdb
        assert PLAYER_SERVERS["vidapi"].needs_imdb

    def test_metadata_entries_are_not_embed_servers(self):
        for sid in ("imdb", "tmdb", "epguides"):
            assert sid in PLAYER_SERVERS and sid not in EMBED_SERVERS
            assert build_player_link(sid, 1, "tt0000001", "movie") is None

    def test_per_site_list_rides_in_play_url(self):
        url = build_player_page_url(
            550, "tt1000000", "movie", "X", servers=("cinesrc", "flicky")
        )
        assert "servers=cinesrc,flicky" in url
        assert "servers=" not in build_player_page_url(550, None, "movie", "X")

    def test_empty_player_servers_disables_play_even_with_modules(self):
        site = SiteConfig(
            name="x", url="https://example.com/", method="rss",
            item_selector="//a", title_selector=".", link_selector=".",
            category="movies", kind="movie", player_servers=[],
            content_modules=["poster", "play"],
        )
        assert "play" not in site.profile.content_modules

    def test_player_page_persists_server_and_times_out(self):
        page = (ROOT / "player" / "index.html").read_text(encoding="utf-8")
        assert "rss-player-server" in page
        assert "did not load in the frame" in page
        assert "15000" in page

    def test_load_handler_is_attached_before_src(self):
        # The handler must be in place before the frame is pointed at the
        # embed, and a late load must retract the timeout error (the
        # embed can be playing while its document still loads).
        page = (ROOT / "player" / "index.html").read_text(encoding="utf-8")
        load_url = page[page.index("function loadUrl"):]
        assert load_url.index("player.onload") < load_url.index("player.src = url")
        onload = load_url[load_url.index("player.onload"):load_url.index("player.src = url")]
        assert "error.style.display = 'none'" in onload


class TestFeedBurnerOrigin:
    def test_origin_first_feedburner_fallback(self):
        config = load_config(ROOT / "config" / "sites.yaml")
        by_name = {s.name: s for s in config.sites}
        for name in ("torrentfreak", "printesa-urbana", "hoinaru",
                     "nwradu", "razvanbb"):
            site = by_name[name]
            assert "feedburner" not in site.url, name
            assert any("feedburner" in u for u in site.fallback_urls), name
        # manafu's origin refused the probe and its links carry utm
        # parameters: switching would churn GUIDs, so it stays.
        assert "feedburner" in by_name["manafu"].url
        # The Hacker News already had origin primary.
        assert "feedburner" in by_name["thehackernews"].fallback_urls[0]


class TestTrimmingAndEgress:
    def test_body_cap_config(self):
        config = load_config(ROOT / "config" / "sites.yaml")
        by_name = {s.name: s for s in config.sites}
        assert by_name["edupedu"].body_cap_chars == 16000
        assert by_name["edupedu"].max_items == 30  # window cannot shrink
        assert by_name["amar-de-zi"].max_items == 12
        with pytest.raises(ValueError, match="body_cap_chars"):
            SiteConfig(
                name="x", url="https://e.com/", method="rss",
                item_selector="//a", title_selector=".", link_selector=".",
                body_cap_chars=10,
            )

    def test_syndicated_body_is_capped(self, tmp_path):
        feed = tmp_path / "f.xml"
        body = "<p>" + "word " * 4000 + "</p>"
        feed.write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
            f"<item><title>i</title><link>https://e.com/1</link>"
            f"<description>{body}</description></item></channel></rss>",
            encoding="utf-8",
        )
        cfg = ArticleEnrichConfig(body_mode="syndicated", max_content_length=4000)
        asyncio.run(enrich_article_feed(feed, config=cfg, base_url="e.com"))
        item = ET.parse(feed).getroot().find(".//item")
        assert len(item.findtext("description") or "") <= 4000 + 100

    def test_excerpt_mode_applies_ad_selectors(self, tmp_path):
        feed = tmp_path / "f.xml"
        feed.write_text(
            '<?xml version="1.0"?><rss version="2.0" '
            'xmlns:content="http://purl.org/rss/1.0/modules/content/">'
            "<channel><title>t</title>"
            "<item><title>i</title><link>https://e.com/1</link>"
            "<description>summary</description>"
            "<content:encoded>&lt;p&gt;Keep me&lt;/p&gt;"
            "&lt;div class='article-share'&gt;share&lt;/div&gt;"
            "</content:encoded>"
            "</item></channel></rss>",
            encoding="utf-8",
        )
        cfg = ArticleEnrichConfig(
            body_mode="excerpt", ad_selectors=[".article-share"]
        )
        _changed, stats = asyncio.run(
            enrich_article_feed(feed, config=cfg, base_url="e.com")
        )
        text = feed.read_text(encoding="utf-8")
        assert "Keep me" in text and "share</div>" not in text
        assert stats["excerpt_only"] == 1

    def test_mode_agreement(self):
        assert effective_body_mode("excerpt", proxy_configured=False) == "excerpt"
        assert effective_body_mode("excerpt", proxy_configured=True) == "article"
        assert effective_body_mode("syndicated", proxy_configured=True) == "syndicated"
        assert effective_body_mode("article", proxy_configured=False) == "article"


class TestIndexOpml:
    def _site(self, name="x"):
        return SiteConfig(
            name=name, url="https://example.com/", method="rss",
            item_selector="//a", title_selector=".", link_selector=".",
            display_name="Example", feed_file=f"{name}.xml",
            category="tech", kind="article",
        )

    def _feed(self, tmp_path, name, items):
        channel_items = "".join(
            f"<item><title>i</title><pubDate>{format_datetime(dt)}</pubDate></item>"
            for dt in items
        )
        (tmp_path / f"{name}.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            f"<title>Example</title>{channel_items}</channel></rss>",
            encoding="utf-8",
        )

    def test_zero_and_stale_are_not_available(self, tmp_path):
        self._feed(tmp_path, "empty", [])
        assert _get_feed_info(self._site("empty"), tmp_path).status == "Empty"
        old = datetime.now(UTC) - timedelta(days=90)
        self._feed(tmp_path, "old", [old])
        assert _get_feed_info(self._site("old"), tmp_path).status == "Stale"
        self._feed(tmp_path, "new", [datetime.now(UTC)])
        assert _get_feed_info(self._site("new"), tmp_path).status == "Available"

    def test_opml_import_shape(self, tmp_path):
        """Inoreader import: opml 2.0, folder outlines, type=rss feeds
        with absolute xmlUrl/htmlUrl, no invalid/missing feeds."""
        self._feed(tmp_path, "new", [datetime.now(UTC)])
        (tmp_path / "bad.xml").write_text("<rss><channel>", encoding="utf-8")
        infos = [
            _get_feed_info(self._site("new"), tmp_path),
            _get_feed_info(self._site("bad"), tmp_path),
            _get_feed_info(self._site("gone"), tmp_path),
        ]
        out = tmp_path / "feeds.opml"
        _write_opml([("Tech", "Tech", infos)], out)
        root = ET.parse(out).getroot()
        assert root.tag == "opml" and root.get("version") == "2.0"
        assert root.findtext("head/title") == "RSS Generator Feeds"
        feeds = root.findall("body/outline/outline")
        assert len(feeds) == 1
        feed = feeds[0]
        assert feed.get("type") == "rss"
        assert feed.get("xmlUrl", "").startswith("https://")
        assert feed.get("xmlUrl", "").endswith("/feeds/new.xml")
        assert feed.get("htmlUrl")
        assert feed.get("text")

    def test_opml_download_is_adjacent(self):
        source = (ROOT / "scripts" / "generate_index.py").read_text()
        assert "fetch('feeds.opml')" in source
        assert "FMHY" not in source


@requires_node
class TestReaderLibraryAndRouting:
    def test_clean_library_and_effective_toc(self):
        # The full script needs a DOM; instead extract the library block.
        page = lr.HTML_PAGE
        start = page.index("const LIBRARY_KEY")
        end = page.index("/* ---------- sync (optional")
        block = page[start:end]
        script = """
        const store = {};
        global.localStorage = { getItem: k => store[k] ?? null,
          setItem: (k, v) => { store[k] = String(v); },
          removeItem: k => { delete store[k]; } };
        const STATE = { toc: [
          { folder: 'Tech', feeds: [
            { file: 'a.xml', name: 'A' }, { file: 'b.xml', name: 'B' },
            { file: 'c.xml', name: 'C' } ] } ] };
        function clampStamp(v) { return v; }
        """ + block + """
        LIBRARY = cleanLibrary({
          folders: [{ id: 'f1', name: 'Mine' }, { id: 'f1', name: 'Dup' },
                    { id: '', name: 'No' }],
          overrides: { 'a.xml': { name: 'Renamed', folder: 'f1' },
                       'b.xml': { hidden: true },
                       'c.xml': { folder: 'nope' } },
          savedSearches: [{ id: 's1', name: '', query: 'cats dogs' }],
          mutes: ['Spam', 'spam', ''],
        });
        const toc = effectiveToc();
        console.log(JSON.stringify({
          folders: LIBRARY.folders, overrides: LIBRARY.overrides,
          saved: LIBRARY.savedSearches, mutes: LIBRARY.mutes,
          toc: toc.map(g => [g.folder, g.feeds.map(f => f.name)]),
          muted: isMuted({ it: { title: 'spam eggs', snippet: '' } }),
          clean: isMuted({ it: { title: 'ham', snippet: '' } }),
        }));
        """
        out = _run_node(script)
        assert out["folders"] == [{"id": "f1", "name": "Mine"}]
        assert out["overrides"] == {
            "a.xml": {"name": "Renamed", "folder": "f1"},
            "b.xml": {"hidden": True},
            "c.xml": {},
        } or out["overrides"] == {
            "a.xml": {"name": "Renamed", "folder": "f1"},
            "b.xml": {"hidden": True},
        }
        assert out["saved"][0]["query"] == "cats dogs"
        assert out["mutes"] == ["spam"]
        assert out["toc"] == [["Tech", ["C"]], ["Mine", ["Renamed"]]]
        assert out["muted"] is True and out["clean"] is False

    def test_route_parse_and_build(self):
        page = lr.HTML_PAGE
        start = page.index("let routeApplying")
        end = page.index("async function boot(reload)")
        block = page[start:end].split("window.addEventListener('hashchange'")[0]
        script = """
        const STATE = { current: null, folder: null, section: 'newsfeed',
          query: '', mode: 'unread', open: null };
        global.location = { hash: '' };
        global.history = { pushState: () => {}, replaceState: () => {} };
        global.document = { getElementById: () => null };
        global.sessionStorage = { getItem: () => null, setItem: () => {} };
        """ + block + """
        const out = {};
        STATE.current = 'a b.xml'; STATE.mode = 'all';
        STATE.open = { key: 'a b.xml::guid/1' };
        out.feed = currentRouteHash();
        STATE.current = null; STATE.open = null; STATE.mode = 'unread';
        STATE.section = 'search'; STATE.query = 'cats dogs';
        out.search = currentRouteHash();
        out.parsed = parseRoute('#/folder/My%20Folder?mode=all');
        out.bad = parseRoute('#nonsense');
        console.log(JSON.stringify(out));
        """
        out = _run_node(script)
        assert out["feed"].startswith("#/feed/a%20b.xml?")
        assert "mode=all" in out["feed"] and "a=" in out["feed"]
        assert out["search"] == "#/search?q=cats+dogs"
        assert out["parsed"]["parts"] == ["folder", "My Folder"]
        assert out["bad"] is None

    def test_reader_features_present(self):
        page = lr.HTML_PAGE
        for marker in (
            "selectSearch", "savedSearches", "custom folders",
            "lib-folder-create", "hashchange", "applyRoute",
            "Search all feeds", "version: 4",
        ):
            assert marker in page, marker
        # Catppuccin default + Unread default survive Phase D.
        assert "catppuccin" in page
        assert re.search(r"mode: 'unread'", page)
