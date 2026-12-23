"""Batch Q of the 2026-12-19 feed-items audit (quick wins).

#1 title-year gate, #2 edupedu bare-URL + promo tail, #7 duplicate
images, #10 sentence-boundary descriptions, #11 tracking/tiny/logo
images + URL encoding, #12 category cap, #13 space-before-punctuation.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from core.feed import generate_rss, sanitise_article_html, summary_from_html
from scraper.parser import ParsedItem, Parser
from scripts import fix_feeds as ff
from scripts.enrichers.removal_modules import apply_modules

ENC = "{http://purl.org/rss/1.0/modules/content/}encoded"


# ---- #1: title year only for movie/episode/torrent kinds -------------------


def test_article_titles_never_gain_a_year():
    # The audit's own examples, verbatim shapes.
    assert ff.fix_title(
        "Memory Prices Rose Again as Micron Warns DRAM Supply "
        "Will Be Tighter in 2027",
        "ghacks.xml",
        "https://www.ghacks.net/2026/12/19/memory-prices/",
    ) == (
        "Memory Prices Rose Again as Micron Warns DRAM Supply "
        "Will Be Tighter in 2027"
    )
    assert ff.fix_title(
        "Top 10 Most Pirated Movies of The Week – 12/14/2026",
        "torrentfreak.xml",
        "https://torrentfreak.com/top-10-261214/",
    ) == "Top 10 Most Pirated Movies of The Week – 12/14/2026"
    # No year in the title, a year in the URL: still no append.
    assert ff.fix_title(
        "Oracle squashes a database bug",
        "ghacks.xml",
        "https://www.ghacks.net/2026/12/19/oracle/",
    ) == "Oracle squashes a database bug"


def test_movie_episode_and_torrent_titles_keep_the_year():
    assert ff.fix_title("Some Movie 2026", "moviedb-movies.xml") == (
        "Some Movie (2026)"
    )
    assert ff.fix_title(
        "Some Show", "serialeonline-episodes.xml", "https://x/show-2024/"
    ) == "Some Show (2024)"
    assert ff.fix_title("Some Release 2025", "predb-releases.xml") == (
        "Some Release (2025)"
    )
    assert ff.fix_title("Some Torrent 2025", "uindex-movies.xml") == (
        "Some Torrent (2025)"
    )


def test_title_gate_leaves_guid_unchanged(tmp_path: Path):
    feed = tmp_path / "ghacks.xml"
    feed.write_text(
        '<?xml version="1.0"?><rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        "<channel><item>"
        "<title>Classic Outlook Gets Support Until at Least 2035</title>"
        "<link>https://www.ghacks.net/2026/12/19/outlook/</link>"
        "<guid>https://www.ghacks.net/2026/12/19/outlook/</guid>"
        "<pubDate>Fri, 19 Dec 2026 10:00:00 +0000</pubDate>"
        "<description>Body text.</description>"
        "</item></channel></rss>",
        encoding="utf-8",
    )
    ff.process_feed(feed)
    item = ET.parse(feed).getroot().find("channel/item")
    assert item.findtext("title") == (
        "Classic Outlook Gets Support Until at Least 2035"
    )
    assert item.findtext("guid") == "https://www.ghacks.net/2026/12/19/outlook/"


# ---- #2: edupedu bare URL + promo tail -------------------------------------


def test_leading_bare_hero_image_url_is_stripped():
    html = (
        '<div id="featured-image-url">'
        "https://cdn.edupedu.ro/wp-content/uploads/2026/07/photo.jpg</div>"
        '<img src="https://cdn.edupedu.ro/photo-150x150.jpg">'
        "<p>Bugetul de stat pe anul viitor ar putea fi aprobat.</p>"
    )
    out = sanitise_article_html(html)
    assert "featured-image-url" not in out
    assert out.startswith("<img")
    assert "Bugetul de stat" in out
    assert sanitise_article_html(out) == out
    # The summary derived from the stripped body starts with prose.
    assert summary_from_html(out).startswith("Bugetul de stat")


def test_bare_url_mid_article_or_linked_is_content():
    html = (
        "<p>See the photo at https://example.com/photo.jpg for detail.</p>"
        '<p><a href="https://example.com/photo.jpg">'
        "https://example.com/photo.jpg</a></p>"
    )
    assert sanitise_article_html(html) == html


def test_dreamstime_promo_tail_is_trimmed_credit_kept():
    html = (
        "<p>Articol.</p>"
        '<p>Foto: © Vlad Ispas | <a href="https://www.dreamstime.com/">'
        'Dreamstime.com</a> / <a href="https://www.dreamstime.com/">'
        "Dreamstime.com</a> sprijină educaţia din România şi oferă "
        "gratuit imagini stock prin care Edupedu.ro îşi poate ilustra "
        "articolele cât mai relevant posibil / Campania Back to school "
        "oferă posibilitatea oricărei școli "
        '<a href="https://www.dreamstime.com/schooliscool">'
        "să descarce imagini de calitate cu 50% discount</a>.<br/></p>"
    )
    out = apply_modules(html, ["dreamstime-promo"])
    assert "Campania" not in out and "discount" not in out
    assert "sprijină" not in out
    assert "Foto: © Vlad Ispas" in out
    assert out.count("Dreamstime.com") == 1
    assert apply_modules(out, ["dreamstime-promo"]) == out


def test_dreamstime_credit_without_promo_is_untouched():
    html = '<p>Foto: Yuri Arcurs | <a href="https://x">Dreamstime.com</a></p>'
    assert apply_modules(html, ["dreamstime-promo"]) == html


# ---- #7: duplicate images ---------------------------------------------------


def test_duplicate_backdrop_is_deduped_keeping_first():
    html = (
        '<p><img src="https://image.tmdb.org/t/p/w342/poster.jpg">'
        '<img src="https://image.tmdb.org/t/p/w342/back.jpg">'
        '<img src="https://image.tmdb.org/t/p/w342/back.jpg"></p>'
        "<p>Plot.</p>"
    )
    out = sanitise_article_html(html)
    assert out.count("back.jpg") == 1
    assert out.count("poster.jpg") == 1
    assert sanitise_article_html(out) == out


def test_size_variant_of_same_photo_is_deduped():
    html = (
        '<img src="https://x/photo-845x321.jpg">'
        '<img src="https://x/photo.jpg"><p>Text.</p>'
    )
    out = sanitise_article_html(html)
    assert out.count("<img") == 1
    assert "photo-845x321.jpg" in out  # first occurrence wins


def test_lazy_placeholder_src_does_not_dedupe_real_images():
    html = (
        '<img src="data:image/gif;base64,R0lGOD" data-src="https://x/a.jpg">'
        '<img src="data:image/gif;base64,R0lGOD" data-src="https://x/b.jpg">'
        "<p>Text.</p>"
    )
    out = sanitise_article_html(html)
    assert 'src="https://x/a.jpg"' in out
    assert 'src="https://x/b.jpg"' in out
    assert sanitise_article_html(out) == out


def test_tiny_lazy_placeholder_promotes_data_src_not_dropped():
    # buletin: src is a 20px placeholder rendition, data-src the hero,
    # width/height the full size. Judging by src deleted the hero.
    html = (
        '<figure><img alt="Hero" '
        'data-src="https://buletin.de/termo-1912.png" height="830" '
        'src="https://buletin.de/termo-1912-20x13.png" width="1249">'
        "<figcaption>Foto: X</figcaption></figure><p>Text.</p>"
    )
    out = sanitise_article_html(html)
    assert 'src="https://buletin.de/termo-1912.png"' in out
    assert "20x13" not in out
    assert sanitise_article_html(out) == out


def test_different_query_ids_are_not_duplicates():
    html = (
        '<img src="https://x/image.php?id=1">'
        '<img src="https://x/image.php?id=2"><p>Text.</p>'
    )
    assert sanitise_article_html(html) == html


# ---- #11: tracking / tiny / logo / encoding --------------------------------


def test_tracking_pixel_and_emoji_images_are_dropped():
    html = (
        "<p>Text.</p>"
        '<img src="https://medium.com/_/stat?event=post.clientViewed'
        '&amp;referrerSource=full_rss&amp;postId=abc">'
        '<img src="https://static.xx.fbcdn.net/images/emoji.php/'
        'v9/t8b/2/16/2696.png">'
        '<img src="https://x/blog-hero-generic-pixel.jpg">'
    )
    out = sanitise_article_html(html)
    assert "<img" not in out
    assert "Text." in out
    assert sanitise_article_html(out) == out


def test_pixel_like_words_in_a_filename_are_not_junk():
    html = (
        '<img src="https://apador.org/asoparea-transparentei-620x321.jpg">'
        '<img src="https://x/blanket-photo.jpg"><p>Story.</p>'
    )
    assert sanitise_article_html(html) == html


def test_tiny_thumbnail_promotes_srcset_original():
    html = (
        '<img alt="" height="80" sizes="(max-width: 37px) 100vw, 37px" '
        'src="https://www.computerblog.ro/0023-3-37x80.jpg" '
        'srcset="https://www.computerblog.ro/0023-3-37x80.jpg 37w, '
        'https://www.computerblog.ro/0023-3-253x550.jpg 253w, '
        'https://www.computerblog.ro/0023-3.jpg 460w" width="37">'
        "<p>Gallery.</p>"
    )
    out = sanitise_article_html(html)
    assert 'src="https://www.computerblog.ro/0023-3.jpg"' in out
    assert "37x80" not in out
    assert sanitise_article_html(out) == out


def test_tiny_image_without_larger_rendition_is_dropped():
    html = '<p>Text.</p><img src="https://x/icon.png" width="32" height="32">'
    out = sanitise_article_html(html)
    assert "<img" not in out


def test_logo_beside_a_photo_is_dropped_sole_logo_kept():
    both = (
        '<img src="https://torrentfreak.com/images/kadokawa-logo.png">'
        '<img src="https://x/photo.jpg"><p>Story.</p>'
    )
    out = sanitise_article_html(both)
    assert "kadokawa-logo" not in out and "photo.jpg" in out

    sole = (
        '<img src="https://x/the-frontlines-logo.jpg"><p>Story.</p>'
    )
    # The only image is the item's thumbnail; dropping it is worse.
    assert sanitise_article_html(sole) == sole


def test_image_urls_are_percent_encoded():
    html = (
        '<img src="https://snoop.ro/„Vii-tu-1024x576.avif" '
        'srcset="https://snoop.ro/„Vii-tu-1024x576.avif 1024w, '
        'https://snoop.ro/„Vii-tu-300x169.avif 300w"><p>Story.</p>'
    )
    out = sanitise_article_html(html)
    assert "„" not in out
    assert "%E2%80%9EVii-tu-1024x576.avif" in out
    assert "%E2%80%9EVii-tu-300x169.avif 300w" in out
    assert sanitise_article_html(out) == out


# ---- #13: space before punctuation ------------------------------------------


def test_space_before_punctuation_is_cleaned_in_text():
    html = "<p>NewsCenter . gHacks . TF , for the latest news .</p>"
    out = sanitise_article_html(html)
    assert "NewsCenter. gHacks. TF, for the latest news." in out
    assert sanitise_article_html(out) == out


def test_space_before_punctuation_across_a_link():
    html = '<p>The post appeared first on <a href="https://x">gHacks</a> .</p>'
    out = sanitise_article_html(html)
    assert "</a>." in out


def test_punctuation_spacing_inside_code_is_kept():
    html = "<p>Try <code>x = 3 ; y = 4 .</code> now , please .</p>"
    out = sanitise_article_html(html)
    assert "<code>x = 3 ; y = 4 .</code>" in out
    assert "now, please." in out

    pre = "<pre>a . b , c ;</pre><p>Clean.</p>"
    assert sanitise_article_html(pre) == pre


def test_decimal_fragment_keeps_its_space():
    html = "<p>The rate rose .5 points , officials said .</p>"
    out = sanitise_article_html(html)
    assert "rose .5 points, officials said." in out


def test_class_name_dot_keeps_its_space():
    html = "<p>Use .foo { color: red; } for errors.</p>"
    assert sanitise_article_html(html) == html


# ---- #10: description sentence-boundary cut ---------------------------------


def test_summary_cuts_at_a_sentence_boundary_within_cap():
    body = (
        "<p>"
        + "First sentence here is quite long and detailed. " * 3
        + "Second sentence follows with more detail to push past the "
        "cap and keep going for a while longer now. "
        "Third sentence should not appear in the summary at all.</p>"
    )
    summary = summary_from_html(body, limit=200)
    assert len(summary) <= 200
    assert summary.endswith(".")
    assert "…" not in summary
    assert "Third" not in summary


def test_summary_without_a_sentence_boundary_still_caps():
    summary = summary_from_html("<p>" + "word " * 200 + "</p>")
    assert len(summary) <= 320
    assert summary.endswith("…")


def test_summary_abbreviation_is_not_a_sentence_boundary():
    body = (
        "<p>" + "A long opening clause with e.g. an example inside it "
        "and plenty more words to fill the summary window up. " * 2
        + "Then a final sentence that runs well past the cap with "
        "additional detail nobody needs in a list preview row.</p>"
    )
    summary = summary_from_html(body, limit=180)
    assert len(summary) <= 180
    assert not summary.endswith("e.g.")


def test_summary_strips_leading_bare_image_url():
    body = (
        "<p>https://cdn.edupedu.ro/photo.jpg Bugetul de stat pe anul "
        "viitor ar putea fi aprobat săptămâna viitoare.</p>"
    )
    assert summary_from_html(body).startswith("Bugetul de stat")


# ---- #12: category cap -------------------------------------------------------


def test_wordpress_tags_are_not_categories():
    rss = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
    <item><title>Post</title><link>https://example.com/p</link>
      <description>Excerpt.</description>
      <category domain="category" nicename="stiri">Știri</category>
      <category domain="category" nicename="educatie">Educație</category>
      <category domain="post_tag" nicename="definitvat-2027">definitvat 2027</category>
      <category domain="post_tag" nicename="profesori">profesori</category>
    </item></channel></rss>"""
    (item,) = Parser().parse_rss_items(rss)
    assert item.categories == ["Știri", "Educație"]


