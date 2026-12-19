from __future__ import annotations

import atexit
import json
import math
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field, replace

import httpx

from core.logging_utils import get_logger

logger = get_logger(__name__)

TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE = "https://image.tmdb.org/t/p/w500"

# API calls are rate-limited to 4/sec; keep the throttle between requests.
MIN_GAP_SECONDS = 0.25

# Disk-backed result cache so a poster/year fetched today serves tomorrow's
# feed of the same movie/series without another API call. Hits live 30 days
# (posters/years are stable); negative results expire in 5 days so titles
# added to TMDb later get another chance to resolve.
TMDB_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "tmdb_cache.json"
)
HIT_TTL_SECONDS = 30 * 24 * 3600
MISS_TTL_SECONDS = 5 * 24 * 3600
# The disk cache is restored from CI cache every run and only ever
# grew: expired/schema-stale entries were skipped on read but never
# removed, and every title ever searched stayed forever. Prune on
# flush and cap the entry count (oldest first).
MAX_CACHE_ENTRIES = 5000
# A stamp this far in the future is clock skew/corruption, not a
# fresh entry: without the clamp it would be immortal (age < 0 < TTL).
FUTURE_STAMP_SKEW_SECONDS = 3600

# Bump when MovieInfo gains a field the enricher depends on, or when the cache
# *semantics* change in a way stale entries would fight. imdb_id is why this is
# 2: entries from before it exist carry no imdb_id, and without the bump every
# cached film would keep its /find search link for the full 30-day hit TTL.
# Version 3 is the "no negative-caching on an unreachable API" bump: a schema-2
# run under rate-limit pressure stored 5-day misses for titles that DO exist,
# which froze their /find search links until the TTL. Only a 200-with-empty
# response is a definitive negative; transport and all-keys-429 failures may be
# transient, so they are never cached, and this tag throws the poisoned
# entries away.
# Bumped for the `overview` field: entries written before it existed carry no
# synopsis, so a schema change makes the one-time backfill fetch it.
# Version 5: rating/runtime/genres/cast/backdrop/trailer on MovieInfo and the
# episode records -- old entries carry none of them, so they must not serve
# the metadata line for the rest of their 30-day TTL.
CACHE_SCHEMA = 5

_last_request = 0.0

# Run counters, published per feed in feed-stats.json (the enrich step
# diffs a snapshot around each streaming feed). Before these existed a
# 429 storm or a dead key looked exactly like "no posters today".
_COUNTERS = {"calls": 0, "cache_hits": 0, "rate_limited": 0, "errors": 0}


def counters_snapshot() -> dict[str, int]:
    """Copy of the TMDb run counters (calls/cache_hits/rate_limited/errors)."""
    return dict(_COUNTERS)


def counters_delta(before: dict[str, int]) -> dict[str, int]:
    """Counter movement since ``before`` (a counters_snapshot())."""
    return {key: _COUNTERS[key] - before.get(key, 0) for key in _COUNTERS}


