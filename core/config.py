from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlparse

import yaml

# Category -> module profile lives in core/profiles.py, the single
# registry every stage resolves through (see its docstring for the
# resolution order). An unknown category is a config error there, not
# a silent streaming fallback.
from core.profiles import KINDS, ResolvedProfile, resolve_profile

FetchMethod = Literal["http", "httpx", "cloudscraper", "playwright", "rss"]

# Where an article feed's body comes from (the `body:` config key):
#   "article"    fetch each new/changed article page and extract it
#   "syndicated" the source feed already carries the full text; never fetch
#   "excerpt"    keep the site excerpt; article pages refuse this network
BODY_MODES = ("article", "syndicated", "excerpt")


def effective_body_mode(body: str, *, proxy_configured: bool) -> str:
    """The body mode both pipeline stages must agree on.

    ``body: excerpt`` exists because the host refuses the CI egress
    address. With a proxy configured the fetch leaves from the proxy's
    address, so the mode becomes ``article`` -- in generation *and*
    enrichment alike. Before Phase D only enrichment flipped, so
    generation wrote no body-cache stamps and every run refetched
    every item (the start-up trap). Syndicated never flips: the full
    text is already in the source feed.
    """
    if body == "excerpt" and proxy_configured:
        return "article"
    return body

# Where an article body is read from when it is fetched (the
# `body_source:` config key). None = the article page itself, extracted
# with detail_article_selector. "wp-rest" = the publisher's own
# WordPress REST API (`/wp-json/wp/v2/posts?slug=...`), whose
# content.rendered is the body without theme chrome, comments or
# related-post blocks; the article page remains the fallback when the
# API does not answer or does not carry the post. Measured 2026-12-19
# on razvanbb/hoinaru/computerblog/schneier, whose HTML pages are the
# part that fails from the CI address while their feeds generate.
BODY_SOURCES = ("wp-rest",)


