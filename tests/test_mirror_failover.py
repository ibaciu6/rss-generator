"""Mirror-feed failover: one active source, backup on degradation.

The filmehd/serialeonline and fsonline/seriale-online pairs publish
the same catalog twice (feed-items audit 2026-12-19 #6). Each pair is
now one feed: the primary generates it, the disabled backup entry is
fetched only when the primary fails / is empty / below min_items /
stale / frozen, and identity GUIDs keep the same title from
reappearing unread when the serving source flips.
"""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import pytest

from core.config import Config, SiteConfig, load_config
from core.engine import GenerationEngine
from core.feed_quality import feed_stats, quality_alerts, write_feed_stats
from core.item_identity import identity_guid
from scraper.parser import ParsedItem

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_TAG = "{https://ibaciu6.github.io/rss-generator/ns/body-cache}source"


def _site(name: str, host: str, **overrides) -> SiteConfig:
    kwargs = dict(
        name=name,
        url=f"https://{host}/filme/",
        method="http",
        item_selector="//article",
        title_selector=".//h2/text()",
        link_selector=".//a/@href",
        display_name=name.title(),
        feed_file=f"{name}.xml",
        category="movies",
        kind="movie",
        max_items=24,
        min_items=2,
    )
    kwargs.update(overrides)
    return SiteConfig(**kwargs)


def _pair() -> tuple[SiteConfig, SiteConfig]:
    primary = _site("primary-movies", "primary.example", backup_site="backup-movies")
    backup = _site("backup-movies", "backup.example", enabled=False)
    return primary, backup


def _items(host: str, titles: list[str]) -> list[ParsedItem]:
    return [
        ParsedItem(
            title=title,
            link=f"https://{host}/film/{title.lower().replace(' ', '-')}/",
            description="<p>poster</p>",
            pub_date=None,
        )
        for title in titles
    ]


def _engine(tmp_path: Path, primary, backup, extract) -> GenerationEngine:
    engine = GenerationEngine(Config(sites=[primary, backup]), tmp_path)
    engine._extract_items = extract  # type: ignore[method-assign]
    return engine


def _feed(tmp_path: Path, name: str = "primary-movies.xml"):
    root = ET.parse(tmp_path / name).getroot()
    channel = root.find("channel")
    assert channel is not None
    return channel


def _guids(channel) -> list[str]:
    return [item.findtext("guid") or "" for item in channel.findall("item")]


class TestIdentityGuid:
    def test_movie_title_year_wins_over_slug_year(self):
        # filmehd: "Retreat (2027)" links to retreat-2025-...; the
        # mirror carries the same title, so title year is the identity.
        guid = identity_guid(
            namespace="filmehd-movies", kind="movie",
            title="Retreat (2027)",
            link="https://filmehd.cc/vezi-filmul/retreat-2025-online-subtitrat/",
        )
        assert guid == "urn:rss-generator:filmehd-movies:movie:retreat:2027"

    def test_movie_slug_year_when_title_has_none(self):
        # fsonline/seriale-online titles carry no year; slugs do, on
        # both mirrors.
        primary = identity_guid(
            namespace="fsonline-movies", kind="movie",
            title="Street Fighter",
            link="https://www3.fsonline.app/film/street-fighter-2026/",
        )
        backup = identity_guid(
            namespace="fsonline-movies", kind="movie",
            title="Street Fighter",
            link="https://seriale-online.net/filme/street-fighter-2026/",
        )
        assert primary == backup
        assert primary.endswith(":street-fighter:2026")

    def test_episode_ignores_year_and_episode_title(self):
        primary = identity_guid(
            namespace="filmehd-episodes", kind="series",
            title="Murder Has Two Faces - 1x3",
            link="https://filmehd.cc/vezi-serialul/murder-has-two-faces-2025/",
        )
        backup = identity_guid(
            namespace="filmehd-episodes", kind="series",
            title='Murder Has Two Faces (2025) - 1x3 "Good Guys Gone Bad"',
            link="https://serialeonline.live/vezi-serialul/murder-has-two-faces/",
        )
        assert primary == backup
        assert primary.endswith(":episode:murder-has-two-faces:s01e03")

    def test_normalisation_folds_case_accents_punctuation(self):
        a = identity_guid(
            namespace="x", kind="series", title="My Sibling's Romance - 2x22",
            link="https://a.example/",
        )
        b = identity_guid(
            namespace="x", kind="series", title="MY SIBLINGS ROMANCE - 2x22",
            link="https://b.example/",
        )
        assert a == b

    def test_same_title_different_year_or_episode_differs(self):
        base = dict(namespace="x", kind="movie", link="https://a.example/")
        assert identity_guid(title="Dune (1984)", **base) != identity_guid(
            title="Dune (2021)", **base
        )
        ep = dict(namespace="x", kind="series", link="https://a.example/")
        assert identity_guid(title="Show - 1x1", **ep) != identity_guid(
            title="Show - 1x2", **ep
        )


