"""Throttling and bot-check detection.

Both are pure functions of their inputs, so they are tested without a network
and without a browser: no Playwright install is needed to run this file.
"""

from __future__ import annotations

from parser.browser import (
    DomainRateLimiter,
    detect_challenge,
    embedded_json_blocks,
)

# ----------------------------------------------------------- challenge detect


def test_normal_page_is_not_a_challenge() -> None:
    assert detect_challenge(200, "<html><h1>Filter element PN-01</h1></html>") is None


def test_429_is_a_challenge_and_honours_retry_after() -> None:
    challenge = detect_challenge(429, "slow down", retry_after_header="7")
    assert challenge is not None
    assert challenge.reason == "http-429"
    assert challenge.retry_after == 7.0


def test_retry_after_header_wins_over_the_default() -> None:
    """When the server says how long to wait, guessing is how you get banned."""
    default = detect_challenge(429, "x")
    explicit = detect_challenge(429, "x", retry_after_header="1")
    assert default is not None and explicit is not None
    assert default.retry_after != explicit.retry_after
    assert explicit.retry_after == 1.0


def test_http_date_retry_after_falls_back_to_default() -> None:
    challenge = detect_challenge(503, "x", retry_after_header="Wed, 21 Oct 2026 07:28:00 GMT")
    assert challenge is not None
    assert challenge.retry_after == 20.0


def test_403_and_503_are_challenges() -> None:
    assert detect_challenge(403, "nope") is not None
    assert detect_challenge(503, "nope") is not None


def test_404_is_not_a_challenge() -> None:
    """A missing product is a fact about the catalog, not a block."""
    assert detect_challenge(404, "not found") is None


def test_interstitial_body_is_detected_on_http_200() -> None:
    # The nastier case: the gate answers 200 and the crawler thinks it won.
    html = "<html><title>Just a moment...</title><body>Checking your browser</body></html>"
    challenge = detect_challenge(200, html)
    assert challenge is not None
    assert challenge.reason in {"cloudflare", "js-interstitial"}


def test_captcha_markers_are_detected() -> None:
    for marker in ('<div class="g-recaptcha">', "<div id=h-captcha>", "Are you a robot?"):
        assert detect_challenge(200, f"<html>{marker}</html>") is not None


def test_marker_deep_in_the_page_is_ignored() -> None:
    """A review that mentions a captcha must not discard a good product page."""
    html = "<html><h1>Filter</h1>" + ("<p>filler</p>" * 2000) + "<p>are you a robot</p></html>"
    assert detect_challenge(200, html) is None


def test_missing_expected_content_is_treated_as_a_challenge() -> None:
    # HTTP 200, plausible page, but the data container is gone. Writing this
    # row as an empty product is how a dataset gets silently corrupted.
    challenge = detect_challenge(
        200, "<html><body>ok</body></html>", expected_marker="ld+json"
    )
    assert challenge is not None
    assert challenge.reason == "expected-content-missing"


def test_expected_content_present_passes() -> None:
    html = '<html><script type="application/ld+json">{}</script></html>'
    assert detect_challenge(200, html, expected_marker="ld+json") is None


# -------------------------------------------------------------- rate limiting


class FakeTime:
    """A clock that only moves when the fake sleep is awaited."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def limiter(clock: FakeTime, interval: float = 2.0) -> DomainRateLimiter:
    return DomainRateLimiter(
        min_interval=interval, jitter=0.0, clock=clock, sleep=clock.sleep
    )


async def test_first_request_to_a_host_is_not_delayed() -> None:
    clock = FakeTime()
    await limiter(clock).acquire("https://example.com/a")
    assert clock.slept == []


async def test_second_request_to_the_same_host_waits() -> None:
    clock = FakeTime()
    rl = limiter(clock, interval=2.0)
    await rl.acquire("https://example.com/a")
    await rl.acquire("https://example.com/b")
    assert clock.slept == [2.0]


async def test_hosts_are_throttled_independently() -> None:
    """Crawling two sites at once should not halve the speed of each."""
    clock = FakeTime()
    rl = limiter(clock)
    await rl.acquire("https://a.example/1")
    await rl.acquire("https://b.example/1")
    assert clock.slept == []


async def test_host_matching_ignores_case() -> None:
    clock = FakeTime()
    rl = limiter(clock)
    await rl.acquire("https://Example.COM/a")
    await rl.acquire("https://example.com/b")
    assert clock.slept == [2.0]


async def test_cooldown_holds_back_every_worker_on_that_host() -> None:
    # One worker sees a 429; the others must not keep hammering the host.
    clock = FakeTime()
    rl = limiter(clock)
    rl.cooldown("https://example.com/a", 30.0)
    await rl.acquire("https://example.com/b")
    assert clock.slept == [30.0]


async def test_cooldown_never_shortens_an_existing_wait() -> None:
    clock = FakeTime()
    rl = limiter(clock)
    rl.cooldown("https://example.com/a", 60.0)
    rl.cooldown("https://example.com/a", 5.0)
    await rl.acquire("https://example.com/b")
    assert clock.slept == [60.0]


async def test_cooldown_on_one_host_does_not_slow_another() -> None:
    clock = FakeTime()
    rl = limiter(clock)
    rl.cooldown("https://a.example/x", 60.0)
    await rl.acquire("https://b.example/x")
    assert clock.slept == []


def test_jitter_varies_the_interval() -> None:
    """A request exactly every 1.000s is itself a bot signature."""
    rl = DomainRateLimiter(min_interval=1.0, jitter=0.4)
    intervals = {round(rl._interval(), 6) for _ in range(50)}
    assert len(intervals) > 40
    assert all(0.6 <= value <= 1.4 for value in intervals)


# ------------------------------------------------------------- embedded json


def test_embedded_json_blocks_are_found() -> None:
    html = """
    <script type="application/ld+json">{"@type": "Product"}</script>
    <script type="application/json">{"state": 1}</script>
    <script>var ignored = 1;</script>
    """
    blocks = embedded_json_blocks(html)
    assert blocks == ['{"@type": "Product"}', '{"state": 1}']


def test_no_embedded_json_returns_empty_list() -> None:
    assert embedded_json_blocks("<html><body>nothing</body></html>") == []
