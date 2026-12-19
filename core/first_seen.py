"""First-seen tombstone store: guid -> when an item first appeared.

The previously published feed file used to be the only first-seen record:
an item that fell out of a feed (listing rotation, a truncated publish, a
source hiccup) and later returned was stamped ``pubDate=now`` and reappeared
unread in every reader. This store outlives the item's absence: entries are
kept for 30 days after they were last recorded, so a returning item keeps
its original ``pubDate``.

The file is ``feeds/first-seen.json``, tracked in git like
``feeds/feed-stats.json`` so the publish workflow's ``git add -u feeds``
stages each run's rewrite and the next CI checkout carries it. Keys are
SHA-256 prefixes of the item GUID/link, not the URLs themselves: the store
stays small and carries no third-party strings. Per-feed namespaces keep a
GUID that legitimately appears in two feeds independent.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

FIRST_SEEN_FILENAME = "first-seen.json"
FIRST_SEEN_SCHEMA = 1
# How long an absent item's first-seen stamp is remembered. Longer than any
# listing rotation / cron gap, short enough that the store stays bounded.
FIRST_SEEN_RETENTION = timedelta(days=30)
# Hard per-feed bound, newest kept, whatever the retention says.
FIRST_SEEN_MAX_PER_FEED = 5000


def first_seen_key(guid_or_link: str) -> str:
    """Stable store key for one item identity (GUID or link)."""
    return hashlib.sha256(guid_or_link.strip().encode("utf-8")).hexdigest()[:16]


class FirstSeenStore:
    """In-memory view of ``first-seen.json``; thread-safe for the engine.

    The generation engine processes sites concurrently, so one store is
    loaded per run, shared by every ``generate_rss`` call, and saved once
    at the end. A corrupt or missing file degrades to an empty store --
    the previous-feed lookup still covers the common case.
    """

    def __init__(self, path: Path, feeds: dict[str, dict[str, datetime]] | None = None):
        self._path = path
        self._feeds: dict[str, dict[str, datetime]] = feeds or {}
        self._lock = threading.Lock()
        self._dirty = False

    @classmethod
    def load(cls, feeds_dir: Path) -> FirstSeenStore:
        path = feeds_dir / FIRST_SEEN_FILENAME
        feeds: dict[str, dict[str, datetime]] = {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls(path)
        raw = data.get("feeds") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            return cls(path)
        for filename, entries in raw.items():
            if not isinstance(filename, str) or not isinstance(entries, dict):
                continue
            parsed: dict[str, datetime] = {}
            for key, stamp in entries.items():
                if not isinstance(key, str) or not isinstance(stamp, str):
                    continue
                try:
                    when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                except ValueError:
                    continue
                parsed[key] = when if when.tzinfo else when.replace(tzinfo=UTC)
            if parsed:
                feeds[filename] = parsed
        return cls(path, feeds)

    def lookup(self, feed_file: str, *identities: str) -> datetime | None:
        """Earliest recorded first-seen for any of the item's identities."""
        with self._lock:
            entries = self._feeds.get(feed_file) or {}
            hits = [
                entries[first_seen_key(identity)]
                for identity in identities
                if identity and identity.strip()
                and first_seen_key(identity) in entries
            ]
        return min(hits) if hits else None

    def record(
        self,
        feed_file: str,
        identities: list[str],
        when: datetime,
        *,
        now: datetime | None = None,
    ) -> None:
        """Remember ``when`` for an item, keeping the earliest stamp seen.

        Recording an item that is still published refreshes its retention
        window only in the sense that the entry is re-pruned against
        ``now``; the stamp itself never moves later, or a long-lived item
        would slowly drift its pubDate forward.
        """
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        now = now or datetime.now(UTC)
        if when > now:  # a future stamp is a release date, not first-seen
            return
        with self._lock:
            entries = self._feeds.setdefault(feed_file, {})
            for identity in identities:
                if not identity or not identity.strip():
                    continue
                key = first_seen_key(identity)
                existing = entries.get(key)
                if existing is None or when < existing:
                    entries[key] = when
                    self._dirty = True
            self._prune_locked(feed_file, now)

    def _prune_locked(self, feed_file: str, now: datetime) -> None:
        entries = self._feeds.get(feed_file)
        if not entries:
            return
        cutoff = now - FIRST_SEEN_RETENTION
        kept = {k: v for k, v in entries.items() if v >= cutoff}
        if len(kept) > FIRST_SEEN_MAX_PER_FEED:
            newest = sorted(kept.items(), key=lambda kv: kv[1], reverse=True)
            kept = dict(newest[:FIRST_SEEN_MAX_PER_FEED])
        if kept != entries:
            self._dirty = True
        if kept:
            self._feeds[feed_file] = kept
        else:
            self._feeds.pop(feed_file, None)

    def prune_all(self, *, now: datetime | None = None) -> None:
        """Drop expired entries everywhere, including feeds not regenerated."""
        now = now or datetime.now(UTC)
        with self._lock:
            for feed_file in list(self._feeds):
                self._prune_locked(feed_file, now)

    def save(self, *, now: datetime | None = None) -> Path:
        """Atomically rewrite the store file (pruning first)."""
        now = now or datetime.now(UTC)
        self.prune_all(now=now)
        with self._lock:
            document = {
                "schema": FIRST_SEEN_SCHEMA,
                "generated_at": now.astimezone(UTC).isoformat(timespec="seconds"),
                "feeds": {
                    filename: {
                        key: stamp.astimezone(UTC).isoformat(timespec="seconds")
                        for key, stamp in sorted(entries.items())
                    }
                    for filename, entries in sorted(self._feeds.items())
                },
            }
            self._dirty = False
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self._path.parent, prefix=self._path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(document, indent=1, sort_keys=True) + "\n")
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
        return self._path

    @property
    def dirty(self) -> bool:
        return self._dirty

    def __len__(self) -> int:
        with self._lock:
            return sum(len(entries) for entries in self._feeds.values())