class TestFailover:
    def test_primary_ok_backup_never_fetched(self, tmp_path):
        primary, backup = _pair()
        fetched = []

        async def extract(site, fetcher):
            fetched.append(site.name)
            return _items("primary.example", ["Alpha (2026)", "Beta (2025)"])

        engine = _engine(tmp_path, primary, backup, extract)
        result = asyncio.run(engine._process_site(primary, None))
        assert result.kind == "ok" and not result.failover
        assert result.source == "primary-movies"
        assert fetched == ["primary-movies"]
        channel = _feed(tmp_path)
        marker = channel.find(SOURCE_TAG)
        assert marker is not None
        assert marker.get("role") == "primary"
        assert marker.get("site") == "primary-movies"
        assert sorted(_guids(channel)) == [
            "urn:rss-generator:primary-movies:movie:alpha:2026",
            "urn:rss-generator:primary-movies:movie:beta:2025",
        ]
        assert not (tmp_path / "backup-movies.xml").exists()

    @pytest.mark.parametrize(
        "primary_items,error",
        [
            (None, RuntimeError("challenge page")),   # fetch failure
            ([], None),                                # empty
            (["Only One (2026)"], None),               # below min_items
        ],
    )
    def test_degraded_primary_fails_over_with_same_guids(
        self, tmp_path, primary_items, error
    ):
        primary, backup = _pair()

        async def extract(site, fetcher):
            if site.name == "primary-movies":
                if error is not None:
                    raise error
                return _items("primary.example", primary_items)
            return _items("backup.example", ["Alpha (2026)", "Beta (2025)"])

        engine = _engine(tmp_path, primary, backup, extract)
        result = asyncio.run(engine._process_site(primary, None))
        assert result.kind == "ok" and result.failover
        assert result.source == "backup-movies"
        channel = _feed(tmp_path)
        # Identity GUIDs: identical to what the primary would publish,
        # so nothing reappears unread; links point at the backup.
        assert sorted(_guids(channel)) == [
            "urn:rss-generator:primary-movies:movie:alpha:2026",
            "urn:rss-generator:primary-movies:movie:beta:2025",
        ]
        links = [i.findtext("link") for i in channel.findall("item")]
        assert all("backup.example" in (link or "") for link in links)
        marker = channel.find(SOURCE_TAG)
        assert marker is not None and marker.get("role") == "backup"
        assert channel.findtext("title") == "Primary-Movies"

    def test_both_fail_keeps_last_good(self, tmp_path, monkeypatch):
        primary, backup = _pair()
        # Last good copy already published.
        (tmp_path / "primary-movies.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<title>Primary-Movies</title><item><title>Alpha (2026)</title>"
            "<guid>urn:rss-generator:primary-movies:movie:alpha:2026</guid>"
            f"<pubDate>{format_datetime(datetime.now(UTC))}</pubDate>"
            "</item></channel></rss>",
            encoding="utf-8",
        )
        before = (tmp_path / "primary-movies.xml").read_bytes()

        async def extract(site, fetcher):
            raise RuntimeError("challenge page")

        engine = _engine(tmp_path, primary, backup, extract)
        result = asyncio.run(engine._process_site(primary, None))
        assert result.kind == "failed"
        assert "primary primary-movies failed" in result.detail
        assert "backup backup-movies failed" in result.detail
        # _process_site never deletes; run()'s transient rule keeps it.
        assert (tmp_path / "primary-movies.xml").read_bytes() == before

    def test_frozen_primary_adopts_backup_with_newer_items(self, tmp_path):
        primary, backup = _pair()
        old = format_datetime(datetime.now(UTC) - timedelta(days=10))
        (tmp_path / "primary-movies.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<title>Primary-Movies</title>"
            "<item><title>Alpha (2026)</title>"
            "<guid>urn:rss-generator:primary-movies:movie:alpha:2026</guid>"
            f"<pubDate>{old}</pubDate></item>"
            "<item><title>Beta (2025)</title>"
            "<guid>urn:rss-generator:primary-movies:movie:beta:2025</guid>"
            f"<pubDate>{old}</pubDate></item>"
            "</channel></rss>",
            encoding="utf-8",
        )

        async def extract(site, fetcher):
            if site.name == "primary-movies":
                return _items("primary.example", ["Alpha (2026)", "Beta (2025)"])
            return _items(
                "backup.example", ["Gamma (2026)", "Alpha (2026)", "Beta (2025)"]
            )

        engine = _engine(tmp_path, primary, backup, extract)
        result = asyncio.run(engine._process_site(primary, None))
        assert result.kind == "ok" and result.failover
        assert any("gamma:2026" in guid for guid in _guids(_feed(tmp_path)))

    def test_frozen_primary_kept_when_backup_has_nothing_newer(self, tmp_path):
        primary, backup = _pair()
        old = format_datetime(datetime.now(UTC) - timedelta(days=10))
        (tmp_path / "primary-movies.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<title>Primary-Movies</title>"
            "<item><title>Alpha (2026)</title>"
            "<guid>urn:rss-generator:primary-movies:movie:alpha:2026</guid>"
            f"<pubDate>{old}</pubDate></item>"
            "<item><title>Beta (2025)</title>"
            "<guid>urn:rss-generator:primary-movies:movie:beta:2025</guid>"
            f"<pubDate>{old}</pubDate></item>"
            "</channel></rss>",
            encoding="utf-8",
        )

        async def extract(site, fetcher):
            host = "primary.example" if site.name == "primary-movies" else "backup.example"
            return _items(host, ["Alpha (2026)", "Beta (2025)"])

        engine = _engine(tmp_path, primary, backup, extract)
        result = asyncio.run(engine._process_site(primary, None))
        assert result.kind == "ok" and not result.failover
        assert result.source == "primary-movies"

    def test_duplicate_identity_within_listing_deduped(self, tmp_path):
        primary, backup = _pair()

        async def extract(site, fetcher):
            return _items(
                "primary.example",
                ["Alpha (2026)", "Alpha (2026)", "Beta (2025)"],
            )

        engine = _engine(tmp_path, primary, backup, extract)
        result = asyncio.run(engine._process_site(primary, None))
        assert result.kind == "ok"
        assert len(_guids(_feed(tmp_path))) == 2


