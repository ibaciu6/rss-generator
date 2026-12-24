"""Hosted PNG action buttons: assets, claiming, and furniture exclusion."""
from __future__ import annotations

import xml.etree.ElementTree as ET

from core.feed import MEDIA_NS, finalise_item, summary_from_html
from scripts.button_assets import BUTTON_SPECS, button_png, write_button_assets
from scripts.enrichers.content_modules import compose_description
from scripts.fix_feeds import fix_poster_style

POSTER = '<img src="https://image.tmdb.org/t/p/w342/x.jpg" alt="X poster">'
PLAY_PNG = (
    '<a href="https://ibaciu6.github.io/rss-generator/player/?tmdb=1" '
    'target="_blank" rel="noopener noreferrer">'
    '<img src="https://ibaciu6.github.io/rss-generator/feeds/buttons/play.png" '
    'alt="▶ Play" width="180" height="64" '
    'style="width:180px;height:64px;border:0;vertical-align:middle;'
    'margin:4px 8px 4px 0;"></a>'
)


def test_button_assets_are_real_pngs_at_1x_display_size(tmp_path) -> None:
    # 1x, not 2x: Inoreader's Android app ignores width/height attributes
    # and renders at intrinsic size (2026-12-24), so intrinsic must equal
    # display size or the buttons render huge/full-width there.
    paths = write_button_assets(tmp_path)
    assert set(paths) == set(BUTTON_SPECS)
    for name, (_label, width, height) in BUTTON_SPECS.items():
        data = paths[name].read_bytes()
        assert data == button_png(name)
        assert data.startswith(b"\x89PNG\r\n\x1a\n")
        # IHDR width/height are the first two big-endian ints after the tag.
        assert int.from_bytes(data[16:20], "big") == width
        assert int.from_bytes(data[20:24], "big") == height


def test_button_anchor_carries_inline_style_size() -> None:
    # Second guard for readers that honour style but not attributes.
    legacy = (
        f"{POSTER}"
        '<a href="https://ibaciu6.github.io/rss-generator/player/?tmdb=1">'
        "<b>▶ Play</b></a>Body"
    )
    out = compose_description(legacy, ("poster", "play"))
    assert 'style="width:180px;height:64px;' in out
    assert compose_description(out, ("poster", "play")) == out


def test_legacy_table_buttons_convert_to_png_and_settle() -> None:
    legacy = (
        f"{POSTER}"
        '<table class="feed-links" border="0" cellpadding="0" cellspacing="8">'
        '<tr><td bgcolor="#a6e3a1" align="center">'
        '<a href="https://ibaciu6.github.io/rss-generator/player/?tmdb=1" '
        'style="background:#a6e3a1;"><b>▶ Play</b></a></td></tr></table>'
        "Body"
    )
    out = compose_description(legacy, ("poster", "play"))
    assert "buttons/play.png" in out and 'alt="▶ Play"' in out
    assert "bgcolor" not in out and "<table" not in out
    assert compose_description(out, ("poster", "play")) == out


def test_a_button_image_is_never_claimed_as_the_poster() -> None:
    desc = f"{PLAY_PNG}<br>Body"
    out = compose_description(desc, ("poster", "play"))
    assert out.index('alt="▶ Play"') < out.index("Body")
    assert compose_description(out, ("poster", "play")) == out


def test_finalise_never_uses_a_button_as_thumbnail() -> None:
    item = ET.Element("item")
    ET.SubElement(item, "title").text = "X (2026)"
    ET.SubElement(item, "link").text = "https://x.test/1"
    ET.SubElement(item, "description").text = f"{PLAY_PNG}<br>Synopsis text."
    finalise_item(item)
    thumb = item.find(f"{{{MEDIA_NS}}}thumbnail")
    assert thumb is None or "buttons/" not in (thumb.get("url") or "")
    body = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
    assert body is not None and 'alt="▶ Play"' in body
    # The poster wrap must not wrap the button in its own player link.
    assert body.count("/player/?tmdb=1") == 1


def test_finalise_wraps_the_poster_not_the_button() -> None:
    item = ET.Element("item")
    ET.SubElement(item, "title").text = "X (2026)"
    ET.SubElement(item, "link").text = "https://x.test/1"
    ET.SubElement(item, "description").text = (
        f"{POSTER}<br>{PLAY_PNG}<br>Synopsis text."
    )
    finalise_item(item)
    body = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
    assert body.index("/player/?tmdb=1") < body.index("image.tmdb.org")
    thumb = item.find(f"{{{MEDIA_NS}}}thumbnail")
    assert thumb is not None and (thumb.get("url") or "").startswith(
        "https://image.tmdb.org/"
    )
    # Idempotent: a second finalise changes nothing.
    assert finalise_item(item) is False


def test_poster_style_never_resizes_buttons() -> None:
    desc = f"{POSTER}<br>{PLAY_PNG}"
    out = fix_poster_style(desc, "fsonline-movies.xml")
    assert 'alt="▶ Play" width="180" height="64"' in out
    assert fix_poster_style(out, "fsonline-movies.xml") == out


def test_summary_never_opens_with_button_labels() -> None:
    body = f'{POSTER}<p class="feed-links">{PLAY_PNG}</p><br>Real synopsis.'
    assert summary_from_html(body) == "Real synopsis."


def test_duplicate_action_anchors_collapse_to_one_button() -> None:
    desc = f"{POSTER}<br>{PLAY_PNG}<br>{PLAY_PNG}<br>Body"
    out = compose_description(desc, ("poster", "play"))
    assert out.count('alt="▶ Play"') == 1
    assert compose_description(out, ("poster", "play")) == out
