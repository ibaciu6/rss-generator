from __future__ import annotations

import os
import random
import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse

import anyio

from core.config import Config, SiteConfig, effective_body_mode
from core.feed import generate_rss
from core.first_seen import FirstSeenStore
from core.item_identity import identity_guid
from core.logging_utils import get_logger
from scraper.fetcher import Fetcher
from scraper.parser import ParsedItem, Parser

logger = get_logger(__name__)

GENERIC_BLOCKED_CONTENT_MARKERS = (
    "just a moment...",
    "attention required!",
    "cf-error-details",
    "cf-challenge",
    "checking your browser",
    "performing security verification",
    "security service to protect against malicious bots",
    "error code 522",
    "error code: 521",
    "web server is down",
    "origin is unreachable",
    "connection timed out",
)
FETCH_METHOD_ORDER = ("http", "cloudscraper", "playwright")

# Limit how many sites we scrape in parallel. Most work is network I/O so
# higher concurrency helps; cap is still needed because Playwright sessions
# have their own cap (CapacityLimiter in fetcher.py).
MAX_CONCURRENT_SITES = 6

# Hard per-site wall-clock cap. With 6 concurrent sites and a Playwright
# CapacityLimiter(2), a site may queue for up to ~90 s before getting a
# browser slot and then need another ~60 s to scrape → 240 s gives enough
# headroom without masking truly hung sessions.
SITE_TIMEOUT_SECONDS = 240

# Pause before retrying the sites that failed the first pass.
#
# Most failures are transient, and the first pass deliberately runs up to
# MAX_CONCURRENT_SITES sites at once behind a single proxy, so a site can lose
# a rate-limit race it would win on its own. A short pause is enough to let
# the burst settle; a second failure is treated as the site being unavailable.
#
# Only one retry pass. Several configured sites are hard-down (orange.ro serves
# HTTP 500 on five venue pages, uflix.cc/uflix.to return 522), and retrying
# those costs a full SITE_TIMEOUT_SECONDS each for nothing.
RETRY_PASS_DELAY_SECONDS = 45

# A feed whose newest item is older than this is considered dead and removed.
#
# Only feeds that actually carry publication dates can be judged. The
# streaming and cinema feeds write no `pubDate` at all — their only date signal
# is a release year in the title (`Star Wars: The Force Awakens (2015)` showing
# this week), so a naive age check would delete all 20 of them while they are
# serving fresh daily listings. No dates means no evidence of staleness, so those
# feeds are left alone.
#
# 90 days, not 30. A reachable site is not the same as a useful one, but plenty
# of sources here are small and irregular: vedem-just is a solo legal-news blog
# that posts when it has news and had published nothing for 63 days, and doublepulsar
# 59. At 30 days both were deleted while plainly alive and healthy — the reader saw
# "Not available" for a site that had simply not had a story. Three months of
# silence on a site we can still fetch and parse is the point where the feed really
# is worth dropping. A threshold tuned to the news sites punishes the small blogs.
STALE_FEED_MAX_AGE_DAYS = 90

# A mirror primary whose listing has not gained a single new item in
# this long is treated as frozen and its backup is consulted (adopted
# only if it has newer items). Streaming catalogs add titles daily, so
# a week of nothing is a stuck listing, not a quiet catalog; shorter
# would spend backup fetches (one backup is Playwright-only) on normal
# slow days.
FAILOVER_FROZEN_DAYS = 7


class _StaleSource(Exception):
    """The source answered, but its newest item is past the stale limit.

    Distinct from a failure: for a plain feed it drops the feed, for a
    mirror feed it fails over, and only when both mirrors are stale
    does the feed drop.
    """


@dataclass(frozen=True)
class SiteResult:
    """Outcome of one generation attempt.

    ``failed`` and ``stale`` both end in the feed being removed, but they are
    reported separately: a failure is "this run could not build it", a stale feed
    is "it built fine, the source has gone quiet". Only failures go into
    ``logs/failed_feeds.txt``.
    """

    site: str
    kind: str  # "ok" | "failed" | "stale"
    detail: str = ""
    # Mirror feeds: which configured source served the feed, and
    # whether that was the backup (a failover event for the summary).
    source: str = ""
    failover: bool = False


# Failure signatures that mean "come back next run", as opposed to "this source
# is finished". Matched case-insensitively against the failure detail.
#
# The test is deliberately one-sided: anything not positively recognised as the
# source being gone is treated as transient and the previous feed is kept. The
# cost of being wrong in that direction is a stale feed surviving one run; the
# cost of the other direction is a healthy source vanishing from the index and
# coming back an hour later, which is what deleting on a timeout produced.
_TRANSIENT_FAILURE_RE = re.compile(
    r"timed?\s*out|timeout|"
    r"ERR_CONNECTION_REFUSED|ERR_CONNECTION_RESET|ERR_CONNECTION_CLOSED|"
    r"ERR_NAME_NOT_RESOLVED|ERR_NETWORK_CHANGED|ERR_INTERNET_DISCONNECTED|"
    r"Temporary failure in name resolution|name or service not known|"
    r"connection (?:refused|reset|aborted|closed|error)|"
    r"failed to parse RSS XML|parse RSS|"
    r"rate limit|too many requests|429|"
    r"\b5\d\d\b|"
    r"bot|challenge|captcha|just a moment|checking your browser",
    re.IGNORECASE,
)

# The only signals that the source itself says it is finished. Everything else
# is assumed transient. 410 is here because it is the affirmative form of
# "gone"; 403 is deliberately not, since a 403 is far more often a bot wall
# than a publisher withdrawing a feed.
_SOURCE_GONE_RE = re.compile(
    r"\b404\b|\b410\b|\bgone\b|no longer exists|has been removed|feed (?:has been )?removed",
    re.IGNORECASE,
)


def _source_is_gone(detail: str) -> bool:
    """True when a failure means the feed is gone, not that this run was unlucky.

    Split out as a function so the rule is testable on its own: it decides
    whether a published file gets unlinked, which is the one irreversible thing
    the pipeline does.
    """
    text = detail or ""
    if _TRANSIENT_FAILURE_RE.search(text):
        return False
    return bool(_SOURCE_GONE_RE.search(text))


