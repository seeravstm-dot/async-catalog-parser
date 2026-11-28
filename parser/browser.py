"""Fetching layer: polite rate limiting, bot-check detection, two fetchers.

The guiding rule is **do not open a browser unless the page needs one**. A
headless Chromium costs roughly 300 MB of RAM and a second or two per page; an
HTTP request costs neither. Most "JavaScript-only" catalogs ship their data in
an embedded JSON blob that plain HTTP can read, so :class:`HttpFetcher` is
tried first and :class:`BrowserFetcher` is the fallback for pages that really
do render client-side.

Both fetchers share :class:`DomainRateLimiter` and :func:`detect_challenge`,
because the throttling and the bot-check handling must not depend on which
transport happened to be used.

Playwright is imported lazily inside :class:`BrowserFetcher`, so the rest of
the package - and the whole test suite - runs without it installed.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

__all__ = [
    "Response",
    "Challenge",
    "DomainRateLimiter",
    "detect_challenge",
    "HttpFetcher",
    "BrowserFetcher",
    "FetchError",
]


class FetchError(RuntimeError):
    """Raised when a URL could not be fetched after the allowed retries."""


@dataclass(frozen=True, slots=True)
class Response:
    url: str
    status: int
    html: str
    via: str  # "http" or "browser"


@dataclass(frozen=True, slots=True)
class Challenge:
    """A detected bot check, with the reason and how long to wait."""

    reason: str
    retry_after: float


# Markers that mean "this is an interstitial, not the page you asked for".
# Matched against the first few KB only: a product page that merely *mentions*
# the word captcha in a review should not be thrown away.
_CHALLENGE_MARKERS: tuple[tuple[str, str], ...] = (
    ("cf-challenge", "cloudflare"),
    ("cf_chl_opt", "cloudflare"),
    ("just a moment", "cloudflare"),
    ("checking your browser", "js-interstitial"),
    ("enable javascript and cookies to continue", "js-interstitial"),
    ("/cdn-cgi/challenge-platform", "cloudflare"),
    ("ddos-guard", "ddos-guard"),
    ("g-recaptcha", "recaptcha"),
    ("h-captcha", "hcaptcha"),
    ("are you a robot", "captcha"),
    ("access denied", "blocked"),
)

_RETRY_STATUS = {403, 429, 503}
_HEAD_BYTES = 8192


def detect_challenge(
    status: int,
    html: str,
    *,
    retry_after_header: str | None = None,
    expected_marker: str | None = None,
) -> Challenge | None:
    """Decide whether a response is a bot check rather than content.

    Three independent signals, cheapest first:

    1. **Status code.** 403/429/503 is a block or a throttle, whatever the body
       says.
    2. **Body markers** in the first few KB - the interstitial HTML that
       Cloudflare, DDoS-Guard and friends serve in place of the page.
    3. **A missing expected marker.** The subtlest case and the one that
       silently corrupts a dataset: HTTP 200, a page that looks fine, but the
       container the data should be in is absent. Treating that as a challenge
       instead of as an empty product is what stops a crawl from writing
       thousands of blank rows.

    ``retry_after_header`` is honoured when the server sends it, because
    guessing a backoff when the server has told you the number is rude and
    gets the crawler banned.
    """
    if status in _RETRY_STATUS:
        wait = _parse_retry_after(retry_after_header)
        return Challenge(
            reason=f"http-{status}",
            retry_after=wait if wait is not None else _default_wait(status),
        )

    head = html[:_HEAD_BYTES].lower()
    for marker, reason in _CHALLENGE_MARKERS:
        if marker in head:
            return Challenge(reason=reason, retry_after=15.0)

    if expected_marker and expected_marker not in html:
        return Challenge(reason="expected-content-missing", retry_after=5.0)

    return None


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        return None  # HTTP-date form; the default backoff is good enough


def _default_wait(status: int) -> float:
    return {429: 30.0, 503: 20.0, 403: 60.0}.get(status, 15.0)


@dataclass
class DomainRateLimiter:
    """Per-host throttle with jitter and a shared cooldown.

    Two things it does that a bare ``asyncio.sleep`` between requests does not:

    * **Per host, not global.** Crawling two sites at once should not make
      each of them half as fast.
    * **A cooldown every worker observes.** When one worker hits a 429, all
      workers on that host back off. Otherwise the remaining workers keep
      hammering the host that just asked for quiet, and the ban arrives
      anyway.

    Jitter is uniform in ``[1 - jitter, 1 + jitter]`` times the base interval.
    A perfectly regular request every 1.000 s is itself a bot signature.
    """

    min_interval: float = 1.0
    jitter: float = 0.4
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], object] = asyncio.sleep
    _next_allowed: dict[str, float] = field(default_factory=dict)
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    _rng: random.Random = field(default_factory=random.Random)

    async def acquire(self, url: str) -> None:
        host = urlsplit(url).netloc.lower()
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._next_allowed.get(host, 0.0) - self.clock()
            if wait > 0:
                await self.sleep(wait)
            self._next_allowed[host] = self.clock() + self._interval()

    def cooldown(self, url: str, seconds: float) -> None:
        """Push back every worker on this host - used after a bot check."""
        host = urlsplit(url).netloc.lower()
        until = self.clock() + seconds
        self._next_allowed[host] = max(self._next_allowed.get(host, 0.0), until)

    def _interval(self) -> float:
        low, high = 1.0 - self.jitter, 1.0 + self.jitter
        return self.min_interval * self._rng.uniform(low, high)


# A real browser's header set. The order matters as much as the values: a
# request with Chrome's User-Agent but Python's header order is an easy tell.
BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
    "Connection": "keep-alive",
}

# Browser-context fingerprint. Kept next to BROWSER_HEADERS because the two
# have to agree: a context claiming ru-RU with an en-US Accept-Language header
# is a contradiction a bot check can read.
CONTEXT_OPTIONS: dict[str, object] = {
    "locale": "ru-RU",
    "timezone_id": "Europe/Moscow",
    "viewport": {"width": 1920, "height": 1080},
    "user_agent": BROWSER_HEADERS["User-Agent"],
    "extra_http_headers": {"Accept-Language": BROWSER_HEADERS["Accept-Language"]},
}


class HttpFetcher:
    """Plain HTTP fetching with retries, cookie reuse and challenge handling.

    Tried before the browser. Keeps one :class:`httpx.AsyncClient` so cookies
    issued by a soft bot check survive into later requests - which is often
    the whole trick: the gate sets a cookie, and every subsequent request with
    that cookie goes straight through.
    """

    via = "http"

    def __init__(
        self,
        *,
        limiter: DomainRateLimiter | None = None,
        timeout: float = 20.0,
        max_attempts: int = 3,
        proxy: str | None = None,
        expected_marker: str | None = None,
        transport: object | None = None,
        sleep: Callable[[float], object] = asyncio.sleep,
    ) -> None:
        self.limiter = limiter or DomainRateLimiter()
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.proxy = proxy
        self.expected_marker = expected_marker
        self._transport = transport
        self._sleep = sleep
        self._client: object | None = None

    async def __aenter__(self) -> HttpFetcher:
        import httpx

        kwargs: dict[str, object] = {
            "headers": BROWSER_HEADERS,
            "timeout": self.timeout,
            "follow_redirects": True,
        }
        # A transport is only injected by the tests; a proxy only matters for
        # a real one, and httpx rejects being given both.
        if self._transport is not None:
            kwargs["transport"] = self._transport
        else:
            kwargs["proxy"] = self.proxy
        self._client = httpx.AsyncClient(**kwargs)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()  # type: ignore[attr-defined]
            self._client = None

    async def fetch(self, url: str) -> Response:
        assert self._client is not None, "use HttpFetcher as an async context manager"
        last = "no attempt made"

        for attempt in range(1, self.max_attempts + 1):
            await self.limiter.acquire(url)
            cookies_before = len(self._client.cookies.jar)  # type: ignore[attr-defined]
            try:
                resp = await self._client.get(url)  # type: ignore[attr-defined]
            except Exception as exc:  # network-level: worth one more try
                last = f"{type(exc).__name__}: {exc}"
                await self._sleep(2**attempt)
                continue

            challenge = detect_challenge(
                resp.status_code,
                resp.text,
                retry_after_header=resp.headers.get("Retry-After"),
                expected_marker=self.expected_marker,
            )
            if challenge is None:
                return Response(url, resp.status_code, resp.text, self.via)

            last = challenge.reason
            got_cookie = len(self._client.cookies.jar) > cookies_before  # type: ignore[attr-defined]

            if got_cookie:
                # The gate answered with a block *and* a cookie, which is how
                # a soft cookie check works: the response that rejects you is
                # the one that hands you the pass. Retrying immediately gets
                # straight through, so serving out the full penalty here would
                # cost a minute per host for a check already passed - and it
                # must not slow down the other workers either.
                await self._sleep(min(challenge.retry_after, 1.0))
                continue

            # A real block or throttle. Hold the whole host back, not just
            # this coroutine, or the other workers keep hammering a site that
            # has just asked for quiet.
            self.limiter.cooldown(url, challenge.retry_after)
            if attempt < self.max_attempts:
                await self._sleep(challenge.retry_after)

        raise FetchError(f"{url}: giving up after {self.max_attempts} attempts ({last})")


class BrowserFetcher:
    """Playwright fetching for pages that genuinely render client-side.

    Contexts are rotated every ``rotate_after`` pages. A context that has made
    four hundred requests carries four hundred requests' worth of cookies and
    fingerprint history, and that is what trips a bot check halfway through a
    long crawl.

    ``playwright`` is imported in :meth:`__aenter__`, so importing this module
    never requires it.
    """

    via = "browser"

    def __init__(
        self,
        *,
        limiter: DomainRateLimiter | None = None,
        headless: bool = True,
        timeout: float = 30.0,
        max_attempts: int = 3,
        rotate_after: int = 50,
        proxy: str | None = None,
        wait_for: str | None = None,
        expected_marker: str | None = None,
    ) -> None:
        self.limiter = limiter or DomainRateLimiter()
        self.headless = headless
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.rotate_after = rotate_after
        self.proxy = proxy
        self.wait_for = wait_for
        self.expected_marker = expected_marker
        self._pw = None
        self._browser = None
        self._context = None
        self._pages_in_context = 0

    async def __aenter__(self) -> BrowserFetcher:
        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        await self._new_context()
        return self

    async def __aexit__(self, *exc: object) -> None:
        for closer in (self._context, self._browser):
            if closer is not None:
                await closer.close()
        if self._pw is not None:
            await self._pw.stop()
        self._context = self._browser = self._pw = None

    async def _new_context(self) -> None:
        """Open a fresh browser context, dropping all accumulated state."""
        if self._context is not None:
            await self._context.close()
        options = dict(CONTEXT_OPTIONS)
        if self.proxy:
            options["proxy"] = {"server": self.proxy}
        self._context = await self._browser.new_context(**options)
        self._pages_in_context = 0

    async def fetch(self, url: str) -> Response:
        last = "no attempt made"

        for attempt in range(1, self.max_attempts + 1):
            if self._pages_in_context >= self.rotate_after:
                await self._new_context()

            await self.limiter.acquire(url)
            page = await self._context.new_page()
            try:
                resp = await page.goto(
                    url, timeout=self.timeout * 1000, wait_until="domcontentloaded"
                )
                if self.wait_for:
                    # The explicit wait that replaces sleep(3) guesswork.
                    await page.wait_for_selector(self.wait_for, timeout=self.timeout * 1000)
                html = await page.content()
                status = resp.status if resp else 0
            except Exception as exc:
                last = f"{type(exc).__name__}: {exc}"
                await page.close()
                await asyncio.sleep(2**attempt)
                continue
            else:
                await page.close()
                self._pages_in_context += 1

            challenge = detect_challenge(status, html, expected_marker=self.expected_marker)
            if challenge is None:
                return Response(url, status, html, self.via)

            last = challenge.reason
            self.limiter.cooldown(url, challenge.retry_after)
            # A fresh context is the one thing that sometimes clears a check a
            # plain retry will not.
            await self._new_context()
            if attempt < self.max_attempts:
                await asyncio.sleep(challenge.retry_after)

        raise FetchError(f"{url}: giving up after {self.max_attempts} attempts ({last})")


_SCRIPT_JSON = re.compile(
    r'<script[^>]+type=["\']application/(?:ld\+)?json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)


def embedded_json_blocks(html: str) -> list[str]:
    """Return raw JSON blocks embedded in ``<script type="application/json">``.

    The cheap win that lets :class:`HttpFetcher` handle most "JS-only" pages:
    the data is already in the HTML, it just is not in the DOM yet.
    """
    return [match.group(1).strip() for match in _SCRIPT_JSON.finditer(html)]
