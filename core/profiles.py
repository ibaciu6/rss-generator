"""The module-profile registry: one place that decides what a feed runs.

Before this module, ``category`` was interpreted by separate hardcoded
sets in at least seven places (enrich routing, content-module defaults,
fix poster pinning, index sections, reader folders, engine pubDate
policy, torrent player links) and they already disagreed: ``series``
was streaming everywhere except poster pinning and the index, ``cinema``
had branches everywhere with zero sites, and an unknown category
silently fell back to streaming enrichment.

Now a category names exactly one :class:`CategoryProfile` here, and a
site's behaviour is resolved **once** into a :class:`ResolvedProfile`
by :func:`resolve_profile`. Resolution order, highest first:

1. **Per-site override** -- ``enhance_mode``, ``content_modules``,
   ``postprocess``, ``player_servers``, ``folder``, ``body``,
   ``removals``/``ad_selectors`` in ``config/sites.yaml``.
2. **Category profile** -- the table below.
3. **Capability default** -- what the source demonstrably is: ``body:
   syndicated``/``excerpt`` (measured, Phase 1) decides article
   fetching, and ``kind`` decides series-ness for EpGuides/air-date.
4. **Global default** -- every postprocess step, 260px posters, the
   default ad selectors.

The three axes that used to be conflated in ``category`` are separate:

- ``folder`` -- reader/index grouping. Defaults from the category
  profile; a site may override it without changing anything else.
- ``kind`` -- ``movie`` / ``series`` / ``article`` / ``release``.
  Required in ``sites.yaml`` and validated at load.
- ``category`` -- display-only label that selects the profile. It must
  be a key of :data:`CATEGORY_PROFILES`; an unknown category is a
  config error, never silent streaming.

Behaviour for the 57 configured sites is pinned by
``tests/test_profiles.py`` against a snapshot taken before this
registry existed, including the two known inconsistencies that are
preserved deliberately rather than "fixed" silently: the ``series``
feed's images are not poster-pinned in the fix stage, and its index
section sorts after the known sections. Both are now one explicit
field here (``poster_feed`` / ``index_order``) if they are ever
revisited.
"""
from __future__ import annotations

from dataclasses import dataclass

KINDS = ("movie", "series", "article", "release")
ENRICH_MODES = ("streaming", "article", "none")
# Fetch capability profiles (Phase 3). ``ssr`` is the measured one: the
# listing is complete server-rendered HTML on a plain GET, so the fetch
# preference is http first and Playwright is only the fallback at the
# end of the chain -- a preference, never a hard switch. The other
# values are derived from ``method`` when a site does not declare a
# capability: rss feeds, browser-first (SPA/challenged) listings, and
# plain http/cloudscraper listings.
FETCH_PROFILES = ("ssr", "browser", "rss", "http")

# Canonical content-module order (layout order). The registry with
# slots/labels lives in scripts/enrichers/content_modules.py; a test
# holds the two name lists to each other.
CONTENT_MODULE_NAMES = (
    "air-date", "poster", "synopsis", "play",
    "trailer", "magnet", "imdb", "tmdb", "epguides",
)
# Canonical fix-stage step order; registry in
# scripts/enrichers/postprocess_steps.py, likewise test-held.
POSTPROCESS_STEP_NAMES = (
    "titles", "images", "labels", "links",
    "layout", "chrome", "magnet", "separators",
)

_STREAMING_MODULES = CONTENT_MODULE_NAMES
_NO_MODULES: tuple[str, ...] = ()


@dataclass(frozen=True)
class CategoryProfile:
    """Everything a category used to decide, in one row."""

    category: str
    enrich_mode: str  # "streaming" | "article"
    default_kind: str  # kind assumed when a direct caller omits it
    folder: str  # reader folder
    index_group: str  # index/OPML grouping key (releases fold into torrents)
    index_title: str
    index_folder: str
    index_order: int | None  # None = after the ordered sections
    content_modules: tuple[str, ...]
    play: bool  # ▶ Play link by default
    poster_feed: bool  # fix stage pins images to poster width
    poster_width: int = 260
    torrent_links: bool = False  # per-server player anchors by default
    first_seen_pubdate: bool = False  # pubDate = first seen, not source date