def test_wordpress_rest_tags_are_not_categories():
    import json

    payload = json.dumps(
        [
            {
                "title": {"rendered": "Post"},
                "link": "https://example.com/p",
                "excerpt": {"rendered": "<p>Excerpt.</p>"},
                "date_gmt": "2026-12-19T10:00:00",
                "_embedded": {
                    "wp:term": [
                        [{"name": "Știri", "taxonomy": "category"}],
                        [{"name": "profesori", "taxonomy": "post_tag"}],
                    ]
                },
            }
        ]
    )
    (item,) = Parser().parse_wordpress_posts(payload)
    assert item.categories == ["Știri"]


def test_published_categories_are_section_plus_a_few(tmp_path: Path):
    out = tmp_path / "news.xml"
    item = ParsedItem(
        title="Story",
        link="https://example.test/story",
        description="<p>Body text here.</p>",
        pub_date=None,
        categories=[
            "Investigații", "AUR", "datorie", "george simion",
            "partidul aur", "realitatea",
        ],
    )
    generate_rss(
        [item],
        site_name="Site",
        site_url="https://example.test/",
        category="news",
        output_path=out,
    )
    published = ET.parse(out).getroot().find("channel/item")
    assert [el.text for el in published.findall("category")] == [
        "news", "Investigații", "AUR", "datorie",
    ]