@dataclass
class MovieInfo:
    poster_url: str | None = None
    year: str | None = None
    title: str | None = None
    release_date: str | None = None
    tmdb_id: int | None = None
    media_type: str | None = None  # "movie" or "tv"
    # TMDb's plot summary. The enricher publishes it as the item's synopsis;
    # for an episode item this is the *series* overview (no extra API call).
    overview: str | None = None
    # IMDb id ("tt…"), so the enricher can write a direct /title/ link instead
    # of a /find search URL. Populated from TMDb details (movie) / external_ids
    # (tv) and from find_by_imdb().
    imdb_id: str | None = None
    # The "is it worth watching" facts the details payload always carried and
    # the enricher used to throw away: rating, runtime, genres, top cast,
    # director/creator, backdrop and the official trailer. All optional --
    # a search hit has votes but no runtime/genres-by-name, so the enricher
    # degrades to whatever is present and fetches details to fill the rest.
    vote_average: float | None = None
    vote_count: int | None = None
    runtime_minutes: int | None = None
    genres: list[str] = field(default_factory=list)
    cast: list[str] = field(default_factory=list)
    director: str | None = None
    backdrop_url: str | None = None
    trailer_url: str | None = None

    def _as_dict(self) -> dict:
        return {
            "poster_url": self.poster_url,
            "year": self.year,
            "title": self.title,
            "release_date": self.release_date,
            "tmdb_id": self.tmdb_id,
            "media_type": self.media_type,
            "overview": self.overview,
            "imdb_id": self.imdb_id,
            "vote_average": self.vote_average,
            "vote_count": self.vote_count,
            "runtime_minutes": self.runtime_minutes,
            "genres": list(self.genres),
            "cast": list(self.cast),
            "director": self.director,
            "backdrop_url": self.backdrop_url,
            "trailer_url": self.trailer_url,
        }

    @classmethod
    def _from_dict(cls, raw: object) -> MovieInfo:
        # The disk cache is restored CI state, not trusted input: a
        # hand-edited or half-written entry must degrade to "no info",
        # never crash the enrich step or poison fields with wrong types.
        if not isinstance(raw, dict):
            return cls()

        def _str(value: object) -> str | None:
            return value if isinstance(value, str) and value else None

        def _num(value: object) -> float | None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            return float(value) if math.isfinite(value) else None

        def _int(value: object) -> int | None:
            num = _num(value)
            return int(num) if num is not None else None

        def _str_list(value: object) -> list[str]:
            if not isinstance(value, list):
                return []
            return [v for v in value if isinstance(v, str)]

        return cls(
            poster_url=_str(raw.get("poster_url")),
            year=_str(raw.get("year")),
            title=_str(raw.get("title")),
            release_date=_str(raw.get("release_date")),
            tmdb_id=_int(raw.get("tmdb_id")),
            media_type=_str(raw.get("media_type")),
            overview=_str(raw.get("overview")),
            imdb_id=_str(raw.get("imdb_id")),
            vote_average=_num(raw.get("vote_average")),
            vote_count=_int(raw.get("vote_count")),
            runtime_minutes=_int(raw.get("runtime_minutes")),
            genres=_str_list(raw.get("genres")),
            cast=_str_list(raw.get("cast")),
            director=_str(raw.get("director")),
            backdrop_url=_str(raw.get("backdrop_url")),
            trailer_url=_str(raw.get("trailer_url")),
        )

    def copy(self) -> MovieInfo:
        """An independent copy: cached instances are shared across feeds,
        and a caller mutating one (enrichers fill fields in) must not
        rewrite what every other feed then reads from the cache."""
        return replace(self, genres=list(self.genres), cast=list(self.cast))


@dataclass
class EpisodeInfo:
    """One episode's own facts, so an episode item is not the series repeated."""

    name: str | None = None
    overview: str | None = None
    air_date: str | None = None
    runtime_minutes: int | None = None
    vote_average: float | None = None
    still_url: str | None = None

    def _as_dict(self) -> dict:
        return {
            "name": self.name,
            "overview": self.overview,
            "air_date": self.air_date,
            "runtime_minutes": self.runtime_minutes,
            "vote_average": self.vote_average,
            "still_url": self.still_url,
        }

    @classmethod
    def _from_dict(cls, raw: object) -> EpisodeInfo:
        if not isinstance(raw, dict):
            return cls()

        def _str(value: object) -> str | None:
            return value if isinstance(value, str) and value else None

        runtime = raw.get("runtime_minutes")
        vote = raw.get("vote_average")
        return cls(
            name=_str(raw.get("name")),
            overview=_str(raw.get("overview")),
            air_date=_str(raw.get("air_date")),
            runtime_minutes=(
                int(runtime)
                if isinstance(runtime, (int, float))
                and not isinstance(runtime, bool)
                and math.isfinite(runtime)
                else None
            ),
            vote_average=(
                float(vote)
                if isinstance(vote, (int, float))
                and not isinstance(vote, bool)
                and math.isfinite(vote)
                else None
            ),
            still_url=_str(raw.get("still_url")),
        )


# In-memory caches. id_cache holds lookup results for a TMDb/IMDb id; the
# search cache stores title→result lookups so repeated searches of the same
# series/movie (multiple feeds, multiple episodes) cost one API call per run.
id_cache: dict[str, MovieInfo] = {}
search_cache: dict[str, MovieInfo] = {}