@dataclass(frozen=True)
class SiteConfig:
    """
    Configuration for a single site feed.
    """

    name: str
    url: str
    method: FetchMethod
    item_selector: str
    title_selector: str
    link_selector: str
    display_name: str | None = None
    # Human-facing home of the source site: the OPML/index "Source" link and the
    # RSS channel <link>. When unset it falls back to the scheme+host of ``url``,
    # which is correct for a scraped listing but wrong when ``url`` is a fetch
    # endpoint (feeds.feedburner.com, api.theregister.com, the TMDb API). Set it
    # explicitly there so the Source link opens the real site, not the endpoint.
    source_url: str | None = None
    description_selector: str | None = None
    date_selector: str | None = None
    feed_file: str = "feed.xml"
    category: str | None = None
    # Reader/index grouping. None = the category profile's folder, which
    # preserves the historical grouping exactly; set it to move a feed
    # between folders without touching its modules.
    folder: str | None = None
    # Content type of the feed: "movie", "series", "article" or
    # "release". Required in sites.yaml (load_config enforces it);
    # drives TV-only enrichments such as the EpGuides link. A direct
    # SiteConfig() caller may omit it and gets the category default.
    kind: str | None = None
    fallback_urls: list[str] = field(default_factory=list)
    # Extra HTML listing pages whose items are MERGED into an rss feed
    # (not fallback: every URL is fetched, every run). For a publisher
    # whose native feed excludes a category that only its archive page
    # lists (gabriel-ursan's "Cafeaua cu știri", measured 2026-12-23:
    # no category feed exists, /category/.../feed/ is 404). Items are
    # parsed with item/title/link/description/date selectors, deduped
    # by link against the feed items (GUID = link, so existing items
    # keep their identity), and the merged list is date-sorted before
    # the max_items cap. A merge source failing raises, like PreDB
    # sections: publishing without it would silently drop the category
    # and re-add it unread on recovery.
    merge_listing_urls: list[str] = field(default_factory=list)
    # /page/N/ pages to fetch per merge listing URL (archive page size
    # can be as small as 5, so one page is a very short window).
    merge_listing_pages: int = 1
    blocked_content_markers: list[str] = field(default_factory=list)
    # If non-empty, HTML must contain every substring (case-insensitive) or fetch fails
    # and the next strategy (e.g. Playwright) is tried. Use when bots get 200 responses
    # without the real listing DOM.
    required_content_markers: list[str] = field(default_factory=list)
    # OR-of-ANDs: fetch passes if any inner group matches (every marker in that group
    # is present). When empty, `required_content_markers` is treated as a single group.
    required_content_marker_groups: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    blocked_final_hosts: list[str] = field(default_factory=list)
    allowed_final_hosts: list[str] = field(default_factory=list)
    allow_empty_title: bool = False
    # Optional post-processing transform applied to every extracted title string.
    # Supported values: "title_case" (converts ALL-CAPS site titles to Title Case).
    title_transform: str | None = None
    detail_method: FetchMethod | None = None
    # Fetch capability profile (core/profiles.FETCH_PROFILES). Only
    # "ssr" is declared in sites.yaml: the listing was measured
    # complete on a plain GET, so http is tried first and Playwright
    # remains the chain fallback. None derives from `method`.
    fetch: str | None = None
    # Article-body source override; see BODY_SOURCES. None = article page.
    body_source: str | None = None
    detail_title_selector: str | None = None
    detail_description_selector: str | None = None
    max_items: int | None = None
    # Drop items dated after today (UTC). Calendar feeds such as TVmaze's
    # followed-shows iCal list scheduled future episodes newest-first; without
    # this they take the whole max_items budget and push aired episodes out.
    # Applied before truncation; undated items are kept.
    exclude_future_items: bool = False
    # If set, Playwright waits for this CSS selector before reading the DOM (helps JS-filled listings).
    playwright_wait_selector: str | None = None
    # If set, Playwright scrolls this selector into view step by step before reading DOM
    # (triggers lazy-load images in carousels). Value is a CSS selector for the scroll container,
    # or "window" to scroll the page.
    playwright_scroll_to: str | None = None
    # If set, Playwright waits for this load state before reading the DOM.
    # Supported values: "load", "domcontentloaded", "networkidle". Default "load".
    # Use "networkidle" for sites that load content via API calls after initial page load.
    playwright_wait_until: str = "load"
    # Language tag for grouping feeds on the index page (e.g. "ro", "en").
    language: str = "ro"
    # Regex patterns for filtering items by title. Items whose title matches any
    # pattern are excluded from the feed. Applied case-insensitively.
    title_filter_patterns: list[str] = field(default_factory=list)
    # XPath selector to extract category tags from each item node (relative to item).
    # Used with blocked_categories to filter out unwanted sections (e.g. adult content).
    category_selector: str | None = None
    # Category values to block. Items whose extracted category matches any entry
    # are filtered out. Only evaluated when category_selector is set.
    blocked_categories: list[str] = field(default_factory=list)
    # How many listing pages to scrape. The engine tries the WordPress
    # /page/N/ shape, then ?page=N, accepting only pages with distinct
    # items (see GenerationEngine._fetch_extra_pages). Default 1 = no
    # extra pages.
    pages: int = 1
    # Whether this feed is enabled. Disabled feeds are skipped during generation.
    # Use this to keep duplicate/fallback feeds in config without generating them.
    enabled: bool = True

    # JSON API parsing configuration (for feeds like TMDB API that return JSON)
    # If set, the feed will be parsed as JSON instead of HTML/RSS
    json_item_path: str | None = None
    json_title_field: str | None = None
    json_link_field: str | None = None
    json_poster_field: str | None = None
    json_date_field: str | None = None
    json_name_field: str | None = None
    json_air_date_field: str | None = None
    json_link_base: str | None = None
    # Selects a specialised JSON parser instead of the default TMDB one.
    # Currently supported values:
    #   "tvmaze_schedule" — TVmaze /schedule or /schedule/web response (root
    #                       array, show data under item.show or
    #                       item._embedded.show, episode number in item.number /
    #                       item.season, episode link in item.url). No site
    #                       currently configures it; retained for future TVmaze
    #                       schedule feeds.
    #   "ical" — an iCal document fetched over http.
    #   "predb" — PreDB.net API section queries: url + fallback_urls are
    #             ALL fetched and merged/deduped (see engine), metadata
    #             only, info-page links.
    json_parser: str | None = None
    # For JSON API feeds: name of an environment variable holding the API key.
    # The engine appends it to the *fetch* URL only (never to site.url, which the
    # OPML/index write out), so no config URL ever carries an api_key parameter.
    api_key_env: str | None = None
    # URL parameter name to use when injecting the api_key_env value.
    # Defaults to "api_key" (TMDB style). Set to "token" for TVmaze personal feeds.
    api_key_param: str = "api_key"

    # Per-site profile override of the enrichment mode chosen from the
    # site's category profile (core/profiles.py). None = category default.
    # - "streaming": TMDb poster lookup, IMDb links, trailer links, EpGuides
    # - "article": Full article content extraction with ad removal
    # - "none": No additional enrichment
    enhance_mode: str | None = None
    # Where the article body comes from; see BODY_MODES above. None means
    # "article" (fetch and extract), unless the legacy flag below says
    # otherwise. "syndicated" is for feeds that already carry full text
    # (measured 2026-12-19: 14 sites): fetching the article page for the
    # body there is pure waste and risk, and unlike "excerpt" it is NOT
    # bypassed by a proxy. The one exception is the meta fallback: an
    # item with no image/byline may fetch the page for og:image/author
    # only (see meta_fallback below).
    body: str | None = None
    # Legacy spelling of `body: excerpt`, kept working: article enrichment
    # keeps the site's own excerpt and never fetches the article page. For
    # hosts that refuse the CI address outright (instant HTTP 403 bot-wall
    # on every article URL): fetching anyway only floods the log with
    # warnings and changes nothing published. Bypassed when
    # RSS_GENERATOR_PROXY_URL is set, since the fetch then leaves from the
    # proxy's address instead. See docs/agent-guide.md (blocked hosts).
    excerpt_only: bool = False
    # Per-site cap on the published article body, in characters of
    # HTML. None = the global 50k cap. For syndicated feeds whose
    # full text makes the file huge (edupedu: 30 items, ~475 KB):
    # trimming the longest bodies keeps the item window (which the
    # schedule gaps need) while bounding the payload.
    body_cap_chars: int | None = None
    # Meta fallback (audit #8/#9): an item whose body needs no fetch
    # (syndicated/reused; excerpt hosts refuse this network) but which has no image and/or no
    # byline still gets one article-page fetch for og:image/author.
    # Set false for a host whose article pages must not be fetched at
    # all. See scripts/enrichers/article_enricher.py.
    meta_fallback: bool = True
    # XPaths for extracting article content from detail pages (for non-RSS feeds)
    detail_article_selector: str | None = None
    # CSS selectors for removing ads and boilerplate (for article enrichment)
    ad_selectors: list[str] = field(default_factory=lambda: [
        ".ad", ".ad-container", ".advertisement", "#sidebar", ".sidebar",
        ".social-share", ".comments", ".related-posts"
    ])
    # Named removal modules to apply to the article body, in order. Each module
    # is implemented once in scripts/enrichers/removal_modules.py and shared
    # across every feed that lists it. When empty, only ad_selectors runs.
    removals: list[str] = field(default_factory=list)
    # Ordered list of streaming embed server ids to add to each item in this feed.
    # None = use per-category default (all-confirmed-working for torrents/releases,
    # none for other categories). [] = disable entirely for this feed.
    # Known ids: see scripts/enrichers/player_servers.py PLAYER_SERVERS.
    # See scripts/enrichers/player_servers.py PLAYER_SERVERS.
    player_servers: tuple[str, ...] | None = None
    # Ordered content modules to apply to each item, e.g.
    # ``[air-date, poster, play]``. None = the category profile's modules
    # (core/profiles.py). [] = run none.
    # Known modules: air-date, poster, play, trailer, imdb, tmdb, epguides.
    content_modules: tuple[str, ...] | None = None
    # Ordered post-processing steps for the fix stage, e.g.
    # ``[images, links, layout]``. None = run every step (the historical
    # behaviour, and the default for a feed whose source really needs them);
    # [] = run none. See scripts/enrichers/postprocess_steps.py for the names.
    postprocess: tuple[str, ...] | None = None
    # Publish the title exactly as the site writes it. The streaming enricher
    # normally replaces it with the TMDb canonical title (and appends the year),
    # which is right for messy source titles but wrong for torrent feeds: the
    # scraped name already carries the year and the release tags the reader
    # wants -- "Crooked Miles (2026) [1080p] [WEBRip]" -- and TMDb-cleaning it
    # throws those away ("Black Zombie").
    keep_titles: bool = False
    # Collapse quality variants of the same release title (uIndex lists
    # 720p/1080p/2160p rows of one film) to the best-quality row, with a
    # GUID derived from title identity so a later quality upgrade does
    # not reappear unread. Applied before max_items truncation.
    dedupe_variants: bool = False
    # Refuse to publish a feed with fewer items than this. A bot-challenged or
    # half-hydrated page renders one card instead of the listing: pontv shipped
    # a feed whose single item was "1 (2026)" linking to /movies/1. Failure is
    # treated as transient, so the last good copy is kept instead of this.
    min_items: int = 0
    # Mirror failover: name of another configured site publishing the
    # same catalog (filmehd == serialeonline, fsonline ==
    # seriale-online). This site is the primary and the only one that
    # publishes a feed; the backup entry must be `enabled: false` and
    # is fetched only when the primary fails, returns nothing usable,
    # or goes frozen (see GenerationEngine._process_site). Items get
    # identity GUIDs (core/item_identity.py) so a failover does not
    # reappear unread. load_config validates the pairing.
    backup_site: str | None = None

    def source_link(self) -> str:
        """Home of the source site, for the OPML/index Source link and channel <link>.

        Uses the explicit ``source_url`` when set, otherwise the scheme+host of
        ``url`` (so a listing endpoint like ``https://site/filme/`` still points
        at ``https://site/``). ``url`` itself stays the fetch URL.
        """
        if self.source_url:
            return self.source_url
        parsed = urlparse(self.url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}/"
        return self.url

    @property
    def resolved_body(self) -> str:
        """The effective body mode: `body:` wins, legacy flag maps across."""
        if self.body is not None:
            return self.body
        return "excerpt" if self.excerpt_only else "article"

    @property
    def profile(self) -> ResolvedProfile:
        """This site's modules, resolved once (core/profiles.py).

        Per-site override > category profile > capability default >
        global default. Raises ValueError on an unknown category, so a
        typo fails at load instead of silently streaming.
        """
        return resolve_profile(
            category=self.category,
            kind=self.kind,
            folder=self.folder,
            enhance_mode=self.enhance_mode,
            body=self.resolved_body,
            content_modules=self.content_modules,
            postprocess=self.postprocess,
            player_servers=self.player_servers,
            fetch=self.fetch,
            method=self.method,
        )

    @property
    def enrichment_mode(self) -> str:
        """The enrichment mode this site runs (override, else profile)."""
        return self.profile.enrich_mode

    @property
    def resolved_kind(self) -> str:
        """The effective kind (explicit, else the category default)."""
        return self.profile.kind

    @property
    def resolved_folder(self) -> str:
        """The reader/index folder (explicit, else the profile's)."""
        return self.profile.folder

    @property
    def enabled_content_modules(self) -> tuple[str, ...]:
        """The content modules this feed runs, defaults filled in."""
        return self.profile.content_modules

    @property
    def enabled_postprocess_steps(self) -> tuple[str, ...]:
        """The fix-stage steps this feed runs, defaults filled in."""
        return self.profile.postprocess

    def __post_init__(self):
        """Validate configuration after initialization."""
        # Bool fields must be bools. YAML parses unquoted true/false
        # to bool, but a quoted "false" is a string -- and bool("false")
        # is True, so `enabled: "false"` used to ENABLE the feed.
        for bool_field in (
            "enabled",
            "allow_empty_title",
            "exclude_future_items",
            "excerpt_only",
            "keep_titles",
            "dedupe_variants",
        ):
            value = getattr(self, bool_field)
            if not isinstance(value, bool):
                raise ValueError(
                    f"{self.name}: {bool_field} must be true or false, "
                    f"got {value!r} ({type(value).__name__})"
                )
        # Numeric fields must be real ints (bool is an int subclass;
        # pages: true is a typo, not 1).
        for int_field in ("pages", "min_items", "merge_listing_pages"):
            value = getattr(self, int_field)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(
                    f"{self.name}: {int_field} must be an integer, got {value!r}"
                )
        if self.max_items is not None and (
            isinstance(self.max_items, bool) or not isinstance(self.max_items, int)
        ):
            raise ValueError(
                f"{self.name}: max_items must be an integer, got {self.max_items!r}"
            )
        if self.body_cap_chars is not None and (
            isinstance(self.body_cap_chars, bool)
            or not isinstance(self.body_cap_chars, int)
            or self.body_cap_chars < 2000
        ):
            raise ValueError(
                f"{self.name}: body_cap_chars must be an integer >= 2000, "
                f"got {self.body_cap_chars!r}"
            )
        if self.backup_site is not None and (
            not isinstance(self.backup_site, str) or not self.backup_site.strip()
        ):
            raise ValueError(
                f"{self.name}: backup_site must be a site name, "
                f"got {self.backup_site!r}"
            )
        if self.min_items < 0:
            raise ValueError(f"{self.name}: min_items cannot be negative")
        if (
            self.max_items is not None
            and self.min_items
            and self.min_items > self.max_items
        ):
            raise ValueError(
                f"{self.name}: min_items ({self.min_items}) exceeds "
                f"max_items ({self.max_items}); the feed could never publish"
            )
        # Inert combinations: config that can never take effect is a
        # typo the author believes is working. Refuse it at load.
        if self.blocked_categories and not self.category_selector:
            raise ValueError(
                f"{self.name}: blocked_categories has no effect without "
                "category_selector (nothing extracts the categories)"
            )
        if self.api_key_param != "api_key" and not self.api_key_env:
            raise ValueError(
                f"{self.name}: api_key_param has no effect without api_key_env"
            )
        json_fields = (
            self.json_title_field,
            self.json_link_field,
            self.json_poster_field,
            self.json_date_field,
            self.json_name_field,
            self.json_air_date_field,
            self.json_link_base,
        )
        if any(json_fields) and not self.json_item_path and not self.json_parser:
            raise ValueError(
                f"{self.name}: json_*_field settings have no effect without "
                "json_item_path or json_parser"
            )
        if self.body_source is not None and self.resolved_body == "syndicated":
            raise ValueError(
                f"{self.name}: body_source has no effect with body: syndicated "
                "(the source feed already carries the full text; nothing "
                "is fetched)"
            )
        overlap = {h.lower() for h in self.allowed_final_hosts} & {
            h.lower() for h in self.blocked_final_hosts
        }
        if overlap:
            raise ValueError(
                f"{self.name}: host(s) {sorted(overlap)} are both allowed "
                "and blocked final hosts"
            )
        for pattern in self.title_filter_patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"{self.name}: invalid title_filter_patterns regex "
                    f"{pattern!r}: {exc}"
                ) from exc
        if self.merge_listing_pages < 1:
            raise ValueError(
                f"{self.name}: merge_listing_pages must be at least 1, "
                f"got {self.merge_listing_pages}"
            )
        if self.merge_listing_urls:
            if self.method != "rss":
                raise ValueError(
                    f"{self.name}: merge_listing_urls only merges into an "
                    "rss feed; a listing site already scrapes its pages"
                )
            if not (self.item_selector.strip() and self.title_selector.strip()
                    and self.link_selector.strip()):
                raise ValueError(
                    f"{self.name}: merge_listing_urls needs item/title/link "
                    "selectors to parse the listing pages"
                )
            for merge_url in self.merge_listing_urls:
                if not merge_url.startswith(("http://", "https://")):
                    raise ValueError(
                        f"{self.name}: merge_listing_url must start with "
                        f"http:// or https://, got {merge_url!r}"
                    )
        elif self.merge_listing_pages != 1:
            raise ValueError(
                f"{self.name}: merge_listing_pages has no effect without "
                "merge_listing_urls"
            )
        for fallback in self.fallback_urls:
            if not fallback.startswith(("http://", "https://")):
                raise ValueError(
                    f"{self.name}: fallback_url must start with http:// or "
                    f"https://, got {fallback!r}"
                )
        if self.source_url and not self.source_url.startswith(
            ("http://", "https://")
        ):
            raise ValueError(
                f"{self.name}: source_url must start with http:// or "
                f"https://, got {self.source_url!r}"
            )
        # Validate required fields are not empty
        if not self.name.strip():
            raise ValueError("Site name cannot be empty")
        
        if not self.url.strip():
            raise ValueError("Site URL cannot be empty")
            
        # Basic URL format validation
        if not (self.url.startswith("http://") or self.url.startswith("https://")):
            raise ValueError(f"Invalid URL format: {self.url}. Must start with http:// or https://")
            
        # Native RSS/Atom feeds carry their own structure; XPath selectors don't apply.
        # JSON API feeds also carry their own structure; JSON path selectors don't apply.
        if self.method != "rss" and not self.json_item_path and not self.json_parser:
            if not self.item_selector.strip():
                raise ValueError("Item selector cannot be empty")

            if not self.title_selector.strip():
                raise ValueError("Title selector cannot be empty")

            if not self.link_selector.strip():
                raise ValueError("Link selector cannot be empty")

        feed_path = Path(self.feed_file)
        if (
            not self.feed_file.strip()
            or feed_path.name != self.feed_file
            or feed_path.suffix != ".xml"
        ):
            raise ValueError(
                "feed_file must be a simple .xml filename, for example 'example.xml'"
            )
            
        # Validate method
        if self.method not in {"http", "httpx", "cloudscraper", "playwright", "rss"}:
            raise ValueError(f"Invalid method: {self.method}. Must be one of: http, httpx, cloudscraper, playwright, rss")
            
        # Validate the normalized method for httpx -> http conversion
        if self.method == "httpx":
            # This should be normalized to "http" by _normalize_fetch_method
            pass  # The normalization happens in load_config
            
        # Validate numeric fields
        if self.max_items is not None and self.max_items <= 0:
            raise ValueError(f"max_items must be positive, got: {self.max_items}")
            
        if self.pages < 1:
            raise ValueError(f"pages must be at least 1, got: {self.pages}")
            
        # Validate language format (basic check)
        # Allow common language codes like "en", "ro", "en-US"
        if not re.match(r'^[a-z]{2}(-[A-Z]{2})?$', self.language) and not re.match(
            r'^[a-z]{2}$', self.language.lower()
        ):
            raise ValueError(f"Invalid language format: {self.language}. Expected format like 'en' or 'ro'")

        if self.kind is not None and self.kind not in KINDS:
            raise ValueError(
                f"kind must be one of {', '.join(KINDS)}, got: {self.kind}"
            )

        # Category selects the module profile; unknown = config error.
        # Resolving here fails the load, not the hourly run. A direct
        # caller may omit category (unit fixtures do); load_config
        # requires it, and any profile access then raises.
        if self.category is not None:
            _ = self.profile

        # Duplicate removal/ad entries are dead config (the second run
        # of a delete-only module is a no-op); fold them away so the
        # published behaviour and the config say the same thing.
        object.__setattr__(self, "removals", list(dict.fromkeys(self.removals)))
        object.__setattr__(
            self, "ad_selectors", list(dict.fromkeys(self.ad_selectors))
        )

        _KNOWN_JSON_PARSERS = {"tvmaze_schedule", "ical", "predb"}
        if self.json_parser is not None and self.json_parser not in _KNOWN_JSON_PARSERS:
            raise ValueError(
                f"json_parser must be None or one of {sorted(_KNOWN_JSON_PARSERS)}, "
                f"got: {self.json_parser!r}"
            )

        if self.enhance_mode is not None and self.enhance_mode not in {"streaming", "article", "none"}:
            raise ValueError(
                f"enhance_mode must be None, 'streaming', 'article', or 'none', got: {self.enhance_mode}"
            )

        if self.body is not None and self.body not in BODY_MODES:
            raise ValueError(
                f"body must be None or one of {list(BODY_MODES)}, got: {self.body!r}"
            )
        if self.excerpt_only and self.body is not None and self.body != "excerpt":
            # Two switches saying different things about the same fetch:
            # refuse rather than guess which one the author meant.
            raise ValueError(
                f"{self.name}: excerpt_only: true conflicts with body: {self.body}; "
                "keep only one (body: excerpt is the current spelling)"
            )

        if self.body_source is not None and self.body_source not in BODY_SOURCES:
            raise ValueError(
                f"{self.name}: body_source must be None or one of "
                f"{list(BODY_SOURCES)}, got: {self.body_source!r}"
            )
        if self.fetch is not None:
            # Resolving the profile validates the value (and the
            # ssr/playwright contradiction) at load, not mid-run.
            _ = self.profile

        # Validate title_transform
        if self.title_transform is not None and self.title_transform not in {"title_case"}:
            raise ValueError(f"title_transform must be None or 'title_case', got: {self.title_transform}")

        # Validate removal module names. Imported lazily so core never depends
        # on the enrichers package at module load.
        if self.removals:
            from scripts.enrichers.removal_modules import known_modules

            unknown = set(self.removals) - set(known_modules())
            if unknown:
                raise ValueError(
                    f"{self.name}: unknown removal module(s) {sorted(unknown)}; "
                    f"known modules: {known_modules()}"
                )

        # Normalize and validate player server names. Lazy import to keep core
        # free of enricher deps. _parse_player_servers also folds the "direct
        # SiteConfig() call with a list" case into tuple[str, ...], so the
        # enricher always sees a tuple regardless of how the config was built.
        object.__setattr__(self, "player_servers", _parse_player_servers(self.player_servers))
        if self.player_servers is not None:
            from scripts.enrichers.player_servers import EMBED_SERVERS

            unknown_servers = set(self.player_servers) - set(EMBED_SERVERS)
            if unknown_servers:
                raise ValueError(
                    f"{self.name}: unknown player_server(s) {sorted(unknown_servers)}; "
                    f"known: {sorted(EMBED_SERVERS)}"
                )

        # Validate content module names against the registry, and normalize the
        # list to a tuple. None stays None ("use the kind/category defaults"),
        # while () stays the explicit "run no modules" list.
        object.__setattr__(
            self, "content_modules", _parse_content_modules(self.content_modules)
        )
        if self.content_modules is not None:
            from scripts.enrichers.content_modules import known_modules

            unknown_modules = set(self.content_modules) - set(known_modules())
            if unknown_modules:
                raise ValueError(
                    f"{self.name}: unknown content module(s) "
                    f"{sorted(unknown_modules)}; known: {known_modules()}"
                )

        # Same treatment for the fix-stage switch list: None means "every step",
        # () means "none", and a typo fails at load rather than silently
        # skipping a repair the feed needed.
        object.__setattr__(self, "postprocess", _parse_postprocess(self.postprocess))
        if self.postprocess is not None:
            from scripts.enrichers.postprocess_steps import known_steps

            unknown_steps = set(self.postprocess) - set(known_steps())
            if unknown_steps:
                raise ValueError(
                    f"{self.name}: unknown postprocess step(s) "
                    f"{sorted(unknown_steps)}; known: {known_steps()}"
                )


