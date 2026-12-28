"""Per-feed quality stats and full-text (syndicated) detection.

Two jobs, both mechanical and offline:

``detect_syndicated``
    Decide from a *source* feed whether it already syndicates full text,
    so article fetching can be switched off for it (`body: syndicated`).
    The rule is the one measured in the 2026-12-19 modules review: median
    ``content:encoded`` visible text >= 1500 chars and >= 3x the median
    ``description``. A feed with no ``content:encoded`` at all whose
    descriptions alone run to a >= 3000-char median is also full text
    (rapid7 ships the article in ``description``). This is a suggestion
    helper for onboarding/probing -- it never rewrites config by itself.

``feed_stats`` / ``quality_alerts`` / ``write_feed_stats``
    The per-feed numbers the health summary renders: items, body median,
    image/author percentages, newest-item age, and the enrich fetch
    counters (attempts/success/reused/syndicated-skipped). Stats are
    committed as ``feeds/feed-stats.json``: the file is tracked, so the
    publish workflow's existing ``git add -u feeds`` stages each run's
    rewrite without a workflow change, and ``cp -R feeds`` ships it to
    Pages with the feeds. Alerts compare this run against the previous
    committed stats and are embedded in the file, because by the time the
    health summary runs the previous copy has been overwritten.

Durability rules (Phase B): entries for feed files that no longer exist
are pruned instead of lingering as zombies; a counter a mode does not
produce is the explicit string ``"n/a"``, never an ambiguous ``null``;
staleness escalates past 30 days from summary-only to issue-worthy; and
every run appends one compact line to ``feeds/feed-stats-history.jsonl``
(90-day retention) so trends survive the one-run baseline reset.
"""
from __future__ import annotations

import json
import re
import statistics
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

CONTENT_TAG = "{http://purl.org/rss/1.0/modules/content/}encoded"
# Channel stamp generation writes on mirror (primary/backup) feeds
# naming the source that served this run (core/feed.py SOURCE_TAG).
SOURCE_TAG = (
    "{https://ibaciu6.github.io/rss-generator/ns/body-cache}source"
)
DC_CREATOR_TAG = "{http://purl.org/dc/elements/1.1/}creator"
STATS_FILENAME = "feed-stats.json"
STATS_SCHEMA = 1
HISTORY_FILENAME = "feed-stats-history.jsonl"
HISTORY_RETENTION_DAYS = 90
HISTORY_MAX_LINES = 500
# Explicit "this mode does not produce this counter" marker. JSON null
# read as "unknown / broken"; "n/a" is a statement.
NOT_APPLICABLE = "n/a"
# Counter keys copied from the enrich stats into each feed's entry.
# A key the enrich mode never sets (streaming feeds have no article
# fetches, article feeds have no TMDb lookups) publishes as "n/a".
COUNTER_KEYS = (
    "fetch_attempts",
    "fetch_success",
    "reused",
    "syndicated_skipped",
    "excerpt_only",
    "kept_excerpt",
    "enriched",
    "fetch_playwright",
    "wp_rest_attempts",
    "wp_rest_success",
    "wp_rest_miss_no_url",
    "wp_rest_miss_fetch",
    "wp_rest_miss_parse",
    "wp_rest_miss_short",
    "wp_rest_miss_gate",
    "refresh_ttl",
    "refresh_changed",
    "refresh_short",
    "tmdb_calls",
    "tmdb_cache_hits",
    "tmdb_429",
    "tmdb_errors",
    "tmdb_miss",
    "posters",
    "years",
    "links",
    "epguides",
)

# Detection thresholds (see module docstring).
SYNDICATED_MIN_MEDIAN = 1500
SYNDICATED_MIN_RATIO = 3.0
SYNDICATED_DESCRIPTION_ONLY_MEDIAN = 3000

