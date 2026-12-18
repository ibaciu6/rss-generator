"""Build-time favicon fetching (scripts/feed_icons.py).

Icons are decoration with a letter-tile fallback, so every failure mode
must end at "" -- and nothing that is not really an image may be inlined
into the manifest.
"""
from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts import feed_icons as fi
from scripts import generate_reader as gr

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
ICO = b"\x00\x00\x01\x00" + b"\x00" * 32


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Opener:
    """url -> bytes (or Exception) fake opener."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.seen: list[str] = []

    def open(self, req, timeout=None):
        url = req.full_url
        self.seen.append(url)
        data = self.routes.get(url)
        if data is None or isinstance(data, Exception):
            raise OSError("nope")
        return _Resp(data)


class TestSniffing:
    def test_known_magics(self):
        assert fi.sniff_image_type(PNG) == "image/png"
        assert fi.sniff_image_type(ICO) == "image/x-icon"
        assert fi.sniff_image_type(b"GIF89a....") == "image/gif"
        assert fi.sniff_image_type(b"\xff\xd8\xff\xe0....") == "image/jpeg"
        assert fi.sniff_image_type(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
        assert fi.sniff_image_type(b'<svg xmlns="x"></svg>') == "image/svg+xml"

    def test_html_error_page_is_not_an_icon(self):
        assert fi.sniff_image_type(b"<html><body>403 Forbidden</body></html>") is None
        assert fi.data_uri(b"<html>nope</html>") == ""

    def test_oversized_rejected(self):
        assert fi.data_uri(PNG + b"\x00" * fi.MAX_ICON_BYTES) == ""

    def test_data_uri_roundtrip_shape(self):
        uri = fi.data_uri(PNG)
        assert uri.startswith("data:image/png;base64,")


class TestFetchIcon:
    def test_favicon_ico_first(self):
        opener = _Opener({"https://example.com/favicon.ico": PNG})
        assert fi.fetch_icon("https://example.com/blog/", opener=opener).startswith(
            "data:image/png"
        )
        assert opener.seen == ["https://example.com/favicon.ico"]

    def test_declared_icon_fallback(self):
        opener = _Opener(
            {
                "https://example.com/": (
                    b'<html><head><link rel="icon" href="/assets/i.png">'
                    b"</head></html>"
                ),
                "https://example.com/assets/i.png": PNG,
            }
        )
        assert fi.fetch_icon("https://example.com/", opener=opener).startswith(
            "data:image/png"
        )

    def test_failure_is_empty_not_exception(self):
        assert fi.fetch_icon("https://example.com/", opener=_Opener({})) == ""
        assert fi.fetch_icon("not a url", opener=_Opener({})) == ""
        assert fi.fetch_icon("", opener=_Opener({})) == ""

    def test_private_hosts_refused(self):
        # A declared icon / redirect must not aim the fetcher inward.
        for url in (
            "http://127.0.0.1/favicon.ico",
            "http://10.0.0.5/",
            "http://192.168.1.1/",
            "http://localhost:8080/",
        ):
            assert fi.fetch_icon(url, opener=_Opener({url: PNG})) == "", url


class TestResolveIconsCache:
    def _manifest(self, path: Path, generated: datetime, icon: str) -> None:
        path.write_text(
            json.dumps(
                {
                    "generated": generated.strftime("%Y-%m-%d %H:%M UTC"),
                    "folders": [
                        {"folder": "X", "feeds": [{"file": "a.xml", "icon": icon}]}
                    ],
                }
            ),
            encoding="utf-8",
        )

    def test_fresh_cache_reused_without_fetch(self, tmp_path, monkeypatch):
        manifest = tmp_path / "manifest.json"
        self._manifest(manifest, datetime.now(UTC), "data:image/png;base64,AAAA")
        monkeypatch.setattr(
            gr, "fetch_icon", lambda url: (_ for _ in ()).throw(AssertionError)
        )
        assert gr.resolve_icons(manifest) == {"a.xml": "data:image/png;base64,AAAA"}

    def test_stale_cache_refetches_and_keeps_last_good(self, tmp_path, monkeypatch):
        manifest = tmp_path / "manifest.json"
        old = datetime.now(UTC) - timedelta(days=30)
        self._manifest(manifest, old, "data:image/png;base64,AAAA")
        monkeypatch.setattr(gr, "site_urls", lambda cfg: {"a.xml": "https://e.com/"})
        monkeypatch.setattr(gr, "fetch_icon", lambda url: "")  # fetch fails
        assert gr.resolve_icons(manifest) == {"a.xml": "data:image/png;base64,AAAA"}

    def test_skip_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RSS_READER_SKIP_ICONS", "1")
        assert gr.resolve_icons(tmp_path / "manifest.json") == {}


class TestGenerateReaderDoesNotFetchForTmpDirs:
    def test_tmp_generation_skips_icon_fetch(self, tmp_path, monkeypatch):
        feeds = tmp_path / "feeds"
        feeds.mkdir()
        (feeds / "a.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
            "<item><title>i</title><link>https://e.com/1</link></item>"
            "</channel></rss>",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            gr, "fetch_icon",
            lambda url: (_ for _ in ()).throw(AssertionError("network in tests")),
        )
        gr.generate_reader(
            feeds_dir=feeds,
            output_file=tmp_path / "reader.html",
            manifest_file=feeds / "manifest.json",
        )
        manifest = json.loads((feeds / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["folders"][0]["feeds"][0]["icon"] == ""