# Disk cache: {key: {"ts": 1735500000, "info": {...}}} persisted across runs.
_disk_cache: dict[str, dict] | None = None
_disk_dirty: bool = False


def _cache_key(media_type: str, tmdb_id: int) -> str:
    return f"{media_type}:{tmdb_id}"


def _normalize_search_title(title: str) -> str:
    """Fold title to a cache key.

    Diacritics fold to their base letters (Amélie == Amelie) instead
    of being deleted (the old [^a-z0-9] strip turned Amélie into
    "amlie"), and non-Latin scripts keep their letters: every CJK
    title used to fold to the empty string, so all of them shared
    one cache entry for 30 days.
    """
    folded = unicodedata.normalize("NFKD", title.casefold())
    return "".join(ch for ch in folded if ch.isalnum())


def _search_key(media_type: str, title: str, year: str | None = None) -> str:
    return f"search:{media_type}:{_normalize_search_title(title)}:{year or ''}"


def _cache_disabled() -> bool:
    return bool(os.environ.get("TMDB_CACHE_DISABLE"))


def _get_api_keys() -> list[str]:
    """Return available TMDb API keys, primary first.

    A second key -- the primary's variable name with a trailing "2" -- is used
    when the primary is rate-limited (HTTP 429), so a burst of lookups (e.g.
    the one-time /find -> /title upgrade pass over every feed) does not stall
    the run. The failover name is built from the base rather than written as a
    second literal: gitleaks' generic-api-key rule reads two key-shaped tokens
    in a row as an assigned secret.
    """
    keys: list[str] = []
    for suffix in ("", "2"):
        key = os.environ.get("TMDB_API_KEY" + suffix)
        if key and key not in keys:
            keys.append(key)
    return keys


def _load_disk_cache() -> dict[str, dict]:
    global _disk_cache
    if _disk_cache is None:
        _disk_cache = {}
        if not _cache_disabled():
            try:
                with open(TMDB_CACHE_FILE, encoding="utf-8") as f:
                    raw = json.load(f)
                # A valid-JSON non-object (list/str/number) used to be
                # kept as-is and crash the first .get() on it.
                if isinstance(raw, dict):
                    _disk_cache = {
                        str(k): v for k, v in raw.items() if isinstance(v, dict)
                    }
            except (OSError, ValueError):
                _disk_cache = {}
    return _disk_cache


def _entry_fresh(entry: object, now: float | None = None) -> bool:
    """Whether a disk entry is well-formed, current-schema and in TTL."""
    if not isinstance(entry, dict) or entry.get("schema") != CACHE_SCHEMA:
        return False
    ts = entry.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return False
    if not math.isfinite(ts):
        return False
    now = time.time() if now is None else now
    if ts > now + FUTURE_STAMP_SKEW_SECONDS:
        return False
    ttl = HIT_TTL_SECONDS if entry.get("is_hit", True) else MISS_TTL_SECONDS
    return now - ts <= ttl


def _prune_disk_cache(disk: dict[str, dict]) -> None:
    """Drop expired/stale/malformed entries and cap the cache size."""
    now = time.time()
    for key in [k for k, v in disk.items() if not _entry_fresh(v, now)]:
        del disk[key]
    if len(disk) > MAX_CACHE_ENTRIES:
        by_age = sorted(disk, key=lambda k: disk[k].get("ts") or 0)
        for key in by_age[: len(disk) - MAX_CACHE_ENTRIES]:
            del disk[key]


def _flush_disk_cache() -> None:
    global _disk_dirty
    if not _disk_dirty or _cache_disabled():
        return
    try:
        _prune_disk_cache(_load_disk_cache())
        os.makedirs(os.path.dirname(TMDB_CACHE_FILE), exist_ok=True)
        tmp = TMDB_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_load_disk_cache(), f, ensure_ascii=False)
        os.replace(tmp, TMDB_CACHE_FILE)
    except OSError as exc:
        logger.warning("tmdb.cache_write_failed", error=str(exc))
    finally:
        _disk_dirty = False


