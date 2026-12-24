"""Profile registry: resolved-once behaviour, pinned per site.

The snapshot below was taken from the pre-Phase-2 code (the seven
hardcoded category sets) for all 58 configured sites. Phase 2 is a
behaviour-identical refactor: if a row changes, either the change is
deliberate and reviewed, or a stage will publish different feeds.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from core.config import SiteConfig, load_config
from core.profiles import (
    CATEGORY_PROFILES,
    CONTENT_MODULE_NAMES,
    POSTPROCESS_STEP_NAMES,
    category_profile,
    resolve_profile,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# name: (category, kind, folder, index_group, index_title, enrich_mode,
#        body, content_modules, poster_feed, torrent_links, first_seen)
SNAPSHOT = {
    'amar-de-zi': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'syndicated', (), False, False, False),
    'apador-ch': ('news', 'article', 'News', 'news', 'News', 'article', 'article', (), False, False, False),
    'atlantic-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'b365': ('local', 'article', 'Local', 'local', 'Local', 'article', 'article', (), False, False, False),
    'buletin-de-bucuresti': ('local', 'article', 'Local', 'local', 'Local', 'article', 'article', (), False, False, False),
    'cinejoy-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'cinemacity-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'computerblog': ('tech', 'article', 'Tech', 'tech', 'Tech', 'article', 'article', (), False, False, False),
    'digital-citizen': ('tech', 'article', 'Tech', 'tech', 'Tech', 'article', 'article', (), False, False, False),
    'doublepulsar': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'syndicated', (), False, False, False),
    'edupedu': ('education', 'article', 'Education', 'education', 'Education', 'article', 'syndicated', (), False, False, False),
    'filmehd-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'filmehd-episodes': ('episodes', 'series', 'Episodes', 'episodes', 'Episodes', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'fsonline-episodes': ('episodes', 'series', 'Episodes', 'episodes', 'Episodes', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'fsonline-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'gabriel-ursan': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'article', (), False, False, False),
    'ghacks': ('tech', 'article', 'Tech', 'tech', 'Tech', 'article', 'syndicated', (), False, False, False),
    'hackingpassion': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'article', (), False, False, False),
    'hackread': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'article', (), False, False, False),
    'hoinaru': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'article', (), False, False, False),
    'hydrahd-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'krebs-on-security': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'syndicated', (), False, False, False),
    'malwarebytes-unpacked': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'syndicated', (), False, False, False),
    'manafu': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'syndicated', (), False, False, False),
    'mihai-vasilescu': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'article', (), False, False, False),
    'ministerul-educatiei': ('education', 'article', 'Education', 'education', 'Education', 'article', 'article', (), False, False, False),
    'moviedb-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'naked-security': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'article', (), False, False, False),
    'nwradu': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'syndicated', (), False, False, False),
    'pontv-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'pressone': ('news', 'article', 'News', 'news', 'News', 'article', 'article', (), False, False, False),
    'printesa-urbana': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'article', (), False, False, False),
    'rapid7-cybersecurity-blog': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'syndicated', (), False, False, False),
    'razvanbb': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'article', (), False, False, False),
    'recorder': ('news', 'article', 'News', 'news', 'News', 'article', 'article', (), False, False, False),
    'predb-episodes': ('releases', 'series', 'Torrents', 'torrents', 'Torrents', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, True, True),
    'predb-movies': ('releases', 'movie', 'Torrents', 'torrents', 'Torrents', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, True, True),
    'revoblog': ('blogs', 'article', 'Blogs', 'blogs', 'Blogs', 'article', 'article', (), False, False, False),
    'ridomovies-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'schneier-on-security': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'article', (), False, False, False),
    'securelist': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'syndicated', (), False, False, False),
    'securityaffairs': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'syndicated', (), False, False, False),
    'seriale-online-episodes': ('episodes', 'series', 'Episodes', 'episodes', 'Episodes', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'seriale-online-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'serialeonline-episodes': ('episodes', 'series', 'Episodes', 'episodes', 'Episodes', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'serialeonline-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),
    'showrss': ('torrents', 'series', 'Torrents', 'torrents', 'Torrents', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, True, True),
    'showrss-personal': ('torrents', 'series', 'Torrents', 'torrents', 'Torrents', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, True, True),
    'snoop': ('news', 'article', 'News', 'news', 'News', 'article', 'syndicated', (), False, False, False),
    'start-up': ('economy', 'article', 'Economy', 'economy', 'Economy', 'article', 'excerpt', (), False, False, False),
    'the-register-security': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'syndicated', (), False, False, False),
    'thehackernews': ('cyber', 'article', 'Cyber', 'cyber', 'Cyber Security', 'article', 'article', (), False, False, False),
    'torrentfreak': ('tech', 'article', 'Tech', 'tech', 'Tech', 'article', 'syndicated', (), False, False, False),
    'tvmaze-followed-ical': ('series', 'series', 'Series', 'series', 'Series', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), False, False, True),
    'uindex-movies': ('torrents', 'movie', 'Torrents', 'torrents', 'Torrents', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, True, True),
    'uindex-tv': ('torrents', 'series', 'Torrents', 'torrents', 'Torrents', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, True, True),
    'vedem-just': ('news', 'article', 'News', 'news', 'News', 'article', 'article', (), False, False, False),
    'watchtv-movies': ('movies', 'movie', 'Movies', 'movies', 'Movies', 'streaming', 'article', ('air-date', 'poster', 'synopsis', 'play', 'trailer', 'magnet', 'imdb', 'tmdb', 'epguides'), True, False, True),}


def test_every_site_resolves_to_its_pre_refactor_snapshot() -> None:
    cfg = load_config(REPO_ROOT / "config" / "sites.yaml")
    assert {s.name for s in cfg.sites} == set(SNAPSHOT)
    for site in cfg.sites:
        p = site.profile
        got = (
            p.category, p.kind, p.folder, p.index_group, p.index_title,
            p.enrich_mode, p.body, p.content_modules, p.poster_feed,
            p.torrent_links, p.first_seen_pubdate,
        )
        assert got == SNAPSHOT[site.name], site.name
        assert p.postprocess == POSTPROCESS_STEP_NAMES, site.name
        assert p.poster_width == 300, site.name


def test_reader_folders_and_index_sections_are_unchanged() -> None:
    cfg = load_config(REPO_ROOT / "config" / "sites.yaml")
    folders = {s.profile.folder for s in cfg.sites}
    assert folders == {
        "Movies", "Episodes", "Torrents", "Series", "Cyber", "Tech",
        "News", "Economy", "Blogs", "Local", "Education",
    }
    sections = sorted(
        {(s.profile.index_order if s.profile.index_order is not None else 50,
          s.profile.index_title) for s in cfg.sites}
    )
    assert [title for _order, title in sections] == [
        "Movies", "Episodes", "Torrents", "Cyber Security", "Tech",
        "News", "Economy", "Blogs", "Local", "Education", "Series",
    ]


def test_no_duplicate_removals_or_ad_selectors_remain() -> None:
    cfg = load_config(REPO_ROOT / "config" / "sites.yaml")
    for site in cfg.sites:
        assert len(site.removals) == len(set(site.removals)), site.name
        assert len(site.ad_selectors) == len(set(site.ad_selectors)), site.name


def test_registry_name_orders_match_the_module_registries() -> None:
    from scripts.enrichers.content_modules import MODULE_NAMES
    from scripts.enrichers.postprocess_steps import STEP_NAMES

    assert CONTENT_MODULE_NAMES == MODULE_NAMES
    assert POSTPROCESS_STEP_NAMES == STEP_NAMES


def test_unknown_category_is_an_error_not_streaming() -> None:
    for bad in ("cinema", "updates", "other", "brand-new", "", None):
        with pytest.raises(ValueError, match="unknown category"):
            category_profile(bad)


def test_kind_is_validated_against_the_four_kinds() -> None:
    for kind in ("movie", "series", "article", "release"):
        assert resolve_profile(category="blogs", kind=kind).kind == kind
    with pytest.raises(ValueError, match="kind must be one of"):
        resolve_profile(category="blogs", kind="podcast")


def test_resolution_order_override_beats_category() -> None:
    p = resolve_profile(
        category="blogs", kind="article", folder="Reading",
        enhance_mode="none", content_modules=("poster",),
        postprocess=("images",), player_servers=(),
    )
    assert p.folder == "Reading"
    assert p.enrich_mode == "none"
    assert p.content_modules == ("poster",)
    assert p.postprocess == ("images",)


def test_folder_defaults_from_category_and_moves_nothing_else() -> None:
    moved = resolve_profile(category="cyber", kind="article", folder="Reading")
    plain = resolve_profile(category="cyber", kind="article")
    assert plain.folder == "Cyber"
    assert moved.folder == "Reading"
    assert moved.enrich_mode == plain.enrich_mode == "article"
    assert moved.content_modules == plain.content_modules


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "sites.yaml"
    path.write_text(body, encoding="utf-8")
    return path


_BASE = """sites:
  demo:
    url: "https://example.com/feed"
    method: "rss"
    feed_file: "demo.xml"
