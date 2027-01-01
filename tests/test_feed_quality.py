"""Body cache, syndicated detection and per-feed quality stats.

Phase 1 of the modules plan (2026-12-19): fetch each article once,
take full text the publisher already syndicates, and make quality
regressions visible in the health summary instead of by eyeball.
"""
from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from core.config import SiteConfig, load_config
from core.feed import BODY_CACHE_TAG, generate_rss
from core.feed_quality import (
    detect_syndicated,
    detect_syndicated_xml,
    feed_stats,
    quality_alerts,
    write_feed_stats,
)
from scraper.parser import ParsedItem, Parser
from scripts.ci_feed_summary import FeedHealth, collect_health, render_health_markdown
from scripts.enrichers import article_enricher as ae

CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
DC_CREATOR = "{http://purl.org/dc/elements/1.1/}creator"
LONG = "<p>" + ("word " * 400) + "</p>"  # ~2000 visible chars
EXCERPT = "<p>word word word opening summary of the piece</p>"
# Relative, not a fixed date: stats tests assert no stale alert, and a
# hardcoded 2026-12-18 crossed the 14-day stale threshold on
# 2027-01-01, failing the publish workflow's test step. Computed once
# so repeated _item() calls share one pub_date (carry-forward hashes it).
RECENT = datetime.now(UTC) - timedelta(days=1)


def _item(title="Title", link="https://example.com/a", description=EXCERPT,
          pub_date=None, author=None):
    return ParsedItem(
        title=title,
        link=link,
        description=description,
        pub_date=pub_date or RECENT,
        author=author,
    )


def _generate(path: Path, items, body_mode="article"):
    generate_rss(
        items,
        site_name="Example",
        site_url="https://example.com/",
        category="blogs",
        output_path=path,
        body_mode=body_mode,
    )


def _read_items(path: Path):
    channel = ET.parse(path).getroot().find("channel")
    return channel.findall("item")


def _stamp(item):
    element = item.find(BODY_CACHE_TAG)
    return dict(element.attrib) if element is not None else None


