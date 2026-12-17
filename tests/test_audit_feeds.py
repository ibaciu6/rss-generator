"""Tests for scripts/audit_feeds.py as a CI gate.

The audit previously crashed on the first invalid feed it met -- exactly the
defect it exists to report -- and always exited 0. Invalid XML is now a
FAIL result and the process exit code reflects the outcome.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from scripts import audit_feeds as af


def _feed(dir_path: Path, name: str, description: str = "A description.") -> Path:
    path = dir_path / name
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version=\"2.0\"><channel><title>t</title>"
        "<item><title>Item</title><link>https://example.com/1</link>"
        f"<description>{description}</description></item>"
        "</channel></rss>",
        encoding="utf-8",
    )
    return path


def _main(*args: str) -> int:
    return asyncio.run(af.main(list(args)))


def test_parse_feed_reports_invalid_xml_instead_of_crashing(tmp_path: Path) -> None:
    path = tmp_path / "rapid7.xml"
    path.write_bytes(
        b"<rss><channel><item><description>body\x0btext</description>"
        b"</item></channel></rss>"
    )
    data = af.parse_feed(path)
    assert data["items"] == []
    assert data["error"] is not None
    assert "invalid XML" in data["error"]


def test_parse_feed_reads_a_valid_feed(tmp_path: Path) -> None:
    data = af.parse_feed(_feed(tmp_path, "ok.xml"))
    assert data["error"] is None
    assert data["items"][0]["title"] == "Item"
    assert data["items"][0]["link"] == "https://example.com/1"


def test_main_fails_on_an_invalid_feed(tmp_path: Path, capsys) -> None:
    _feed(tmp_path, "ok.xml")
    (tmp_path / "broken.xml").write_bytes(b"<rss><channel><item>\x0b</item>")
    assert _main("--feeds-dir", str(tmp_path), "--offline") == 1
    out = capsys.readouterr()
    assert "INVALID XML" in out.out
    assert "AUDIT FAILED" in out.err


def test_main_passes_on_valid_feeds_offline(tmp_path: Path, capsys) -> None:
    _feed(tmp_path, "ok.xml")
    assert _main("--feeds-dir", str(tmp_path), "--offline") == 0
    assert "AUDIT PASSED" in capsys.readouterr().out


def test_main_fails_when_there_are_no_feeds(tmp_path: Path) -> None:
    assert _main("--feeds-dir", str(tmp_path), "--offline") == 1
    assert _main("--feeds-dir", str(tmp_path / "missing"), "--offline") == 1


def test_fail_on_warn(tmp_path: Path) -> None:
    # An empty description is a WARN: passes by default, fails on request.
    _feed(tmp_path, "warn.xml", description="")
    assert _main("--feeds-dir", str(tmp_path), "--offline") == 0
    assert _main("--feeds-dir", str(tmp_path), "--offline", "--fail-on-warn") == 1
