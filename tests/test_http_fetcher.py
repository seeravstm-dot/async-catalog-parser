"""HttpFetcher against a scripted transport.

``httpx.MockTransport`` lets the real fetcher - real retry loop, real cookie
jar, real header set - run against a server that can be told to misbehave on
command. Sleeping is injected, so the suite stays fast even where the code
under test would wait a minute.
"""

from __future__ import annotations

import httpx
import pytest

from parser.browser import DomainRateLimiter, FetchError, HttpFetcher

URL = "https://catalog.test/product/PN-1"
OK_BODY = "<html><body><h1>PN-1</h1></body></html>"


class Recorder:
    """A fake clock that records waits instead of serving them out.

    Time only moves when something awaits this, so a test of a code path that
    would really wait a minute still finishes instantly. Both the fetcher and
    its rate limiter are wired to the same instance - otherwise the limiter
    keeps its own real clock and the suite genuinely sleeps.
    """

    def __init__(self) -> None:
        self.waits: list[float] = []
        self.now = 0.0

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


def fetcher(handler, recorder: Recorder, **kwargs: object) -> HttpFetcher:
    kwargs.setdefault(
        "limiter",
        DomainRateLimiter(
            min_interval=0.0, jitter=0.0, clock=recorder.clock, sleep=recorder
        ),
    )
    return HttpFetcher(
        transport=httpx.MockTransport(handler),
        sleep=recorder,
        **kwargs,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------- happy path


async def test_fetches_a_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=OK_BODY)

    recorder = Recorder()
    async with fetcher(handler, recorder) as client:
        response = await client.fetch(URL)

    assert (response.status, response.via) == (200, "http")
    assert "PN-1" in response.html
    assert recorder.waits == []


async def test_sends_a_browser_header_set() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, text=OK_BODY)

    async with fetcher(handler, Recorder()) as client:
        await client.fetch(URL)

    assert "Chrome/" in seen["user-agent"]
    assert seen["accept-language"].startswith("ru-RU")
    assert seen["sec-fetch-mode"] == "navigate"


# --------------------------------------------------------------- cookie gate


async def test_cookie_gate_is_passed_on_the_retry() -> None:
    """The response that blocks you is the one that hands you the cookie."""
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie")
        calls.append(cookie)
        if cookie and "gate=passed" in cookie:
            return httpx.Response(200, text=OK_BODY)
        return httpx.Response(
            403,
            text="<html><title>Just a moment...</title>Checking your browser</html>",
            headers={"Set-Cookie": "gate=passed; Path=/"},
        )

    recorder = Recorder()
    async with fetcher(handler, recorder) as client:
        response = await client.fetch(URL)

    assert response.status == 200
    assert len(calls) == 2
    # The point of the fix: a check already passed must not cost the 60s a
    # bare HTTP 403 would otherwise imply.
    assert recorder.waits == [1.0]


async def test_cookie_gate_does_not_cool_down_the_whole_host() -> None:
    """Other workers must not be punished for a gate that already let us in."""

    def handler(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie")
        if cookie and "gate=passed" in cookie:
            return httpx.Response(200, text=OK_BODY)
        return httpx.Response(
            403, text="Checking your browser", headers={"Set-Cookie": "gate=passed"}
        )

    recorder = Recorder()
    limiter = DomainRateLimiter(
        min_interval=0.0, jitter=0.0, clock=recorder.clock, sleep=recorder
    )
    async with fetcher(handler, recorder, limiter=limiter) as client:
        await client.fetch(URL)

    # cooldown() was never called, so nothing is queued up for this host.
    assert limiter._next_allowed.get("catalog.test", 0.0) <= limiter.clock()


async def test_cookie_is_reused_on_later_requests() -> None:
    """One gate crossing, then every later page goes straight through."""
    statuses: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie")
        if cookie and "gate=passed" in cookie:
            statuses.append(200)
            return httpx.Response(200, text=OK_BODY)
        statuses.append(403)
        return httpx.Response(
            403, text="Checking your browser", headers={"Set-Cookie": "gate=passed"}
        )

    async with fetcher(handler, Recorder()) as client:
        await client.fetch(URL)
        await client.fetch("https://catalog.test/product/PN-2")
        await client.fetch("https://catalog.test/product/PN-3")

    assert statuses == [403, 200, 200, 200]  # the gate is crossed exactly once


# ---------------------------------------------------------------- throttling


async def test_429_is_retried_and_honours_retry_after() -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, text="slow down", headers={"Retry-After": "3"})
        return httpx.Response(200, text=OK_BODY)

    recorder = Recorder()
    async with fetcher(handler, recorder) as client:
        response = await client.fetch(URL)

    assert response.status == 200
    assert recorder.waits == [3.0]


async def test_429_cools_down_the_host_for_every_worker() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down", headers={"Retry-After": "5"})

    recorder = Recorder()
    limiter = DomainRateLimiter(
        min_interval=0.0, jitter=0.0, clock=recorder.clock, sleep=recorder
    )
    async with fetcher(handler, recorder, limiter=limiter, max_attempts=2) as client:
        with pytest.raises(FetchError):
            await client.fetch(URL)

    assert limiter._next_allowed["catalog.test"] >= limiter.clock() + 4.9


async def test_gives_up_after_max_attempts_and_says_why() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="maintenance")

    recorder = Recorder()
    async with fetcher(handler, recorder, max_attempts=3) as client:
        with pytest.raises(FetchError, match="http-503"):
            await client.fetch(URL)

    assert len(recorder.waits) == 2  # no sleep after the final attempt


async def test_network_error_is_retried() -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise httpx.ConnectTimeout("timed out")
        return httpx.Response(200, text=OK_BODY)

    recorder = Recorder()
    async with fetcher(handler, recorder, max_attempts=3) as client:
        response = await client.fetch(URL)

    assert response.status == 200
    assert recorder.waits == [2.0, 4.0]  # exponential


async def test_missing_expected_marker_is_retried_then_fails() -> None:
    """HTTP 200 with the data container gone is a silent-corruption case."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>empty shell</body></html>")

    async with fetcher(
        handler, Recorder(), max_attempts=2, expected_marker="ld+json"
    ) as client:
        with pytest.raises(FetchError, match="expected-content-missing"):
            await client.fetch(URL)


async def test_404_is_returned_not_retried() -> None:
    """A missing product is an answer about the catalog, not a failure."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(404, text="not found")

    async with fetcher(handler, Recorder()) as client:
        response = await client.fetch(URL)

    assert response.status == 404
    assert calls["n"] == 1