class TestBodyCacheCarryForward:
    def test_unchanged_enriched_body_is_carried_and_stamped_reused(self, tmp_path):
        path = tmp_path / "x.xml"
        # First publish: excerpt only, stamp says fetch.
        _generate(path, [_item()])
        (item,) = _read_items(path)
        assert _stamp(item)["state"] == "fetch"

        # Simulate enrichment writing the full body + cached stamp.
        tree = ET.parse(path)
        item = tree.getroot().find("channel").find("item")
        item.find(CONTENT).text = LONG
        stamp = item.find(BODY_CACHE_TAG)
        stamp.set("state", "cached")
        stamp.set("fetched", datetime.now(UTC).isoformat(timespec="seconds"))
        tree.write(path, encoding="utf-8", xml_declaration=True)

        # Next generation with the same source item reuses the body.
        _generate(path, [_item()])
        (item,) = _read_items(path)
        assert _stamp(item)["state"] == "reused"
        assert "word word" in (item.findtext(CONTENT) or "")
        assert len(item.findtext(CONTENT) or "") > 1500
        # Summary stays a summary; GUID is the link, unchanged.
        assert len(item.findtext("description") or "") <= 330
        assert item.findtext("guid") == "https://example.com/a"

    def test_changed_excerpt_forces_refresh_with_old_body_as_fallback(self, tmp_path):
        path = tmp_path / "x.xml"
        _generate(path, [_item()])
        tree = ET.parse(path)
        item = tree.getroot().find("channel").find("item")
        item.find(CONTENT).text = LONG
        stamp = item.find(BODY_CACHE_TAG)
        stamp.set("state", "cached")
        stamp.set("fetched", datetime.now(UTC).isoformat(timespec="seconds"))
        tree.write(path, encoding="utf-8", xml_declaration=True)

        changed = _item(description="<p>completely rewritten opening now</p>")
        _generate(path, [changed])
        (item,) = _read_items(path)
        assert _stamp(item)["state"] == "refresh"
        # Old body still published as the fallback until refetch succeeds.
        assert len(item.findtext(CONTENT) or "") > 1500

    def test_expired_ttl_forces_refresh(self, tmp_path):
        path = tmp_path / "x.xml"
        _generate(path, [_item()])
        tree = ET.parse(path)
        item = tree.getroot().find("channel").find("item")
        item.find(CONTENT).text = LONG
        stamp = item.find(BODY_CACHE_TAG)
        stamp.set("state", "cached")
        old = datetime.now(UTC) - timedelta(days=8)
        stamp.set("fetched", old.isoformat(timespec="seconds"))
        tree.write(path, encoding="utf-8", xml_declaration=True)

        _generate(path, [_item()])
        (item,) = _read_items(path)
        assert _stamp(item)["state"] == "refresh"

    def test_unstamped_stub_is_not_inferred_enriched(self, tmp_path):
        # A body published before the cache existed that is barely more
        # than the excerpt is a failed fetch, not a cached article:
        # it must stay fetchable instead of freezing for a TTL.
        path = tmp_path / "x.xml"
        _generate(path, [_item()], body_mode=None)
        _generate(path, [_item()])
        (item,) = _read_items(path)
        assert _stamp(item)["state"] == "fetch"

    def test_unstamped_full_body_is_migrated_to_reused(self, tmp_path):
        path = tmp_path / "x.xml"
        _generate(path, [_item(description=LONG)], body_mode=None)
        # The source excerpt is the article's opening, as real feeds ship.
        _generate(path, [_item(description="<p>" + ("word " * 30) + "</p>")])
        (item,) = _read_items(path)
        assert _stamp(item)["state"] == "reused"
        assert len(item.findtext(CONTENT) or "") > 1500

    def test_syndicated_never_carries_old_body(self, tmp_path):
        path = tmp_path / "x.xml"
        _generate(path, [_item(description=LONG)], body_mode="syndicated")
        fresh = "<p>" + ("fresh " * 400) + "</p>"
        _generate(path, [_item(description=fresh)], body_mode="syndicated")
        (item,) = _read_items(path)
        assert "fresh" in (item.findtext(CONTENT) or "")
        assert _stamp(item) is None

    def test_author_carried_when_source_states_none(self, tmp_path):
        path = tmp_path / "x.xml"
        _generate(path, [_item(author="Jane Doe")], body_mode="syndicated")
        (item,) = _read_items(path)
        assert item.findtext(DC_CREATOR) == "Jane Doe"
        _generate(path, [_item(author=None)], body_mode="syndicated")
        (item,) = _read_items(path)
        assert item.findtext(DC_CREATOR) == "Jane Doe"


