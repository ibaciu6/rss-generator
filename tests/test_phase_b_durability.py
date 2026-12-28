"""Phase B durability (full-review 2026-12-19).

Starred snapshots + feed-alias migration, first-seen tombstones,
multi-tab/sync races, stats history/zombie/stale-escalation/counters,
heartbeat. Reader logic is the page's own JavaScript under node, the
same harness style as test_reader_phase4.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import textwrap
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from core.feed import generate_rss
from core.feed_quality import (
    NOT_APPLICABLE,
    append_stats_history,
    quality_alerts,
    write_feed_stats,
)
from core.first_seen import FirstSeenStore
from scraper.parser import ParsedItem
from scripts import local_reader as lr
from scripts.ci_feed_summary import FeedHealth, render_health_markdown

requires_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


def _run_node(source: str) -> str:
    result = subprocess.run(
        ["node", "-e", source], capture_output=True, text=True,
        timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _harness(body: str) -> str:
    start = lr.HTML_PAGE.index("/* ---------- persistence ---------- */")
    end = lr.HTML_PAGE.index("/* ---------- helpers ---------- */")
    return textwrap.dedent(
        f"""
        const store = {{}};
        global.localStorage = {{
          getItem: (k) => (k in store ? store[k] : null),
          setItem: (k, v) => {{ store[k] = String(v); }},
          removeItem: (k) => {{ delete store[k]; }},
        }};
        const KEY = 'localreader.read.';
        {lr.HTML_PAGE[start:end]}
        {body}
        """
    )


def _item(title: str, link: str, pub_date=None) -> ParsedItem:
    return ParsedItem(
        title=title, link=link, description=f"<p>{title} body</p>",
        pub_date=pub_date,
    )


def _pub_dates(path: Path) -> dict[str, str]:
    root = ET.parse(path).getroot()
    return {
        item.findtext("guid"): item.findtext("pubDate")
        for item in root.find("channel").findall("item")
    }


class TestFirstSeenTombstones:
    def test_store_roundtrip_and_earliest_wins(self, tmp_path):
        store = FirstSeenStore.load(tmp_path)
        when = datetime(2026, 12, 1, tzinfo=UTC)
        store.record("a.xml", ["guid-1", "https://e.test/1"], when, now=when)
        store.record(
            "a.xml", ["guid-1"], when + timedelta(days=2),
            now=when + timedelta(days=2),
        )
        store.save(now=when + timedelta(days=2))
        loaded = FirstSeenStore.load(tmp_path)
        assert loaded.lookup("a.xml", "guid-1") == when
        assert loaded.lookup("a.xml", "https://e.test/1") == when
        assert loaded.lookup("b.xml", "guid-1") is None

    def test_store_prunes_after_30_days_and_survives_corruption(self, tmp_path):
        store = FirstSeenStore.load(tmp_path)
        old = datetime(2026, 11, 1, tzinfo=UTC)
        store.record("a.xml", ["guid-1"], old, now=old)
        store.save(now=old + timedelta(days=31))
        assert FirstSeenStore.load(tmp_path).lookup("a.xml", "guid-1") is None
        (tmp_path / "first-seen.json").write_text("{not json", encoding="utf-8")
        assert len(FirstSeenStore.load(tmp_path)) == 0

    def test_returning_item_keeps_its_pubdate(self, tmp_path):
        path = tmp_path / "movies.xml"
        generate_rss(
            [_item("Film A", "https://e.test/a"),
             _item("Film B", "https://e.test/b")],
            site_name="Movies", site_url="https://e.test",
            category="movies", output_path=path,
            pub_date_policy="first-seen",
        )
        first = _pub_dates(path)
        # Film A falls out of the listing for a run...
        generate_rss(
            [_item("Film B", "https://e.test/b")],
            site_name="Movies", site_url="https://e.test",
            category="movies", output_path=path,
            pub_date_policy="first-seen",
        )
        # ...and returns. Without the tombstone it would be re-stamped
        # "now" and reappear unread; with it, the stamp is original.
        generate_rss(
            [_item("Film A", "https://e.test/a"),
             _item("Film B", "https://e.test/b")],
            site_name="Movies", site_url="https://e.test",
            category="movies", output_path=path,
            pub_date_policy="first-seen",
        )
        assert _pub_dates(path) == first
        assert (tmp_path / "first-seen.json").is_file()


def _feed_xml(path: Path, *, days_old: float = 0, items: int = 3,
              span_hours: float = 100) -> None:
    now = datetime.now(UTC)
    rows = []
    for i in range(items):
        when = now - timedelta(days=days_old) - timedelta(
            hours=span_hours * i / max(items - 1, 1)
        )
        rows.append(
            f"<item><title>t{i}</title><guid>g{i}</guid>"
            f"<pubDate>{when.strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>"
            f"<description>{'body text ' * 30}</description></item>"
        )
    path.write_text(
        '<?xml version="1.0"?><rss><channel><title>t</title>'
        + "".join(rows) + "</channel></rss>",
        encoding="utf-8",
    )


class TestStatsDurability:
    def test_zombie_entries_pruned_and_na_counters(self, tmp_path):
        _feed_xml(tmp_path / "live.xml")
        (tmp_path / "feed-stats.json").write_text(json.dumps({
            "schema": 1,
            "feeds": {"gone.xml": {"items": 5, "alerts": []}},
        }), encoding="utf-8")
        write_feed_stats(tmp_path, {"live.xml": {"mode": "streaming",
                                                 "tmdb_calls": 4}})
        doc = json.loads((tmp_path / "feed-stats.json").read_text())
        assert "gone.xml" not in doc["feeds"]
        entry = doc["feeds"]["live.xml"]
        assert entry["tmdb_calls"] == 4
        # Streaming produces no article-fetch counters: explicit n/a.
        assert entry["fetch_attempts"] == NOT_APPLICABLE
        assert entry["enriched"] == NOT_APPLICABLE
        assert entry["mode"] == "streaming"
        assert entry["window_hours"] is not None

    def test_stale_escalation_and_per_mode_threshold(self):
        critical = quality_alerts(None, {"newest_age_days": 44.0, "items": 5})
        assert [a["kind"] for a in critical] == ["stale-critical"]
        # Streaming listings freeze fast: 10d is stale there, fine for a blog.
        streaming = quality_alerts(
            None, {"newest_age_days": 10.0, "items": 5}, mode="streaming"
        )
        assert [a["kind"] for a in streaming] == ["stale"]
        assert quality_alerts(None, {"newest_age_days": 10.0, "items": 5}) == []

    def test_omission_risk_alert_at_cap_short_window(self):
        alerts = quality_alerts(
            None,
            {"newest_age_days": 0.1, "items": 24, "window_hours": 9.0},
            mode="streaming", max_items=24,
        )
        assert [a["kind"] for a in alerts] == ["omission-risk"]
        # Below cap or a wide window: no alert.
        assert quality_alerts(
            None, {"newest_age_days": 0.1, "items": 10, "window_hours": 9.0},
            max_items=24,
        ) == []
        assert quality_alerts(
            None, {"newest_age_days": 0.1, "items": 24, "window_hours": 50.0},
            max_items=24,
        ) == []

    def test_omission_risk_alert_when_extra_pages_yield_nothing(self):
        # hydrahd-movies 2026-12-23: cap 72 / 3 pages configured, but
        # published 24 items / 16.6h -- below cap, so the at-cap alert
        # never fired. Pagination degradation must alert too.
        alerts = quality_alerts(
            None,
            {"newest_age_days": 0.1, "items": 24, "window_hours": 16.6},
            mode="streaming", max_items=72, pages=3,
        )
        assert [a["kind"] for a in alerts] == ["omission-risk"]
        assert "extra listing" in alerts[0]["detail"]
        # Same numbers without extra pages configured: no alert.
        assert quality_alerts(
            None,
            {"newest_age_days": 0.1, "items": 24, "window_hours": 16.6},
            mode="streaming", max_items=72,
        ) == []
        # Pagination working (wide window): no alert.
        assert quality_alerts(
            None,
            {"newest_age_days": 0.1, "items": 72, "window_hours": 50.0},
            mode="streaming", max_items=72, pages=3,
        ) == []

    def test_history_appends_and_prunes(self, tmp_path):
        _feed_xml(tmp_path / "x.xml")
        write_feed_stats(tmp_path, {"x.xml": {"fetch_attempts": 2}})
        write_feed_stats(tmp_path, {"x.xml": {"fetch_attempts": 3}})
        lines = (tmp_path / "feed-stats-history.jsonl").read_text().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[-1])["totals"]["fetch_attempts"] == 3
        # An ancient line is pruned on the next append; junk lines too.
        history = tmp_path / "feed-stats-history.jsonl"
        history.write_text(
            '{"generated_at": "2020-01-01T00:00:00+00:00"}\nnot json\n'
            + lines[-1] + "\n",
            encoding="utf-8",
        )
        append_stats_history(tmp_path, {"generated_at": None, "feeds": {}})
        kept = history.read_text().splitlines()
        assert len(kept) == 2
        assert all("2020" not in line for line in kept)

    def test_summary_escalates_stale_critical_only(self):
        critical = FeedHealth(quality_alerts=[
            {"file": "x.xml", "kind": "stale-critical", "detail": "44d"},
        ])
        assert critical.needs_issue
        assert "stale-critical" in render_health_markdown(
            critical, heading="## Feed health"
        )
        omission = FeedHealth(quality_alerts=[
            {"file": "x.xml", "kind": "omission-risk", "detail": "9h window"},
        ])
        assert not omission.needs_issue
        assert "Omission-risk" in render_health_markdown(
            omission, heading="## Feed health"
        )


class TestHeartbeat:
    def test_disabled_and_invalid_urls_are_noops(self):
        from scripts.heartbeat import heartbeat_url, ping

        assert heartbeat_url("success", {}) == ""
        assert heartbeat_url("success", {"RSS_HEARTBEAT_URL": "http://x.test/p"}) == ""
        assert heartbeat_url("bogus", {"RSS_HEARTBEAT_URL": "https://hc.test/p"}) == ""
        assert ping("success", environ={}) is True

    def test_suffixes_and_no_url_in_output(self, capsys):
        from scripts.heartbeat import heartbeat_url, ping

        env = {"RSS_HEARTBEAT_URL": "https://hc-ping.example/secret-uuid/"}
        assert heartbeat_url("success", env) == "https://hc-ping.example/secret-uuid"
        assert heartbeat_url("fail", env).endswith("/secret-uuid/fail")
        assert heartbeat_url("start", env).endswith("/secret-uuid/start")

        class FakeResponse:
            status_code = 200

        class FakeClient:
            def get(self, url, timeout):
                assert url.endswith("/fail")
                return FakeResponse()

        assert ping("fail", environ=env, client=FakeClient()) is True
        out = capsys.readouterr().out
        assert "secret-uuid" not in out
        assert "hc-ping.example" in out


class TestTmdbCounters:
    def test_429_rotation_and_errors_counted(self, monkeypatch):
        from core import tmdb

        monkeypatch.setenv("TMDB_API_KEY", "key-one")
        monkeypatch.setenv("TMDB_API_KEY" + "2", "key-two")
        monkeypatch.setattr(tmdb, "_rate_limit", lambda: None)
        responses = iter([429, 200])

        class FakeResponse:
            def __init__(self, status_code):
                self.status_code = status_code

        monkeypatch.setattr(
            tmdb.httpx, "get",
            lambda *a, **kw: FakeResponse(next(responses)),
        )
        before = tmdb.counters_snapshot()
        resp = tmdb._api_get("/movie/1", {})
        delta = tmdb.counters_delta(before)
        assert resp.status_code == 200
        assert delta == {
            "calls": 2, "cache_hits": 0, "rate_limited": 1, "errors": 0,
        }


class TestWpRestMissCounters:
    def _feed(self, tmp_path: Path) -> Path:
        path = tmp_path / "blog.xml"
        path.write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
            "<item><title>Un articol</title>"
            "<link>https://blog.example/un-articol/</link>"
            "<guid>https://blog.example/un-articol/</guid>"
            "<description>Excerpt.</description></item>"
            "</channel></rss>",
            encoding="utf-8",
        )
        return path

    def _run(self, tmp_path, monkeypatch, rest_payload):
        from scripts.enrichers import article_enricher as ae

        page = (
            "<html><body><div class='post-content'><p>"
            + ("Corp din pagina articolului. " * 12)
            + "</p></div></body></html>"
        )

        async def fake_fetch(url, client=None, timeout=0, method="http", **_kw):
            return rest_payload if "wp-json" in url else page

        monkeypatch.setattr(ae, "_fetch_article_page", fake_fetch)
        _changed, stats = asyncio.run(ae.enrich_article_feed(
            self._feed(tmp_path),
            config=ae.ArticleEnrichConfig(
                body_source="wp-rest", site_origin="https://blog.example/",
                content_selectors=[".post-content"],
            ),
        ))
        return stats

    def test_miss_reasons_distinguished(self, tmp_path, monkeypatch):
        stats = self._run(tmp_path, monkeypatch, None)
        assert stats["wp_rest_attempts"] == 1
        assert stats["wp_rest_miss_fetch"] == 1
        assert stats["wp_rest_success"] == 0

        stats = self._run(tmp_path, monkeypatch, "[]")
        assert stats["wp_rest_miss_parse"] == 1

        short = json.dumps([{
            "link": "https://blog.example/un-articol/",
            "content": {"rendered": "<p>scurt</p>", "protected": False},
        }])
        stats = self._run(tmp_path, monkeypatch, short)
        assert stats["wp_rest_miss_short"] == 1
        assert stats["wp_rest_success"] == 0


@requires_node
class TestReaderDurability:
    def test_starred_snapshot_survives_aging_out(self):
        out = _run_node(_harness("""
            const feed = { file: 'a.xml', name: 'Feed A', items: [] };
            const it = { guid: 'g1', title: 'Saved story',
              link: 'https://e.test/1', date: '2026-12-01 10:00',
              snippet: 'the summary', thumb: 'https://e.test/t.jpg',
              author: 'Jane' };
            STARRED.add(itemKey(feed.file, it)); saveStars();
            rememberStarred(feed, it);
            // The item ages out: manifest no longer lists it.
            syncReadState([{ file: 'a.xml', guids: ['other'] }]);
            console.log(JSON.stringify({
              starred: [...STARRED],
              snap: STARRED_SNAPSHOTS['a.xml::g1'],
              exported: exportState().starredSnapshots['a.xml::g1'].title,
            }));
        """))
        data = json.loads(out)
        assert data["starred"] == ["a.xml::g1"]  # not pruned, no tombstone
        assert data["snap"]["title"] == "Saved story"
        assert data["snap"]["link"] == "https://e.test/1"
        assert data["exported"] == "Saved story"

    def test_alias_migration_moves_marks_and_snapshots(self):
        out = _run_node(_harness("""
            READ.add('reddit-scenereleases.xml::g1'); saveSet(READ);
            STARRED.add('reddit-scenereleases.xml::g2'); saveStars();
            STARRED_SNAPSHOTS = { 'reddit-scenereleases.xml::g2': {
              feed: 'reddit-scenereleases.xml', guid: 'g2', title: 'Film',
              link: 'https://e.test/f', date: '', snippet: 's', thumb: '',
              author: '', feedName: 'PreDB Movies', starredAt: 1000 } };
            persistSnapshots();
            const evBefore = JSON.parse(localStorage.getItem(EVENTS_KEY))
              .starred['reddit-scenereleases.xml::g2'];
            syncReadState([{ file: 'predb-movies.xml', guids: ['g1', 'g2'] }]);
            console.log(JSON.stringify({
              read: [...READ], starred: [...STARRED],
              snapKeys: Object.keys(STARRED_SNAPSHOTS),
              snapFeed: STARRED_SNAPSHOTS['predb-movies.xml::g2'].feed,
              evKept: stateEvents().starred['predb-movies.xml::g2'] === evBefore,
            }));
        """))
        data = json.loads(out)
        assert data["read"] == ["predb-movies.xml::g1"]
        assert data["starred"] == ["predb-movies.xml::g2"]
        assert data["snapKeys"] == ["predb-movies.xml::g2"]
        assert data["snapFeed"] == "predb-movies.xml"
        assert data["evKept"] is True

    def test_stale_tab_save_does_not_tombstone_other_tab(self):
        out = _run_node(_harness("""
            // This tab's baseline: {a::1}. Another tab then adds a::2
            // directly to storage. This tab (stale) adds a::3 and saves:
            // a::2 must survive and must not gain a tombstone.
            READ = new Set(['a.xml::1']); readBaseline = new Set(READ);
            localStorage.setItem(KEY + 'set',
              JSON.stringify(['a.xml::1', 'a.xml::2']));
            READ.add('a.xml::3');
            saveSet(READ);
            console.log(JSON.stringify({
              read: [...READ].sort(),
              ev2: stateEvents().read['a.xml::2'] || null,
            }));
        """))
        data = json.loads(out)
        assert data["read"] == ["a.xml::1", "a.xml::2", "a.xml::3"]
        assert data["ev2"] is None

    def test_future_timestamps_clamped(self):
        out = _run_node(_harness("""
            const future = Date.now() + 365 * 86400000;
            const cleaned = cleanSyncState({
              read: ['a.xml::1'], starred: [],
              events: { read: { 'a.xml::1': future }, starred: {} },
              settingsAt: future,
            });
            console.log(JSON.stringify({
              ev: cleaned.events.read['a.xml::1'],
              settingsAt: cleaned.settingsAt,
              now: Date.now(),
            }));
        """))
        data = json.loads(out)
        assert data["ev"] <= data["now"] + 1000
        assert data["settingsAt"] <= data["now"] + 1000

    def test_snapshot_merge_unstar_deletes_saved_copy(self):
        out = _run_node(_harness("""
            const snap = { feed: 'a.xml', guid: 'g1', title: 'T',
              link: 'https://e.test/1', date: '', snippet: 's', thumb: '',
              author: '', feedName: 'A', starredAt: 100 };
            const local = cleanSyncState({ read: [], starred: ['a.xml::g1'],
              starredSnapshots: { 'a.xml::g1': snap },
              events: { read: {}, starred: { 'a.xml::g1': 100 } } });
            const remote = cleanSyncState({ read: [], starred: [],
              events: { read: {}, starred: { 'a.xml::g1': -200 } } });
            const merged = mergeSyncStates(local, remote);
            console.log(JSON.stringify({
              starred: merged.starred,
              snaps: Object.keys(merged.starredSnapshots),
            }));
        """))
        assert json.loads(out) == {"starred": [], "snaps": []}

    def test_disconnect_aborts_in_flight_sync(self):
        out = _run_node(_harness("""
            saveSyncConfig({ token: 'tok', gistId: 'g1', lastSync: 0 });
            global.fetch = async () => {
              // The user disconnects while the request is in flight.
              syncGeneration++;
              saveSyncConfig(null);
              return { ok: true, status: 200,
                headers: { get: () => '"etag1"' },
                json: async () => ({ files: { 'reader-state.json': {
                  content: JSON.stringify({ read: [], starred: [] }) } } }) };
            };
            syncNow('manual').then(result => {
              console.log(JSON.stringify({
                result: result, cfg: syncConfig(),
              }));
            });
        """))
        assert json.loads(out) == {"result": "aborted", "cfg": None}

    def test_truncated_gist_fetched_via_raw_url_without_token(self):
        out = _run_node(_harness("""
            saveSyncConfig({ token: 'tok', gistId: 'g1', lastSync: 0 });
            const seen = [];
            global.fetch = async (url, opts) => {
              seen.push({ url: String(url),
                auth: !!(opts && opts.headers && opts.headers.Authorization) });
              if (String(url).includes('api.github.com')) {
                return { ok: true, status: 200,
                  headers: { get: () => '"etag1"' },
                  json: async () => ({ files: { 'reader-state.json': {
                    truncated: true,
                    raw_url: 'https://gist.githubusercontent.com/u/g1/raw/reader-state.json',
                    content: '{"read": ["a.xml::' } } }) };
              }
              return { ok: true, status: 200,
                text: async () => JSON.stringify(
                  { read: ['a.xml::9'], starred: [] }) };
            };
            syncNow('manual').then(result => {
              console.log(JSON.stringify({
                result: result, read: [...READ], seen: seen,
              }));
            });
        """))
        data = json.loads(out)
        assert data["result"] == "ok"
        assert data["read"] == ["a.xml::9"]
        raw_calls = [s for s in data["seen"] if "gist.githubusercontent" in s["url"]]
        assert raw_calls and raw_calls[0]["auth"] is False


def test_frozen_escalates_omission_risk_when_newest_over_2d():
    # PreDB episodes 2026-12-24: at cap, 18h window, newest 3.4d old,
    # generation succeeding on a frozen set -> frozen, not summary-only.
    alerts = quality_alerts(
        None,
        {"newest_age_days": 3.4, "items": 90, "window_hours": 17.7},
        mode="streaming", max_items=90,
    )
    assert [a["kind"] for a in alerts] == ["frozen"]
    # Fresh at-cap feed stays omission-risk; quiet article feed never frozen.
    fresh = quality_alerts(
        None,
        {"newest_age_days": 0.1, "items": 90, "window_hours": 17.7},
        mode="streaming", max_items=90,
    )
    assert [a["kind"] for a in fresh] == ["omission-risk"]
    article = quality_alerts(
        None,
        {"newest_age_days": 3.4, "items": 90, "window_hours": 17.7},
        mode="article", max_items=90,
    )
    assert "frozen" not in [a["kind"] for a in article]
