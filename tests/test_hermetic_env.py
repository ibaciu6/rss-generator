"""Regression: the suite must pass under the publish workflow's env.

update.yml runs pytest with the pipeline secrets set and the TMDb cache
restored; tests.yml runs it bare. The 2026-12-18 publish run failed its
test step on a SHA that passed tests.yml, so conftest scrubs that env
and redirects the cache -- these tests pin that isolation. They fail
without conftest when the pipeline env is present (e.g. in update.yml).
"""

from __future__ import annotations

import os
from pathlib import Path

import core.tmdb as tmdb


def test_pipeline_secrets_are_scrubbed():
    for name in (
        "TMDB_API_KEY",
        "TMDB_API_KEY2",
        "PLAYER_TMDB_API_KEY",
        "OMDB_API_KEY",
        "TVMAZE_TOKEN",
        "RSS_FEED_PUBLIC_BASE",
        "RSS_GENERATOR_PROXY_URL",
    ):
        assert name not in os.environ, f"{name} leaked from the pipeline env"


def test_tmdb_cache_is_not_the_restored_ci_cache():
    cache = Path(tmdb.TMDB_CACHE_FILE)
    assert cache.name == "tmdb_cache.json"
    assert "data" not in cache.parts[-2:-1] or not str(cache).endswith(
        "data/tmdb_cache.json"
    )
    assert tmdb.id_cache == {}
    assert tmdb.search_cache == {}
    assert tmdb._disk_cache is None