class TestEnricherBodyModes:
    def _feed(self, tmp_path, body=LONG, stamp_state=None):
        path = tmp_path / "x.xml"
        _generate(path, [_item(description=body)], body_mode=None)
        if stamp_state:
            tree = ET.parse(path)
            item = tree.getroot().find("channel").find("item")
            stamp = ET.SubElement(item, BODY_CACHE_TAG)
            stamp.set("state", stamp_state)
            stamp.set("fetched", datetime.now(UTC).isoformat(timespec="seconds"))
            stamp.set("source", "abc")
            tree.write(path, encoding="utf-8", xml_declaration=True)
        return path

    def _run(self, path, config, monkeypatch, fetch=None):
        calls = []

        async def fake_fetch(url, client=None, timeout=15.0, method="http", **_kw):
            calls.append(url)
            return fetch

        monkeypatch.setattr(ae, "_fetch_article_page", fake_fetch)
        changed, stats = asyncio.run(
            ae.enrich_article_feed(path, config=config)
        )
        return changed, stats, calls

    def test_syndicated_fetches_no_body(self, tmp_path, monkeypatch):
        # The fixture item has no image/byline, so the meta fallback
        # (audit #8/#9) is the one permitted fetch; the body is never
        # fetched. A complete item fetches nothing at all (covered in
        # test_batch_m_medium).
        path = self._feed(tmp_path)
        _, stats, calls = self._run(
            path, ae.ArticleEnrichConfig(body_mode="syndicated"), monkeypatch
        )
        assert stats["syndicated_skipped"] == 1
        assert stats["fetch_attempts"] == 0
        assert stats["meta_attempts"] == len(calls) == 1

    def test_reused_fetches_no_body_and_restamps_cached(self, tmp_path, monkeypatch):
        path = self._feed(tmp_path, stamp_state="reused")
        _, stats, calls = self._run(
            path, ae.ArticleEnrichConfig(body_mode="article"), monkeypatch
        )
        # Only the meta fallback may fetch (fixture lacks image/byline).
        assert stats["fetch_attempts"] == 0
        assert stats["meta_attempts"] == len(calls) == 1
        assert stats["reused"] == 1
        (item,) = _read_items(path)
        assert _stamp(item)["state"] == "cached"

    def test_failed_refresh_keeps_carried_body(self, tmp_path, monkeypatch):
        path = self._feed(tmp_path, stamp_state="refresh")
        _, stats, calls = self._run(
            path, ae.ArticleEnrichConfig(body_mode="article"), monkeypatch,
            fetch=None,
        )
        assert len(calls) == 1
        assert stats["fetch_attempts"] == 1
        assert stats["fetch_failed"] == 1
        assert stats["kept_excerpt"] == 0
        assert stats["reused"] == 1
        (item,) = _read_items(path)
        assert len(item.findtext(CONTENT) or "") > 1500
        assert _stamp(item)["state"] == "cached"

    def test_failed_fetch_stamps_fetch_for_retry(self, tmp_path, monkeypatch):
        path = self._feed(tmp_path, body=EXCERPT, stamp_state="fetch")
        _, stats, _ = self._run(
            path, ae.ArticleEnrichConfig(body_mode="article"), monkeypatch,
            fetch=None,
        )
        assert stats["kept_excerpt"] == 1
        (item,) = _read_items(path)
        assert _stamp(item)["state"] == "fetch"

    def test_excerpt_only_legacy_flag_still_works(self, tmp_path, monkeypatch):
        path = self._feed(tmp_path, body=EXCERPT)
        _, stats, calls = self._run(
            path, ae.ArticleEnrichConfig(excerpt_only=True), monkeypatch
        )
        assert calls == []
        assert stats["excerpt_only"] == 1


class TestSyndicatedDetection:
    def test_full_text_content_detected(self):
        pairs = [(LONG, EXCERPT)] * 5
        verdict = detect_syndicated(pairs)
        assert verdict.syndicated
        assert "body: syndicated suggested" in verdict.suggestion()

    def test_excerpt_feed_not_detected(self):
        pairs = [(EXCERPT, EXCERPT)] * 5
        assert not detect_syndicated(pairs).syndicated

    def test_description_only_full_text_detected(self):
        pairs = [(None, "<p>" + ("word " * 800) + "</p>")] * 5
        assert detect_syndicated(pairs).syndicated

    def test_too_few_items_never_detected(self):
        assert not detect_syndicated([(LONG, EXCERPT)] * 2).syndicated

    def test_xml_detection(self):
        items = "".join(
            f"<item><title>t{i}</title><description>{EXCERPT}</description>"
            f"<content:encoded>{LONG}</content:encoded></item>"
            for i in range(4)
        )
        xml = (
            '<rss version="2.0" '
            'xmlns:content="http://purl.org/rss/1.0/modules/content/">'
            f"<channel>{items}</channel></rss>"
        )
        verdict = detect_syndicated_xml(xml)
        assert verdict is not None and verdict.syndicated
        assert detect_syndicated_xml("<html><body>hi</body></html>") is None