"""


def test_load_config_requires_category_and_kind(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing required 'category'"):
        load_config(_write(tmp_path, _BASE))
    with pytest.raises(ValueError, match="missing required 'kind'"):
        load_config(_write(tmp_path, _BASE + '    category: "blogs"\n'))
    cfg = load_config(
        _write(tmp_path, _BASE + '    category: "blogs"\n    kind: "article"\n')
    )
    assert cfg.sites[0].profile.folder == "Blogs"


def test_load_config_rejects_unknown_category_and_dead_keys(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown category 'cinema'"):
        load_config(
            _write(tmp_path, _BASE + '    category: "cinema"\n    kind: "movie"\n')
        )
    # detail_url_transform was accepted and silently ignored; now unknown.
    with pytest.raises(ValueError, match="Unknown configuration key"):
        load_config(
            _write(
                tmp_path,
                _BASE + '    category: "blogs"\n    kind: "article"\n'
                '    detail_url_transform: "x"\n',
            )
        )


def test_vidnest_is_no_longer_a_known_player_server() -> None:
    with pytest.raises(ValueError, match="unknown player_server"):
        SiteConfig(
            name="demo", url="https://example.com/", method="rss",
            item_selector="", title_selector="", link_selector="",
            category="movies", kind="movie", player_servers=("vidnest",),
        )


def test_every_profile_category_is_used_or_documented() -> None:
    cfg = load_config(REPO_ROOT / "config" / "sites.yaml")
    used = {s.category for s in cfg.sites}
    assert used == set(CATEGORY_PROFILES)