def _streaming(category: str, **kw) -> CategoryProfile:
    kw.setdefault("enrich_mode", "streaming")
    kw.setdefault("content_modules", _STREAMING_MODULES)
    kw.setdefault("play", True)
    kw.setdefault("poster_feed", True)
    kw.setdefault("first_seen_pubdate", True)
    return CategoryProfile(category=category, **kw)


def _article(category: str, *, title: str, order: int, folder: str | None = None) -> CategoryProfile:
    return CategoryProfile(
        category=category,
        enrich_mode="article",
        default_kind="article",
        folder=folder or title,
        index_group=category,
        index_title=title,
        index_folder=folder or title,
        index_order=order,
        content_modules=_NO_MODULES,
        play=False,
        poster_feed=False,
    )


CATEGORY_PROFILES: dict[str, CategoryProfile] = {
    p.category: p
    for p in (
        _streaming(
            "movies", default_kind="movie", folder="Movies",
            index_group="movies", index_title="Movies",
            index_folder="Movies", index_order=0,
        ),
        _streaming(
            "episodes", default_kind="series", folder="Episodes",
            index_group="episodes", index_title="Episodes",
            index_folder="Episodes", index_order=1,
        ),
        _streaming(
            "torrents", default_kind="series", folder="Torrents",
            index_group="torrents", index_title="Torrents",
            index_folder="Torrents", index_order=2, torrent_links=True,
        ),
        _streaming(
            "releases", default_kind="release", folder="Torrents",
            index_group="torrents", index_title="Torrents",
            index_folder="Torrents", index_order=2, torrent_links=True,
        ),
        _streaming(
            "series", default_kind="series", folder="Series",
            index_group="series", index_title="Series",
            index_folder="Series", index_order=None,
            # Preserved inconsistency (see module docstring): the fix
            # stage never poster-pinned the series feed.
            poster_feed=False,
        ),
        _article("cyber", title="Cyber Security", order=3, folder="Cyber"),
        _article("tech", title="Tech", order=4),
        _article("news", title="News", order=5),
        _article("economy", title="Economy", order=6),
        _article("blogs", title="Blogs", order=7),
        _article("local", title="Local", order=8),
        _article("education", title="Education", order=9),
    )
}

KNOWN_CATEGORIES = tuple(CATEGORY_PROFILES)


def category_profile(category: str | None) -> CategoryProfile:
    """The profile for ``category``; unknown is an error, not streaming."""
    key = (category or "").strip().lower()
    try:
        return CATEGORY_PROFILES[key]
    except KeyError:
        raise ValueError(
            f"unknown category {category!r}; known categories: "
            f"{', '.join(KNOWN_CATEGORIES)} "
            "(add a row to core/profiles.py CATEGORY_PROFILES for a new one)"
        ) from None


@dataclass(frozen=True)
class ResolvedProfile:
    """One site's modules, resolved once from override > category >
    capability > global. Every stage reads this instead of
    re-interpreting ``category``."""

    category: str
    kind: str
    folder: str
    index_group: str
    index_title: str
    index_folder: str
    index_order: int | None
    enrich_mode: str
    body: str  # article | syndicated | excerpt
    content_modules: tuple[str, ...]
    postprocess: tuple[str, ...]
    player_servers: tuple[str, ...] | None  # None = torrent default / none
    play: bool
    poster_feed: bool
    poster_width: int
    torrent_links: bool
    first_seen_pubdate: bool
    fetch_profile: str = "http"  # ssr | browser | rss | http
    fetch_method: str = "http"  # first strategy of the fetch chain


def _default_content_modules(
    profile: CategoryProfile,
    *,
    kind: str,
    enhance_mode: str | None,
    player_servers: tuple[str, ...] | None,
) -> tuple[str, ...]:
    """Category defaults, with the enhance_mode adjustments preserved.

    ``enhance_mode: none`` runs no modules; ``enhance_mode: streaming``
    on an article category gains the streaming block but not ▶ Play
    (play follows the category / explicit server list, as before).
    """
    mode = (enhance_mode or "").strip().lower()
    if mode == "none":
        return _NO_MODULES
    if mode == "streaming" and profile.enrich_mode != "streaming":
        modules = [m for m in _STREAMING_MODULES if m != "play"]
    else:
        modules = list(profile.content_modules)
    if kind == "series" and "air-date" not in modules:
        modules.append("air-date")
    play = bool(player_servers) if player_servers is not None else profile.play
    if play and "play" not in modules:
        modules.append("play")
    if not play and "play" in modules:
        modules.remove("play")
    return tuple(m for m in CONTENT_MODULE_NAMES if m in modules)


