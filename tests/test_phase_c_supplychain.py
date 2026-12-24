"""Phase C (supply-chain/perf) regression tests.

Lockfiles, reader metadata/body-cache behaviour, TMDb cache
validation/eviction/immutability/key handling, extraction
leftovers, engine filter-before-truncate and config validation.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from core import tmdb
from core.config import Config, SiteConfig, load_config
from core.engine import GenerationEngine
from scraper.parser import ParsedItem
from scripts import local_reader as lr
from scripts.enrichers.ad_remover import extract_main_content, remove_ads_and_boilerplate
from scripts.generate_reader import STATIC_ADAPTER, write_meta_files

ROOT = Path(__file__).resolve().parent.parent
requires_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


def _pins(name: str) -> dict[str, str]:
    text = (ROOT / name).read_text(encoding="utf-8")
    return {
        m.group(1).lower(): m.group(2)
        for m in re.finditer(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", text, re.M)
    }


class TestLockfiles:
    def test_every_lock_entry_is_hashed(self):
        for name in ("requirements.txt", "requirements-runtime.txt",
                     "requirements-lint.txt"):
            text = (ROOT / name).read_text(encoding="utf-8")
            entries = re.findall(r"^[A-Za-z0-9_.-]+==[^\n]+(?:\n[ \t]+[^\n]+)*",
                                 text, re.M)
            assert entries, name
            for entry in entries:
                assert "--hash=sha256:" in entry, (name, entry[:80])

    def test_runtime_lock_has_no_dev_tools_or_pydantic(self):
        runtime = _pins("requirements-runtime.txt")
        for dev_only in ("pytest", "pytest-asyncio", "pytest-cov", "ruff",
                         "coverage", "pydantic"):
            assert dev_only not in runtime
        full = _pins("requirements.txt")
        assert "pydantic" not in full
        for dev_only in ("pytest", "pytest-asyncio", "pytest-cov", "ruff"):
            assert dev_only in full

    def test_locks_agree_with_each_other(self):
        """Dependabot may bump one lock without the others; this fails
        that PR instead of letting the locks silently drift apart."""
        full = _pins("requirements.txt")
        for name in ("requirements-runtime.txt", "requirements-lint.txt"):
            for pkg, version in _pins(name).items():
                assert full.get(pkg) == version, (name, pkg)

    def test_direct_deps_have_upper_bounds(self):
        for name in ("requirements.in", "requirements-dev.in"):
            for line in (ROOT / name).read_text().splitlines():
                line = line.strip()
                if not line or line.startswith(("#", "-r")):
                    continue
                if "==" in line:  # ruff, pinned exactly on purpose
                    continue
                assert ">=" in line and "<" in line, (name, line)

    def test_dependabot_groups_and_actions(self):
        text = (ROOT / ".github/dependabot.yml").read_text()
        assert "package-ecosystem: pip" in text
        assert "package-ecosystem: github-actions" in text
        assert "groups:" in text

    def test_docker_installs_runtime_lock_hashed(self):
        text = (ROOT / "docker/Dockerfile").read_text()
        assert "requirements-runtime.txt" in text
        assert "--require-hashes" in text
        assert "requirements.txt" not in text.replace(
            "requirements-runtime.txt", "")


class TestReaderPerf:
    def test_meta_files_drop_id_tags_and_bodies(self, tmp_path):
        (tmp_path / "a.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<title>t</title><link>https://example.com/</link>"
            "<item><title>i</title><link>https://example.com/1</link>"
            "<guid>g1</guid><description>&lt;b&gt;Trailer&lt;/b&gt; body"
            "</description></item></channel></rss>",
            encoding="utf-8",
        )
        write_meta_files(tmp_path)
        meta = json.loads((tmp_path / "reader/a.json").read_text())
        item = meta["items"][0]
        assert "id" not in item and "tags" not in item
        assert "desc_html" not in item
        assert item["guid"] == "g1"

    def test_page_perf_markers(self):
        page = lr.HTML_PAGE
        # Debounced search, lazy expanded fill, folder collapse
        # persistence, body/feed promise caches, refresh clearing.
        assert "searchTimer" in page and "150" in page
        assert "setupLazyFill" in page and "rootMargin" in page
        assert "localreader.collapsedFolders" in page
        assert "COLLAPSED.has(group.folder)" in page
        assert "STATE.bodyPromises" in page
        assert "STATE.feedPromises" in page
        assert "ADAPTER.clearBodyCache" in page
        # Expanded no longer fills every row up front.
        assert "querySelectorAll('.art .inline-body').forEach(el => fillInline(el))" not in page

    @requires_node
    def test_static_adapter_promise_cache_and_lru(self):
        script = STATIC_ADAPTER + """