atexit.register(_flush_disk_cache)


def _store_cache(key: str, info: MovieInfo, *, is_hit: bool, ts: float | None = None) -> None:
    """Record a result in memory and on disk (write-through, flushed at exit)."""
    global _disk_dirty
    if _cache_disabled():
        return
    # Store a copy: the caller keeps (and may mutate) `info`.
    stored = info.copy()
    id_cache[key] = stored
    search_cache[key] = stored

    disk = _load_disk_cache()
    disk[key] = {
        "ts": ts if ts is not None else time.time(),
        "is_hit": is_hit,
        "schema": CACHE_SCHEMA,
        "info": info._as_dict(),
    }
    _disk_dirty = True


def _lookup_cache(key: str) -> MovieInfo | None:
    """Return a fresh cached result (memory then disk), None if absent/stale."""
    if _cache_disabled():
        return None

    if key in id_cache or key in search_cache:
        _COUNTERS["cache_hits"] += 1
        info = id_cache.get(key) or search_cache.get(key)
        # Hand out a copy: the cached instance is shared across feeds
        # and callers mutate what they are given.
        return info.copy() if info is not None else None

    disk = _load_disk_cache()
    entry = disk.get(key)
    if not _entry_fresh(entry):
        return None

    _COUNTERS["cache_hits"] += 1
    info = MovieInfo._from_dict(entry.get("info"))
    search_cache[key] = info
    return info.copy()


def _rate_limit() -> None:
    global _last_request
    now = time.monotonic()
    gap = now - _last_request
    if gap < MIN_GAP_SECONDS:
        time.sleep(MIN_GAP_SECONDS - gap)
    _last_request = time.monotonic()


# Per-key run state. A 401/403 key is dead for the whole run (revoked
# or wrong): retrying it on every item multiplied calls and log noise
# without ever succeeding. A 429 key cools down until its Retry-After
# (capped) instead of being hammered by the next item immediately.
_dead_keys: set[str] = set()
_key_cooldown_until: dict[str, float] = {}
MAX_COOLDOWN_SECONDS = 120.0
DEFAULT_COOLDOWN_SECONDS = 30.0


def _reset_key_state() -> None:
    """Forget dead/cooled keys (tests; a fresh process starts clean)."""
    _dead_keys.clear()
    _key_cooldown_until.clear()


def _retry_after_seconds(resp: httpx.Response) -> float:
    headers = getattr(resp, "headers", None)
    raw = headers.get("Retry-After") if headers else None
    try:
        seconds = float(raw) if raw else DEFAULT_COOLDOWN_SECONDS
    except (TypeError, ValueError):
        seconds = DEFAULT_COOLDOWN_SECONDS
    return max(0.0, min(seconds, MAX_COOLDOWN_SECONDS))


def _api_get(path: str, params: dict[str, str]) -> httpx.Response | None:
    """GET a TMDb endpoint, rotating keys on 429/401/403.

    Returns the first usable response, or None when every key is
    dead, cooling down, rate-limited or errored. Callers keep their
    existing 404 / raise_for_status handling.
    """
    for api_key in _get_api_keys():
        if api_key in _dead_keys:
            continue
        if _key_cooldown_until.get(api_key, 0.0) > time.monotonic():
            continue
        _rate_limit()
        _COUNTERS["calls"] += 1
        try:
            resp = httpx.get(
                f"{TMDB_BASE}{path}",
                params={**params, "api_key": api_key},
                timeout=10,
                # Ambient HTTP_PROXY/NO_PROXY must not reroute or break API
                # calls; the pipeline proxy, where one is configured, comes
                # only from RSS_GENERATOR_PROXY_URL.
                trust_env=False,
            )
        except httpx.HTTPError:
            _COUNTERS["errors"] += 1
            continue
        if resp.status_code == 429:
            _COUNTERS["rate_limited"] += 1
            _key_cooldown_until[api_key] = (
                time.monotonic() + _retry_after_seconds(resp)
            )
            logger.warning("tmdb.rate_limited", key_suffix=api_key[-4:])
            continue
        if resp.status_code in (401, 403):
            _COUNTERS["errors"] += 1
            _dead_keys.add(api_key)
            logger.warning(
                "tmdb.key_rejected",
                status=resp.status_code,
                key_suffix=api_key[-4:],
            )
            continue
        if resp.status_code >= 400:
            _COUNTERS["errors"] += 1
        return resp
    return None