def resolve_profile(
    *,
    category: str | None,
    kind: str | None = None,
    folder: str | None = None,
    enhance_mode: str | None = None,
    body: str = "article",
    content_modules: tuple[str, ...] | None = None,
    postprocess: tuple[str, ...] | None = None,
    player_servers: tuple[str, ...] | None = None,
    fetch: str | None = None,
    method: str | None = None,
) -> ResolvedProfile:
    """Resolve one site's profile. Raises on unknown category/kind."""
    profile = category_profile(category)
    resolved_kind = (kind or profile.default_kind).strip().lower()
    if resolved_kind not in KINDS:
        raise ValueError(
            f"kind must be one of {', '.join(KINDS)}, got {kind!r}"
        )
    if content_modules is None:
        modules = _default_content_modules(
            profile, kind=resolved_kind,
            enhance_mode=enhance_mode, player_servers=player_servers
        )
    else:
        modules = tuple(content_modules)
        # An explicit player_servers list is the more specific
        # statement about Play than an explicit module list: [] turns
        # it off, a named list turns it on.
        if player_servers is not None:
            if player_servers and "play" not in modules:
                modules = (*modules, "play")
            elif not player_servers and "play" in modules:
                modules = tuple(m for m in modules if m != "play")
    steps = (
        POSTPROCESS_STEP_NAMES
        if postprocess is None
        else tuple(s for s in POSTPROCESS_STEP_NAMES if s in postprocess)
    )
    fetch_profile, fetch_method = _resolve_fetch(fetch, method)
    return ResolvedProfile(
        category=profile.category,
        kind=resolved_kind,
        folder=(folder or "").strip() or profile.folder,
        index_group=profile.index_group,
        index_title=profile.index_title,
        index_folder=profile.index_folder,
        index_order=profile.index_order,
        enrich_mode=(enhance_mode or profile.enrich_mode).strip().lower(),
        body=body,
        fetch_profile=fetch_profile,
        fetch_method=fetch_method,
        content_modules=modules,
        postprocess=steps,
        player_servers=player_servers,
        play="play" in modules,
        poster_feed=profile.poster_feed,
        poster_width=profile.poster_width,
        torrent_links=profile.torrent_links,
        first_seen_pubdate=profile.first_seen_pubdate or resolved_kind == "series",
    )


def _resolve_fetch(fetch: str | None, method: str | None) -> tuple[str, str]:
    """(fetch_profile, first chain strategy) for one site.

    ``fetch: ssr`` is a capability claim, measured per site: the listing
    parses complete from a plain GET. It only reorders the preference
    (http -> cloudscraper -> playwright); the browser stays in the
    chain, so a site that later starts challenging plain HTTP still
    generates, just slower. Declaring ``ssr`` alongside
    ``method: playwright`` is a contradiction and an error, so the
    config cannot say both things at once.
    """
    declared = (fetch or "").strip().lower() or None
    if declared is not None and declared not in FETCH_PROFILES:
        raise ValueError(
            f"fetch must be one of {', '.join(FETCH_PROFILES)}, got {fetch!r}"
        )
    base_method = (method or "http").strip().lower()
    if base_method == "httpx":
        base_method = "http"
    if declared == "ssr":
        if base_method == "playwright":
            raise ValueError(
                "fetch: ssr contradicts method: playwright; an SSR "
                "listing is fetched http-first (Playwright stays as "
                "the chain fallback), so set method: http"
            )
        return "ssr", "http"
    if declared is not None:
        return declared, base_method
    derived = {
        "rss": "rss",
        "playwright": "browser",
    }.get(base_method, "http")
    return derived, base_method