# Alert thresholds. Drops are measured against the previous run's stats,
# not absolute floors: some feeds legitimately publish short bodies or no
# bylines forever, and an absolute floor would keep the health issue open
# permanently for them (the stale-feed lesson in ci_feed_summary).
BODY_COLLAPSE_MIN_PREVIOUS = 800
BODY_COLLAPSE_RATIO = 0.5
PCT_DROP_MIN_PREVIOUS = 40.0
PCT_DROP_POINTS = 30.0
STALE_DAYS = 14
# Streaming listings rotate daily; a week without a new item means the
# listing froze, not that the source is quiet. Article blogs get the
# longer leash. Past STALE_CRITICAL_DAYS either kind escalates from
# summary-only to the health issue: a month of silence needs a human
# decision (disable the feed, or accept it), not another quiet line.
STALE_DAYS_STREAMING = 7
STALE_CRITICAL_DAYS = 30
# A feed at its item cap whose published window spans less than this is
# one long cron gap away from omitting items entirely (the PreDB lesson,
# generalised). Summary-only: the fix is a cap/source change or an
# external trigger, and the alert is the standing reminder.
OMISSION_WINDOW_HOURS = 24.0
# Failsafe (2026-12-28, PreDB episodes): a streaming feed that is at
# cap (or paged below cap) inside a <24h window AND whose newest item
# is over 2 days old is not merely omission-risky -- its source has
# stopped producing matching items (e.g. a section rename) while
# generation keeps succeeding on the same frozen set. That escalates
# to "frozen": issue-worthy in the health summary and failed by the
# workflow's failsafe job, so a silent freeze turns the run red
# within ~2 days instead of waiting for a human to notice. Quiet
# blogs and uncapped listings never match the signature.
FROZEN_AGE_DAYS = 2.0

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_IMG_RE = re.compile(r"<img\b", re.IGNORECASE)


def visible_text(html: str | None) -> str:
    """Reader-visible text of an HTML fragment, whitespace-normalised."""
    return _WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", html or ""))).strip()


def visible_length(html: str | None) -> int:
    return len(visible_text(html))


def _median(values: list[int]) -> float:
    return float(statistics.median(values)) if values else 0.0


@dataclass(frozen=True)
class SyndicatedVerdict:
    """Whether a source feed already carries full text, and the evidence."""

    syndicated: bool
    items: int
    median_content: float
    median_description: float
    reason: str

    def suggestion(self) -> str:
        if self.syndicated:
            return (
                f"body: syndicated suggested (median content "
                f"{self.median_content:.0f} chars vs description "
                f"{self.median_description:.0f}); not applied automatically"
            )
        return ""


def detect_syndicated(pairs: list[tuple[str | None, str | None]]) -> SyndicatedVerdict:
    """Verdict from (content:encoded, description) pairs of a source feed."""
    contents = [visible_length(content) for content, _ in pairs if content]
    descriptions = [visible_length(desc) for _, desc in pairs if desc]
    median_content = _median(contents)
    median_description = _median(descriptions)
    if len(pairs) < 3:
        return SyndicatedVerdict(
            False, len(pairs), median_content, median_description,
            "too few items to judge",
        )
    if (
        contents
        and median_content >= SYNDICATED_MIN_MEDIAN
        and (
            median_description == 0
            or median_content >= SYNDICATED_MIN_RATIO * median_description
        )
    ):
        return SyndicatedVerdict(
            True, len(pairs), median_content, median_description,
            "content:encoded is full text",
        )
    if not contents and median_description >= SYNDICATED_DESCRIPTION_ONLY_MEDIAN:
        return SyndicatedVerdict(
            True, len(pairs), median_description, median_description,
            "description alone is full text",
        )
    return SyndicatedVerdict(
        False, len(pairs), median_content, median_description,
        "excerpt feed; article fetch still needed",
    )


def _element_text(node: ET.Element, tag: str) -> str | None:
    element = node.find(tag)
    if element is None:
        return None
    # CDATA/escaped HTML arrives as text; unescaped markup as children.
    return "".join(element.itertext()) or None


def detect_syndicated_xml(xml_content: str) -> SyndicatedVerdict | None:
    """Verdict from raw source-feed XML, or None when it is not a feed."""
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        return None
    items = root.findall(".//item")
    if items:
        pairs = [
            (_element_text(node, CONTENT_TAG), _element_text(node, "description"))
            for node in items
        ]
        return detect_syndicated(pairs)
    atom_ns = "{http://www.w3.org/2005/Atom}"
    entries = root.findall(f"{atom_ns}entry")
    if entries:
        pairs = [
            (
                _element_text(node, f"{atom_ns}content"),
                _element_text(node, f"{atom_ns}summary"),
            )
            for node in entries
        ]
        return detect_syndicated(pairs)
    return None


def _parse_item_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def feed_stats(path: Path, *, now: datetime | None = None) -> dict | None:
    """Quality numbers for one published feed file, or None if unreadable."""
    try:
        return feed_stats_xml(path.read_bytes(), now=now)
    except OSError:
        return None


