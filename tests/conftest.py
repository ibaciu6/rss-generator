"""Hermetic test environment.

The publish workflow (update.yml) runs this suite with the pipeline's real
secrets in the environment and the TMDb disk cache restored from the
previous hourly run; tests.yml runs it with neither. Run 50371575110
(2026-12-18) failed in the publish job's test step on the same SHA that
passed tests.yml, so the suite must not depend on either difference:
every test starts with the pipeline env scrubbed and the TMDb cache
redirected to a per-test tmp file with in-memory caches reset. Tests
that need a key or a cache set them explicitly via monkeypatch.
"""

from __future__ import annotations

import pytest

# Env the publish workflow injects (update.yml) that must never leak into
# a test: API secrets, the public feed base, and the article proxy.
_PIPELINE_ENV = (
    "TMDB_API_KEY",
    "TMDB_API_KEY2",
    "PLAYER_TMDB_API_KEY",
    "OMDB_API_KEY",
    "TVMAZE_TOKEN",
    "RSS_FEED_PUBLIC_BASE",
    "RSS_GENERATOR_PROXY_URL",
    "TMDB_CACHE_DISABLE",
)


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch, tmp_path):
    for name in _PIPELINE_ENV:
        monkeypatch.delenv(name, raising=False)

    import core.tmdb as tmdb

    # Never read or write the restored CI cache (data/tmdb_cache.json):
    # its contents depend on the previous hourly run, not on the test.
    monkeypatch.setattr(tmdb, "TMDB_CACHE_FILE", str(tmp_path / "tmdb_cache.json"))
    tmdb.id_cache.clear()
    tmdb.search_cache.clear()
    tmdb._disk_cache = None
    tmdb._disk_dirty = False
    tmdb._reset_key_state()
    yield
    tmdb.id_cache.clear()
    tmdb.search_cache.clear()
    tmdb._disk_cache = None
    tmdb._disk_dirty = False
    tmdb._reset_key_state()
