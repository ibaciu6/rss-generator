"""Tests for scripts/ci_feed_summary.py (CI feed-health helpers)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from scripts.ci_feed_summary import (
    FeedHealth,
    collect_health,
    configured_feed_files,
    inject_player_key,
    main,
    parse_failed_feeds,
    quarantine_invalid_feeds,
    render_issue_body,
    validate_feed_bytes,
)

NOW = datetime(2026, 12, 17, tzinfo=UTC)


def _feed(pub_date: str = "Thu, 17 Dec 2026 04:45:02 +0000") -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version=\"2.0\"><channel><title>T</title>"
        f"<item><title>I</title><pubDate>{pub_date}</pubDate></item>"
        "</channel></rss>"
    ).encode()


def _config(tmp_path: Path) -> Path:
    config = tmp_path / "sites.yaml"
    config.write_text(
        "sites:\n"
        "  alpha:\n"
        "    feed_file: alpha.xml\n"
        "  beta:\n"
        "    feed_file: beta.xml\n"
        "  missing-like:\n"
        "    feed_file: missing.xml\n"
        "  disabled-one:\n"
        "    feed_file: disabled.xml\n"
        "    enabled: false\n"
        "  defaulted:\n"
        "    display_name: No feed_file key\n",
        encoding="utf-8",
    )
    return config


def test_configured_feed_files_skips_disabled_and_defaults_name(tmp_path):
    assert configured_feed_files(_config(tmp_path)) == [
        "alpha.xml",
        "beta.xml",
        "defaulted.xml",
        "missing.xml",
    ]


def test_parse_failed_feeds_ignores_blank_lines():
    assert parse_failed_feeds("a: boom\n\n  \nb: bang\n") == ["a: boom", "b: bang"]
    assert parse_failed_feeds("") == []


def test_validate_feed_bytes():
    assert validate_feed_bytes(_feed()) is None
    assert validate_feed_bytes(b"") == "empty file"
    # Vertical tab: the exact illegal-XML-1.0 byte from audit H1.
    assert validate_feed_bytes(b"<rss><channel>\x0b</channel></rss>") is not None


def test_collect_health_counts_missing_failed_invalid_stale(tmp_path):
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    (feeds / "alpha.xml").write_bytes(_feed())
    (feeds / "beta.xml").write_bytes(_feed("Mon, 01 Dec 2025 04:45:02 +0000"))  # stale
    (feeds / "defaulted.xml").write_bytes(b"<rss><channel>\x0b</channel></rss>")  # invalid
    failed = tmp_path / "failed_feeds.txt"
    failed.write_text("gamma: HTTP 500\n", encoding="utf-8")

    health = collect_health(
        config_path=_config(tmp_path), feeds_dir=feeds, failed_file=failed, now=NOW
    )

    assert health.missing == ["missing.xml"]
    assert health.failed == ["gamma: HTTP 500"]
    assert [entry["file"] for entry in health.invalid] == ["defaulted.xml"]
    assert [entry["file"] for entry in health.stale] == ["beta.xml"]
    assert health.needs_issue is True


def test_stale_alone_does_not_need_issue():
    health = FeedHealth(
        configured=["a.xml"],
        present=["a.xml"],
        stale=[{"file": "a.xml", "age_days": 90, "newest": "2026-09-01"}],
        generate_outcome="success",
    )
    assert health.needs_issue is False


def test_generate_crash_needs_issue_but_skipped_does_not():
    assert FeedHealth(generate_outcome="failure").needs_issue is True
    assert FeedHealth(generate_outcome="skipped").needs_issue is False
    assert FeedHealth(generate_outcome="success").needs_issue is False


def test_fingerprint_stable_and_problem_sensitive():
    one = FeedHealth(failed=["a: x"], missing=["m.xml"])
    same = FeedHealth(missing=["m.xml"], failed=["a: x"])
    different = FeedHealth(failed=["a: x"])
    assert one.fingerprint == same.fingerprint
    assert one.fingerprint != different.fingerprint
    assert f"feed-health-fingerprint: {one.fingerprint}" in render_issue_body(one)


def test_quarantine_restores_valid_previous_copy(tmp_path):
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    (feeds / "alpha.xml").write_bytes(b"<rss>\x0b</rss>")
    (feeds / "beta.xml").write_bytes(_feed())

    report = quarantine_invalid_feeds(feeds, restore=lambda name: _feed())

    assert [entry["file"] for entry in report] == ["alpha.xml"]
    assert report[0]["action"] == "restored last published copy"
    assert validate_feed_bytes((feeds / "alpha.xml").read_bytes()) is None


def test_quarantine_removes_when_previous_also_invalid_or_absent(tmp_path):
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    (feeds / "alpha.xml").write_bytes(b"<rss>\x0b</rss>")
    (feeds / "beta.xml").write_bytes(b"not xml at all")

    report = quarantine_invalid_feeds(
        feeds, restore=lambda name: b"<rss>\x0b</rss>" if name == "alpha.xml" else None
    )

    assert len(report) == 2
    assert not (feeds / "alpha.xml").exists()
    assert not (feeds / "beta.xml").exists()


def test_inject_player_key_survives_sed_hostile_characters(tmp_path):
    page = tmp_path / "index.html"
    page.write_text("const K='__PLAYER_TMDB_API_KEY__';", encoding="utf-8")

    assert inject_player_key(page, "ab/cd&ef'gh\\ij") is True
    # & is \\u0026: the placeholder sits inside an inline <script>, so the
    # escaping covers the HTML context as well as the JS string.
    assert page.read_text(encoding="utf-8") == "const K='ab/cd\\u0026ef\\'gh\\\\ij';"


def test_inject_player_key_no_key_or_no_placeholder(tmp_path):
    page = tmp_path / "index.html"
    page.write_text("const K='__PLAYER_TMDB_API_KEY__';", encoding="utf-8")
    assert inject_player_key(page, "") is False
    assert "__PLAYER_TMDB_API_KEY__" in page.read_text(encoding="utf-8")

    page.write_text("const K='already-set';", encoding="utf-8")
    assert inject_player_key(page, "secret") is False


def test_summary_cli_writes_outputs_and_issue_body(tmp_path):
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    (feeds / "alpha.xml").write_bytes(_feed())
    summary_file = tmp_path / "summary.md"
    issue_file = tmp_path / "issue.md"
    output_file = tmp_path / "github_output.txt"

    rc = main(
        [
            "summary",
            "--config", str(_config(tmp_path)),
            "--feeds-dir", str(feeds),
            "--failed-file", str(tmp_path / "nope.txt"),
            "--invalid-report", str(tmp_path / "nope.json"),
            "--generate-outcome", "success",
            "--summary-file", str(summary_file),
            "--issue-body-file", str(issue_file),
            "--github-output", str(output_file),
        ]
    )

    assert rc == 0
    assert "Missing (configured, no file) | 3" in summary_file.read_text(encoding="utf-8")
    assert "missing.xml" in issue_file.read_text(encoding="utf-8")
    assert "needs_issue=true" in output_file.read_text(encoding="utf-8")


def test_quarantine_cli_writes_report(tmp_path):
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    (feeds / "alpha.xml").write_bytes(b"<rss>\x0b</rss>")
    report_file = tmp_path / "logs" / "invalid_feeds.json"

    # No git repo under tmp_path: restore returns None, file is removed.
    rc = main(["quarantine", "--feeds-dir", str(feeds), "--report-file", str(report_file)])

    assert rc == 0
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert [entry["file"] for entry in report] == ["alpha.xml"]
    assert not (feeds / "alpha.xml").exists()


def test_inject_player_key_cli_prefers_dedicated_secret(tmp_path, monkeypatch, capsys):
    page = tmp_path / "index.html"
    page.write_text("const K='__PLAYER_TMDB_API_KEY__';", encoding="utf-8")
    monkeypatch.setenv("PLAYER_TMDB_API_KEY", "player/key&1")
    monkeypatch.setenv("TMDB_API_KEY", "pipeline-key")

    assert main(["inject-player-key", "--path", str(page)]) == 0
    assert "player/key\\u00261" in page.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "PLAYER_TMDB_API_KEY" in out
    assert "player/key&1" not in out  # the key itself is never printed


def test_inject_player_key_cli_falls_back_to_pipeline_key(tmp_path, monkeypatch):
    page = tmp_path / "index.html"
    page.write_text("const K='__PLAYER_TMDB_API_KEY__';", encoding="utf-8")
    monkeypatch.delenv("PLAYER_TMDB_API_KEY", raising=False)
    monkeypatch.setenv("TMDB_API_KEY", "pipeline/key&2")

    assert main(["inject-player-key", "--path", str(page)]) == 0
    assert "pipeline/key\\u00262" in page.read_text(encoding="utf-8")


def test_inject_player_key_cannot_close_the_script_block(tmp_path):
    """The placeholder is in a JS string inside an inline <script>: quote
    escaping alone left </script> free to close the element."""
    page = tmp_path / "index.html"
    page.write_text(
        "<script>const K='__PLAYER_TMDB_API_KEY__';</script>", encoding="utf-8"
    )
    assert inject_player_key(page, "x</script><script>alert(1)//") is True
    out = page.read_text(encoding="utf-8")
    assert out.count("</script>") == 1
    assert "\\u003c/script\\u003e" in out


def test_fix_outcome_failure_needs_issue():
    # fix_feeds now runs continue-on-error in update.yml (one invalid feed
    # must not block publishing the rest); its failure still has to open
    # the health issue rather than vanish.
    health = FeedHealth(fix_outcome="failure")
    assert health.needs_issue is True
    assert "fix: failure" in health.problem_lines()
    assert FeedHealth(fix_outcome="success").needs_issue is False
    assert FeedHealth(fix_outcome="skipped").needs_issue is False


def test_issue_bullets_are_length_capped():
    health = FeedHealth(failed=["site: " + "x" * 5000])
    body = render_issue_body(health)
    assert "x" * 301 not in body


def test_newest_item_date_ignores_channel_build_stamp() -> None:
    from xml.etree import ElementTree as ET

    from scripts.ci_feed_summary import newest_item_date

    root = ET.fromstring(
        "<rss><channel><pubDate>Thu, 17 Dec 2026 08:00:00 GMT</pubDate>"
        "<item><pubDate>Mon, 01 Jan 2024 08:00:00 GMT</pubDate></item>"
        "</channel></rss>"
    )
    newest = newest_item_date(root)
    assert newest is not None and newest.year == 2024


def test_enrich_failure_needs_issue_and_fingerprint_ignores_error_detail() -> None:
    from scripts.ci_feed_summary import FeedHealth

    a = FeedHealth(failed=["site-a: timeout after 30s"], enrich_outcome="failure")
    b = FeedHealth(failed=["site-a: HTTP 503 from origin"], enrich_outcome="failure")
    assert a.needs_issue
    assert a.fingerprint == b.fingerprint


def test_fail_if_frozen_gate(tmp_path) -> None:
    import json as _json

    from scripts.ci_feed_summary import FeedHealth, main

    stats = tmp_path / "feed-stats.json"
    stats.write_text(_json.dumps({"feeds": {"x.xml": {"alerts": [
        {"kind": "frozen", "detail": "newest 3.4d old"}]}}}))
    assert main(["fail-if-frozen", "--stats-file", str(stats)]) == 1
    stats.write_text(_json.dumps({"feeds": {"x.xml": {"alerts": []}}}))
    assert main(["fail-if-frozen", "--stats-file", str(stats)]) == 0
    # Frozen is issue-worthy, never summary-only.
    health = FeedHealth(quality_alerts=[
        {"file": "x.xml", "kind": "frozen", "detail": "d"}])
    assert health.needs_issue