@dataclass(frozen=True)
class Config:
    """
    Root configuration model for all sites.
    """

    sites: list[SiteConfig]


def _parse_player_servers(raw) -> tuple[str, ...] | None:
    """
    Parse player_servers from YAML config.

    Returns None when key is absent (use category default),
    () when empty list (explicitly disable),
    or tuple of strings when list provided.
    """
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise ValueError(
            f"player_servers must be a list of server ids, got {type(raw).__name__}"
        )
    servers = tuple(str(s).strip() for s in raw)
    blank_servers = [s for s in servers if not s]
    if blank_servers:
        # An empty id ("player_servers: [cinesrc, \"\"]", or a null in the YAML)
        # is a typo; without this guard it would collapse the whole list to ()
        # and silently disable every player server instead of erroring out.
        raise ValueError(
            f"player_servers contains empty server id(s): {blank_servers!r}"
        )
    return servers


def _parse_content_modules(raw) -> tuple[str, ...] | None:
    """Parse content_modules from YAML config.

    Returns None when the key is absent (use kind/category defaults), () when
    an empty list is given (run no modules), or a tuple of module names.
    """
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise ValueError(
            f"content_modules must be a list of module names, got {type(raw).__name__}"
        )
    modules = tuple(str(name).strip() for name in raw)
    blank = [name for name in modules if not name]
    if blank:
        raise ValueError("content_modules contains an empty module name")
    return modules