def feed_stats_xml(data: bytes | None, *, now: datetime | None = None) -> dict | None:
    """Quality numbers for one feed document, or None if unreadable.

    Body length is *visible text* of ``content:encoded`` (falling back to
    ``description``), never the summary in ``description`` when a body
    exists -- gotcha 39: guards and measurements read the body. The
    bytes form lets enrichment measure the feed *as generated* (the
    "in" side of the preservation gate) before it rewrites it.
    """
    now = now or datetime.now(UTC)
    if not data:
        return None
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    channel = root.find("channel")
    items = channel.findall("item") if channel is not None else []
    bodies: list[str] = []
    with_image = 0
    with_author = 0
    dates: list[datetime] = []
    for item in items:
        body = item.findtext(CONTENT_TAG) or item.findtext("description") or ""
        bodies.append(body)
        if _IMG_RE.search(body):
            with_image += 1
        if (item.findtext(DC_CREATOR_TAG) or "").strip():
            with_author += 1
        parsed = _parse_item_date(item.findtext("pubDate"))
        if parsed is not None:
            dates.append(parsed)
    count = len(items)
    newest = max(dates) if dates else None
    oldest = min(dates) if dates else None
    # Mirror feeds only: which source served this run. Absent marker
    # (every non-mirror feed, and mirror feeds published before the
    # marker existed) publishes as "n/a", never an ambiguous null.
    marker = channel.find(SOURCE_TAG) if channel is not None else None
    source_site = (marker.get("site") if marker is not None else None) or NOT_APPLICABLE
    source_role = (marker.get("role") if marker is not None else None) or NOT_APPLICABLE
    return {
        "source_site": source_site,
        "source_role": source_role,
        "failover": source_role == "backup",
        "items": count,
        "body_median_chars": int(_median([visible_length(b) for b in bodies])),
        "img_pct": round(100.0 * with_image / count, 1) if count else 0.0,
        "author_pct": round(100.0 * with_author / count, 1) if count else 0.0,
        "newest_age_days": (
            round((now - newest).total_seconds() / 86400, 1) if newest else None
        ),
        # Published window: how much history one fetch of this feed
        # covers. With the item cap this is the omission-risk measure --
        # a window shorter than a cron gap loses items between runs.
        "window_hours": (
            round((newest - oldest).total_seconds() / 3600, 1)
            if newest and oldest and len(dates) > 1
            else None
        ),
    }


def quality_alerts(
    previous: dict | None,
    current: dict,
    *,
    mode: str | None = None,
    max_items: int | None = None,
    pages: int | None = None,
) -> list[dict]:
    """Regression alerts for one feed: this run vs the previous stats.

    Staleness is reported here too so it travels with the stats; the
    health summary keeps plain ``stale`` summary-only, while
    ``stale-critical`` (> 30d) and the omission-window warning are
    distinguished so the summary can escalate the former and merely
    list the latter.
    """
    alerts: list[dict] = []
    age = current.get("newest_age_days")
    stale_days = STALE_DAYS_STREAMING if mode == "streaming" else STALE_DAYS
    if age is not None and age > STALE_CRITICAL_DAYS:
        alerts.append(
            {
                "kind": "stale-critical",
                "detail": (
                    f"newest item {age:.0f}d old (> {STALE_CRITICAL_DAYS}d): "
                    "disable the feed or confirm the source is alive"
                ),
            }
        )
    elif age is not None and age > stale_days:
        alerts.append(
            {"kind": "stale", "detail": f"newest item {age:.0f}d old (> {stale_days}d)"}
        )
    window = current.get("window_hours")
    items = current.get("items") or 0
    if (
        window is not None
        and max_items
        and items >= max_items
        and window < OMISSION_WINDOW_HOURS
    ):
        alerts.append(
            {
                "kind": "omission-risk",
                "detail": (
                    f"at cap {max_items} with a {window:.0f}h window "
                    f"(< {OMISSION_WINDOW_HOURS:.0f}h): a long schedule gap "
                    "omits items before they publish"
                ),
            }
        )
    elif (
        window is not None
        and max_items
        and pages
        and pages > 1
        and items < max_items
        and window < OMISSION_WINDOW_HOURS
    ):
        # Configured to widen the window with extra listing pages but
        # publishing below cap inside a short window: the extra pages
        # yielded no distinct items (hydrahd-movies, 2026-12-23: cap
        # 72 / 3 pages, published 24 items / 16.6h, and the at-cap
        # alert above could never fire). Same omission risk, named
        # as the pagination degradation it is.
        alerts.append(
            {
                "kind": "omission-risk",
                "detail": (
                    f"configured for {pages} pages / cap {max_items} but "
                    f"published {items} items with a {window:.0f}h window "
                    f"(< {OMISSION_WINDOW_HOURS:.0f}h): extra listing "
                    "pages yielded no distinct items"
                ),
            }
        )
    if (
        mode == "streaming"
        and age is not None
        and age > FROZEN_AGE_DAYS
        and any(a["kind"] == "omission-risk" for a in alerts)
    ):
        alerts = [a for a in alerts if a["kind"] != "omission-risk"]
        alerts.append(
            {
                "kind": "frozen",
                "detail": (
                    f"newest item {age:.1f}d old inside a {window:.0f}h "
                    f"window at/near cap {max_items}: source stopped "
                    "producing matching items (section/filter mismatch?) "
                    "while generation succeeds on a frozen set"
                ),
            }
        )
    if current.get("failover"):
        # Visible, not alarming: the backup serving is the system
        # working. The health summary lists it summary-only; both
        # sources failing is what opens the issue (failed_feeds).
        alerts.append(
            {
                "kind": "failover",
                "detail": (
                    f"served by backup source {current.get('source_site')} "
                    "(primary degraded)"
                ),
            }
        )
    if not previous:
        return alerts
    prev_median = previous.get("body_median_chars") or 0
    median = current.get("body_median_chars") or 0
    if prev_median >= BODY_COLLAPSE_MIN_PREVIOUS and median < BODY_COLLAPSE_RATIO * prev_median:
        alerts.append(
            {
                "kind": "body-collapse",
                "detail": f"body median {prev_median} -> {median} chars",
            }
        )
    for key, kind, label in (
        ("author_pct", "author-drop", "author"),
        ("img_pct", "img-drop", "image"),
    ):
        prev_pct = previous.get(key) or 0.0
        pct = current.get(key) or 0.0
        if prev_pct >= PCT_DROP_MIN_PREVIOUS and pct <= prev_pct - PCT_DROP_POINTS:
            alerts.append(
                {
                    "kind": kind,
                    "detail": f"{label} coverage {prev_pct:.0f}% -> {pct:.0f}%",
                }
            )
    return alerts