class TestConfigValidation:
    def _write(self, tmp_path: Path, body: str) -> Path:
        path = tmp_path / "sites.yaml"
        path.write_text(body, encoding="utf-8")
        return path

    _PRIMARY = """
sites:
  primary-movies:
    url: https://primary.example/filme/
    method: http
    item_selector: //article
    title_selector: .//h2/text()
    link_selector: .//a/@href
    feed_file: primary-movies.xml
    kind: movie
    category: movies
    backup_site: backup-movies
  backup-movies:
    url: https://backup.example/filme/
    method: http
    item_selector: //article
    title_selector: .//h2/text()
    link_selector: .//a/@href
    feed_file: backup-movies.xml
    kind: movie
    category: movies
{extra}"""

    def test_backup_must_be_disabled(self, tmp_path):
        path = self._write(tmp_path, self._PRIMARY.format(extra=""))
        with pytest.raises(ValueError, match="must be enabled: false"):
            load_config(path)

    def test_valid_pair_loads(self, tmp_path):
        path = self._write(
            tmp_path, self._PRIMARY.format(extra="    enabled: false\n")
        )
        config = load_config(path)
        assert [s.name for s in config.sites if s.enabled] == ["primary-movies"]

    def test_unknown_backup_rejected(self, tmp_path):
        body = self._PRIMARY.format(extra="    enabled: false\n").replace(
            "backup_site: backup-movies", "backup_site: nope"
        )
        with pytest.raises(ValueError, match="not a configured site"):
            load_config(self._write(tmp_path, body))


class TestRealConfig:
    def test_four_catalogs_53_enabled_feeds(self):
        config = load_config(REPO_ROOT / "config" / "sites.yaml")
        enabled = [s for s in config.sites if s.enabled]
        assert len(config.sites) == 58
        assert len(enabled) == 54
        pairs = {s.name: s.backup_site for s in enabled if s.backup_site}
        assert pairs == {
            "filmehd-movies": "serialeonline-movies",
            "filmehd-episodes": "serialeonline-episodes",
            "fsonline-movies": "seriale-online-movies",
            "fsonline-episodes": "seriale-online-episodes",
        }
        feed_files = {s.feed_file for s in enabled}
        assert {
            "filmehd-movies.xml", "filmehd-episodes.xml",
            "fsonline-movies.xml", "fsonline-episodes.xml",
        } <= feed_files
        # The old duplicate feed files are claimed by no enabled site,
        # so the publish orphan sweep removes them.
        assert not feed_files & {
            "filmehd-cc-filme.xml", "filmehd-cc-seriale.xml",
            "serialeonline-movies.xml", "serialeonline-episodes.xml",
            "fsonline-film.xml", "fsonline-episoade.xml",
            "seriale-online-movies.xml", "seriale-online-episodes.xml",
        }