def _parse_postprocess(raw) -> tuple[str, ...] | None:
    """Parse the fix stage's ``postprocess:`` switch list from YAML config.

    Returns None when the key is absent (run every step), () when an empty list
    is given (run none), or a tuple of step names.
    """
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise ValueError(
            f"postprocess must be a list of step names, got {type(raw).__name__}"
        )
    steps = tuple(str(name).strip() for name in raw)
    blank = [name for name in steps if not name]
    if blank:
        raise ValueError("postprocess contains an empty step name")
    return steps


def _parse_marker_groups(cfg: dict) -> tuple[tuple[str, ...], ...]:
    """
    Build marker OR-groups from YAML.

    ``required_content_marker_groups: [["a","b"], ["c"]]`` → pass if (a AND b) OR (c).
    If absent, fall back to a single group from ``required_content_markers`` (AND).
    """
    raw_groups = cfg.get("required_content_marker_groups")
    if raw_groups:
        out: list[tuple[str, ...]] = []
        for group in raw_groups:
            if not isinstance(group, (list, tuple)):
                continue
            cleaned = tuple(str(x).strip() for x in group if str(x).strip())
            if cleaned:
                out.append(cleaned)
        return tuple(out)
    legacy = [str(m).strip() for m in (cfg.get("required_content_markers") or []) if str(m).strip()]
    if legacy:
        return (tuple(legacy),)
    return ()