def movie_lookup(tmdb_id: int) -> MovieInfo:
    key = _cache_key("movie", tmdb_id)
    cached = _lookup_cache(key)
    if cached is not None:
        return cached

    result = _fetch("movie", tmdb_id)
    if result is None:
        # The API was unreachable or every key rate-limited. That is not a
        # negative answer, so no miss is cached (a cached miss keeps the film
        # without an IMDb link for its whole TTL).
        return MovieInfo()
    _store_cache(key, result, is_hit=bool(result.poster_url or result.year or result.title))
    return result


def tv_lookup(tmdb_id: int) -> MovieInfo:
    key = _cache_key("tv", tmdb_id)
    cached = _lookup_cache(key)
    if cached is not None:
        return cached

    result = _fetch("tv", tmdb_id)
    if result is None:
        return MovieInfo()
    _store_cache(key, result, is_hit=bool(result.poster_url or result.year or result.title))
    return result


def _trailer_url(data: dict) -> str | None:
    """The official YouTube trailer from an appended ``videos`` payload.

    Official Trailer first, then any Trailer, then a Teaser -- a direct
    ``watch?v=`` link beats the YouTube search the enricher used to write.
    Only YouTube keys are usable; other sites' keys are not watch URLs.
    """
    videos = ((data.get("videos") or {}).get("results")) or []
    candidates = [
        v for v in videos
        if isinstance(v, dict)
        and (v.get("site") or "").lower() == "youtube"
        and v.get("key")
        and re.fullmatch(r"[A-Za-z0-9_-]{6,}", str(v["key"]))
    ]
    for want_type, want_official in (
        ("trailer", True), ("trailer", False), ("teaser", True), ("teaser", False),
    ):
        for video in candidates:
            if (video.get("type") or "").lower() != want_type:
                continue
            if want_official and not video.get("official"):
                continue
            return f"https://www.youtube.com/watch?v={video['key']}"
    return None


def _credits(data: dict, media_type: str) -> tuple[list[str], str | None]:
    """Top-3 cast names and the director (movie) / creator (tv)."""
    credits = data.get("credits") or {}
    cast = [
        str(person["name"]).strip()
        for person in (credits.get("cast") or [])
        if isinstance(person, dict) and person.get("name")
    ][:3]
    director = None
    if media_type == "movie":
        for person in credits.get("crew") or []:
            if isinstance(person, dict) and person.get("job") == "Director" and person.get("name"):
                director = str(person["name"]).strip()
                break
    else:
        creators = [
            str(person["name"]).strip()
            for person in (data.get("created_by") or [])
            if isinstance(person, dict) and person.get("name")
        ]
        director = ", ".join(creators[:2]) or None
    return cast, director


def _runtime_minutes(data: dict, media_type: str) -> int | None:
    if media_type == "movie":
        runtime = data.get("runtime")
    else:
        runtimes = data.get("episode_run_time") or []
        runtime = runtimes[0] if runtimes else None
    return int(runtime) if isinstance(runtime, (int, float)) and runtime > 0 else None