class TestStatsAndHealth:
    def test_feed_stats_names_serving_source_and_alerts_on_failover(
        self, tmp_path
    ):
        primary, backup = _pair()

        async def extract(site, fetcher):
            if site.name == "primary-movies":
                raise RuntimeError("challenge page")
            return _items("backup.example", ["Alpha (2026)", "Beta (2025)"])

        engine = _engine(tmp_path, primary, backup, extract)
        asyncio.run(engine._process_site(primary, None))

        stats = feed_stats(tmp_path / "primary-movies.xml")
        assert stats is not None
        assert stats["source_site"] == "backup-movies"
        assert stats["source_role"] == "backup"
        assert stats["failover"] is True
        alerts = quality_alerts(None, stats, mode="streaming")
        assert [a["kind"] for a in alerts] == ["failover"]

        write_feed_stats(tmp_path, {"primary-movies.xml": {"mode": "streaming"}})
        import json

        doc = json.loads((tmp_path / "feed-stats.json").read_text())
        entry = doc["feeds"]["primary-movies.xml"]
        assert entry["source_site"] == "backup-movies"
        assert entry["failover"] is True
        assert entry["alerts"][0]["kind"] == "failover"

    def test_non_mirror_feed_stats_source_is_na(self, tmp_path):
        (tmp_path / "plain.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<title>Plain</title><item><title>A</title><guid>g</guid>"
            "</item></channel></rss>",
            encoding="utf-8",
        )
        stats = feed_stats(tmp_path / "plain.xml")
        assert stats is not None
        assert stats["source_site"] == "n/a"
        assert stats["failover"] is False

    def test_health_summary_lists_failover_without_opening_issue(self):
        from scripts.ci_feed_summary import FeedHealth, render_health_markdown

        health = FeedHealth(
            configured=["filmehd-movies.xml"],
            present=["filmehd-movies.xml"],
            quality_alerts=[
                {
                    "file": "filmehd-movies.xml",
                    "kind": "failover",
                    "detail": "served by backup source serialeonline-movies "
                    "(primary degraded)",
                }
            ],
        )
        assert not health.needs_issue
        markdown = render_health_markdown(health, heading="## Feed health")
        assert "Mirror failovers" in markdown
        assert "serialeonline-movies" in markdown


class TestOpml:
    def test_opml_has_one_entry_per_catalog_no_dupes(self, tmp_path):
        """Inoreader import shape: OPML 2.0, folders, absolute URLs."""
        from scripts.generate_index import generate_index

        config = load_config(REPO_ROOT / "config" / "sites.yaml")
        feeds_dir = tmp_path / "feeds"
        feeds_dir.mkdir()
        minimal = (
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<title>T</title><item><title>A</title><guid>g</guid></item>"
            "</channel></rss>"
        )
        for site in config.sites:
            if site.enabled:
                (feeds_dir / site.feed_file).write_text(minimal, encoding="utf-8")
        generate_index(
            feeds_dir=feeds_dir,
            output_file=tmp_path / "index.html",
            output_opml=tmp_path / "feeds.opml",
        )
        root = ET.parse(tmp_path / "feeds.opml").getroot()
        assert root.tag == "opml" and root.get("version") == "2.0"
        body = root.find("body")
        assert body is not None
        folders = [outline.get("text") for outline in body]
        assert "Movies" in folders and "Episodes" in folders
        urls = [
            outline.get("xmlUrl") or ""
            for outline in root.iter("outline")
            if outline.get("type") == "rss"
        ]
        assert len(urls) == 54
        assert len(set(urls)) == 54
        assert all(url.startswith("https://") for url in urls)
        for name in (
            "filmehd-movies", "filmehd-episodes",
            "fsonline-movies", "fsonline-episodes",
        ):
            assert any(url.endswith(f"/feeds/{name}.xml") for url in urls)
        assert not any(
            old in url
            for url in urls
            for old in (
                "filmehd-cc-", "serialeonline-", "seriale-online-",
                "fsonline-film", "fsonline-episoade",
            )
        )


class TestMarkerSurvivesLaterStages:
    def test_fix_stage_preserves_source_marker(self, tmp_path):
        """feed-stats reads the marker after enrich+fix rewrote the XML."""
        from scripts.fix_feeds import process_feed

        primary, backup = _pair()

        async def extract(site, fetcher):
            if site.name == "primary-movies":
                raise RuntimeError("challenge page")
            return _items("backup.example", ["Alpha (2026)", "Beta (2025)"])

        engine = _engine(tmp_path, primary, backup, extract)
        asyncio.run(engine._process_site(primary, None))
        process_feed(tmp_path / "primary-movies.xml")
        stats = feed_stats(tmp_path / "primary-movies.xml")
        assert stats is not None
        assert stats["source_role"] == "backup"
        assert stats["failover"] is True