class _DuplicateKeyLoader(yaml.SafeLoader):
    """A ``SafeLoader`` that refuses a mapping with a repeated key."""


def _construct_mapping_strict(loader: yaml.SafeLoader, node: yaml.MappingNode):
    seen: set[object] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=False)
        if key in seen:
            line = key_node.start_mark.line + 1
            raise ValueError(
                f"{loader.name}:{line}: duplicate key {key!r}. YAML keeps the last "
                f"one and discards the rest, so this silently changes behaviour "
                f"rather than failing."
            )
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=False)


_DuplicateKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping_strict
)


def _load_yaml_strict(stream, path: Path) -> dict:
    """Parse YAML, refusing a mapping with a repeated key.

    `yaml.safe_load` accepts duplicates and keeps the last one. That is a trap
    in a config file: two sites each had a second `removals:` block left over
    from an edit, which quietly overrode the first, so `dedupe-images` and
    `head-meta` never ran on hackread and darknet. Nothing warns, the file
    parses, and the effect is that a filter is not applied -- the same
    invisible failure as a published article emptied by a removal rule.
    """
    try:
        data = yaml.load(stream, _DuplicateKeyLoader)
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    return data or {}


def load_config(path: Path) -> Config:
    """
    Load configuration from a YAML file.
    """
    with path.open("r", encoding="utf-8") as f:
        data = _load_yaml_strict(f, path)

    raw_sites: dict[str, dict] = data.get("sites", {})
    if not isinstance(raw_sites, dict):
        raise ValueError("'sites' must be a mapping of site names to configurations")

    accepted_keys = {field.name for field in fields(SiteConfig)} | {
        "required_content_markers",
    }
    sites: list[SiteConfig] = []
    feed_files: set[str] = set()

    for name, cfg in raw_sites.items():
        if not isinstance(cfg, dict):
            raise ValueError(f"Configuration for site {name!r} must be a mapping")
        unknown_keys = set(cfg) - accepted_keys
        if unknown_keys:
            unknown = ", ".join(sorted(map(str, unknown_keys)))
            raise ValueError(f"Unknown configuration key(s) for site {name!r}: {unknown}")
        # kind and category are the two required axes (folder defaults
        # from the category profile). Missing either used to mean
        # "guess streaming"; now it is a config error naming the site.
        for required in ("category", "kind"):
            if not cfg.get(required):
                raise ValueError(
                    f"Site {name!r} is missing required {required!r} "
                    "(see core/profiles.py for the known values)"
                )
        site = SiteConfig(
                name=name,
                url=str(cfg["url"]),
                method=_normalize_fetch_method(cfg.get("method", "http")),
                item_selector=str(cfg.get("item_selector", "")),
                title_selector=str(cfg.get("title_selector", "")),
                link_selector=str(cfg.get("link_selector", "")),
                display_name=cfg.get("display_name"),
                source_url=cfg.get("source_url"),
                description_selector=cfg.get("description_selector"),
                date_selector=cfg.get("date_selector"),
                feed_file=str(cfg.get("feed_file", f"{name}.xml")),
                category=cfg.get("category"),
                folder=cfg.get("folder"),
                kind=cfg.get("kind"),
                fallback_urls=[str(url) for url in cfg.get("fallback_urls", [])],
                merge_listing_urls=[
                    str(url) for url in cfg.get("merge_listing_urls", [])
                ],
                merge_listing_pages=cfg.get("merge_listing_pages", 1),
                blocked_content_markers=[
                    str(marker) for marker in cfg.get("blocked_content_markers", [])
                ],
                required_content_markers=[
                    str(marker) for marker in cfg.get("required_content_markers", [])
                ],
                required_content_marker_groups=_parse_marker_groups(cfg),
                blocked_final_hosts=[str(host) for host in cfg.get("blocked_final_hosts", [])],
                allowed_final_hosts=[str(host) for host in cfg.get("allowed_final_hosts", [])],
                allow_empty_title=cfg.get("allow_empty_title", False),
                title_transform=cfg.get("title_transform"),
                detail_method=cfg.get("detail_method"),
                fetch=cfg.get("fetch"),
                body_source=cfg.get("body_source"),
                detail_title_selector=cfg.get("detail_title_selector"),
                detail_description_selector=cfg.get("detail_description_selector"),
                max_items=cfg.get("max_items"),
                exclude_future_items=cfg.get("exclude_future_items", False),
                playwright_wait_selector=cfg.get("playwright_wait_selector"),
                playwright_scroll_to=cfg.get("playwright_scroll_to"),
                playwright_wait_until=cfg.get("playwright_wait_until", "load"),
                language=str(cfg.get("language", "ro")),
                json_item_path=cfg.get("json_item_path"),
                json_title_field=cfg.get("json_title_field"),
                json_link_field=cfg.get("json_link_field"),
                json_poster_field=cfg.get("json_poster_field"),
                json_date_field=cfg.get("json_date_field"),
                json_name_field=cfg.get("json_name_field"),
                json_air_date_field=cfg.get("json_air_date_field"),
                json_link_base=cfg.get("json_link_base"),
                json_parser=cfg.get("json_parser"),
                api_key_env=cfg.get("api_key_env"),
                api_key_param=cfg.get("api_key_param", "api_key"),
                title_filter_patterns=[
                    str(p) for p in cfg.get("title_filter_patterns", [])
                ],
                category_selector=cfg.get("category_selector"),
                blocked_categories=[
                    str(c) for c in cfg.get("blocked_categories", [])
                ],
                pages=cfg.get("pages", 1),
                enabled=cfg.get("enabled", True),
                enhance_mode=cfg.get("enhance_mode"),
                body=cfg.get("body"),
                excerpt_only=cfg.get("excerpt_only", False),
                body_cap_chars=cfg.get("body_cap_chars"),
                meta_fallback=cfg.get("meta_fallback", True),
                detail_article_selector=cfg.get("detail_article_selector"),
                ad_selectors=[str(s) for s in cfg.get("ad_selectors", [
                    ".ad", ".ad-container", ".advertisement", "#sidebar", ".sidebar",
                    ".social-share", ".comments", ".related-posts"
                ])],
                removals=[str(s) for s in cfg.get("removals", [])],
                player_servers=_parse_player_servers(cfg.get("player_servers")),
                content_modules=_parse_content_modules(cfg.get("content_modules")),
                postprocess=_parse_postprocess(cfg.get("postprocess")),
                keep_titles=cfg.get("keep_titles", False),
                dedupe_variants=cfg.get("dedupe_variants", False),
                min_items=cfg.get("min_items", 0) or 0,
                backup_site=cfg.get("backup_site"),
            )
        if site.feed_file in feed_files:
            raise ValueError(f"Duplicate feed_file in configuration: {site.feed_file}")
        feed_files.add(site.feed_file)
        sites.append(site)

    _validate_backup_sites(sites)
    return Config(sites=sites)