def episode_lookup(tv_id: int, season: int, episode: int) -> EpisodeInfo:
    """Episode name/overview/air date/still for one episode, disk-cached.

    An aired episode's facts never change, so the hit TTL is the same 30
    days as a poster; a miss (episode not on TMDb yet) expires in 5. An
    unreachable API caches nothing, same rule as the title lookups.
    """
    key = f"episode:{tv_id}:{season}:{episode}"
    if not _cache_disabled():
        disk = _load_disk_cache()
        entry = disk.get(key)
        if _entry_fresh(entry):
            return EpisodeInfo._from_dict(entry.get("info"))
    if not _get_api_keys():
        return EpisodeInfo()
    resp = _api_get(f"/tv/{tv_id}/season/{season}/episode/{episode}", {})
    if resp is None:
        return EpisodeInfo()
    try:
        if resp.status_code == 404:
            info = EpisodeInfo()
        else:
            resp.raise_for_status()
            data = resp.json()
            still = data.get("still_path")
            runtime = data.get("runtime")
            vote = data.get("vote_average")
            info = EpisodeInfo(
                name=(data.get("name") or "").strip() or None,
                overview=(data.get("overview") or "").strip() or None,
                air_date=data.get("air_date") or None,
                runtime_minutes=(
                    int(runtime) if isinstance(runtime, (int, float)) and runtime > 0 else None
                ),
                vote_average=float(vote) if isinstance(vote, (int, float)) and vote > 0 else None,
                still_url=f"https://image.tmdb.org/t/p/w780{still}" if still else None,
            )
    except Exception as exc:
        logger.warning(
            "tmdb.episode_lookup_failed", tv_id=tv_id, season=season,
            episode=episode, error=str(exc),
        )
        return EpisodeInfo()
    if not _cache_disabled():
        global _disk_dirty
        _load_disk_cache()[key] = {
            "ts": time.time(),
            "is_hit": bool(info.name or info.overview),
            "schema": CACHE_SCHEMA,
            "info": info._as_dict(),
        }
        _disk_dirty = True
    return info


def _tv_external_imdb(tv_id: int) -> str | None:
    """IMDb id for a series, via TMDb's external_ids endpoint.

    A series' ``/tv/{id}`` payload has no ``imdb_id`` (unlike a movie's), so the
    direct title link for a TV item needs this second call. Its own failures are
    swallowed: a missing IMDb id costs a search-style link, not the poster.
    """
    resp = _api_get(f"/tv/{tv_id}/external_ids", {})
    if resp is None:
        return None
    try:
        resp.raise_for_status()
        return (resp.json() or {}).get("imdb_id") or None
    except Exception:
        return None


def _fetch(media_type: str, tmdb_id: int, imdb_id: str | None = None) -> MovieInfo | None:
    """Details for one TMDb id; None when the API could not be reached.

    None means "no answer", never "not found": a transport failure or an
    all-keys-429 is transient and must not be turned into a cached miss. ``404``
    and an empty body are real answers and come back as an empty MovieInfo.
    """
    if not _get_api_keys():
        return None

    # One call carries everything the item renders: credits for cast/director,
    # videos for the direct trailer, external_ids for a series' IMDb id.
    resp = _api_get(
        f"/{media_type}/{tmdb_id}",
        {"append_to_response": "credits,videos,external_ids"},
    )
    if resp is None:
        return None
    try:
        if resp.status_code == 404:
            return MovieInfo()
        resp.raise_for_status()
        data = resp.json()

        poster_url: str | None = None
        poster = data.get("poster_path")
        if poster:
            poster_url = f"{TMDB_IMAGE}{poster}"

        year: str | None = None
        date_key = "release_date" if media_type == "movie" else "first_air_date"
        date_str = data.get(date_key) or ""
        if len(date_str) >= 4:
            year = date_str[:4]

        title: str | None = None
        raw = data.get("title") or data.get("name")
        if raw:
            title = raw.strip()

        # The direct IMDb link needs the id, and TMDb carries it for movies in
        # the details payload and for series only under /external_ids.
        imdb = imdb_id
        if not imdb and media_type == "movie":
            imdb = data.get("imdb_id") or None
        if not imdb and media_type == "tv":
            imdb = (data.get("external_ids") or {}).get("imdb_id") or None
            if not imdb:
                imdb = _tv_external_imdb(tmdb_id)

        cast, director = _credits(data, media_type)
        vote = data.get("vote_average")
        votes = data.get("vote_count")
        backdrop = data.get("backdrop_path")
        return MovieInfo(
            poster_url=poster_url,
            year=year,
            title=title,
            release_date=date_str if len(date_str) >= 4 else None,
            tmdb_id=tmdb_id,
            media_type=media_type,
            overview=(data.get("overview") or "").strip() or None,
            imdb_id=imdb,
            vote_average=float(vote) if isinstance(vote, (int, float)) and vote > 0 else None,
            vote_count=int(votes) if isinstance(votes, (int, float)) and votes > 0 else None,
            runtime_minutes=_runtime_minutes(data, media_type),
            genres=[
                str(genre["name"]).strip()
                for genre in (data.get("genres") or [])
                if isinstance(genre, dict) and genre.get("name")
            ],
            cast=cast,
            director=director,
            backdrop_url=(
                f"https://image.tmdb.org/t/p/w780{backdrop}" if backdrop else None
            ),
            trailer_url=_trailer_url(data),
        )
    except Exception as exc:
        logger.warning(
            "tmdb.lookup_failed",
            media_type=media_type,
            tmdb_id=tmdb_id,
            error=str(exc),
        )
        # The response was not usable; treat like an unreachable API so no
        # negative entry is cached for a film that may resolve next run.
        return None


