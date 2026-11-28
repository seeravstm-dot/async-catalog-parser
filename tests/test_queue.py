"""Queue tests.

These are the tests that matter in this project. Everything else can be
re-run; losing or double-crawling 194 000 URLs cannot be undone cheaply.

Time is a fake clock, so lease expiry is tested by moving time forward rather
than by sleeping. The whole file runs in well under a second.
"""

from __future__ import annotations

import pytest

from parser.queue import CrawlQueue


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def queue(clock: FakeClock) -> CrawlQueue:
    with CrawlQueue(":memory:", max_attempts=3, backoff_base=10.0, clock=clock) as q:
        yield q


# ------------------------------------------------------------------ adding


def test_add_many_returns_number_inserted(queue: CrawlQueue) -> None:
    assert queue.add_many(["/a", "/b", "/c"]) == 3


def test_duplicate_urls_are_ignored(queue: CrawlQueue) -> None:
    queue.add_many(["/a", "/b"])
    assert queue.add_many(["/b", "/c"]) == 1
    assert queue.stats().total == 3


def test_duplicates_within_one_batch_are_ignored(queue: CrawlQueue) -> None:
    # Two categories listing the same product must not create two rows.
    assert queue.add_many(["/same", "/same", "/other"]) == 2


def test_empty_and_blank_urls_are_skipped(queue: CrawlQueue) -> None:
    assert queue.add_many(["", None, "/real"]) == 1  # type: ignore[list-item]


# ----------------------------------------------------------------- claiming


def test_claim_marks_rows_leased_and_respects_limit(queue: CrawlQueue) -> None:
    queue.add_many(["/a", "/b", "/c"])
    claimed = queue.claim("w1", limit=2)

    assert len(claimed) == 2
    stats = queue.stats()
    assert (stats.leased, stats.pending) == (2, 1)


def test_two_workers_never_get_the_same_url(queue: CrawlQueue) -> None:
    queue.add_many([f"/p{i}" for i in range(6)])

    first = queue.claim("w1", limit=3)
    second = queue.claim("w2", limit=3)

    assert {u.url for u in first}.isdisjoint({u.url for u in second})
    assert len(first) + len(second) == 6


def test_claim_returns_nothing_when_queue_is_drained(queue: CrawlQueue) -> None:
    queue.add("/only")
    queue.claim("w1", limit=5)
    assert queue.claim("w2", limit=5) == []


def test_higher_priority_is_claimed_first(queue: CrawlQueue) -> None:
    queue.add("/normal", priority=0)
    queue.add("/urgent", priority=10)
    assert queue.claim("w1", limit=1)[0].url == "/urgent"


def test_claim_carries_discovery_context(queue: CrawlQueue) -> None:
    queue.add("/p1", kind="product", parent_url="/catalog/3")
    item = queue.claim("w1")[0]
    assert (item.kind, item.parent_url) == ("product", "/catalog/3")


# ------------------------------------------------------- the dead-worker case


def test_expired_lease_is_handed_to_another_worker(
    queue: CrawlQueue, clock: FakeClock
) -> None:
    queue.add("/p1")
    queue.claim("w1", lease_seconds=60)

    # w1 dies here without calling complete() or fail().
    assert queue.claim("w2") == []  # lease still valid

    clock.advance(61)
    recovered = queue.claim("w2")
    assert [u.url for u in recovered] == ["/p1"]


def test_renew_keeps_a_slow_page_from_being_stolen(
    queue: CrawlQueue, clock: FakeClock
) -> None:
    queue.add("/slow")
    item = queue.claim("w1", lease_seconds=60)[0]

    clock.advance(50)
    queue.renew(item.id, lease_seconds=60)

    clock.advance(50)  # 100s since claim, but renewed at 50s
    assert queue.claim("w2") == []


def test_completed_url_is_never_handed_out_again(
    queue: CrawlQueue, clock: FakeClock
) -> None:
    queue.add("/p1")
    item = queue.claim("w1", lease_seconds=60)[0]
    queue.complete(item.id)

    clock.advance(10_000)
    assert queue.claim("w2") == []
    assert queue.stats().done == 1


# ------------------------------------------------------- failure and backoff


def test_failed_url_waits_for_its_backoff(queue: CrawlQueue, clock: FakeClock) -> None:
    queue.add("/flaky")
    item = queue.claim("w1")[0]
    assert queue.fail(item.id, "timeout") == "pending"

    assert queue.claim("w1") == []  # backoff is 10 ** 1 = 10s

    clock.advance(11)
    assert len(queue.claim("w1")) == 1


