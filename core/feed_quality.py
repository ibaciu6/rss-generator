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
"""
from __future__ import annotations

import json
import re
import statistics
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

CONTENT_TAG = "{http://purl.org/rss/1.0/modules/content/}encoded"
DC_CREATOR_TAG = "{http://purl.org/dc/elements/1.1/}creator"
STATS_FILENAME = "feed-stats.json"
STATS_SCHEMA = 1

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
    return {
        "items": count,
        "body_median_chars": int(_median([visible_length(b) for b in bodies])),
        "img_pct": round(100.0 * with_image / count, 1) if count else 0.0,
        "author_pct": round(100.0 * with_author / count, 1) if count else 0.0,
        "newest_age_days": (
            round((now - newest).total_seconds() / 86400, 1) if newest else None
        ),
    }


def quality_alerts(previous: dict | None, current: dict) -> list[dict]:
    """Regression alerts for one feed: this run vs the previous stats.

    Staleness is reported here too (newest item > 14d) so it travels with
    the stats; the health summary keeps it summary-only for issue
    purposes, as before.
    """
    alerts: list[dict] = []
    age = current.get("newest_age_days")
    if age is not None and age > STALE_DAYS:
        alerts.append(
            {"kind": "stale", "detail": f"newest item {age:.0f}d old (> {STALE_DAYS}d)"}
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
    wipe the rest of the fleet's stats. Alerts are computed against the
    previous entry and embedded, with the previous quality numbers kept
    alongside for the health summary to quote.
    """
    now = now or datetime.now(UTC)
    stats_path = feeds_dir / STATS_FILENAME
    previous_doc = load_feed_stats(stats_path)
    feeds: dict[str, dict] = dict(previous_doc.get("feeds") or {})
    for filename, counters in sorted(enrich_stats.items()):
        quality = feed_stats(feeds_dir / filename, now=now)
        if quality is None:
            continue
        previous = feeds.get(filename)
        entry = {
            **quality,
            "fetch_attempts": counters.get("fetch_attempts"),
            "fetch_success": counters.get("fetch_success"),
            "reused": counters.get("reused"),
            "syndicated_skipped": counters.get("syndicated_skipped"),
            "excerpt_only": counters.get("excerpt_only"),
            "kept_excerpt": counters.get("kept_excerpt"),
            "enriched": counters.get("enriched"),
            # Phase 3 fetch provenance (additive; schema stays 1):
            # browser-strategy fetches and WP REST bodies per feed.
            "fetch_playwright": counters.get("fetch_playwright"),
            "wp_rest_success": counters.get("wp_rest_success"),
            "refresh_ttl": counters.get("refresh_ttl"),
            "refresh_changed": counters.get("refresh_changed"),
            "refresh_short": counters.get("refresh_short"),
            "previous": (
                {
                    key: previous.get(key)
                    for key in ("body_median_chars", "img_pct", "author_pct", "items")
                }
                if previous
                else None
            ),
            "source_author_pct": counters.get("source_author_pct"),
            "source_img_pct": counters.get("source_img_pct"),
            "alerts": quality_alerts(previous, quality)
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
    return stats_path