class TestConfigBodyMode:
    def _site(self, **kw):
        return SiteConfig(
            name="x", url="https://example.com/feed", method="rss",
            item_selector="", title_selector="", link_selector="", **kw,
        )

    def test_defaults_and_legacy_mapping(self):
        assert self._site().resolved_body == "article"
        assert self._site(excerpt_only=True).resolved_body == "excerpt"
        assert self._site(body="syndicated").resolved_body == "syndicated"
        assert self._site(body="excerpt").resolved_body == "excerpt"

    def test_invalid_and_conflicting_body_rejected(self):
        with pytest.raises(ValueError):
            self._site(body="full")
        with pytest.raises(ValueError):
            self._site(body="syndicated", excerpt_only=True)

    def test_real_config_syndicated_set(self):
        cfg = load_config(Path("config/sites.yaml"))
        syndicated = {s.name for s in cfg.sites if s.resolved_body == "syndicated"}
        assert syndicated == {
            "securityaffairs", "doublepulsar", "krebs-on-security",
            "malwarebytes-unpacked", "securelist",
            "rapid7-cybersecurity-blog", "the-register-security",
            "torrentfreak", "ghacks", "snoop", "amar-de-zi", "manafu",
            "nwradu", "edupedu",
        }
        excerpt = {s.name for s in cfg.sites if s.resolved_body == "excerpt"}
        assert excerpt == set()  # start-up flipped to article 2026-12-31


class TestAuthorParsing:
    def test_dc_creator_and_author_email_unwrapped(self):
        xml = """<rss version="2.0"
            xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
          <item><title>a</title><link>https://e.com/1</link>
            <dc:creator>Jane Doe</dc:creator></item>
          <item><title>b</title><link>https://e.com/2</link>
            <author>jane@example.com (Jane Doe)</author></item>
          <item><title>c</title><link>https://e.com/3</link>
            <author>jane@example.com</author></item>
        </channel></rss>"""
        items = Parser().parse_rss_items(xml)
        assert [i.author for i in items] == ["Jane Doe", "Jane Doe", None]


