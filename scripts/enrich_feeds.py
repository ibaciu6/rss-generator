#!/usr/bin/env python3
"""Enrich feed items with posters, years, IMDb links, full article content, and more.

Dispatch is by each site's resolved profile (core/profiles.py):
streaming profiles get TMDb posters/years/IMDb/trailer/EpGuides,
article profiles get full article bodies with ad removal, and a
per-site ``enhance_mode: none`` profile override leaves a feed alone.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from core import tmdb
from core.config import effective_body_mode, load_config, resolve_feed_files
from core.feed import feed_xml_error
from core.feed_quality import feed_stats_xml, write_feed_stats
from core.logging_utils import get_logger
from scripts.enrichers.article_enricher import (
    ArticleEnrichConfig,
    ArticleFetcher,
    enrich_article_feed,
)
from scripts.enrichers.streaming_enricher import _feed_kinds, resolve_epguides_misses
from scripts.enrichers.streaming_enricher import process_feed as process_streaming_feed

FEEDS_DIR = Path(__file__).resolve().parent.parent / "feeds"
REPO_ROOT = Path(__file__).resolve().parent.parent

logger = get_logger(__name__)

# Enrichment modes come from the resolved profile (core/profiles.py):
# streaming / article / none. A feed file with no config entry (an
# orphan left in feeds/) keeps the historical streaming treatment.
ORPHAN_MODE = "streaming"


def _base_url(url: str) -> str:
    """Return the scheme-less host of a site URL (for resolving relative links)."""
    if not url:
        return ""
    parts = urlsplit(url)
    return parts.netloc or parts.path.split("/")[0]


def _proxy_url() -> str:
    """The configured article-fetch proxy, or "" when there is none.

    The generate step has read `RSS_GENERATOR_PROXY_URL` since the fetcher was
    written; article enrichment did not, so setting the secret only fixed half
    the pipeline. The symptom was visible in a production run: hackread serves
    its feed over the bare host with a 200 and 403s its article pages from a
    datacenter address, so the feed generated and every item came back as the
    site's own excerpt, with nothing saying the address was the problem.
    """
    return (os.environ.get("RSS_GENERATOR_PROXY_URL") or "").strip()


def _client_kwargs() -> dict:
    """Kwargs for the shared httpx client used by every article fetch.

    The per-request fallback in `article_enricher` is not the path that
    matters: the enrich loop shares one client, so a proxy applied only to the
    one-shot call would reach nothing.
    """
    proxy = _proxy_url()
    # trust_env=False is load-bearing here: this client is built once,
    # outside the per-feed loop, so an ambient NO_PROXY that httpx cannot
    # parse used to abort the whole enrichment run, and an ambient
    # HTTP_PROXY silently rerouted article fetches. The only proxy is
    # RSS_GENERATOR_PROXY_URL.
    return {
        "timeout": 15.0,
        "trust_env": False,
        **({"proxy": proxy} if proxy else {}),
    }


async def _enrich_with_article_content(
    path: Path,
    base_url: str,
    config: ArticleEnrichConfig,
    client: httpx.AsyncClient,
) -> tuple[bool, dict]:
    """Enrich an article/blog/news feed with full content."""
    return await enrich_article_feed(
        path,
        client=client,
        config=config,
        base_url=base_url,
    )


def _restore_if_invalid(
    path: Path, snapshot: bytes | None, snapshot_error: str | None
) -> str | None:
    """Restore ``snapshot`` if enrichment left ``path`` unparseable.

    Returns a short problem description when the feed on disk is invalid
    XML, else None. A feed that was already invalid before enrichment is
    reported but not restored over itself -- the fix stage repairs
    XML-illegal characters, and generation rewrites the feed next run.
    """
    error = feed_xml_error(path)
    if error is None:
        return None
    if snapshot is not None and snapshot_error is None:
        try:
            if path.read_bytes() != snapshot:
                # Atomic replace, like every other feed write: a crash
                # mid-restore must not leave a truncated feed behind.
                fd, tmp_name = tempfile.mkstemp(
                    dir=path.parent, prefix=path.name + ".", suffix=".tmp"
                )
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(snapshot)
                    os.chmod(tmp_name, 0o644)
                    os.replace(tmp_name, path)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_name)
                    raise
                return f"enrichment produced invalid XML ({error}); last good feed restored"
        except OSError:
            pass
    return f"feed is not valid XML ({error})"


async def main(argv: list[str] | None = None) -> int:
    """Main entry point for feed enrichment.

    Args:
        argv: CLI arguments. ``--site NAME`` restricts the run to those feeds
            (repeatable, accepts a site name or a ``.xml`` filename). Omit it to
            enrich every feed in ``feeds/``.

    Returns:
        Process exit code: 0 on success, 1 if a requested site matched nothing.
    """
    parser = argparse.ArgumentParser(
        prog="enrich_feeds",
        description="Enrich feed items with posters, years, IMDb links and full article content.",
    )
    parser.add_argument(
        "--site",
        dest="sites",
        action="append",
        metavar="NAME",
        help=(
            "Only enrich this feed (matches the site `name` or the feed_file, with or "
            "without .xml). Repeatable. Defaults to every feed in feeds/."
        ),
    )
    # argv or [] rather than argv: a programmatic main() call must never pick up
    # the *process* arguments, which is what argparse's None default would do.
    args = parser.parse_args(argv or [])

    api_key = os.environ.get("TMDB_API_KEY")
    if not api_key:
        # Article enrichment does not need TMDb, so only the streaming half is
        # skipped here. Falling through to the streaming branch without a key
        # would burn an API call per item and fail every one of them.
        print("WARN  TMDB_API_KEY not set - streaming enrichment disabled (article enrichment still runs)")

    # Load site configuration to get categories
    config_path = REPO_ROOT / "config" / "sites.yaml"
    site_configs = load_config(config_path)

    # Build a map of feed file → site config
    feed_config: dict[str, dict] = {}
    for site in site_configs.sites:
        profile = site.profile
        feed_config[site.feed_file] = {
            "category": site.category,
            "url": site.url,
            "base_url": _base_url(site.url),
            "mode": profile.enrich_mode,
            "body": profile.body,
            "body_cap_chars": site.body_cap_chars,
            "torrent_links": profile.torrent_links,
            "detail_method": site.detail_method,
            "detail_article_selector": site.detail_article_selector,
            "ad_selectors": list(site.ad_selectors),
            "removals": list(site.removals),
            "keep_titles": site.keep_titles,
            "player_servers": site.player_servers,
            "content_modules": profile.content_modules,
            "max_items": site.max_items,
            "pages": site.pages,
            "enabled": site.enabled,
            "body_source": site.body_source,
            "meta_fallback": site.meta_fallback,
            # Referer / WP REST base: the site's own origin, not the
            # feed endpoint (feedburner-fronted sites link the origin).
            "site_origin": (
                f"{urlsplit(site.source_link()).scheme}://"
                f"{urlsplit(site.source_link()).netloc}/"
            ),
        }

    # Restrict to the requested sites, if any. Done before globbing so a typo
    # fails loudly instead of quietly re-enriching every feed.
    wanted, unmatched = resolve_feed_files(site_configs, args.sites)
    for name in unmatched:
        print(f"ERROR unknown site: {name}", file=sys.stderr)
    if args.sites and not wanted:
        return 1

    if args.sites:
        disabled = sorted(
            name for name in wanted
            if not feed_config.get(name, {}).get("enabled", True)
        )
        for feed_file in disabled:
            print(
                f"ERROR site is disabled in config: {feed_file} "
                "(enrichment would only polish a stale feed file)",
                file=sys.stderr,
            )
        if disabled:
            return 1
    # A disabled site's stale feed file (reddit-scenereleases) is not
    # enriched in a full sweep either: generation skips it, the index
    # excludes it, and the publish orphan sweep removes the file.
    # Orphan files with no config entry keep the historical treatment.
    xml_files = [
        p for p in sorted(FEEDS_DIR.glob("*.xml"))
        if (not args.sites or p.name in wanted)
        and feed_config.get(p.name, {}).get("enabled", True)
    ]
    if args.sites:
        # A configured site whose feed file was never generated is a real
        # problem for a targeted run, unlike in a full sweep.
        missing = sorted(wanted - {p.name for p in xml_files})
        for feed_file in missing:
            print(f"ERROR no such feed file: {FEEDS_DIR / feed_file} (run generate for it first)", file=sys.stderr)
        if missing:
            return 1
    total_feeds = len(xml_files)

    # Series-ness comes from the site config's `kind` field, not the category:
    # e.g. showrss.xml is `category: movies` but `kind: series`. Passing None
    # for undeclared sites lets process_feed fall back to its per-item SxxEyy
    # heuristic, which is what the pre-split enrich_posters.py did.
    feed_kinds = _feed_kinds()
    epguides_misses: dict[Path, list] = {}

    # Statistics
    total_items = 0
    total_posters = 0
    total_years = 0
    total_links = 0
    total_epguides = 0
    total_enriched = 0
    total_errors = 0
    total_articles = 0
    total_kept_excerpt = 0
    total_fetch_failed = 0
    total_excerpt_only = 0
    total_fetch_attempts = 0
    total_reused = 0
    total_syndicated = 0
    # Per-feed counters for feeds/feed-stats.json (quality + fetch stats).
    per_feed_stats: dict[str, dict] = {}
    # Feeds where *every* article fetch failed. A partial failure is a site
    # being flaky; a total one is a pattern, and the useful question is which.
    blocked_hosts: list[str] = []
    proxy = _proxy_url()

    if _proxy_url():
        print("  (article fetches via the configured proxy)")
    # One unified fetcher for the whole run: generate's chain (browser
    # headers, pacing/jitter, retry, cloudscraper -> Playwright capped
    # per feed, one session). The bare httpx client remains only as
    # the legacy fallback seam for direct enrich_article_feed callers.
    article_fetcher = ArticleFetcher(timeout=15.0)
    async with httpx.AsyncClient(**_client_kwargs()) as client:
        for idx, path in enumerate(xml_files, 1):
            feed_name = path.stem
            site_cfg = feed_config.get(path.name, {})
            category = site_cfg.get("category") or "uncategorised"

            print(f"  [{idx}/{total_feeds}] {feed_name} ({category})... ", end="", flush=True)

            mode = site_cfg.get("mode") or ORPHAN_MODE

            # Per-feed validity gate, keep-last-good: snapshot the feed as
            # generated, and if enrichment leaves it unparseable, put the
            # snapshot back rather than publish XML no reader can open. The
            # enrichers already write through a validating writer; this is
            # the belt to that braces, covering every mode uniformly. One
            # feed in memory at a time, so the cost is the largest feed file.
            try:
                snapshot = path.read_bytes()
            except OSError:
                snapshot = None
            snapshot_error = feed_xml_error(path) if snapshot is not None else None
            # In-vs-out preservation gate: author/image coverage of the
            # feed as generated, compared with the enriched result in
            # feed-stats.json (core/feed_quality.preservation_alerts).
            source_quality = feed_stats_xml(snapshot) if snapshot else None

            tmdb_before = tmdb.counters_snapshot()
            try:
                if mode == "streaming":
                    if not api_key:
                        changed, stats = False, {"items": 0}
                    else:
                        kind = feed_kinds.get(path.name)
                        changed, stats = process_streaming_feed(
                            path,
                            is_series_feed=None if kind is None else kind == "series",
                            epguides_misses=epguides_misses,
                            torrent_links=bool(site_cfg.get("torrent_links", False)),
                            keep_titles=bool(site_cfg.get("keep_titles", False)),
                            player_servers=site_cfg.get("player_servers"),
                            content_modules=site_cfg.get("content_modules"),
                        )
                        total_posters += stats.get("posters", 0)
                        total_years += stats.get("years", 0)
                        total_links += stats.get("links", 0)
                        total_epguides += stats.get("epguides", 0)

                elif mode == "article":
                    # Article/blog/news feed: fetch full content. Per-site
                    # detail_article_selector / ad_selectors refine extraction.
                    content_selectors = []
                    if site_cfg.get("detail_article_selector"):
                        content_selectors.append(site_cfg["detail_article_selector"])
                    # A configured proxy changes the egress address, so the
                    # 403 `body: excerpt` exists to avoid may not happen:
                    # attempt the fetch and let the result speak. Syndicated
                    # is not bypassed for the body -- the full text is
                    # already here (the meta fallback may still fetch a
                    # missing og:image/byline).
                    # Same agreement as generation (core.config.
                    # effective_body_mode): excerpt flips to article
                    # only when a proxy changes the egress address.
                    body_mode = effective_body_mode(
                        site_cfg.get("body") or "article",
                        proxy_configured=bool(proxy),
                    )
                    article_cfg = ArticleEnrichConfig(
                        content_selectors=content_selectors,
                        ad_selectors=site_cfg.get("ad_selectors", []),
                        add_featured_image=True,
                        replace_summary=True,
                        removals=site_cfg.get("removals", []),
                        max_content_length=(
                            site_cfg.get("body_cap_chars") or 50_000
                        ),
                        fetch_method=site_cfg.get("detail_method") or "http",
                        body_mode=body_mode,
                        body_source=site_cfg.get("body_source"),
                        meta_fallback=site_cfg.get("meta_fallback", True),
                        site_origin=site_cfg.get("site_origin"),
                        article_fetcher=article_fetcher,
                    )
                    changed, stats = await _enrich_with_article_content(
                        path,
                        base_url=site_cfg.get("base_url", ""),
                        config=article_cfg,
                        client=client,
                    )
                    total_articles += stats.get("enriched", 0)
                    total_kept_excerpt += stats.get("kept_excerpt", 0)
                    total_fetch_failed += stats.get("fetch_failed", 0)
                    total_excerpt_only += stats.get("excerpt_only", 0)
                    total_fetch_attempts += stats.get("fetch_attempts", 0)
                    total_reused += stats.get("reused", 0)
                    total_syndicated += stats.get("syndicated_skipped", 0)
                    if (
                        stats.get("fetch_failed")
                        and stats.get("fetch_failed", 0) >= stats.get("items", 0)
                    ):
                        blocked_hosts.append(feed_name)

                else:
                    # mode == "none": leave the feed untouched
                    changed, stats = False, {"items": 0}

                if changed:
                    total_enriched += 1
                # feed-stats context: which mode produced these counters
                # (stale thresholds + "n/a" semantics), the item cap
                # (omission-window alert), and this feed's TMDb traffic.
                stats["mode"] = mode
                stats["max_items"] = site_cfg.get("max_items")
                stats["pages"] = site_cfg.get("pages")
                if mode == "streaming" and api_key:
                    delta = tmdb.counters_delta(tmdb_before)
                    stats["tmdb_calls"] = delta["calls"]
                    stats["tmdb_cache_hits"] = delta["cache_hits"]
                    stats["tmdb_429"] = delta["rate_limited"]
                    stats["tmdb_errors"] = delta["errors"]
                if source_quality:
                    stats["source_author_pct"] = source_quality["author_pct"]
                    stats["source_img_pct"] = source_quality["img_pct"]
                per_feed_stats[path.name] = stats

                # Counted once per feed, after the branch, so no mode can
                # double-count its items into the run total. Branches therefore
                # add their own specific counters only (posters, articles, ...).
                total_items += stats.get("items", 0)

                status = "OK" if changed else "no-change"
                parts = f"items={stats.get('items', 0)}"
                if stats.get("posters"):
                    parts += f" posters={stats['posters']}"
                if stats.get("years"):
                    parts += f" years={stats['years']}"
                if stats.get("links"):
                    parts += f" links={stats['links']}"
                if stats.get("epguides"):
                    parts += f" epguides={stats['epguides']}"
                if stats.get("enriched"):
                    parts += f" rich={stats['enriched']}"
                if stats.get("reused"):
                    parts += f" reused={stats['reused']}"
                if stats.get("syndicated_skipped"):
                    parts += f" syndicated={stats['syndicated_skipped']}"
                if stats.get("excerpt_only"):
                    parts += f" excerpt-only={stats['excerpt_only']}"
                if stats.get("skipped"):
                    parts += f" skipped={stats['skipped']}"
                # Spelled out because "skipped" reads like a bookkeeping detail
                # and is not one: every one of these items is a stub in the
                # published feed, indistinguishable from an article.
                if stats.get("kept_excerpt"):
                    parts += f" ON-EXCERPT={stats['kept_excerpt']}"
                    if stats.get("fetch_failed"):
                        parts += f"(fetch {stats['fetch_failed']}"
                    if stats.get("challenge"):
                        parts += ("," if stats.get("fetch_failed") else "(") + f"wall {stats['challenge']}"
                    if stats.get("chrome_only"):
                        parts += ("," if (stats.get("fetch_failed") or stats.get("challenge")) else "(")
                        parts += f"chrome {stats['chrome_only']}"
                    if stats.get("fetch_failed") or stats.get("challenge") or stats.get("chrome_only"):
                        parts += ")"
                if stats.get("errors"):
                    parts += f" errors={stats['errors']}"

            except Exception as e:
                total_errors += 1
                problem = _restore_if_invalid(path, snapshot, snapshot_error)
                suffix = f" | {problem}" if problem else ""
                print(f"[ERR] {type(e).__name__}: {str(e)[:80]}{suffix}")
                continue

            problem = _restore_if_invalid(path, snapshot, snapshot_error)
            if problem:
                total_errors += 1
                parts += f" INVALID-XML: {problem}"

            print(f"[{status}] {parts}")

    await article_fetcher.close()

    # Second pass: TV series missing from the local EpGuides mirror get a fresh
    # allshows.txt and one more attempt (exact page, else a site-search link).
    if epguides_misses:
        total_epguides += resolve_epguides_misses(epguides_misses, feed_kinds)

    # Per-feed quality + fetch stats, committed as feeds/feed-stats.json.
    # The file is tracked, so the publish workflow's existing
    # `git add -u feeds` stages this rewrite -- no workflow change needed
    # -- and the health summary reads the alerts embedded in it. A stats
    # failure must never fail enrichment itself.
    try:
        write_feed_stats(FEEDS_DIR, per_feed_stats)
    except OSError as exc:
        print(f"WARN  could not write feed stats: {exc}")

    summary = f"Enriched {total_enriched}/{total_feeds} feeds | {total_items} items"
    if total_posters:
        summary += f" | {total_posters} posters"
    if total_years:
        summary += f" | {total_years} years added"
    if total_links:
        summary += f" | {total_links} links added"
    if total_epguides:
        summary += f" | {total_epguides} epguides"
    if total_articles:
        summary += f" | {total_articles} article bodies"
    if total_fetch_attempts or total_reused or total_syndicated:
        summary += (
            f" | article fetches {total_fetch_attempts},"
            f" reused {total_reused}, syndicated {total_syndicated}"
        )
    if total_excerpt_only:
        # Informational, not a warning: these feeds are excerpt-only by
        # config because the host 403s this network. Kept out of the
        # ON-EXCERPT alarm below so a deliberate skip never reads as a
        # fetch failure.
        summary += f" | {total_excerpt_only} excerpt-only by config (fetch skipped)"
    if total_kept_excerpt:
        # Deliberately not a footnote. A feed whose items all keep the site's
        # own snippet looks identical to an enriched one everywhere downstream,
        # and this is the only place the difference is recorded.
        summary += f" | !! {total_kept_excerpt} ITEMS STILL ON THEIR SITE EXCERPT"
        # ...and the interesting half of that number is *why*. A fetch failure
        # and a site that has gone quiet produce the same published item, and
        # 108 items once vanished into per-feed "fetch 19" markers with nothing
        # in the log to say the address was at fault. Measured directly:
        # ghacks, doublepulsar and hackread answer 403 to GitHub's runners and
        # serve normally from a residential address; edu.ro times out
        # connecting. None of that is a code fault, and all of it is invisible
        # unless it is said.
        if total_fetch_failed:
            if proxy:
                summary += (
                    f" ({total_fetch_failed} could not be fetched even through"
                    f" the configured proxy)"
                )
            else:
                summary += (
                    f" ({total_fetch_failed} could not be fetched from this"
                    f" network; RSS_GENERATOR_PROXY_URL is not set, so this runs"
                    f" from the CI address)"
                )
                if blocked_hosts:
                    summary += f" | fetched by none, in: {', '.join(blocked_hosts)}"
    if total_errors:
        summary += f" | {total_errors} errors"

    print(summary)
    return 0


if __name__ == "__main__":
    import asyncio

    raise SystemExit(asyncio.run(main(sys.argv[1:])))