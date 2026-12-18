"""Themes on the index and reader: same five as the player, one shared
localStorage choice, Catppuccin Mocha by default, AA contrast throughout.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from scripts import local_reader as lr
from scripts.generate_index import generate_index
from scripts.page_themes import THEME_NAMES, THEMES


def _browser_available() -> bool:
    if importlib.util.find_spec("playwright") is None:
        return False
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


requires_chromium = pytest.mark.skipif(
    not _browser_available(), reason="playwright chromium is not installed"
)


@pytest.fixture(scope="module")
def index_html(tmp_path_factory) -> str:
    out = tmp_path_factory.mktemp("index") / "index.html"
    generate_index(output_file=out, output_opml=out.with_suffix(".opml"))
    return out.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def reader_html() -> str:
    return lr.HTML_PAGE


@pytest.fixture(scope="module")
def pages(index_html, reader_html):
    return {"index": index_html, "reader": reader_html}


class TestThemeMarkup:
    def test_every_theme_has_a_palette_and_a_picker_option(self, pages):
        for name, page in pages.items():
            for theme in THEME_NAMES:
                assert f':root[data-theme="{theme}"]' in page, (name, theme)
                assert f'<option value="{theme}"' in page, (name, theme)
            assert '<option value="catppuccin" selected>' in page, name
            assert 'id="themeSelect"' in page, name
            assert 'for="themeSelect"' in page, name

    def test_catppuccin_is_mocha_and_the_no_js_default(self, pages):
        for name, page in pages.items():
            block = re.search(
                r':root, :root\[data-theme="catppuccin"\] \{(.*?)\}', page, re.S
            ).group(1)
            for hex_value in ("#11111b", "#181825", "#1e1e2e", "#313244",
                              "#cdd6f4", "#a6adc8", "#cba6f7", "#89b4fa"):
                assert hex_value in block, (name, hex_value)

    def test_light_is_the_original_cream(self, pages):
        for name, page in pages.items():
            block = re.search(
                r':root\[data-theme="light"\] \{(.*?)\}', page, re.S
            ).group(1)
            assert "--bg: #f5f1e8" in block, name
            assert "--panel: #fffaf0" in block, name

    def test_the_theme_is_applied_before_first_paint(self, pages):
        for name, page in pages.items():
            # The early script must precede the stylesheet, or a stored
            # theme flashes the default before it applies. The storage key
            # is the player's, so one pick applies on all three pages.
            assert page.index("rss-player-theme") < page.index("<style>"), name
            assert "localStorage.setItem('rss-player-theme'" in page, name
            assert '"catppuccin"' in page.split("<style>")[0], name

    def test_no_system_scheme_palette_remains(self, pages):
        # Themes replaced the prefers-color-scheme palettes: Catppuccin is
        # the default whatever the system scheme says.
        for name, page in pages.items():
            assert "@media (prefers-color-scheme: dark)" not in page, name
            assert "@media (prefers-color-scheme: light)" not in page, name

    def test_reader_article_html_follows_dark_themes(self, reader_html):
        # Source sites' dark-on-white inline colours must not survive on a
        # dark panel; every theme but Light gets the override, and article
        # code/tables/captions take theme colours.
        assert ':root:not([data-theme="light"]) .panel-desc' in reader_html
        assert ".panel-desc :is(code, pre)" in reader_html
        assert ".panel-desc figcaption" in reader_html

    def test_gate_follows_the_theme(self, index_html):
        # The password gate is the first thing seen; it takes the page's
        # theme variables (with the original cream as fallback).
        assert "background: var(--bg, #f5f1e8)" in index_html
        assert "background: var(--btn-accent, #9f3a16)" in index_html


def _luminance(hex_value: str) -> float:
    h = hex_value.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    channels = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
        for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


# Every foreground/background pair the index and reader actually render.
_TEXT_PAIRS = [
    ("--text", "--bg"), ("--text", "--panel"), ("--muted", "--bg"),
    ("--muted", "--panel"), ("--accent", "--bg"), ("--accent", "--panel"),
    ("--ok", "--ok-bg"), ("--warn", "--warn-bg"), ("--error", "--error-bg"),
    ("--info", "--info-bg"), ("--btn-text", "--btn-accent"),
    ("--btn-text", "--btn-accent-hover"), ("--btn-text", "--btn-opml"),
    ("--btn-text", "--btn-opml-hover"), ("--btn-text", "--btn-player"),
    ("--btn-text", "--btn-player-hover"), ("--active-text", "--active"),
    ("--unread-text", "--unread"), ("--text", "--accent-soft"),
    ("--muted", "--accent-soft"), ("--accent", "--accent-soft"),
]


class TestThemeContrast:
    def test_every_text_pair_is_aa(self):
        for theme, palette in THEMES.items():
            for fg, bg in _TEXT_PAIRS:
                ratio = _contrast(palette[fg], palette[bg])
                assert ratio >= 4.5, f"{theme}: {fg} on {bg} is {ratio:.2f}:1"

    def test_all_themes_define_the_same_variables(self):
        reference = set(THEMES["catppuccin"])
        for theme, palette in THEMES.items():
            assert set(palette) == reference, theme


@requires_chromium
class TestThemesInBrowser:
    """The shared choice, end to end: pick on the index, the reader (and
    player, via the same key) open in it; bogus values fall back."""

    @pytest.fixture()
    def browser_page(self, tmp_path, index_html, reader_html):
        from playwright.sync_api import sync_playwright

        index_file = tmp_path / "index.html"
        # The gate would hide the page behind a password prompt; the theme
        # behaviour under test is the page's own.
        index_file.write_text(
            re.sub(r"<!-- rssgate:begin.*?<!-- rssgate:end -->", "",
                   index_html, flags=re.S),
            encoding="utf-8",
        )
        reader_file = tmp_path / "reader.html"
        reader_file.write_text(reader_html, encoding="utf-8")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            yield page, index_file, reader_file
            browser.close()

    def test_default_shared_choice_and_fallback(self, browser_page):
        page, index_file, reader_file = browser_page
        # First visit defaults to Catppuccin even on a light system scheme.
        page.emulate_media(color_scheme="light")
        page.goto(index_file.as_uri())
        assert page.evaluate("document.documentElement.dataset.theme") == "catppuccin"

        page.select_option("#themeSelect", "dark")
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        page.reload(wait_until="domcontentloaded")
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        assert page.eval_on_selector("#themeSelect", "el => el.value") == "dark"

        # Same origin, same key: the reader opens in the index's choice.
        page.goto(reader_file.as_uri())
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        assert page.eval_on_selector("#themeSelect", "el => el.value") == "dark"

        # Reader theme picker lives in the Options dialog now.
        page.click("#open-settings")
        page.select_option("#themeSelect", "slate")
        page.goto(index_file.as_uri())
        assert page.evaluate("document.documentElement.dataset.theme") == "slate"

        # A bogus stored value falls back to Catppuccin, not a broken page.
        page.evaluate("localStorage.setItem('rss-player-theme', 'neon')")
        page.reload(wait_until="domcontentloaded")
        assert page.evaluate("document.documentElement.dataset.theme") == "catppuccin"
