"""Identity-based item GUIDs for mirror (primary/backup) feeds.

A mirror pair publishes the same catalog from two hosts, so the item
link -- the GUID everywhere else -- differs by source: the same movie
served by the backup would reappear unread in Inoreader the hour the
primary hiccups. For feeds with a ``backup_site`` the GUID is derived
from what the item *is* instead of where it was fetched from:

- movie:   normalised title + year (title year first, then a year in
  the link slug -- fsonline/seriale-online titles carry no year but
  their slugs do; filmehd titles carry the year and its slug year
  sometimes disagrees, so the title wins there)
- episode: normalised series title + season/episode. The episode
  title and the series year are dropped: one mirror may state them
  and the other not, and neither is the episode's identity.

Normalisation folds case, accents and punctuation, so
``My Sibling's Romance`` and ``My Siblings Romance`` agree. The feed's
primary site name namespaces the GUID, so the same title in two
catalogs stays two items. Renaming a primary site therefore
reshuffles its GUIDs once -- the same one-time cost as renaming the
feed file, and the reason both happen together.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlparse

# "Title - 1x3", 'Title (2025) - 1x3 "Episode name"', "Title S01E03".
_EPISODE_X_RE = re.compile(
    r"^(?P<title>.+?)\s*[-–—]\s*(?P<season>\d{1,2})x(?P<episode>\d{1,3})\b",
    re.IGNORECASE,
)
_EPISODE_SE_RE = re.compile(
    r"^(?P<title>.+?)\s*[-–—]?\s*S(?P<season>\d{1,2})E(?P<episode>\d{1,3})\b",
    re.IGNORECASE,
)
_YEAR_PAREN_RE = re.compile(r"\((?:19|20)\d{2}\)")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_SLUG_YEAR_RE = re.compile(r"[-_/]((?:19|20)\d{2})(?:[-_/]|$)")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalise_title(title: str) -> str:
    """Fold a title to its identity form: lowercase, no accents/punct."""
    folded = unicodedata.normalize("NFKD", title or "")
    ascii_only = "".join(ch for ch in folded if not unicodedata.combining(ch))
    # Apostrophes vanish rather than becoming a word break, so
    # "Sibling's" and "Siblings" (one mirror drops the quote) agree.
    ascii_only = ascii_only.replace("'", "").replace("’", "")
    return _NON_ALNUM_RE.sub("-", ascii_only.lower()).strip("-")


def _slug_year(link: str) -> str | None:
    path = urlparse(link or "").path
    match = _SLUG_YEAR_RE.search(path)
    return match.group(1) if match else None


def identity_guid(*, namespace: str, kind: str, title: str, link: str) -> str:
    """Stable GUID for one catalog item, independent of the source host.

    ``namespace`` is the primary site's name; ``kind`` is the feed's
    resolved kind (``movie`` / ``series``). A title that does not parse
    as an episode on a series feed falls back to the movie form
    (title + year) rather than failing: a GUID that is merely less
    precise beats a generation failure.
    """
    raw_title = " ".join((title or "").split())
    if kind == "series":
        match = _EPISODE_X_RE.match(raw_title) or _EPISODE_SE_RE.match(raw_title)
        if match:
            series = _YEAR_PAREN_RE.sub("", match.group("title")).strip(" -–—")
            return (
                f"urn:rss-generator:{namespace}:episode:"
                f"{normalise_title(series)}"
                f":s{int(match.group('season')):02d}"
                f"e{int(match.group('episode')):02d}"
            )
    year_match = _YEAR_RE.search(raw_title)
    year = year_match.group(1) if year_match else _slug_year(link)
    bare = _YEAR_PAREN_RE.sub("", raw_title).strip(" -–—")
    return (
        f"urn:rss-generator:{namespace}:movie:"
        f"{normalise_title(bare)}:{year or 'no-year'}"
    )