def preservation_alerts(source: dict | None, current: dict) -> list[dict]:
    """In-vs-out gate: metadata the source carried must survive enrichment.

    ``source`` is the feed as generated (author/image coverage the
    source itself supplied); ``current`` is the enriched result. A
    collapse here is the pipeline damaging good input -- the measured
    author 100% -> 0% class -- which a run-vs-run comparison cannot
    see once the damaged state becomes the baseline. Same thresholds
    as the drop alerts, so a feed that never had bylines stays quiet.
    """
    if not source:
        return []
    alerts: list[dict] = []
    for key, kind, label in (
        ("author_pct", "author-loss", "author"),
        ("img_pct", "img-loss", "image"),
    ):
        source_pct = source.get(key) or 0.0
        pct = current.get(key) or 0.0
        if source_pct >= PCT_DROP_MIN_PREVIOUS and pct <= source_pct - PCT_DROP_POINTS:
            alerts.append(
                {
                    "kind": kind,
                    "detail": (
                        f"{label} coverage {source_pct:.0f}% in source "
                        f"-> {pct:.0f}% published"
                    ),
                }
            )
    return alerts


def load_feed_stats(path: Path) -> dict:
    """Previous committed stats document, or an empty one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": STATS_SCHEMA, "feeds": {}}
    if not isinstance(data, dict) or not isinstance(data.get("feeds"), dict):
        return {"schema": STATS_SCHEMA, "feeds": {}}
    return data


def write_feed_stats(
    feeds_dir: Path,
    enrich_stats: dict[str, dict],
    *,
    now: datetime | None = None,
) -> Path:
    """Write ``feeds/feed-stats.json`` for the feeds in ``enrich_stats``.

    ``enrich_stats`` maps feed filename -> the enrich counters for this
    run (fetch attempts/success, reused, syndicated-skipped, ...). Feeds
    not in the map keep their previous entry, so a ``--site`` run does not
    wipe the rest of the fleet's stats -- unless the feed file itself is
    gone, in which case the entry is a zombie (a renamed/removed feed)
    and is pruned. Alerts are computed against the previous entry and
    embedded, with the previous quality numbers kept alongside for the
    health summary to quote. One compact history line is appended per
    call (see ``append_stats_history``).
    """
    now = now or datetime.now(UTC)
    stats_path = feeds_dir / STATS_FILENAME
    previous_doc = load_feed_stats(stats_path)
    feeds: dict[str, dict] = dict(previous_doc.get("feeds") or {})
    # Zombie prune: an entry whose feed file no longer exists (renamed
    # or removed feed, e.g. reddit-scenereleases.xml) must not linger
    # forever reporting a stale age for a feed nobody publishes. A feed
    # in this run's enrich map is exempt -- its file is being written.
    present = (
        {path.name for path in feeds_dir.glob("*.xml")}
        if feeds_dir.is_dir()
        else set()
    )
    feeds = {
        filename: entry
        for filename, entry in feeds.items()
        if filename in present or filename in enrich_stats
    }
    for filename, counters in sorted(enrich_stats.items()):
        quality = feed_stats(feeds_dir / filename, now=now)
        if quality is None:
            continue
        previous = feeds.get(filename)
        entry = {
            **quality,
            # Counters this feed's enrich mode does not produce are
            # "n/a", not null: streaming feeds have no article fetches,
            # article feeds have no TMDb lookups, and a reader of the
            # file should not have to guess which nulls are broken.
            **{
                key: counters[key] if counters.get(key) is not None else NOT_APPLICABLE
                for key in COUNTER_KEYS
            },
            "mode": counters.get("mode") or NOT_APPLICABLE,
            "previous": (
                {
                    key: previous.get(key)
                    for key in ("body_median_chars", "img_pct", "author_pct", "items")
                }
                if previous
                else None
            ),
            "source_author_pct": (
                counters["source_author_pct"]
                if counters.get("source_author_pct") is not None
                else NOT_APPLICABLE
            ),
            "source_img_pct": (
                counters["source_img_pct"]
                if counters.get("source_img_pct") is not None
                else NOT_APPLICABLE
            ),
            "alerts": quality_alerts(
                previous,
                quality,
                mode=counters.get("mode"),
                max_items=counters.get("max_items"),
                pages=counters.get("pages"),
            )
            + preservation_alerts(
                {
                    "author_pct": counters.get("source_author_pct"),
                    "img_pct": counters.get("source_img_pct"),
                }
                if counters.get("source_author_pct") is not None
                else None,
                quality,
            ),
        }
        feeds[filename] = entry
    document = {
        "schema": STATS_SCHEMA,
        "generated_at": now.astimezone(UTC).isoformat(timespec="seconds"),
        "feeds": feeds,
    }
    feeds_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = stats_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    tmp_path.replace(stats_path)
    append_stats_history(feeds_dir, document, now=now)
    return stats_path


def append_stats_history(
    feeds_dir: Path, document: dict, *, now: datetime | None = None
) -> Path:
    """Append one compact trend line to ``feed-stats-history.jsonl``.

    ``feed-stats.json`` only ever holds the latest run, so a one-run
    alert resets its own baseline and no trend is visible. The history
    keeps per-feed items/body-median/newest-age/alert-kinds plus fleet
    fetch totals, pruned to 90 days / 500 lines. The file is tracked
    like the stats file, so ``git add -u feeds`` publishes each append.
    A corrupt existing line is dropped rather than wedging the append.
    """
    now = now or datetime.now(UTC)
    history_path = feeds_dir / HISTORY_FILENAME
    feeds = document.get("feeds") or {}
    totals: dict[str, int] = {}
    for key in (
        "fetch_attempts", "reused", "syndicated_skipped",
        "wp_rest_success", "tmdb_calls", "tmdb_429",
    ):
        totals[key] = sum(
            entry[key]
            for entry in feeds.values()
            if isinstance(entry, dict) and isinstance(entry.get(key), int)
        )
    line = {
        "generated_at": document.get("generated_at")
        or now.astimezone(UTC).isoformat(timespec="seconds"),
        "totals": totals,
        "feeds": {
            filename: {
                "items": entry.get("items"),
                "body_median_chars": entry.get("body_median_chars"),
                "newest_age_days": entry.get("newest_age_days"),
                "source_role": entry.get("source_role"),
                "alerts": [
                    alert.get("kind")
                    for alert in entry.get("alerts") or []
                    if isinstance(alert, dict)
                ],
            }
            for filename, entry in sorted(feeds.items())
            if isinstance(entry, dict)
        },
    }
    cutoff = now - timedelta(days=HISTORY_RETENTION_DAYS)
    kept: list[str] = []
    try:
        existing = history_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        existing = []
    for raw in existing:
        if not raw.strip():
            continue
        try:
            stamp = datetime.fromisoformat(
                str(json.loads(raw).get("generated_at") or "").replace(
                    "Z", "+00:00"
                )
            )
        except (ValueError, AttributeError):
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        if stamp >= cutoff:
            kept.append(raw)
    kept.append(json.dumps(line, sort_keys=True, separators=(",", ":")))
    kept = kept[-HISTORY_MAX_LINES:]
    feeds_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = history_path.with_suffix(".jsonl.tmp")
    tmp_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    tmp_path.replace(history_path)
    return history_path
