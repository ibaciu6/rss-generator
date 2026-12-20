"""uIndex quality-variant dedupe (Ionut, 2026-12-20).

The top listing carries 720p/1080p/2160p rows of one title; the feed
keeps the best-quality row per title identity with a GUID hashed from
that identity, so a later quality upgrade does not reappear unread.
"""

from pathlib import Path

from core.config import load_config
from scraper.parser import ParsedItem, Parser


def _item(title, seeders=None, link=None):
    description = (
        f"<strong>Seeders:</strong> {seeders}" if seeders is not None else None
    )
    return ParsedItem(
        title=title,
        link=link or f"https://uindex.org/details.php?id={abs(hash(title))}",
        description=description,
        pub_date=None,
    )


def _dedupe(*titles):
    return Parser.dedupe_release_variants(
        [_item(t) for t in titles], "uindex-movies"
    )


def test_movie_variants_collapse_to_best_quality():
    out = _dedupe(
        "Paper Tiger (2026) [720p] [WEBRip]",
        "Paper Tiger 2026 1080p AMZN WEB-DL DDP5 1 H 264-BYNDR",
        "Paper Tiger (2026) [2160p] [WEBRip] [x265] [10bit] [5.1]",
        "Hershey (2026) [1080p] [WEBRip] [5.1]",
    )
    assert [i.title for i in out] == [
        "Paper Tiger (2026) [2160p] [WEBRip] [x265] [10bit] [5.1]",
        "Hershey (2026) [1080p] [WEBRip] [5.1]",
    ]


def test_guid_stable_when_keeper_changes():
    first = _dedupe("Ray Gunn (2026) [720p] [WEBRip]")
    upgraded = _dedupe(
        "Ray Gunn (2026) [720p] [WEBRip]",
        "Ray Gunn 2026 1080p NF WEB-DL DDP5 1 Atmos DV HDR H 265-Kitsune",
    )
    assert upgraded[0].title.startswith("Ray Gunn 2026 1080p")
    assert upgraded[0].guid == first[0].guid
    assert upgraded[0].guid.startswith("uindex-movies:")


def test_year_inside_title_is_not_release_year():
    out = _dedupe(
        "Blade Runner 2049 2021 720p WEBRip",
        "Blade Runner 2049 (2021) [1080p] [BluRay]",
        "1917 2019 1080p WEB-DL",
        "1917 (2019) [720p] [WEBRip]",
    )
    assert len(out) == 2
    assert "1080p" in out[0].title and "1080p" in out[1].title


def test_remakes_and_distinct_episodes_survive():
    out = _dedupe(
        "Dune (1984) [1080p] [BluRay]",
        "Dune (2021) [1080p] [WEBRip]",
        "The Sopranos S04E04 The Weight 1080p AMZN WEB-DL",
        "The Sopranos S04E03 Christopher 1080p AMZN WEB-DL",
        "SpongeBob SquarePants S18E04E05 Imagine That 1080p AMZN WEB-DL",
        "SpongeBob SquarePants S18E04 1080p AMZN WEB-DL",
    )
    assert len(out) == 6


def test_tv_year_before_marker_is_furniture():
    out = Parser.dedupe_release_variants(
        [
            _item("Yellowstone 2018 S03E09 Meaner Than Evil 720p WEB"),
            _item("Yellowstone S03E09 1080p WEB H264-CAKES"),
            _item("Nocturne 2026 S01E09 1080p WEB H264-CAKES"),
            _item("Nocturne S01E09 MULTI 1080p WEB H264-HiggsBoson"),
        ],
        "uindex-tv",
    )
    assert len(out) == 2
    assert out[0].title.startswith("Yellowstone S03E09 1080p")


def test_cam_loses_to_clean_lower_resolution():
    out = _dedupe(
        "Dune 3 2026 1080p VOSTFR CAM x264-FS",
        "Dune 3 (2026) [720p] [WEBRip]",
    )
    assert out[0].title == "Dune 3 (2026) [720p] [WEBRip]"


def test_seeders_break_exact_quality_ties():
    out = Parser.dedupe_release_variants(
        [
            _item("Survivor S51E13 1080p HEVC x265-MeGusta", seeders=10),
            _item("Survivor S51E13 1080p WEB h264-GRACE", seeders="1,234"),
        ],
        "uindex-tv",
    )
    assert len(out) == 1
    assert "GRACE" in out[0].title


def test_listing_order_preserved():
    out = _dedupe(
        "Hershey (2026) [720p] [WEBRip]",
        "Paper Tiger (2026) [720p] [WEBRip]",
        "Hershey (2026) [1080p] [WEBRip]",
    )
    assert [i.title.split(" (")[0] for i in out] == ["Hershey", "Paper Tiger"]


def test_uindex_sites_opt_in_with_full_listing_cap():
    config = load_config(Path("config/sites.yaml"))
    sites = {s.name: s for s in config.sites}
    for name in ("uindex-movies", "uindex-tv"):
        assert sites[name].dedupe_variants is True
        # 100-row listing; dedupe runs before the cap, so the cap must
        # not truncate variants before they collapse.
        assert sites[name].max_items == 100
    # showRSS personal: raw release-name titles, same variant problem
    # historically (none in the current 44, key verified against them).
    assert sites["showrss-personal"].dedupe_variants is True
    # The additions feed lists shows, not episodes: no variants.
    assert sites["showrss"].dedupe_variants is False


def test_showrss_raw_release_titles():
    out = Parser.dedupe_release_variants(
        [
            _item("yellowjackets s04e05 720p web h264 cakes"),
            _item("Yellowjackets S04E05 1080p AMZN WEB-DL DDP5 1 H 264 playWEB"),
            _item("yellowjackets s04e04 1080p web h264 cakes"),
        ],
        "showrss-personal",
    )
    assert len(out) == 2
    assert "1080p AMZN" in out[0].title
    assert out[0].guid.startswith("showrss-personal:")