def _validate_backup_sites(sites: list[SiteConfig]) -> None:
    """Mirror pairings must be unambiguous and publish exactly one feed.

    A backup that is itself enabled would publish the duplicate feed
    the pairing exists to remove; a chain (backup with its own
    backup) or a shared backup would make "which source served this
    feed" unanswerable in the stats. Kind/category must match: the
    backup's items are written under the primary's profile, so a
    mismatch would enrich episodes as movies.
    """
    by_name = {site.name: site for site in sites}
    claimed: dict[str, str] = {}
    for site in sites:
        if not site.backup_site:
            continue
        if site.backup_site == site.name:
            raise ValueError(f"{site.name}: backup_site cannot be itself")
        backup = by_name.get(site.backup_site)
        if backup is None:
            raise ValueError(
                f"{site.name}: backup_site {site.backup_site!r} is not a "
                "configured site"
            )
        if backup.enabled:
            raise ValueError(
                f"{site.name}: backup_site {backup.name!r} must be "
                "enabled: false (it publishes through this feed only)"
            )
        if backup.backup_site:
            raise ValueError(
                f"{site.name}: backup_site {backup.name!r} itself declares "
                "a backup_site; chains are not supported"
            )
        if backup.name in claimed:
            raise ValueError(
                f"{site.name}: backup_site {backup.name!r} is already the "
                f"backup of {claimed[backup.name]!r}"
            )
        claimed[backup.name] = site.name
        if (backup.resolved_kind, backup.category) != (
            site.resolved_kind,
            site.category,
        ):
            raise ValueError(
                f"{site.name}: backup_site {backup.name!r} kind/category "
                f"({backup.resolved_kind}/{backup.category}) does not match "
                f"the primary ({site.resolved_kind}/{site.category})"
            )


