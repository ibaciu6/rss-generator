import asyncio

import httpx

from scraper.fetcher import Fetcher, FetchResult, _get_random_headers


def test_random_headers_do_not_advertise_brotli() -> None:
    # httpx only auto-decodes gzip/deflate out of the box; advertising "br"
    # without a brotli decoder yields undecoded binary bodies (mojibake feeds).
    encoding = _get_random_headers()["Accept-Encoding"]
    assert "br" not in encoding.lower().split(",")


def test_random_headers_use_desktop_agents_only() -> None:
    # Mobile UAs trigger device-based redirects on some sites (e.g. Cinemagia
    # -> m.cinemagia.ro) which serve a different DOM and zero parseable items.
    for _ in range(50):
        ua = _get_random_headers()["User-Agent"]
        assert not any(
            marker in ua
            for marker in (
                "Android", "iPhone", "iPad", "iPod", "Mobile",
                "Windows Phone", "MQQBrowser", "CriOS", "FxiOS",
            )
        )


class _StrategyFetcher(Fetcher):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def close(self) -> None:
        return None

    def _build_strategy_chain(self, method: str, playwright_wait_selector=None, playwright_scroll_to=None, playwright_wait_until="load", referer=None, allow_playwright=True, user_agent=None):
        return [self._blocked, self._working]

    async def _blocked(self, url: str) -> FetchResult:
        self.calls.append("blocked")
        return FetchResult(url=url, content="cf-error-details", status_code=200)

    async def _working(self, url: str) -> FetchResult:
        self.calls.append("working")
        return FetchResult(url=url, content="<html>ok</html>", status_code=200)


def test_fetch_tries_next_strategy_when_validator_rejects_result() -> None:
    fetcher = _StrategyFetcher()

    def _validator(result: FetchResult) -> None:
        if "cf-error-details" in result.content:
            raise ValueError("blocked content")

    result = asyncio.run(fetcher.fetch("https://example.com", method="http", validator=_validator))

    assert result.content == "<html>ok</html>"
    assert fetcher.calls == ["blocked", "working"]


def test_fetcher_ignores_empty_proxy_env(monkeypatch) -> None:
    monkeypatch.setenv("RSS_GENERATOR_PROXY_URL", "   ")

    fetcher = Fetcher()
    try:
        assert fetcher._proxy_url is None
        assert isinstance(fetcher._client, httpx.AsyncClient)
    finally:
        asyncio.run(fetcher.close())


def test_fetcher_ignores_hostile_ambient_proxy_env(monkeypatch) -> None:
    """Ambient HTTP_PROXY/NO_PROXY must neither reroute scraping nor crash
    client construction: the only proxy is RSS_GENERATOR_PROXY_URL.

    A malformed NO_PROXY made httpx.AsyncClient() raise InvalidURL, which
    aborted whole runs; a well-formed HTTP_PROXY silently routed fetches
    through a proxy nobody configured for this pipeline.
    """
    monkeypatch.delenv("RSS_GENERATOR_PROXY_URL", raising=False)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(var, "::bad[")

    fetcher = Fetcher()  # must not raise
    try:
        assert fetcher._proxy_url is None
        assert isinstance(fetcher._client, httpx.AsyncClient)
    finally:
        asyncio.run(fetcher.close())