let calls = 0;
ADAPTER._fetchFeedXml = async (file) => {
  calls++;
  await new Promise(r => setTimeout(r, 5));
  return { file: file, items: [] };
};
(async () => {
  const [a, b] = await Promise.all([
    ADAPTER._feedXml('x.xml'), ADAPTER._feedXml('x.xml')]);
  const deduped = calls;
  await ADAPTER._feedXml('x.xml');
  const cached = calls;
  for (let i = 0; i < 10; i++) await ADAPTER._feedXml('f' + i + '.xml');
  const bounded = Object.keys(ADAPTER._xmlCache).length;
  ADAPTER.clearBodyCache();
  const cleared = Object.keys(ADAPTER._xmlCache).length;
  console.log(JSON.stringify({ deduped, cached, bounded, cleared,
                               same: a === b }));
})();
"""
        out = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, timeout=30,
        )
        assert out.returncode == 0, out.stderr
        got = json.loads(out.stdout.strip().splitlines()[-1])
        assert got == {"deduped": 1, "cached": 1, "bounded": 8,
                       "cleared": 0, "same": True}


class TestTmdbCache:
    def test_search_key_folds_diacritics_and_keeps_cjk(self):
        assert tmdb._normalize_search_title("Amélie") == "amelie"
        assert tmdb._normalize_search_title("Amelie") == "amelie"
        cjk_a = tmdb._normalize_search_title("千と千尋の神隠し")
        cjk_b = tmdb._normalize_search_title("となりのトトロ")
        assert cjk_a and cjk_b and cjk_a != cjk_b

    def test_malformed_disk_entries_degrade_not_crash(self, tmp_path):
        cache = tmp_path / "tmdb_cache.json"
        cache.write_text(json.dumps({
            "movie:1": {"ts": "yesterday", "schema": tmdb.CACHE_SCHEMA,
                        "info": {"title": "x"}},
            "movie:2": {"ts": time.time() + 10 * 365 * 86400,
                        "schema": tmdb.CACHE_SCHEMA,
                        "info": {"title": "future"}},
            "movie:3": {"ts": time.time(), "schema": tmdb.CACHE_SCHEMA,
                        "info": "not-a-dict"},
            "movie:4": "not-a-dict",
        }))
        with patch.object(tmdb, "TMDB_CACHE_FILE", str(cache)):
            tmdb._disk_cache = None
            assert tmdb._lookup_cache("movie:1") is None
            assert tmdb._lookup_cache("movie:2") is None  # future stamp
            info = tmdb._lookup_cache("movie:3")
            assert info is not None and info.title is None
            assert tmdb._lookup_cache("movie:4") is None

    def test_non_object_disk_cache_is_ignored(self, tmp_path):
        cache = tmp_path / "tmdb_cache.json"
        cache.write_text("[1, 2, 3]")
        with patch.object(tmdb, "TMDB_CACHE_FILE", str(cache)):
            tmdb._disk_cache = None
            assert tmdb._load_disk_cache() == {}

    def test_flush_prunes_expired_and_caps(self, tmp_path):
        cache = tmp_path / "tmdb_cache.json"
        now = time.time()
        disk = {
            f"movie:{i}": {"ts": now - i, "schema": tmdb.CACHE_SCHEMA,
                           "is_hit": True, "info": {}}
            for i in range(tmdb.MAX_CACHE_ENTRIES + 5)
        }
        disk["movie:old"] = {"ts": now - tmdb.HIT_TTL_SECONDS - 1,
                             "schema": tmdb.CACHE_SCHEMA, "info": {}}
        disk["movie:stale-schema"] = {"ts": now, "schema": 1, "info": {}}
        with patch.object(tmdb, "TMDB_CACHE_FILE", str(cache)):
            tmdb._disk_cache = disk
            tmdb._disk_dirty = True
            tmdb._flush_disk_cache()
        saved = json.loads(cache.read_text())
        assert len(saved) == tmdb.MAX_CACHE_ENTRIES
        assert "movie:old" not in saved
        assert "movie:stale-schema" not in saved

    def test_cached_info_is_not_shared_mutable(self):
        tmdb._store_cache("movie:9", tmdb.MovieInfo(title="A", genres=["x"]),
                          is_hit=True)
        first = tmdb._lookup_cache("movie:9")
        first.title = "MUTATED"
        first.genres.append("y")
        second = tmdb._lookup_cache("movie:9")
        assert second.title == "A"
        assert second.genres == ["x"]

    def test_from_dict_rejects_wrong_types(self):
        info = tmdb.MovieInfo._from_dict({
            "title": 42, "tmdb_id": "7", "vote_average": "high",
            "genres": "Drama", "cast": ["Ana", 3],
        })
        assert info.title is None and info.tmdb_id is None
        assert info.vote_average is None and info.genres == []
        assert info.cast == ["Ana"]

    def test_dead_key_is_not_retried(self, monkeypatch):
        monkeypatch.setenv("TMDB_API_KEY", "deadkey1234")
        calls = []

        def fake_get(url, params=None, **kwargs):
            calls.append(params["api_key"])
            return httpx.Response(401, request=httpx.Request("GET", url))

        with patch("core.tmdb.httpx.get", side_effect=fake_get):
            assert tmdb._api_get("/movie/1", {}) is None
            assert tmdb._api_get("/movie/2", {}) is None
        assert len(calls) == 1

    def test_rate_limited_key_cools_down(self, monkeypatch):
        monkeypatch.setenv("TMDB_API_KEY", "limited1234")
        calls = []

        def fake_get(url, params=None, **kwargs):
            calls.append(1)
            return httpx.Response(
                429, headers={"Retry-After": "60"},
                request=httpx.Request("GET", url))

        with patch("core.tmdb.httpx.get", side_effect=fake_get):
            assert tmdb._api_get("/movie/1", {}) is None
            # Cooling down: no second hammering call.
            assert tmdb._api_get("/movie/2", {}) is None
        assert len(calls) == 1
        assert tmdb._retry_after_seconds(
            httpx.Response(429, headers={"Retry-After": "99999"})) == \
            tmdb.MAX_COOLDOWN_SECONDS

    def test_pick_search_result_prefers_exact_title(self):
        results = [
            {"id": 1, "title": "Dune: Part Two", "poster_path": "/p.jpg"},
            {"id": 2, "title": "Dune", "poster_path": None},
        ]
        assert tmdb._pick_search_result(results, "Dune")["id"] == 2
        # Among exact hits, poster wins; without a title, old behaviour.
        results.append({"id": 3, "title": "Dune", "poster_path": "/d.jpg"})
        assert tmdb._pick_search_result(results, "Dune")["id"] == 3
        assert tmdb._pick_search_result(results)["id"] == 1


class TestExtraction:
    def test_ad_class_boundary_keeps_read_more_and_download(self):
        html = (
            '<div class="read-more">KEEP READ</div>'
            '<div class="download-box">KEEP DL</div>'
            '<div class="head-line">KEEP HEAD</div>'
            '<div class="ad-banner">DROP1</div>'
            '<div class="sidebar-ad-1">DROP2</div>'
            '<div class="foo ad-slot">DROP3</div>'
            '<div id="ad-top">DROP4</div>'
        )
        out = remove_ads_and_boilerplate(html)
        assert "KEEP READ" in out and "KEEP DL" in out and "KEEP HEAD" in out
        for dropped in ("DROP1", "DROP2", "DROP3", "DROP4"):
            assert dropped not in out

    def test_declared_shell_falls_back_to_generic(self):
        body = "Real article prose. " * 60
        html = (
            '<html><body><div class="declared">Home / News</div>'
            f'<div class="entry-content"><p>{body}</p></div></body></html>'
        )
        out = extract_main_content(html, article_selectors=[".declared"])
        assert "Real article prose" in out

    def test_declared_short_post_still_trusted(self):
        short = "A short but real post about a thing that happened today. " * 4
        comments = "Commenter opinion goes here at length. " * 60
        html = (
            f'<html><body><div class="declared"><p>{short}</p></div>'
            f'<div id="content"><p>{comments}</p></div></body></html>'
        )
        out = extract_main_content(html, article_selectors=[".declared"])
        assert "short but real" in out
        assert "Commenter opinion" not in out


def _site(**overrides) -> SiteConfig:
    base = dict(
        name="example", url="https://example.com/", method="rss",
        item_selector="", title_selector="", link_selector="",
        feed_file="example.xml", category="blogs", kind="article",
    )
    base.update(overrides)
    return SiteConfig(**base)


class TestEngineFilterBeforeTruncate:
    def test_filtered_items_do_not_consume_max_items_slots(self, tmp_path):
        items = [
            ParsedItem(title="Coming soon: X", link="https://e/1",
                       description="d", pub_date=None),
            ParsedItem(title="Real One", link="https://e/2",
                       description="d", pub_date=None),
            ParsedItem(title="Real Two", link="https://e/3",
                       description="d", pub_date=None),
        ]

        class _Stubbed(GenerationEngine):
            async def _extract_items(self, site, fetcher):
                return items

        feeds = tmp_path / "feeds"
        feeds.mkdir()
        site = _site(max_items=2)
        engine = _Stubbed(Config(sites=[site]), feeds)
        result = asyncio.run(engine._process_site(site, None))
        assert result.kind == "ok"
        root = ET.parse(feeds / site.feed_file).getroot()
        titles = [i.findtext("title") for i in root.findall(".//item")]
        assert sorted(titles) == ["Real One", "Real Two"]

    def test_enrich_items_preserves_author_categories_guid(self, tmp_path):
        site = _site(detail_description_selector="//p/text()")
        item = ParsedItem(
            title="T", link="https://e/1", description=None, pub_date=None,
            categories=["news"], author="Ana", guid="stable-guid",
        )

        class _Fetcher:
            async def fetch(self, url, method="http", validator=None, **kw):
                return type("R", (), {"url": url,
                                      "content": "<p>filled</p>"})()

        engine = GenerationEngine(Config(sites=[site]), tmp_path)
        with patch("core.engine.anyio.sleep", new=_no_sleep):
            out = asyncio.run(engine._enrich_items(site, [item], _Fetcher()))
        assert out[0].description == "filled"
        assert out[0].author == "Ana"
        assert out[0].categories == ["news"]
        assert out[0].guid == "stable-guid"


async def _no_sleep(_seconds):
    return None


class TestConfigValidation:
    def test_enabled_string_false_is_rejected(self, tmp_path):
        cfg = tmp_path / "sites.yaml"
        cfg.write_text(
            "sites:\n  ex:\n    url: https://example.com/\n"
            "    method: rss\n    category: blogs\n    kind: article\n"
            '    enabled: "false"\n'
        )
        with pytest.raises(ValueError, match="enabled must be true or false"):
            load_config(cfg)

    def test_bool_and_int_types_enforced(self):
        with pytest.raises(ValueError, match="enabled"):
            _site(enabled="false")
        with pytest.raises(ValueError, match="pages"):
            _site(pages=True)
        with pytest.raises(ValueError, match="max_items"):
            _site(max_items="10")

    def test_inert_combinations_rejected(self):
        with pytest.raises(ValueError, match="blocked_categories"):
            _site(blocked_categories=["adult"])
        with pytest.raises(ValueError, match="api_key_param"):
            _site(api_key_param="token")
        with pytest.raises(ValueError, match="json_"):
            _site(json_title_field="title")
        with pytest.raises(ValueError, match="body_source"):
            _site(body="syndicated", body_source="wp-rest")
        with pytest.raises(ValueError, match="both allowed"):
            _site(allowed_final_hosts=["a.example"],
                  blocked_final_hosts=["A.example"])
        with pytest.raises(ValueError, match=r"min_items.*exceeds"):
            _site(min_items=30, max_items=20)
        with pytest.raises(ValueError, match="title_filter_patterns"):
            _site(title_filter_patterns=["(["])
        with pytest.raises(ValueError, match="fallback_url"):
            _site(fallback_urls=["ftp://example.com/"])

    def test_real_config_still_loads(self):
        config = load_config(ROOT / "config/sites.yaml")
        assert len(config.sites) == 58