def test_fix_stage_prunes_a_kept_last_good_category_list(tmp_path: Path):
    feed = tmp_path / "edupedu.xml"
    categories = "".join(
        f"<category>{term}</category>"
        for term in [
            "education", "Știri", "definitvat 2027", "profesori",
            "programe definitivat", "Eurostat", "AI la Școală",
        ]
    )
    feed.write_text(
        '<?xml version="1.0"?><rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        "<channel><item><title>Story</title>"
        "<link>https://www.edupedu.ro/story/</link>"
        "<guid>https://www.edupedu.ro/story/</guid>"
        "<pubDate>Fri, 19 Dec 2026 10:00:00 +0000</pubDate>"
        f"{categories}"
        "<description>Body text.</description>"
        "</item></channel></rss>",
        encoding="utf-8",
    )
    ff.process_feed(feed)
    item = ET.parse(feed).getroot().find("channel/item")
    assert [el.text for el in item.findall("category")] == [
        "education", "Știri", "definitvat 2027", "profesori",
    ]
    # Idempotent: a second pass changes nothing.
    before = feed.read_text(encoding="utf-8")
    ff.process_feed(feed)
    assert feed.read_text(encoding="utf-8") == before


def test_button_table_bgcolor_survives_sanitiser_non_hex_does_not():
    html = (
        '<table class="feed-links" border="0" cellpadding="0" '
        'cellspacing="8" style="border-collapse:separate;'
        'border-spacing:8px 4px;margin:4px 0;"><tr>'
        '<td bgcolor="#a6e3a1" align="center" '
        'style="background:#a6e3a1;border:none;border-radius:8px;'
        'padding:12px 26px;text-align:center;">'
        '<a href="https://x.test/player/?tmdb=1"><b>▶ Play</b></a>'
        "</td></tr></table><p>Body.</p>"
    )
    # Clean generated markup passes through byte for byte.
    assert sanitise_article_html(html) == html
    bad = html.replace('bgcolor="#a6e3a1"', 'bgcolor="red;behavior:url(x)"')
    out = sanitise_article_html(bad)
    assert "bgcolor" not in out and "behavior" not in out
    assert "▶ Play" in out