class TestFeedStatsAndAlerts:
    def test_stats_measure_body_not_summary(self, tmp_path):
        path = tmp_path / "x.xml"
        _generate(path, [_item(description=LONG, author="Jane")], body_mode=None)
        stats = feed_stats(path)
        assert stats is not None
        assert stats["items"] == 1
        assert stats["body_median_chars"] > 1500
        assert stats["author_pct"] == 100.0

    def test_alert_thresholds(self):
        previous = {"body_median_chars": 4000, "author_pct": 100.0, "img_pct": 90.0}
        collapsed = {
            "body_median_chars": 300, "author_pct": 0.0, "img_pct": 10.0,
            "newest_age_days": 20.0,
        }
        kinds = {a["kind"] for a in quality_alerts(previous, collapsed)}
        assert kinds == {"body-collapse", "author-drop", "img-drop", "stale"}
        healthy = {
            "body_median_chars": 3900, "author_pct": 95.0, "img_pct": 85.0,
            "newest_age_days": 1.0,
        }
        assert quality_alerts(previous, healthy) == []
        # No previous run: only staleness can alert.
        assert quality_alerts(None, collapsed)[0]["kind"] == "stale"

    def test_write_stats_embeds_alerts_and_merges_subset(self, tmp_path):
        path = tmp_path / "x.xml"
        _generate(path, [_item(description=LONG)], body_mode=None)
        write_feed_stats(tmp_path, {"x.xml": {"fetch_attempts": 3, "reused": 7}})
        document = json.loads((tmp_path / "feed-stats.json").read_text())
        entry = document["feeds"]["x.xml"]
        assert entry["fetch_attempts"] == 3
        assert entry["reused"] == 7
        assert entry["alerts"] == []

        # Body collapses next run; a subset write keeps other feeds.
        _generate(path, [_item(description=EXCERPT)], body_mode=None)
        write_feed_stats(tmp_path, {"x.xml": {"fetch_attempts": 1}})
        document = json.loads((tmp_path / "feed-stats.json").read_text())
        kinds = {a["kind"] for a in document["feeds"]["x.xml"]["alerts"]}
        assert "body-collapse" in kinds

    def test_health_summary_surfaces_regressions(self, tmp_path):
        feeds = tmp_path / "feeds"
        feeds.mkdir()
        _generate(feeds / "x.xml", [_item(description=LONG)], body_mode=None)
        write_feed_stats(feeds, {"x.xml": {"fetch_attempts": 2, "reused": 5}})
        _generate(feeds / "x.xml", [_item(description=EXCERPT)], body_mode=None)
        write_feed_stats(feeds, {"x.xml": {"fetch_attempts": 1, "reused": 0}})

        health = collect_health(
            config_path=tmp_path / "missing.yaml",
            feeds_dir=feeds,
            failed_file=None,
        )
        assert health.needs_issue
        assert health.fetch_totals["fetch_attempts"] == 1
        markdown = render_health_markdown(health, heading="## Feed health")
        assert "Quality regressions" in markdown
        assert "body-collapse" in markdown
        assert "Article fetches this run: 1" in markdown

    def test_stale_stats_do_not_reopen_issue(self, tmp_path):
        feeds = tmp_path / "feeds"
        feeds.mkdir()
        _generate(feeds / "x.xml", [_item(description=LONG)], body_mode=None)
        write_feed_stats(feeds, {"x.xml": {}})
        document = json.loads((feeds / "feed-stats.json").read_text())
        document["generated_at"] = (
            datetime.now(UTC) - timedelta(hours=10)
        ).isoformat(timespec="seconds")
        document["feeds"]["x.xml"]["alerts"] = [
            {"kind": "body-collapse", "detail": "old"}
        ]
        (feeds / "feed-stats.json").write_text(json.dumps(document))
        health = collect_health(
            config_path=tmp_path / "missing.yaml",
            feeds_dir=feeds,
            failed_file=None,
        )
        assert health.quality_alerts == []
        assert not health.needs_issue

    def test_stale_only_alert_is_summary_only(self):
        health = FeedHealth(
            quality_alerts=[{"file": "x.xml", "kind": "stale", "detail": "20d"}]
        )
        assert not health.needs_issue


class TestPreservationGate:
    """In-vs-out: metadata the source carried must survive enrichment."""

    def test_author_and_image_collapse_alert(self):
        from core.feed_quality import preservation_alerts

        alerts = preservation_alerts(
            {"author_pct": 100.0, "img_pct": 100.0},
            {"author_pct": 0.0, "img_pct": 13.0},
        )
        assert [a["kind"] for a in alerts] == ["author-loss", "img-loss"]

    def test_no_source_coverage_no_alert(self):
        from core.feed_quality import preservation_alerts

        assert preservation_alerts(
            {"author_pct": 0.0, "img_pct": 10.0},
            {"author_pct": 0.0, "img_pct": 0.0},
        ) == []
        assert preservation_alerts(None, {"author_pct": 0.0}) == []

    def test_stats_embed_source_coverage_and_alerts(self, tmp_path):
        from core.feed_quality import write_feed_stats

        feeds = tmp_path / "feeds"
        feeds.mkdir()
        (feeds / "x.xml").write_text(
            '<?xml version="1.0"?><rss><channel>'
            "<item><title>i</title><description>body</description></item>"
            "</channel></rss>",
            encoding="utf-8",
        )
        write_feed_stats(
            feeds,
            {"x.xml": {"source_author_pct": 100.0, "source_img_pct": 100.0}},
        )
        entry = json.loads((feeds / "feed-stats.json").read_text())["feeds"]["x.xml"]
        assert entry["source_author_pct"] == 100.0
        assert {a["kind"] for a in entry["alerts"]} == {"author-loss", "img-loss"}