def test_backoff_grows_with_each_attempt(queue: CrawlQueue, clock: FakeClock) -> None:
    queue.add("/flaky")

    item = queue.claim("w1")[0]  # attempts -> 1
    queue.fail(item.id, "boom")
    clock.advance(11)  # 10 ** 1

    item = queue.claim("w1")[0]  # attempts -> 2
    queue.fail(item.id, "boom")

    clock.advance(11)
    assert queue.claim("w1") == []  # needs 10 ** 2 = 100s
    clock.advance(90)
    assert len(queue.claim("w1")) == 1


def test_backoff_is_capped(clock: FakeClock) -> None:
    with CrawlQueue(
        ":memory:", max_attempts=10, backoff_base=10.0, backoff_cap=30.0, clock=clock
    ) as queue:
        queue.add("/flaky")
        for _ in range(3):
            item = queue.claim("w1")[0]
            queue.fail(item.id, "boom")
            clock.advance(31)
        assert len(queue.claim("w1")) == 1


def test_url_dies_after_max_attempts(queue: CrawlQueue, clock: FakeClock) -> None:
    queue.add("/broken")

    for _ in range(queue.max_attempts - 1):
        item = queue.claim("w1")[0]
        assert queue.fail(item.id, "layout changed") == "pending"
        clock.advance(10_000)

    item = queue.claim("w1")[0]
    assert queue.fail(item.id, "layout changed") == "dead"

    clock.advance(10_000)
    assert queue.claim("w1") == []
    assert queue.stats().dead == 1


def test_a_worker_killing_url_still_dies_eventually(
    queue: CrawlQueue, clock: FakeClock
) -> None:
    """A URL that crashes its worker every time must not loop forever.

    This is why attempts are counted at claim time: nobody is alive to call
    fail(), so a failure-time counter would never increment.
    """
    queue.add("/segfault")

    for _ in range(queue.max_attempts):
        assert len(queue.claim("w1", lease_seconds=30)) == 1
        clock.advance(31)  # worker died, lease expired

    item = queue.claim("w1", lease_seconds=30)[0]
    assert queue.fail(item.id, "crashed") == "dead"


def test_fail_on_unknown_id_raises(queue: CrawlQueue) -> None:
    with pytest.raises(KeyError):
        queue.fail(999, "nope")


def test_dead_letters_report_the_reason(queue: CrawlQueue, clock: FakeClock) -> None:
    queue.add("/broken")
    for _ in range(queue.max_attempts):
        item = queue.claim("w1")[0]
        queue.fail(item.id, "selector .price not found")
        clock.advance(10_000)

    dead = queue.dead_letters()
    assert len(dead) == 1
    assert "selector .price not found" in dead[0]["last_error"]


# ---------------------------------------------------------------- shutdown


def test_release_does_not_consume_an_attempt(queue: CrawlQueue) -> None:
    queue.add("/p1")
    item = queue.claim("w1")[0]
    assert item.attempts == 1

    queue.release(item.id)  # graceful Ctrl-C

    again = queue.claim("w1")[0]
    assert again.attempts == 1  # not 2
    assert queue.stats().pending == 0


def test_release_makes_the_url_immediately_claimable(queue: CrawlQueue) -> None:
    queue.add("/p1")
    item = queue.claim("w1")[0]
    queue.release(item.id)
    assert len(queue.claim("w2")) == 1


# ------------------------------------------------------------------ resuming


def test_crawl_resumes_from_disk(tmp_path, clock: FakeClock) -> None:
    db = tmp_path / "queue.db"

    with CrawlQueue(db, clock=clock) as queue:
        queue.add_many([f"/p{i}" for i in range(10)])
        for item in queue.claim("w1", limit=4):
            queue.complete(item.id)
        queue.claim("w1", limit=2, lease_seconds=60)  # in flight when killed

    # Process restarts; a different worker picks up where it left off.
    clock.advance(61)
    with CrawlQueue(db, clock=clock) as queue:
        stats = queue.stats()
        assert stats.done == 4
        assert stats.remaining == 6

        assert queue.add_many([f"/p{i}" for i in range(10)]) == 0  # still deduped
        assert len(queue.claim("w2", limit=10)) == 6


def test_stats_and_has_work(queue: CrawlQueue) -> None:
    assert queue.has_work() is False

    queue.add_many(["/a", "/b"])
    assert queue.has_work() is True

    for item in queue.claim("w1", limit=2):
        queue.complete(item.id)

    assert queue.has_work() is False
    stats = queue.stats()
    assert (stats.done, stats.total, stats.remaining) == (2, 2, 0)