def find_by_imdb(imdb_id: str) -> MovieInfo:
    """Look up a movie by IMDb ID using TMDb's find endpoint."""
    if not _get_api_keys():
        return MovieInfo()

    key = f"imdb:{imdb_id}"
    cached = _lookup_cache(key)
    if cached is not None:
        return cached

    resp = _api_get(f"/find/{imdb_id}", {"external_source": "imdb_id"})
    if resp is None:
        # Unreachable/rate-limited is not a negative answer; do not cache it.
        return MovieInfo()
    try:
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("tmdb.imdb_find_failed", imdb_id=imdb_id, error=str(exc))
        return MovieInfo()

    results = data.get("movie_results") or data.get("tv_results") or []
    if not results:
        # A real 200 with no results is a definitive negative: cache the miss.
        empty = MovieInfo()
        _store_cache(key, empty, is_hit=False)
        return empty

    entry = results[0]
    tmdb_id = entry["id"]
    media_type = "movie" if entry.get("media_type") == "movie" or "title" in entry else "tv"
    result = _fetch(media_type, tmdb_id, imdb_id=imdb_id)
    if result is None:
        return MovieInfo()
    result.tmdb_id = tmdb_id
    result.media_type = media_type
    result.imdb_id = imdb_id
    _store_cache(key, result, is_hit=bool(result.poster_url or result.year or result.title))
    return result


def _pick_search_result(
    results: list[dict], title: str | None = None
) -> dict | None:
    """The search hit to trust: exact title first, then poster, then top.

    TMDb regularly returns a thin partial match (no ``poster_path``) above a
    fuller one, so taking ``results[0]`` alone loses the poster for a title we
    did in fact match. But "first with a poster" alone is relevance-blind:
    a same-franchise sequel with artwork beat the exact-title hit without
    one. Exact normalized title (title/name/original_*) outranks poster
    presence; among exact hits, one with a poster wins.
    """
    if not results:
        return None
    if title:
        wanted = _normalize_search_title(title)
        exact = [
            entry
            for entry in results
            if wanted
            and wanted
            in {
                _normalize_search_title(str(entry.get(field) or ""))
                for field in ("title", "name", "original_title", "original_name")
            }
        ]
        for entry in exact:
            if entry.get("poster_path"):
                return entry
        if exact:
            return exact[0]
    for entry in results:
        if entry.get("poster_path"):
            return entry
    return results[0]