class GenerationEngine:
    """
    High‑level orchestration engine for generating feeds for all configured sites.
    """

    def __init__(
        self,
        config: Config,
        feeds_dir: Path,
        only_sites: Sequence[str] | None = None,
    ) -> None:
        self._config = config
        self._feeds_dir = feeds_dir
        self._only_sites = set(only_sites) if only_sites else None
        self._parser = Parser()
        # One first-seen tombstone store per run, shared across the
        # concurrent site tasks and saved once at the end (see
        # core/first_seen.py). Loaded here so a --site run still prunes
        # and preserves the rest of the fleet's entries.
        self._first_seen = FirstSeenStore.load(feeds_dir)

    def _select_sites(self) -> tuple[list[SiteConfig], list[str]]:
        """Return the sites to generate, honouring an optional name/feed_file filter.

        A site matches when its ``name`` or its ``feed_file`` stem equals one of
        the requested values, so both ``showrss`` and ``showrss.xml`` work.
        Returns the selection plus the names of any unmatched requests.
        """
        enabled = [site for site in self._config.sites if site.enabled]
        if not self._only_sites:
            return enabled, []

        requested = {s.strip() for s in self._only_sites if s and s.strip()}
        # Accept the feed_file with or without its .xml suffix.
        wanted = requested | {s.removesuffix(".xml") for s in requested}
        selected = [
            site
            for site in enabled
            if site.name in wanted or Path(site.feed_file).stem in wanted
        ]
        # Report only the values the user actually typed that matched nothing,
        # so `--site showrss.xml` is not flagged just because .xml was stripped.
        matched = {s.name for s in selected} | {Path(s.feed_file).stem for s in selected}
        unmatched = [r for r in sorted(requested) if r not in matched and r.removesuffix(".xml") not in matched]
        return selected, unmatched

    async def run(self) -> None:
        # Filter out disabled sites, then apply the optional single-site filter.
        enabled_sites, unmatched = self._select_sites()
        disabled_count = len(self._config.sites) - len([s for s in self._config.sites if s.enabled])

        if disabled_count > 0 and not self._only_sites:
            disabled_names = [site.name for site in self._config.sites if not site.enabled]
            logger.info(
                "engine.disabled_sites",
                disabled_count=disabled_count,
                disabled_sites=disabled_names,
            )

        if unmatched:
            logger.warning(
                "engine.site_filter_unmatched",
                requested=sorted(self._only_sites or ()),
                unmatched=unmatched,
            )

        if not enabled_sites:
            raise ValueError(
                "No enabled sites to generate"
                + (f" matching {sorted(self._only_sites)}" if self._only_sites else "")
            )

        logger.info(
            "engine.start",
            sites=len(enabled_sites),
            total_configured=len(self._config.sites),
            max_concurrent=MAX_CONCURRENT_SITES,
        )
        fetcher = Fetcher()
        by_name: dict[str, SiteResult] = {}
        try:
            results = await self._run_pass(enabled_sites, fetcher)

            failed = {r.site: r.detail for r in results if r.kind == "failed"}
            if failed:
                # A second, serial-ish pass for whatever failed. Most failures
                # are transient: the first pass runs up to MAX_CONCURRENT_SITES
                # sites at once behind one proxy, so a site can lose a race it
                # would win on its own. Sites that fail again are genuinely
                # unavailable, not unlucky.
                logger.info(
                    "engine.retry_pass",
                    retrying=len(failed),
                    sites=sorted(failed),
                    delay_s=RETRY_PASS_DELAY_SECONDS,
                )
                await anyio.sleep(RETRY_PASS_DELAY_SECONDS)
                failed_sites = [s for s in enabled_sites if s.name in failed]
                retry_results = await self._run_pass(failed_sites, fetcher)
                # Keep first-pass successes; overlay retry outcomes.
                by_name = {r.site: r for r in results}
                by_name.update({r.site: r for r in retry_results})
            else:
                by_name = {r.site: r for r in results}

            for site in enabled_sites:
                result = by_name.get(site.name)
                if result is None or result.kind == "ok":
                    continue
                if result.kind == "stale":
                    # The source is reachable and answered, it just has nothing
                    # recent. Removed too, but reported separately: this is not
                    # a generation failure and must not reach failed_feeds.txt.
                    self._drop_failed_feed(site, result.detail, event="site.feed_stale")
                    continue
                if not _source_is_gone(result.detail):
                    # Transient. Keep whatever the last good run published: a
                    # feed that is a few hours stale is worth far more to a
                    # reader than no feed at all, and deleting on a single bad
                    # run is how healthy sources disappear. Measured on a real
                    # run: six cinema malls all "timed out after 240s" in the
                    # same pass, and four established blogs were dropped for
                    # "failed to parse RSS XML" -- three of which serve valid
                    # RSS from a residential IP and were simply handed a bot
                    # challenge by the datacenter address. All seven came back
                    # an hour later. A 240s timeout is the definition of
                    # transient; deleting on it cannot be defended.
                    #
                    # The one thing that must still be dropped: a source that
                    # is dead *and* answers with a 5xx or a timeout would
                    # otherwise be kept forever, because the staleness check
                    # only runs on a successful generation. The feed we already
                    # hold is the only clock available -- CI checks out a fresh
                    # tree each run, so there is no cross-run state -- and if
                    # its newest item is older than the stale threshold, the
                    # source has nothing left to publish.
                    age = self._published_age_days(site)
                    if age is not None and age > STALE_FEED_MAX_AGE_DAYS:
                        self._drop_failed_feed(
                            site,
                            f"{result.detail[:160]}; last published item is {age} days old",
                            event="site.feed_stale",
                        )
                        continue
                    logger.warning(
                        "engine.transient_failure site=%s detail=%s keeping_previous",
                        site.name,
                        result.detail[:120],
                    )
                    continue
                self._drop_failed_feed(site, result.detail, event="site.error")
        finally:
            await fetcher.close()
            # Persist first-seen tombstones even when some sites failed:
            # the feeds that did publish recorded stamps the next run
            # needs. A save failure is logged, never fatal -- the
            # previous-feed lookup remains as the fallback.
            try:
                self._first_seen.save()
            except OSError as exc:
                logger.warning(
                    "engine.first_seen_save_failed", error=str(exc)[:160]
                )
            if by_name:
                self._log_run_summary(enabled_sites, by_name)
            logger.info("engine.done")

    async def _run_pass(
        self,
        sites: Sequence[SiteConfig],
        fetcher: Fetcher,
    ) -> list[SiteResult]:
        """Generate every site once, returning one result per site."""
        if not sites:
            return []

        ordered = list(sites)
        random.shuffle(ordered)

        semaphore = anyio.Semaphore(MAX_CONCURRENT_SITES)
        results: list[SiteResult] = []

        async with anyio.create_task_group() as tg:
            for idx, site in enumerate(ordered):
                # Stagger site starts a bit to avoid bursts. Concurrency
                # itself is capped by the semaphore.
                stagger_delay = idx * random.uniform(0.5, 1.5)
                tg.start_soon(
                    self._process_site_with_delay,
                    site,
                    fetcher,
                    stagger_delay,
                    semaphore,
                    results,
                )
        return results

    async def _process_site_with_delay(
        self,
        site: SiteConfig,
        fetcher: Fetcher,
        delay: float,
        semaphore: anyio.Semaphore,
        results: list[SiteResult],
    ) -> None:
        """Process a site after an initial delay; append its result."""
        if delay > 0:
            logger.info("site.stagger_wait", site=site.name, delay_s=round(delay, 2))
            await anyio.sleep(delay)
        result: SiteResult
        async with semaphore:
            with anyio.move_on_after(SITE_TIMEOUT_SECONDS) as cancel_scope:
                result = await self._process_site(site, fetcher)
            if cancel_scope.cancelled_caught:
                result = SiteResult(
                    site=site.name,
                    kind="failed",
                    detail=f"Site timed out after {SITE_TIMEOUT_SECONDS}s",
                )
                logger.warning(
                    "site.timeout",
                    site=site.name,
                    timeout_s=SITE_TIMEOUT_SECONDS,
                )
        results.append(result)

    async def _process_site(
        self, site: SiteConfig, fetcher: Fetcher
    ) -> SiteResult:
        """Generate one site's feed, failing over to its mirror if set.

        The caller owns the outcome: a failure here is not yet final, because
        ``run()`` retries failed sites once more before anything is removed.

        Mirror failover (``backup_site`` in config): the primary is the
        only active source. The backup -- a disabled config entry
        publishing the same catalog -- is fetched only when the primary
        is degraded, meaning any of:

        - extraction failed (fetch error, bot wall, unparseable page),
        - it produced no usable items, or fewer than ``min_items``,
        - its newest dated item is past the stale threshold, or
        - it is frozen: every item identity is already in the
          previously published feed and that feed's newest item is
          more than ``FAILOVER_FROZEN_DAYS`` old. Streaming listings
          carry no dates, so a frozen listing is otherwise
          indistinguishable from a quiet day; the backup is consulted
          only then, and only adopted if it actually has newer items.

        Items from either source carry identity GUIDs
        (core/item_identity.py), so the same title/episode does not
        reappear unread when the serving source flips. If both sources
        fail, the combined failure is returned and ``run()`` applies
        the usual keep-last-good / source-gone classification.
        """
        logger.info("site.start", site=site.name, url=site.url, method=site.method)
        backup = self._backup_site(site)
        namespace = site.name if backup is not None else None
        try:
            try:
                items = await self._collect_items(
                    site, fetcher, identity_namespace=namespace
                )
            except _StaleSource as stale:
                if backup is None:
                    return SiteResult(
                        site=site.name, kind="stale", detail=str(stale)
                    )
                return await self._failover(
                    site, backup, fetcher,
                    primary_error=str(stale), primary_stale=True,
                )
            except Exception as exc:
                if backup is None:
                    raise
                return await self._failover(
                    site, backup, fetcher,
                    primary_error=str(exc), primary_stale=False,
                )

            if backup is not None and self._is_frozen(site, items):
                adopted = await self._adopt_backup_if_newer(
                    site, backup, fetcher, primary_items=items
                )
                if adopted is not None:
                    return adopted
            return self._write_site_feed(
                site, items, source=site, backup=backup
            )
        except Exception as exc:
            logger.warning(
                "site.attempt_failed", site=site.name, error=str(exc)[:200]
            )
            return SiteResult(site=site.name, kind="failed", detail=str(exc))

    def _backup_site(self, site: SiteConfig) -> SiteConfig | None:
        if not site.backup_site:
            return None
        for candidate in self._config.sites:
            if candidate.name == site.backup_site:
                return candidate
        # load_config validates the pairing; a hand-built Config that
        # skips it gets a loud failure, not a silently unmirrored feed.
        raise ValueError(
            f"{site.name}: backup_site {site.backup_site!r} is not configured"
        )

    async def _failover(
        self,
        site: SiteConfig,
        backup: SiteConfig,
        fetcher: Fetcher,
        *,
        primary_error: str,
        primary_stale: bool,
    ) -> SiteResult:
        """Serve ``site``'s feed from its backup mirror."""
        logger.warning(
            "site.failover",
            site=site.name,
            primary=site.name,
            backup=backup.name,
            reason=primary_error[:200],
        )
        try:
            items = await self._collect_items(
                backup,
                fetcher,
                identity_namespace=site.name,
                previous_feed_file=site.feed_file,
            )
        except _StaleSource as stale:
            if primary_stale:
                # Both mirrors answered and both are quiet: the catalog
                # is dead, which is the stale outcome, not a failure.
                return SiteResult(
                    site=site.name,
                    kind="stale",
                    detail=(
                        f"primary {site.name}: {primary_error}; "
                        f"backup {backup.name}: {stale}"
                    ),
                )
            raise RuntimeError(
                f"primary {site.name} failed: {primary_error}; "
                f"backup {backup.name} is stale: {stale}"
            ) from stale
        except Exception as exc:
            raise RuntimeError(
                f"primary {site.name} failed: {primary_error}; "
                f"backup {backup.name} failed: {exc}"
            ) from exc
        return self._write_site_feed(site, items, source=backup, backup=backup)

    async def _adopt_backup_if_newer(
        self,
        site: SiteConfig,
        backup: SiteConfig,
        fetcher: Fetcher,
        *,
        primary_items: list[ParsedItem],
    ) -> SiteResult | None:
        """Frozen primary: adopt the backup only if it has new items.

        Returns ``None`` to keep the primary's (usable, merely frozen)
        listing -- including when the backup fails, because a frozen
        feed beats failing a feed that did generate.
        """
        previous_guids, _ = self._previous_feed_state(site)
        try:
            items = await self._collect_items(
                backup,
                fetcher,
                identity_namespace=site.name,
                previous_feed_file=site.feed_file,
            )
        except Exception as exc:
            logger.warning(
                "site.failover_check_failed",
                site=site.name,
                backup=backup.name,
                error=str(exc)[:200],
            )
            return None
        if not any(item.guid not in previous_guids for item in items):
            logger.info(
                "site.failover_checked",
                site=site.name,
                backup=backup.name,
                detail="backup has no newer items; keeping primary",
            )
            return None
        logger.warning(
            "site.failover",
            site=site.name,
            primary=site.name,
            backup=backup.name,
            reason=(
                f"primary frozen: no new items in "
                f"{FAILOVER_FROZEN_DAYS}+ days, backup has newer items"
            ),
        )
        return self._write_site_feed(site, items, source=backup, backup=backup)

    def _is_frozen(self, site: SiteConfig, items: list[ParsedItem]) -> bool:
        """Primary listing unchanged for ``FAILOVER_FROZEN_DAYS``+.

        Judged against the previously published feed: every current
        identity already there, and its newest pubDate (a first-seen
        stamp for streaming feeds) older than the threshold. No
        previous feed, or no dates in it, means no evidence -- not
        frozen.
        """
        previous_guids, newest = self._previous_feed_state(site)
        if not previous_guids or newest is None:
            return False
        if any(item.guid not in previous_guids for item in items):
            return False
        return (datetime.now(UTC) - newest).days >= FAILOVER_FROZEN_DAYS

    def _previous_feed_state(
        self, site: SiteConfig
    ) -> tuple[set[str], datetime | None]:
        """(item GUIDs, newest pubDate) of the published feed file."""
        rss_path = self._feeds_dir / site.feed_file
        try:
            root = ET.parse(rss_path).getroot()
        except (OSError, ET.ParseError):
            return set(), None
        channel = root.find("channel")
        if channel is None:
            return set(), None
        guids: set[str] = set()
        dates: list[datetime] = []
        for item in channel.findall("item"):
            guid = (item.findtext("guid") or "").strip()
            if guid:
                guids.add(guid)
            raw = item.findtext("pubDate")
            if raw:
                try:
                    parsed = parsedate_to_datetime(raw.strip())
                except (TypeError, ValueError):
                    continue
                if parsed is not None:
                    dates.append(
                        parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
                    )
        return guids, (max(dates) if dates else None)

    async def _collect_items(
        self,
        site: SiteConfig,
        fetcher: Fetcher,
        *,
        identity_namespace: str | None = None,
        previous_feed_file: str | None = None,
    ) -> list[ParsedItem]:
        """Extract and vet one source's items; raise on any degradation.

        ``identity_namespace`` (the primary site's name, for mirror
        feeds) stamps identity GUIDs and dedupes by them, so the same
        title listed twice by one mirror -- or served by either
        mirror -- is one item.
        """
        items = await self._extract_items(site, fetcher)
        items = self._drop_future_items(items, site)
        items = self._deduplicate_items(items)
        # Filter BEFORE truncating: filtered items used to occupy
        # max_items slots (and detail fetches) and then vanish,
        # shrinking the published feed below the cap for no reason.
        items = self._filter_items(items, site)
        if site.dedupe_variants:
            before = len(items)
            items = self._parser.dedupe_release_variants(items, site.name)
            if len(items) < before:
                logger.info(
                    "item.deduped_variants",
                    site=site.name,
                    dropped=before - len(items),
                    kept=len(items),
                )
        if not (site.detail_title_selector or site.detail_description_selector):
            # No detail pass will fill these in; they cannot publish.
            items = [item for item in items if item.title and item.link]
        if identity_namespace:
            items = self._apply_identity_guids(items, site, identity_namespace)
        if site.max_items:
            items = items[: site.max_items]

        if site.detail_title_selector or site.detail_description_selector:
            items = await self._enrich_items(site, items, fetcher)
            # Detail titles can newly match a filter; re-check.
            items = self._filter_items(items, site)

        items = [item for item in items if item.title and item.link]
        if identity_namespace:
            # Detail pages may have rewritten titles; identity follows
            # the final title, deduped again.
            items = self._apply_identity_guids(items, site, identity_namespace)
        if not items:
            raise ValueError("No items parsed from validated content")
        if site.min_items and len(items) < site.min_items:
            # A challenge page or a half-hydrated Next.js shell renders one
            # card instead of the listing. Publishing that would replace a
            # healthy feed with a single junk item; failing keeps the last
            # good copy (transient failures never drop a feed) -- or, for
            # a mirror feed, fails over to the backup.
            raise ValueError(
                f"Only {len(items)} items parsed; {site.min_items} required"
            )

        age = self._staleness_days(items)
        if age is not None and age > STALE_FEED_MAX_AGE_DAYS:
            newest = max(
                i.pub_date for i in items if i.pub_date  # type: ignore[type-var]
            )
            logger.info(
                "site.feed_stale",
                site=site.name,
                age_days=age,
                newest=newest.date().isoformat(),
                threshold_days=STALE_FEED_MAX_AGE_DAYS,
            )
            raise _StaleSource(
                f"Newest item is {age} days old "
                f"({newest.date().isoformat()}); threshold is "
                f"{STALE_FEED_MAX_AGE_DAYS} days"
            )
        items = self._retain_previous_items(
            site,
            items,
            feed_file=previous_feed_file or site.feed_file,
            identity_namespace=identity_namespace,
        )
        return items

    def _retain_previous_items(
        self,
        site: SiteConfig,
        items: list[ParsedItem],
        *,
        feed_file: str | None = None,
        identity_namespace: str | None = None,
    ) -> list[ParsedItem]:
        """Top a paged feed up to its cap from the previous publish.

        A ``pages > 1`` site whose pagination yields no distinct items
        in production (hydrahd-movies: neither ``/page/N/`` nor
        ``?page=N`` produced a new link across two publishes after
        PR #140, so it stayed at its 24-item first page against a
        cap of 72) would otherwise reset its window to one listing
        page every run -- the omission risk the widened cap exists
        to prevent. Retaining the previous publish's items that have
        since fallen off page 1 lets the window accumulate across
        publishes up to the cap instead. Fresh items keep listing
        order and win every duplicate (by link or GUID); retained
        items follow in published order with their enriched body,
        GUID and pubDate intact, so enrichment's idempotency guards
        leave them alone and readers see no reshuffle. Runs only
        after the fresh listing passed the min-items and staleness
        checks, so retention can never mask a stub or a dead source,
        and only below cap, so a site whose pagination works
        (fsonline at 72) is untouched. Mirror feeds retain too:
        ``feed_file`` is the primary's published feed (the backup's
        own file is never published) and duplicates are matched by
        identity GUID as well as link, since the same item's link
        differs by host.
        """
        if site.pages <= 1 or not site.max_items or len(items) >= site.max_items:
            return items
        rss_path = self._feeds_dir / (feed_file or site.feed_file)
        try:
            root = ET.parse(rss_path).getroot()
        except (OSError, ET.ParseError):
            return items
        channel = root.find("channel")
        if channel is None:
            return items
        seen_links = {item.link for item in items if item.link}
        seen_guids = {item.guid for item in items if item.guid}
        retained: list[ParsedItem] = []
        for element in channel.findall("item"):
            if len(items) + len(retained) >= site.max_items:
                break
            title = (element.findtext("title") or "").strip()
            link = (element.findtext("link") or "").strip()
            guid = (element.findtext("guid") or "").strip() or None
            if not title or not link:
                continue
            if link in seen_links or (guid and guid in seen_guids):
                continue
            identity = None
            if identity_namespace:
                # Mirror feeds: the same item's link differs by host,
                # so dedupe retained items by identity too (a legacy
                # link GUID in the previous publish must not resurrect
                # a duplicate of a fresh item). Keep the published
                # GUID when there is one; only fill a missing one.
                identity = identity_guid(
                    namespace=identity_namespace,
                    kind=site.resolved_kind,
                    title=title,
                    link=link,
                )
                if identity in seen_guids:
                    continue
                guid = guid or identity
            body = (
                element.findtext(
                    "{http://purl.org/rss/1.0/modules/content/}encoded"
                )
                or element.findtext("description")
                or None
            )
            pub_date = None
            raw_date = element.findtext("pubDate")
            if raw_date:
                try:
                    parsed = parsedate_to_datetime(raw_date.strip())
                except (TypeError, ValueError):
                    parsed = None
                if parsed is not None:
                    pub_date = (
                        parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
                    )
            retained.append(
                ParsedItem(
                    title=title,
                    link=link,
                    description=body,
                    pub_date=pub_date,
                    categories=[
                        category.text.strip()
                        for category in element.findall("category")
                        if category.text and category.text.strip()
                    ],
                    author=(
                        element.findtext(
                            "{http://purl.org/dc/elements/1.1/}creator"
                        )
                        or None
                    ),
                    guid=guid,
                )
            )
            seen_links.add(link)
            if guid:
                seen_guids.add(guid)
            if identity:
                seen_guids.add(identity)
        if retained:
            logger.info(
                "site.retained_previous",
                site=site.name,
                fresh=len(items),
                retained=len(retained),
                total=len(items) + len(retained),
                cap=site.max_items,
            )
            items = [*items, *retained]
        return items

    @staticmethod
    def _apply_identity_guids(
        items: list[ParsedItem], site: SiteConfig, namespace: str
    ) -> list[ParsedItem]:
        seen: set[str] = set()
        kept: list[ParsedItem] = []
        for item in items:
            item.guid = identity_guid(
                namespace=namespace,
                kind=site.resolved_kind,
                title=item.title,
                link=item.link,
            )
            if item.guid in seen:
                continue
            seen.add(item.guid)
            kept.append(item)
        return kept

    def _write_site_feed(
        self,
        site: SiteConfig,
        items: list[ParsedItem],
        *,
        source: SiteConfig,
        backup: SiteConfig | None,
    ) -> SiteResult:
        """Write ``site``'s feed from whichever source served it.

        Identity (title, feed file, category, profile) is always the
        primary's; item links and the channel link are the serving
        source's, so a failover feed clicks through to the mirror
        that actually has the title. The channel source marker lets
        feed-stats/health name the serving source.
        """
        output_path = self._feeds_dir / site.feed_file
        generate_rss(
            items,
            site_name=self._site_title(site),
            site_url=source.url,
            source_url=source.source_link(),
            category=site.category,
            output_path=output_path,
            content_modules=site.profile.content_modules,
            language=site.language,
            # Streaming/torrent items are dated by release/air date or
            # not at all; pubDate must mean "appeared in this feed".
            pub_date_policy=(
                "first-seen" if site.profile.first_seen_pubdate else "source"
            ),
            poster_width=site.profile.poster_width,
            # Article feeds carry the previous enriched body forward
            # (body cache); streaming bodies are rebuilt by the TMDb
            # enricher's own idempotency guards and must not freeze.
            # Generation and enrichment must agree on the mode:
            # with a proxy configured, excerpt flips to article in
            # both, so stamps/carried bodies exist and enrichment
            # fetches only new items instead of all of them.
            body_mode=(
                effective_body_mode(
                    site.profile.body,
                    proxy_configured=bool(
                        os.environ.get("RSS_GENERATOR_PROXY_URL", "").strip()
                    ),
                )
                if site.profile.enrich_mode == "article"
                else None
            ),
            first_seen=self._first_seen,
            source_marker=(
                {
                    "site": source.name,
                    "role": "backup" if source is backup else "primary",
                    "primary": site.name,
                    "backup": backup.name,
                }
                if backup is not None
                else None
            ),
        )
        self._remove_legacy_sidecar_outputs(output_path)
        failover = backup is not None and source is backup
        logger.info(
            "site.done",
            site=site.name,
            items=len(items),
            source=source.name,
            failover=failover,
        )
        return SiteResult(
            site=site.name, kind="ok", source=source.name, failover=failover
        )

    def _published_age_days(self, site: SiteConfig) -> int | None:
        """Age of the newest item in the feed file we already published.

        The safety valve for a source that is dead *and* answers with a 5xx or a
        timeout: the transient rule would otherwise keep it forever, because the
        staleness check only runs on a successful generation. Reads the file
        rather than any run history, because there is no run history to read --
        CI checks out a fresh tree, so the published file is the only record
        that survives between deployments.

        ``None`` when the file is missing, unparseable, or carries no dates.
        The streaming and cinema feeds have no ``pubDate`` at all, and "no date"
        must never read as "infinitely old".
        """
        rss_path = self._feeds_dir / site.feed_file
        if not rss_path.is_file():
            return None
        try:
            root = ET.parse(rss_path).getroot()
        except (ET.ParseError, OSError):
            return None
        channel = root.find("channel")
        if channel is None:
            return None
        dates: list[datetime] = []
        for item in channel.findall("item"):
            raw = item.findtext("pubDate")
            if not raw:
                continue
            try:
                dt = parsedate_to_datetime(raw.strip())
            except (TypeError, ValueError):
                continue
            if dt is not None:
                dates.append(dt if dt.tzinfo else dt.replace(tzinfo=UTC))
        if not dates:
            return None
        return (datetime.now(UTC) - max(dates)).days

    @staticmethod
    def _staleness_days(items: Sequence[ParsedItem]) -> int | None:
        """Age in days of the newest dated item, or ``None`` if none are dated.

        ``None`` is the important case: the streaming and cinema feeds carry no
        ``pubDate`` at all, and treating "no date" as "infinitely old" would
        delete every one of them.
        """
        dated = [i.pub_date for i in items if i.pub_date is not None]
        if not dated:
            return None
        newest = max(dated)
        if newest.tzinfo is None:
            newest = newest.replace(tzinfo=UTC)
        return (datetime.now(UTC) - newest).days

    async def _extract_items(self, site: SiteConfig, fetcher: Fetcher) -> list[ParsedItem]:
        # Native RSS/Atom feeds (e.g. Reddit .rss) skip HTML/XPath scraping entirely.
        if site.method == "rss":
            errors: list[str] = []
            # Resolve the API key once (same pattern as _extract_json_items).
            rss_api_key = ""
            if site.api_key_env:
                rss_api_key = os.environ.get(site.api_key_env) or ""
            for raw_url in [site.url, *site.fallback_urls]:
                # Inject the auth token at request time; never store it in the
                # config URL or any committed file.
                if rss_api_key:
                    param = site.api_key_param
                    extra = {param: rss_api_key}
                    url = f"{raw_url}{'?' if '?' not in raw_url else '&'}{urlencode(extra)}"
                else:
                    url = raw_url
                parsed: list[ParsedItem] | None = None

                def _validate_rss(result) -> None:
                    nonlocal parsed
                    items = self._parser.parse_rss_items(result.content)
                    if not items:
                        raise ValueError("no items in native RSS")
                    parsed = items

                try:
                    await fetcher.fetch(url, method="http", validator=_validate_rss)
                    if parsed:
                        if site.merge_listing_urls:
                            parsed = await self._merge_listing_items(
                                site, fetcher, parsed
                            )
                        return parsed
                except Exception as exc:
                    # Log the *keyless* URL so the token never appears in logs.
                    logger.warning("site.rss_fetch_failed", site=site.name, url=raw_url, error=str(exc))
                    errors.append(f"native RSS fetch failed ({raw_url}): {exc}")
            raise RuntimeError("; ".join(errors))

        # JSON API feeds (e.g. TMDB API, TVmaze) parse JSON directly
        if site.json_item_path or site.json_parser:
            return await self._extract_json_items(site, fetcher)

        errors: list[str] = []

        try:
            return await self._extract_html_items(site, fetcher)
        except Exception as exc:
            logger.warning("site.html_parse_failed", site=site.name, error=str(exc))
            errors.append(f"HTML scrape failed: {exc}")

        rss_urls = self._candidate_rss_urls(site)
        if rss_urls:
            try:
                result = await self._fetch_candidate_urls(
                    site,
                    rss_urls,
                    fetcher,
                    source_name="RSS",
                    require_listing_markers=False,
                )
                items = self._parser.parse_rss_items(result.content)
                if items:
                    return items
                raise ValueError("No items parsed from native RSS")
            except Exception as exc:
                logger.warning("site.rss_fallback_failed", site=site.name, error=str(exc))
                errors.append(f"Native RSS failed: {exc}")

        wordpress_urls = self._candidate_wordpress_urls(site)
        if wordpress_urls:
            try:
                result = await self._fetch_candidate_urls(
                    site,
                    wordpress_urls,
                    fetcher,
                    source_name="WordPress API",
                    require_listing_markers=False,
                )
                items = self._parser.parse_wordpress_posts(result.content)
                if items:
                    return items
                raise ValueError("No posts parsed from WordPress API")
            except Exception as exc:
                logger.warning("site.wordpress_fallback_failed", site=site.name, error=str(exc))
                errors.append(f"WordPress API failed: {exc}")

        raise RuntimeError("; ".join(errors))

    async def _merge_listing_items(
        self, site: SiteConfig, fetcher: Fetcher, items: list[ParsedItem]
    ) -> list[ParsedItem]:
        """Merge archive-listing items into a native-RSS feed's items.

        The publisher's feed excludes a category its archive page lists
        (see SiteConfig.merge_listing_urls). Every merge URL and page
        is fetched; ANY failure raises (PreDB-section semantics):
        publishing the feed alone would silently drop the category,
        then re-add it unread when the archive recovers, while
        keep-last-good preserves the whole previous copy. Dedupe is by
        link in _collect_items, and GUID = link, so an item present in
        both sources keeps the identity it already had. The merged
        list is date-sorted (undated last, stable) so the max_items
        cap truncates the oldest, not whichever source came second.
        """
        merged = list(items)
        for base_url in site.merge_listing_urls:
            base = base_url.rstrip("/")
            for page_num in range(1, site.merge_listing_pages + 1):
                page_url = base_url if page_num == 1 else f"{base}/page/{page_num}/"
                result = await fetcher.fetch(page_url, method="http")
                page_items = self._parser.parse_items(
                    result.content,
                    item_selector=site.item_selector,
                    title_selector=site.title_selector,
                    link_selector=site.link_selector,
                    description_selector=site.description_selector,
                    date_selector=site.date_selector,
                    allow_empty_title=site.allow_empty_title,
                    title_transform=site.title_transform,
                    category_selector=site.category_selector,
                )
                if not page_items:
                    raise RuntimeError(
                        f"merge listing {page_url} parsed no items for "
                        f"{site.name}; refusing to publish without it"
                    )
                # Relative links resolve against the listing page; the
                # feed items carry absolute links and dedupe/GUIDs are
                # link identity, so both spellings must match.
                for item in page_items:
                    item.link = urljoin(page_url, item.link)
                    if item.pub_date is None:
                        # Edition titles carry their date ("..., 22
                        # decembrie 2026"); an undated merged item
                        # would sort last and fall off the cap.
                        match = re.search(
                            r"\d{1,2}\s+\w+\s+\d{4}", item.title
                        )
                        if match:
                            item.pub_date = self._parser._try_parse_date(
                                match.group(0)
                            )
                merged.extend(page_items)
                logger.info(
                    "site.merge_listing_fetched",
                    site=site.name,
                    url=page_url,
                    items=len(page_items),
                )
        # Feed dates arrive tz-aware, listing dates naive; normalize
        # so downstream max()/comparisons never mix the two.
        for item in merged:
            if item.pub_date is not None and item.pub_date.tzinfo is None:
                item.pub_date = item.pub_date.replace(tzinfo=UTC)

        def _sort_key(item: ParsedItem) -> datetime:
            if item.pub_date is None:
                return datetime.min.replace(tzinfo=UTC)
            if item.pub_date.tzinfo is None:
                return item.pub_date.replace(tzinfo=UTC)
            return item.pub_date

        merged.sort(key=_sort_key, reverse=True)
        return merged

    async def _extract_predb_items(self, site: SiteConfig, fetcher: Fetcher) -> list[ParsedItem]:
        """Extract items from the PreDB.net API, one call per section.

        Unlike the fallback semantics elsewhere, `url` + `fallback_urls`
        are the section queries (X265 movies, TV-X264, TV-HD) and ALL of
        them are fetched and merged -- 3 calls per hourly run, far under
        the API's 30/60s limit. ANY section failing raises: publishing
        the surviving sections would silently truncate the feed (every
        TV item vanishes, then reappears unread when the section
        recovers), while keep-last-good preserves the whole previous
        copy and the retry pass / next run heals a transient failure.
        A permanently dead section surfaces in the health issue instead
        of quietly shrinking the feed.
        """
        collected: list[ParsedItem] = []
        errors: list[str] = []
        for url in [site.url, *site.fallback_urls]:
            try:
                result = await fetcher.fetch(
                    url,
                    method="http",
                    allow_playwright=False,
                    user_agent=(
                        "rss-generator/1.0 "
                        "(+https://github.com/ibaciu6/rss-generator)"
                    ),
                )
                collected.extend(self._parser.parse_predb(result.content))
            except Exception as exc:
                logger.warning("site.predb_section_failed", site=site.name,
                               url=url, error=str(exc))
                errors.append(f"PreDB section failed ({url}): {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))
        if not collected:
            raise RuntimeError("No items from PreDB API")
        return self._parser.curate_predb_items(
            collected, cap=site.max_items or 25, kind=site.kind
        )

    async def _extract_json_items(self, site: SiteConfig, fetcher: Fetcher) -> list[ParsedItem]:
        """Extract items from a JSON API feed."""
        if not site.json_item_path and not site.json_parser:
            return []
        if site.json_parser == "predb":
            return await self._extract_predb_items(site, fetcher)

        errors: list[str] = []
        for raw_url in [site.url, *site.fallback_urls]:
            # site.url is the *fetch* URL, but it is also a committed config URL
            # that must never carry an api_key (gitleaks). When a JSON feed's API
            # needs a key, inject it here -- at request time only, from the env
            # var named by site.api_key_env. The public Source link is a separate
            # field (site.source_url / site.source_link()), never the fetch URL.
            if site.api_key_env:
                api_key = os.environ.get(site.api_key_env) or ""
                if api_key:
                    param = site.api_key_param
                    extra = {param: api_key}
                    url = f"{raw_url}{'?' if '?' not in raw_url else '&'}{urlencode(extra)}"
                else:
                    url = raw_url
            else:
                url = raw_url
            try:
                result = await fetcher.fetch(
                    url,
                    method="http",
                    validator=lambda result, s=site: self._validate_fetch_result(
                        s, result.url, result.content, require_listing_markers=False
                    ),
                )
                if site.json_parser == "tvmaze_schedule":
                    items = self._parser.parse_tvmaze_schedule(result.content)
                elif site.json_parser == "ical":
                    items = self._parser.parse_ical(result.content)
                else:
                    items = self._parser.parse_tmdb_json(
                        result.content,
                        item_path=site.json_item_path or "results",
                        title_field=site.json_title_field or "title",
                        link_field=site.json_link_field or "id",
                        poster_field=site.json_poster_field or "poster_path",
                        date_field=site.json_date_field or "release_date",
                        name_field=site.json_name_field or "name",
                        air_date_field=site.json_air_date_field or "first_air_date",
                        link_base=site.json_link_base or "https://www.themoviedb.org",
                    )
                if items:
                    return items
                raise ValueError("No items parsed from JSON API")
            except Exception as exc:
                # Log/bubble the *keyless* URL; the fetcher's own message may
                # contain the injected key, which the logger masks.
                logger.warning("site.json_fallback_failed", site=site.name, error=str(exc))
                errors.append(f"JSON API failed ({raw_url}): {exc}")
        
        raise RuntimeError("; ".join(errors))

    async def _extract_html_items(self, site: SiteConfig, fetcher: Fetcher) -> list[ParsedItem]:
        """One Fetcher chain call per URL, count-aware acceptance.

        The Fetcher already tries http -> cloudscraper -> Playwright
        behind the preferred method, so looping methods x marker modes
        x URLs here ran the whole chain up to 3x per URL. Acceptance is
        count-aware: a listing that parses below ``min_items`` (an SSR
        page degrading to a few cards) falls through to the next URL
        and then to the RSS/WordPress fallbacks, instead of publishing
        the stub or failing straight to keep-last-good. Listing markers
        are advisory once items parse -- blocked/challenge markers and
        host rules still reject inside the validator.
        """
        method = site.profile.fetch_method
        errors: list[str] = []
        best: list[ParsedItem] = []
        for url in [site.url, *site.fallback_urls]:
            try:
                result = await fetcher.fetch(
                    url,
                    method=method,
                    validator=lambda result, s=site: self._validate_fetch_result(
                        s, result.url, result.content,
                        require_listing_markers=False,
                    ),
                    playwright_wait_selector=site.playwright_wait_selector,
                    playwright_scroll_to=site.playwright_scroll_to,
                    playwright_wait_until=site.playwright_wait_until,
                )
            except Exception as exc:
                logger.warning(
                    "site.html_fetch_failed", site=site.name, url=url,
                    method=method, error=str(exc),
                )
                errors.append(f"{url}: {exc}")
                continue
            items = self._parser.parse_items(
                result.content,
                item_selector=site.item_selector,
                title_selector=site.title_selector,
                link_selector=site.link_selector,
                description_selector=site.description_selector,
                date_selector=site.date_selector,
                allow_empty_title=site.allow_empty_title,
                title_transform=site.title_transform,
                category_selector=site.category_selector,
            )
            if len(items) > len(best):
                best = items
            if items and len(items) >= site.min_items:
                if self._listing_marker_groups(site) and not self._markers_match(
                    site, result.content
                ):
                    logger.warning(
                        "site.listing_relaxed_markers",
                        site=site.name,
                        method=method,
                        note="accepted HTML after skipping listing marker checks (blocked/challenge rules still apply)",
                    )
                if site.pages > 1:
                    items = await self._fetch_extra_pages(
                        site, fetcher, method, False, items,
                    )
                return items
            errors.append(
                f"{url}: only {len(items)} items parsed"
                + (f"; {site.min_items} required" if site.min_items else "")
            )
        raise RuntimeError(
            f"All HTML methods failed for {site.name}: {'; '.join(errors)}"
        )

    def _markers_match(self, site: SiteConfig, content: str) -> bool:
        groups = self._listing_marker_groups(site)
        if not groups:
            return True
        lowered = content.lower()
        return any(
            all(str(marker).lower() in lowered for marker in group)
            for group in groups
        )

    @staticmethod
    def _page_url_candidates(base: str, page_num: int) -> list[str]:
        """Pagination URL shapes for page ``page_num`` of ``base``.

        Path form first (WordPress), query form second. A base that
        already carries a query string gets ``&page=`` appended.
        """
        separator = "&" if "?" in base else "?"
        return [
            f"{base}/page/{page_num}/",
            f"{base}{separator}page={page_num}",
        ]

    async def _fetch_extra_pages(
        self,
        site: SiteConfig,
        fetcher: Fetcher,
        method: str,
        require_markers: bool,
        items: list[ParsedItem],
    ) -> list[ParsedItem]:
        """Fetch pages 2..N and append their distinct items.

        Two pagination shapes are tried per page, in order: the
        WordPress path form (``{base}/page/{n}/``, fsonline) and the
        query form (``{base}?page={n}``, FMovies-style listings such
        as hydrahd). A candidate only counts when it yields items
        whose links were not already seen: a wrong pattern typically
        redirects back to page 1 or 404s, and accepting its duplicate
        items silently degraded hydrahd-movies to its 24-item first
        page in every publish after the cap was widened to 72
        (2026-12-23 health check) -- the duplicates were deduped
        downstream and nothing logged the loss. The winning shape is
        tried first for the next page, and a page where no shape
        yields a new item logs a warning naming every URL tried, so
        the degradation is visible in the run log instead of only in
        the published item count.
        """
        base = site.url.rstrip("/")
        seen_links = {item.link for item in items if item.link}
        preferred = 0
        for page_num in range(2, site.pages + 1):
            candidates = self._page_url_candidates(base, page_num)
            ordered = candidates[preferred:] + candidates[:preferred]
            tried: list[str] = []
            accepted = False
            for page_url in ordered:
                tried.append(page_url)
                try:
                    result = await fetcher.fetch(
                        page_url,
                        method=method,
                        playwright_wait_selector=site.playwright_wait_selector,
                        playwright_scroll_to=site.playwright_scroll_to,
                    )
                    page_items = self._parser.parse_items(
                        result.content,
                        item_selector=site.item_selector,
                        title_selector=site.title_selector,
                        link_selector=site.link_selector,
                        description_selector=site.description_selector,
                        date_selector=site.date_selector,
                        allow_empty_title=site.allow_empty_title,
                        title_transform=site.title_transform,
                        category_selector=site.category_selector,
                    )
                except Exception as exc:
                    logger.warning(
                        "site.page_fetch_failed",
                        site=site.name,
                        page=page_num,
                        url=page_url,
                        error=str(exc),
                    )
                    continue
                new_items = []
                for item in page_items:
                    if item.link and item.link not in seen_links:
                        seen_links.add(item.link)
                        new_items.append(item)
                if not new_items:
                    logger.warning(
                        "site.page_no_new_items",
                        site=site.name,
                        page=page_num,
                        url=page_url,
                        final_url=result.url,
                        parsed=len(page_items),
                    )
                    continue
                items.extend(new_items)
                preferred = candidates.index(page_url)
                accepted = True
                logger.info(
                    "site.page_fetched",
                    site=site.name,
                    page=page_num,
                    url=page_url,
                    items=len(new_items),
                )
                break
            if not accepted:
                logger.warning(
                    "site.pages_degraded",
                    site=site.name,
                    page=page_num,
                    tried=tried,
                    total_items=len(items),
                    note="extra page yielded no distinct items; "
                    "feed window is one listing page",
                )
        logger.info(
            "site.pages_done",
            site=site.name,
            pages=site.pages,
            total_items=len(items),
        )
        return items

    async def _fetch_candidate_urls(
        self,
        site: SiteConfig,
        urls: list[str],
        fetcher: Fetcher,
        source_name: str,
        method: str | None = None,
        *,
        require_listing_markers: bool = True,
    ):
        last_error: Exception | None = None
        fetch_method = method or site.profile.fetch_method
        for url in urls:
            try:
                return await fetcher.fetch(
                    url,
                    method=fetch_method,
                    validator=lambda result, s=site, r=require_listing_markers: self._validate_fetch_result(
                        s,
                        result.url,
                        result.content,
                        require_listing_markers=r,
                    ),
                    playwright_wait_selector=site.playwright_wait_selector,
                    playwright_scroll_to=site.playwright_scroll_to,
                    playwright_wait_until=site.playwright_wait_until,
                )
            except Exception as exc:
                logger.warning(
                    "site.fetch_candidate_failed",
                    site=site.name,
                    source=source_name,
                    method=fetch_method,
                    url=url,
                    error=str(exc),
                )
                last_error = exc

        if last_error is None:
            raise RuntimeError(f"No {source_name} candidates were configured for {site.name}")
        raise RuntimeError(
            f"All {source_name} candidates failed for {site.name} via {fetch_method}: {last_error}"
        ) from last_error

    @staticmethod
    def _listing_marker_groups(site: SiteConfig) -> tuple[tuple[str, ...], ...]:
        if site.required_content_marker_groups:
            return site.required_content_marker_groups
        if site.required_content_markers:
            return (tuple(site.required_content_markers),)
        return ()

    def _validate_fetch_result(
        self,
        site: SiteConfig,
        final_url: str,
        content: str,
        *,
        require_listing_markers: bool = True,
    ) -> None:
        host = urlparse(final_url).netloc.lower()
        blocked_hosts = {host_name.lower() for host_name in site.blocked_final_hosts}
        allowed_hosts = {host_name.lower() for host_name in site.allowed_final_hosts}

        if blocked_hosts and host in blocked_hosts:
            raise ValueError(f"Blocked final host {host}")
        if allowed_hosts and host not in allowed_hosts:
            raise ValueError(f"Unexpected final host {host}")

        lowered = content.lower()
        if require_listing_markers:
            groups = self._listing_marker_groups(site)
            if groups:
                matched = any(
                    all(str(marker).lower() in lowered for marker in group) for group in groups
                )
                if not matched:
                    raise ValueError(
                        "Required content marker groups: no group matched "
                        f"(tried {len(groups)} group(s))"
                    )
        markers = [*GENERIC_BLOCKED_CONTENT_MARKERS, *site.blocked_content_markers]
        for marker in markers:
            if marker.lower() in lowered:
                raise ValueError(f"Blocked content marker detected: {marker}")

    async def _enrich_items(
        self,
        site: SiteConfig,
        items: list[ParsedItem],
        fetcher: Fetcher,
    ) -> list[ParsedItem]:
        enriched_items: list[ParsedItem] = []
        detail_method = site.detail_method or site.profile.fetch_method

        for item in items:
            title = item.title
            description = item.description

            if title and (description or not site.detail_description_selector):
                enriched_items.append(item)
                continue

            try:
                detail = await fetcher.fetch(
                    item.link,
                    method=detail_method,
                    validator=lambda result, s=site: self._validate_fetch_result(
                        s,
                        result.url,
                        result.content,
                        require_listing_markers=False,
                    ),
                )

                if not title and site.detail_title_selector:
                    title = self._parser.extract_first(detail.content, site.detail_title_selector) or title
                if site.detail_description_selector:
                    description = (
                        self._parser.extract_first(detail.content, site.detail_description_selector)
                        or description
                    )
                # Random delay between detail fetches to avoid rate limiting (1-4s)
                await anyio.sleep(random.uniform(1.0, 4.0))
            except Exception as exc:
                logger.warning(
                    "site.detail_enrichment_failed",
                    site=site.name,
                    link=item.link,
                    error=str(exc),
                )

            # replace(), not a rebuilt ParsedItem: rebuilding silently
            # dropped author/categories when those fields were added,
            # and would drop the next field the same way.
            enriched_items.append(
                replace(item, title=title, description=description)
            )

        return enriched_items

    def _drop_failed_feed(
        self, site: SiteConfig, error_message: str, event: str = "site.error"
    ) -> None:
        """Delete a site feed that should not be published.

        Two reasons reach here. A site that could not be generated at all, once
        the retry pass is exhausted. Or a site that answered but whose newest
        item is older than ``STALE_FEED_MAX_AGE_DAYS`` -- the source is gone
        quiet, and a feed of last month's news is worse than no feed.

        Either way the file is deleted rather than replaced: no stale items from
        the last deployment (there is no restore path) and no placeholder.
        ``generate_index.py`` skips feeds with no file, so the site drops out of
        ``feeds.opml`` and shows as "Not available" on the index.

        The caller's ``event`` keeps the two causes distinguishable in the logs.
        """
        rss_path = self._feeds_dir / site.feed_file
        removed = False
        if rss_path.exists():
            rss_path.unlink()
            removed = True
        self._remove_legacy_sidecar_outputs(rss_path)
        log = logger.error if event == "site.error" else logger.info
        # The reason MUST land in a field named "error" for site.error: the CI
        # step that builds logs/failed_feeds.txt reads payload["error"], and
        # renaming the field silently turned the report into "<site>: None".
        detail_field = "error" if event == "site.error" else "reason"
        log(
            event,
            site=site.name,
            feed=str(rss_path),
            existed=removed,
            **{detail_field: error_message[:200]},
        )

    def _remove_legacy_sidecar_outputs(self, rss_path: Path) -> None:
        atom_path = rss_path.with_suffix(".atom.xml")
        if atom_path.exists():
            atom_path.unlink()
            logger.info("site.output_removed", path=str(atom_path))

    def _log_run_summary(
        self,
        enabled_sites: Sequence[SiteConfig],
        by_name: dict[str, SiteResult],
    ) -> None:
        total = len(enabled_sites)
        generated = sum(1 for s in enabled_sites if by_name.get(s.name, SiteResult(s.name, "ok")).kind == "ok")
        kept_previous = []
        dropped_stale = []
        failed_gone = []
        failovers = [
            f"{s.name}<-{by_name[s.name].source}"
            for s in enabled_sites
            if by_name.get(s.name) is not None and by_name[s.name].failover
        ]
        for site in enabled_sites:
            result = by_name.get(site.name)
            if result is None or result.kind == "ok":
                continue
            if result.kind == "stale":
                dropped_stale.append(site.name)
                continue
            age = self._published_age_days(site)
            if age is not None and age > STALE_FEED_MAX_AGE_DAYS:
                dropped_stale.append(site.name)
            elif _source_is_gone(result.detail):
                failed_gone.append(site.name)
            else:
                kept_previous.append(site.name)

        summary = (
            f"Scraped {generated}/{total} feeds (kept_previous={len(kept_previous)}, "
            f"dropped_stale={len(dropped_stale)}, source_gone={len(failed_gone)}, "
            f"failovers={len(failovers)})"
        )
        print(summary)
        logger.info(
            "engine.summary",
            scraped=generated,
            total=total,
            kept_previous=len(kept_previous),
            dropped_stale=len(dropped_stale),
            source_gone=len(failed_gone),
            failovers=len(failovers),
        )
        if failovers:
            logger.info("engine.summary.failovers", sites=sorted(failovers))
        if kept_previous:
            logger.info("engine.summary.kept_previous", sites=sorted(kept_previous))
        if dropped_stale:
            logger.info("engine.summary.dropped_stale", sites=sorted(dropped_stale))
        if failed_gone:
            logger.info("engine.summary.source_gone", sites=sorted(failed_gone))

    def _drop_future_items(self, items: list[ParsedItem], site: SiteConfig) -> list[ParsedItem]:
        """Drop items dated after today for sites that opt in.

        TVmaze's followed-shows iCal lists upcoming episodes newest-first, so a
        future airing otherwise occupies one of the ``max_items`` slots and an
        already-aired episode falls out of the feed. Run before dedup and
        truncation so the budget is spent on items that have actually aired.
        Undated items are kept: there is no evidence they are in the future.
        """
        if not site.exclude_future_items:
            return items
        today = datetime.now(UTC).date()
        kept: list[ParsedItem] = []
        dropped = 0
        for item in items:
            published = item.pub_date
            if published is not None:
                if isinstance(published, datetime):
                    if published.tzinfo is not None:
                        published = published.astimezone(UTC)
                    published_date: date = published.date()
                else:
                    # An all-day iCal DTSTART arrives as a bare date object.
                    published_date = published
                if published_date > today:
                    dropped += 1
                    continue
            kept.append(item)
        if dropped:
            logger.info(
                "item.filtered.future_date",
                site=site.name,
                dropped=dropped,
                today=today.isoformat(),
            )
        return kept

    def _deduplicate_items(self, items: list[ParsedItem]) -> list[ParsedItem]:
        seen_links: set[str] = set()
        deduplicated: list[ParsedItem] = []
        for item in items:
            if item.link in seen_links:
                continue
            seen_links.add(item.link)
            deduplicated.append(item)
        return deduplicated

    def _filter_items(self, items: list[ParsedItem], site: SiteConfig) -> list[ParsedItem]:
        """Filter out low-quality items before feed generation.

        Applied at scrape time (before TMDb enrichment). Covers:
        - "Coming soon" titles (generic)
        - Site-specific title filter patterns (e.g. erotic keywords)
        """
        filtered: list[ParsedItem] = []
        for item in items:
            if self._is_item_filtered(item, site):
                continue
            filtered.append(item)
        return filtered

    def _is_item_filtered(self, item: ParsedItem, site: SiteConfig) -> bool:
        if item.title and "coming soon" in item.title.lower():
            logger.info("item.filtered.coming_soon", title=item.title, site=site.name)
            return True

        for pattern in site.title_filter_patterns:
            if item.title and re.search(pattern, item.title):
                logger.info(
                    "item.filtered.title_pattern",
                    title=item.title,
                    site=site.name,
                    pattern=pattern,
                )
                return True
            if item.link and re.search(pattern, item.link):
                logger.info(
                    "item.filtered.link_pattern",
                    link=item.link,
                    site=site.name,
                    pattern=pattern,
                )
                return True

        if site.blocked_categories and item.categories:
            for cat in item.categories:
                if cat in site.blocked_categories:
                    logger.info(
                        "item.filtered.category",
                        category=cat,
                        title=item.title,
                        site=site.name,
                    )
                    return True

        return False

    @staticmethod
    def _site_title(site: SiteConfig) -> str:
        return site.display_name or site.name

    @staticmethod
    def _candidate_fetch_methods(site: SiteConfig) -> list[str]:
        # The resolved fetch profile decides the preference: an SSR
        # listing (fetch: ssr) tries http first, and Playwright stays
        # in the order as the fallback -- a chain, not a hard switch.
        methods: list[str] = []
        seen: set[str] = set()
        for method in (site.profile.fetch_method, *FETCH_METHOD_ORDER):
            if method in seen:
                continue
            seen.add(method)
            methods.append(method)
        return methods

    @staticmethod
    def _candidate_rss_urls(site: SiteConfig) -> list[str]:
        """
        Candidate native RSS URLs to try when HTML scraping fails.

        Many WordPress themes publish a per-archive feed at ``<listing>/feed/``
        (e.g. ``xfilme.ro/filme/feed/`` returns 10 movie posts while the root
        ``/feed/`` is empty). Try those listing-local feeds first, then fall
        back to ``<root>/feed/``.
        """
        candidates: list[str] = []
        seen: set[str] = set()

        for raw_url in [site.url, *site.fallback_urls]:
            parsed = urlparse(raw_url)
            if not parsed.scheme or not parsed.netloc:
                continue
            path = parsed.path or "/"
            if not path.endswith("/"):
                path = path + "/"
            listing_feed = f"{parsed.scheme}://{parsed.netloc}{path}feed/"
            if listing_feed not in seen:
                seen.add(listing_feed)
                candidates.append(listing_feed)

        for root_url in GenerationEngine._root_urls(site):
            root_feed = urljoin(root_url, "feed/")
            if root_feed not in seen:
                seen.add(root_feed)
                candidates.append(root_feed)

        return candidates

    @staticmethod
    def _candidate_wordpress_urls(site: SiteConfig) -> list[str]:
        limit = site.max_items or 25
        return [
            urljoin(root_url, f"wp-json/wp/v2/posts?per_page={limit}&_embed=1")
            for root_url in GenerationEngine._root_urls(site)
        ]

    @staticmethod
    def _root_urls(site: SiteConfig) -> list[str]:
        roots: list[str] = []
        seen: set[str] = set()
        for raw_url in [site.url, *site.fallback_urls]:
            parsed = urlparse(raw_url)
            if not parsed.scheme or not parsed.netloc:
                continue
            root_url = f"{parsed.scheme}://{parsed.netloc}/"
            if root_url in seen:
                continue
            seen.add(root_url)
            roots.append(root_url)
        return roots