def resolve_feed_files(config: Config, wanted: Sequence[str] | None) -> tuple[set[str], list[str]]:
    """Resolve site names / feed filenames to the matching ``feed_file`` values.

    A request matches a site when its ``name`` equals the request, or when its
    ``feed_file`` equals the request with or without the ``.xml`` suffix, so
    ``showrss``, ``showrss.xml`` and a custom ``feed_file`` all work. This is
    the same matching rule :meth:`GenerationEngine._select_sites` uses, shared
    so the post-generation stages (enrich, fix) accept identical input.

    Args:
        config: The loaded configuration.
        wanted: Requested names. Empty or ``None`` means "every site".

    Returns:
        ``(feed_files, unmatched)`` -- the matched ``feed_file`` values, and the
        requests that matched nothing. ``unmatched`` is what lets a caller tell
        "disabled site" apart from "typo" instead of silently doing nothing.
    """
    requests = {s.strip() for s in (wanted or []) if s and s.strip()}
    if not requests:
        return {site.feed_file for site in config.sites}, []

    # Accept the feed_file with or without its .xml suffix.
    names = requests | {r.removesuffix(".xml") for r in requests}
    matched = {
        site.feed_file
        for site in config.sites
        if site.name in names or Path(site.feed_file).stem in names
    }

    def _hit(request: str) -> bool:
        stem = request.removesuffix(".xml")
        return any(
            site.name == request
            or site.name == stem
            or Path(site.feed_file).stem == stem
            for site in config.sites
        )

    # Report only what the user actually typed, so `--site showrss.xml` is not
    # flagged just because .xml was stripped for matching.
    return matched, sorted(r for r in requests if not _hit(r))


def _normalize_fetch_method(method: str) -> FetchMethod:
    normalized = str(method).strip().lower()
    if normalized == "httpx":
        return "http"
    if normalized in {"http", "cloudscraper", "playwright", "rss"}:
        return cast(FetchMethod, normalized)
    raise ValueError(
        f"Invalid method: {method}. Must be one of: http, httpx, cloudscraper, playwright, rss"
    )