def search_movie(title: str, year: str | None = None) -> MovieInfo:
    """Search TMDb by title for year/poster. Optional year param narrows results."""
    if not _get_api_keys():
        return MovieInfo()

    key = _search_key("movie", title, year)
    cached = _lookup_cache(key)
    if cached is not None:
        return cached

    try:
        params: dict[str, str | int] = {"query": title}
        if year:
            params["year"] = int(year)
        resp = _api_get("/search/movie", params)
        if resp is None:
            # Unreachable/rate-limited: not a negative answer, so no miss cache.
            return MovieInfo()
        resp.raise_for_status()
        data = resp.json()
        results = data.get("results") or []
        entry = _pick_search_result(results, title)
        if entry is None:
            _store_cache(key, MovieInfo(), is_hit=False)
            return MovieInfo()

        tmdb_id = entry["id"]
        poster_path = entry.get("poster_path")
        poster_url = f"{TMDB_IMAGE}{poster_path}" if poster_path else None
        date_str = entry.get("release_date") or ""
        movie_year = date_str[:4] if len(date_str) >= 4 else None
        movie_title = (entry.get("title") or "").strip() or None

        result = MovieInfo(
            poster_url=poster_url,
            year=movie_year,
            title=movie_title,
            release_date=date_str if len(date_str) >= 4 else None,
            tmdb_id=tmdb_id,
            media_type="movie",
            overview=(entry.get("overview") or "").strip() or None,
            vote_average=(
                float(entry["vote_average"])
                if isinstance(entry.get("vote_average"), (int, float))
                and entry["vote_average"] > 0
                else None
            ),
            vote_count=(
                int(entry["vote_count"])
                if isinstance(entry.get("vote_count"), (int, float))
                and entry["vote_count"] > 0
                else None
            ),
            backdrop_url=(
                f"https://image.tmdb.org/t/p/w780{entry['backdrop_path']}"
                if entry.get("backdrop_path")
                else None
            ),
        )
        # Deliberately *not* stored under the id key. A search hit carries no
        # imdb_id (the endpoint does not return one), and the enricher's
        # follow-up movie_lookup() must reach _fetch() to learn it -- caching the
        # partial record under the id key made that lookup a no-op and left
        # every searched film with a /find link instead of /title/tt…/.
        _store_cache(key, result, is_hit=True)
        return result
    except Exception as exc:
        logger.warning("tmdb.search_failed", title=title, error=str(exc))
        return MovieInfo()


def search_tv(title: str, year: str | None = None) -> MovieInfo:
    """Search TMDb by title for a TV series year/poster (mirrors search_movie)."""
    if not _get_api_keys():
        return MovieInfo()

    key = _search_key("tv", title, year)
    cached = _lookup_cache(key)
    if cached is not None:
        return cached

    try:
        params: dict[str, str | int] = {"query": title}
        if year:
            # /search/tv filters by first air year via first_air_date_year.
            params["first_air_date_year"] = int(year)
        resp = _api_get("/search/tv", params)
        if resp is None:
            # Unreachable/rate-limited: not a negative answer, so no miss cache.
            return MovieInfo()
        resp.raise_for_status()
        data = resp.json()
        results = data.get("results") or []
        entry = _pick_search_result(results, title)
        if entry is None:
            _store_cache(key, MovieInfo(), is_hit=False)
            return MovieInfo()

        tmdb_id = entry["id"]
        poster_path = entry.get("poster_path")
        poster_url = f"{TMDB_IMAGE}{poster_path}" if poster_path else None
        date_str = entry.get("first_air_date") or ""
        series_year = date_str[:4] if len(date_str) >= 4 else None
        series_title = (entry.get("name") or "").strip() or None

        result = MovieInfo(
            poster_url=poster_url,
            year=series_year,
            title=series_title,
            release_date=date_str if len(date_str) >= 4 else None,
            tmdb_id=tmdb_id,
            media_type="tv",
            overview=(entry.get("overview") or "").strip() or None,
            vote_average=(
                float(entry["vote_average"])
                if isinstance(entry.get("vote_average"), (int, float))
                and entry["vote_average"] > 0
                else None
            ),
            vote_count=(
                int(entry["vote_count"])
                if isinstance(entry.get("vote_count"), (int, float))
                and entry["vote_count"] > 0
                else None
            ),
            backdrop_url=(
                f"https://image.tmdb.org/t/p/w780{entry['backdrop_path']}"
                if entry.get("backdrop_path")
                else None
            ),
        )
        # Same reasoning as search_movie: a series' imdb_id lives under
        # /tv/{id}/external_ids, so the search hit must not shadow the details
        # lookup that fetches it.
        _store_cache(key, result, is_hit=True)
        return result
    except Exception as exc:
        logger.warning("tmdb.search_tv_failed", title=title, error=str(exc))
        return MovieInfo()


def poster_for_movie(tmdb_id: int) -> str | None:
    return movie_lookup(tmdb_id).poster_url


def poster_for_tv(tmdb_id: int) -> str | None:
    return tv_lookup(tmdb_id).poster_url