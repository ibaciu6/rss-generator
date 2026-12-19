from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from os import getenv

import anyio
import cloudscraper
import httpx
from tenacity import (
    RetryError,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

from core.logging_utils import get_logger
from core.url_safety import MAX_RESPONSE_BYTES, url_is_public

logger = get_logger(__name__)

# Desktop-only user agents. Mobile UAs trigger device-based redirects on some
# sites (e.g. Cinemagia -> m.cinemagia.ro) which serve a different DOM and
# yield zero parseable items. The pool is rebuilt on every process start, so a
# docker-worker import or module reload picks up new UAs without restarting.
def _build_user_agents():
    try:
        from fake_useragent import UserAgent
        ua = UserAgent()
        uas = [ua.random for _ in range(60)]
    except ImportError:
        uas = []
        for chrome in range(100, 210, 5):
            uas.append(f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome}.0.0.0 Safari/537.36")
            uas.append(f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome}.0.0.0 Safari/537.36")
            uas.append(f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome}.0.0.0 Safari/537.36 Edg/{chrome}.0.0.0")
        for fx in range(100, 210, 5):
            uas.append(f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{fx}.0) Gecko/20100101 Firefox/{fx}.0")
        for safari in range(15, 30):
            uas.append(f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/{safari}.0 Safari/605.1.15")

    # Strip mobile UAs so sites that redirect by device never serve their mobile DOM.
    desktop_uas = [
        ua
        for ua in uas
        if not any(
            marker in ua
            for marker in (
                "Android", "iPhone", "iPad", "iPod", "Mobile",
                "Windows Phone", "MQQBrowser", "CriOS", "FxiOS",
            )
        )
    ]
    return desktop_uas or uas

USER_AGENTS = _build_user_agents()


def _get_random_headers() -> dict:
    """Generate headers with a random user agent to avoid fingerprinting."""
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    }


# Default headers (used for httpx client init, will be overridden per-request)
BROWSER_HEADERS = _get_random_headers()


@dataclass
class FetchResult:
    url: str
    content: str
    status_code: int
    # Which strategy produced this result ("http" / "cloudscraper" /
    # "playwright"), filled in by Fetcher.fetch. Callers that cap the
    # expensive strategy (article enrichment) count on this.
    strategy: str = ""


class FetchError(Exception):
    pass


class _NonRetryableFetchError(FetchError):
    """Guard/size refusal: another strategy/retry would fetch the same
    refused target, so the chain aborts instead of multiplying."""


def _is_retryable(exc: BaseException) -> bool:
    """Status-aware retries: transport failures and 429/5xx only.

    A 404/403 will still be a 404/403 after backoff; retrying it three
    times per strategy multiplied a failing site's chain for nothing.
    """
    if isinstance(exc, _NonRetryableFetchError):
        return False
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return status == 429 or status >= 500
    return True


def _check_url(url: str) -> None:
    if not url_is_public(url):
        raise _NonRetryableFetchError(f"refusing non-public URL {url!r}")


def _check_content(url: str, content: str) -> None:
    if len(content.encode("utf-8", "ignore")) > MAX_RESPONSE_BYTES:
        raise _NonRetryableFetchError(
            f"response from {url!r} exceeds {MAX_RESPONSE_BYTES} bytes"
        )


class Fetcher:
    """
    Multi‑strategy fetcher with automatic fallback:
    HTTP client -> cloudscraper -> Playwright.
    Uses browser-like headers and locale so sites that redirect by
    User-Agent or Accept-Language (e.g. sitefilme.com) serve the same
    content as a manual visit.
    """

    def __init__(self, timeout: float = 20.0):
        self._timeout = timeout
        proxy_url = (getenv("RSS_GENERATOR_PROXY_URL") or "").strip()
        self._proxy_url = proxy_url or None
        self._playwright_available = self._detect_playwright()
        # trust_env=False: the only proxy this pipeline may use is the one
        # configured in RSS_GENERATOR_PROXY_URL. An ambient HTTP_PROXY in the
        # host environment must neither reroute scraping nor (via a malformed
        # NO_PROXY) crash client construction.
        self._client = httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=True,
            headers=BROWSER_HEADERS,
            proxy=self._proxy_url,
            trust_env=False,
        )
        # Cap concurrent Playwright launches to 1. With multiple sites scraped
        # in parallel each could fall back to Chromium; launching several at
        # once on a GitHub runner (2 CPU / 7 GB) triggered OOM-like timeouts.
        # GitHub runners have 2 vCPUs and 7 GB RAM; Chromium uses ~300 MB each,
        # so two concurrent browser sessions are safe and halve Playwright wait time.
        self._playwright_limiter = anyio.CapacityLimiter(2)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        url: str,
        method: str = "http",
        validator: Callable[[FetchResult], None] | None = None,
        playwright_wait_selector: str | None = None,
        playwright_scroll_to: str | None = None,
        playwright_wait_until: str = "load",
        referer: str | None = None,
        allow_playwright: bool = True,
        user_agent: str | None = None,
    ) -> FetchResult:
        """
        Fetch a URL using the configured strategy with fallback.
        If `validator` raises, the next strategy is attempted.

        `method` is a preference, not a hard switch: the chain always
        carries the other strategies behind it. `allow_playwright=False`
        strips the browser from the chain (article enrichment caps how
        many browser fetches one feed may spend). `referer` is sent as
        the Referer header / navigation referer, the way following a
        link from the site's own listing would.
        """
        _check_url(url)
        logger.info("fetch.start", url=url, method=method)
        strategies = self._build_strategy_chain(
            method, playwright_wait_selector, playwright_scroll_to,
            playwright_wait_until, referer=referer,
            allow_playwright=allow_playwright,
            user_agent=user_agent,
        )

        last_error: Exception | None = None
        for strategy in strategies:
            try:
                result = await strategy(url)
                _check_url(result.url)
                _check_content(result.url, result.content)
                result.strategy = getattr(strategy, "strategy_name", strategy.__name__)
                if validator is not None:
                    validator(result)
                logger.info(
                    "fetch.success",
                    url=url,
                    final_url=result.url,
                    status_code=result.status_code,
                    strategy=strategy.__name__,
                )
                return result
            except _NonRetryableFetchError:
                raise
            except Exception as exc:
                logger.warning(
                    "fetch.strategy_failed",
                    url=url,
                    strategy=strategy.__name__,
                    error=self._format_error(exc),
                )
                last_error = exc

        detail = self._format_error(last_error) if last_error is not None else "unknown error"
        raise FetchError(f"Failed to fetch {url!r}: {detail}") from last_error

    def _build_strategy_chain(
        self,
        method: str,
        playwright_wait_selector: str | None = None,
        playwright_scroll_to: str | None = None,
        playwright_wait_until: str = "load",
        referer: str | None = None,
        allow_playwright: bool = True,
        user_agent: str | None = None,
    ):
        async def fetch_http(url: str) -> FetchResult:
            return await self._fetch_http(url, referer=referer,
                                          user_agent=user_agent)

        async def fetch_cloudscraper(url: str) -> FetchResult:
            return await self._fetch_cloudscraper(url, referer=referer)

        async def fetch_playwright(url: str) -> FetchResult:
            return await self._fetch_playwright(
                url, playwright_wait_selector, playwright_scroll_to,
                playwright_wait_until, referer=referer,
            )

        fetch_http.strategy_name = "http"  # type: ignore[attr-defined]
        fetch_cloudscraper.strategy_name = "cloudscraper"  # type: ignore[attr-defined]
        fetch_playwright.strategy_name = "playwright"  # type: ignore[attr-defined]

        if method in {"http", "httpx"}:
            chain = [fetch_http, fetch_cloudscraper, fetch_playwright]
        elif method == "cloudscraper":
            chain = [fetch_cloudscraper, fetch_http, fetch_playwright]
        elif method == "playwright":
            chain = [fetch_playwright, fetch_http, fetch_cloudscraper]
        else:
            chain = [fetch_http, fetch_cloudscraper, fetch_playwright]
        if self._playwright_available and allow_playwright:
            return chain
        return [strategy for strategy in chain if strategy is not fetch_playwright]

    @staticmethod
    def _detect_playwright() -> bool:
        try:
            import playwright.sync_api  # noqa: F401
        except ImportError:
            return False
        return True

    @classmethod
    def _format_error(cls, exc: Exception) -> str:
        if isinstance(exc, RetryError):
            last_attempt = exc.last_attempt
            if last_attempt is not None:
                inner = last_attempt.exception()
                if inner is not None:
                    return cls._format_error(inner)
            return "retry attempts exhausted"

        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        response_url = getattr(response, "url", None)
        if status_code is not None:
            if response_url is not None:
                return f"HTTP {status_code} from {response_url}"
            return f"HTTP {status_code}"

        return str(exc)

    @staticmethod
    def _looks_like_browser_challenge(content: str) -> bool:
        lowered = content.lower()
        markers = (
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
        return any(marker in lowered for marker in markers)

    @staticmethod
    def _headers_for(url: str, referer: str | None,
                     user_agent: str | None = None) -> dict:
        headers = _get_random_headers()
        if user_agent:
            # Documented public APIs (PreDB) get an honest UA instead of
            # browser imitation; they welcome API use and the operator
            # can see who is calling.
            headers["User-Agent"] = user_agent
        if referer:
            from urllib.parse import urlsplit

            headers["Referer"] = referer
            headers["Sec-Fetch-Site"] = (
                "same-origin"
                if urlsplit(referer).netloc == urlsplit(url).netloc
                else "cross-site"
            )
        return headers

    @retry(wait=wait_random_exponential(multiplier=1, min=1, max=15), stop=stop_after_attempt(3), retry=retry_if_exception(_is_retryable), reraise=True)
    async def _fetch_http(self, url: str, referer: str | None = None,
                          user_agent: str | None = None) -> FetchResult:
        # Add random delay before request (0.5-2s jitter)
        await anyio.sleep(random.uniform(0.5, 2.0))
        headers = self._headers_for(url, referer, user_agent=user_agent)
        async with self._client.stream("GET", url, headers=headers) as resp:
            _check_url(str(resp.url))
            resp.raise_for_status()
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise _NonRetryableFetchError(
                        f"response from {url!r} exceeds {MAX_RESPONSE_BYTES} bytes"
                    )
            content = bytes(body).decode(resp.encoding or "utf-8", "replace")
            return FetchResult(
                url=str(resp.url), content=content, status_code=resp.status_code
            )

    @retry(wait=wait_random_exponential(multiplier=1, min=1, max=15), stop=stop_after_attempt(3), retry=retry_if_exception(_is_retryable), reraise=True)
    async def _fetch_cloudscraper(self, url: str, referer: str | None = None) -> FetchResult:
        # cloudscraper is synchronous; run in thread.
        def _run() -> FetchResult:
            import time
            # Random delay before request (0.5-3s jitter)
            time.sleep(random.uniform(0.5, 3.0))
            
            session = cloudscraper.create_scraper(
                browser={
                    "browser": "chrome",
                    "platform": random.choice(["windows", "darwin"]),
                    "mobile": False,
                }
            )
            # Same rule as the httpx client: no ambient proxy environment.
            session.trust_env = False
            headers = self._headers_for(url, referer)
            for key, value in headers.items():
                session.headers[key] = value
            if self._proxy_url:
                session.proxies = {"http": self._proxy_url, "https": self._proxy_url}
            resp = session.get(url, timeout=self._timeout, stream=True)
            _check_url(resp.url)
            resp.raise_for_status()
            body = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise _NonRetryableFetchError(
                        f"response from {url!r} exceeds {MAX_RESPONSE_BYTES} bytes"
                    )
            content = bytes(body).decode(resp.encoding or "utf-8", "replace")
            return FetchResult(url=resp.url, content=content, status_code=resp.status_code)

        try:
            return await anyio.to_thread.run_sync(_run)
        except RetryError as exc:  # pragma: no cover - defensive
            raise exc

    @retry(wait=wait_random_exponential(multiplier=1, min=2, max=20), stop=stop_after_attempt(2), retry=retry_if_exception(_is_retryable), reraise=True)
    async def _fetch_playwright(
        self,
        url: str,
        playwright_wait_selector: str | None = None,
        playwright_scroll_to: str | None = None,
        playwright_wait_until: str = "load",
        referer: str | None = None,
    ) -> FetchResult:
        def _run() -> FetchResult:
            import time

            from playwright.sync_api import sync_playwright

            time.sleep(random.uniform(1.0, 4.0))

            with sync_playwright() as p:
                launch_kwargs: dict = {
                    "headless": True,
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if self._proxy_url:
                    launch_kwargs["proxy"] = {"server": self._proxy_url}
                browser = p.chromium.launch(**launch_kwargs)

                viewport_width = random.choice([1366, 1440, 1536, 1920])
                viewport_height = random.choice([768, 900, 864, 1080])
                headers = _get_random_headers()
                # Forward only CORS-safelisted headers. Forcing the full
                # browser-imitation set (Sec-Fetch-*, Upgrade-Insecure-Requests,
                # DNT, Connection) onto every XHR/fetch makes cross-origin API
                # calls fail their CORS preflight -- cinejoy.pk then renders
                # "No results found" and the wait selector times out. Chromium
                # sends the navigation-context headers itself anyway.
                extra_headers = {"Accept-Language": headers["Accept-Language"]}

                context = browser.new_context(
                    locale="en-US",
                    viewport={"width": viewport_width, "height": viewport_height},
                    user_agent=headers["User-Agent"],
                    extra_http_headers=extra_headers,
                )
                context.add_init_script(
                    """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = { runtime: {} };
"""
                )
                _check_url(url)
                page = context.new_page()
                nav_timeout_ms = max(25000, min(90000, int(self._timeout * 2500)))
                goto_kwargs: dict = {
                    "wait_until": playwright_wait_until,
                    "timeout": nav_timeout_ms,
                }
                if referer:
                    goto_kwargs["referer"] = referer
                response = page.goto(url, **goto_kwargs)

                # If networkidle was requested, also wait for network idle after initial load
                # to capture post-load API calls that load dynamic content
                if playwright_wait_until == "networkidle":
                    page.wait_for_load_state("networkidle", timeout=30000)

                for _ in range(4):
                    content = page.content()
                    if not self._looks_like_browser_challenge(content):
                        page.wait_for_timeout(2000)
                        content = page.content()
                        break
                    logger.info("fetch.playwright.waiting_for_challenge", url=url)
                    page.wait_for_timeout(5000)

                if playwright_wait_selector:
                    try:
                        page.wait_for_selector(
                            playwright_wait_selector,
                            timeout=180000,
                            state="attached",
                        )
                        page.wait_for_timeout(1500)
                    except Exception as exc:
                        logger.warning(
                            "fetch.playwright.wait_selector_timeout",
                            url=url,
                            selector=playwright_wait_selector,
                            error=str(exc),
                        )

                if playwright_scroll_to:
                    try:
                        if playwright_scroll_to == "window":
                            page.evaluate(
                                """
                                const totalHeight = document.body.scrollHeight;
                                const step = window.innerHeight * 0.8;
                                for (let y = 0; y < totalHeight; y += step) {
                                    window.scrollTo(0, y);
                                    new Promise(r => setTimeout(r, 200));
                                }
                                window.scrollTo(0, 0);
                                """
                            )
                        else:
                            page.evaluate(
                                """
                                (selector) => {
                                    const container = document.querySelector(selector);
                                    if (!container) return;
                                    const step = 400;
                                    const total = container.scrollWidth || container.scrollHeight || 2000;
                                    for (let x = 0; x < total; x += step) {
                                        container.scrollBy(step, 0);
                                    }
                                    container.scrollTo(0, 0);
                                }
                                """,
                                playwright_scroll_to,
                            )
                        page.wait_for_timeout(1000)
                    except Exception as exc:
                        logger.warning(
                            "fetch.playwright.scroll_error",
                            url=url,
                            selector=playwright_scroll_to,
                            error=str(exc),
                        )

                content = page.content()
                status_code = response.status if response else 200
                final_url = page.url
                _check_url(final_url)
                _check_content(final_url, content)

                if self._looks_like_browser_challenge(content):
                    logger.warning("fetch.playwright.challenge_unsolved", url=url)

                context.close()
                browser.close()
                return FetchResult(url=final_url, content=content, status_code=status_code)

        # Serialize Playwright launches via the capacity limiter.
        # cancellable=True lets anyio release the limiter slot immediately when
        # the caller's cancel scope fires (e.g. the per-site 240 s timeout in
        # engine.py). The _run thread itself continues until Playwright returns,
        # but it no longer blocks other sites from acquiring a slot.
        return await anyio.to_thread.run_sync(
            _run, limiter=self._playwright_limiter, cancellable=True
        )
