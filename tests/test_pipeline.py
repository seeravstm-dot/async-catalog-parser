"""End-to-end crawls against a fake fetcher.

No network and no browser: the fetcher is a dict of URL to HTML, which makes
it possible to test the parts that are hard to trigger against a real site -
a URL that fails twice and then succeeds, a product linked from two
categories, a crawl that is killed and restarted.
"""

from __future__ import annotations

import json

import pytest

from parser.browser import FetchError, Response
from parser.export import JsonlSink, MemorySink
from parser.pipeline import CrawlConfig, Crawler
from parser.queue import CrawlQueue

BASE = "https://x.test"


def product_html(sku: str, price: float = 100.0) -> str:
    payload = {
        "@context": "https://schema.org",
        "@type": "Product",
        "sku": sku,
        "name": f"Part {sku}",
        "offers": {"@type": "Offer", "price": price, "priceCurrency": "USD"},
    }
    return (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(payload)}</script></head><body></body></html>"
    )


def category_html(skus: list[str], next_page: str | None = None) -> str:
    items = "".join(f'<a class="product-link" href="/product/{s}">{s}</a>' for s in skus)
    nav = f'<a class="next-page" href="{next_page}">next</a>' if next_page else ""
    return f"<html><body>{items}{nav}</body></html>"


def tiny_site() -> dict[str, str]:
    """One category over two pages, four products."""
    return {
        f"{BASE}/catalog/1": category_html(["A-1", "A-2"], next_page="/catalog/1/2"),
        f"{BASE}/catalog/1/2": category_html(["A-3", "A-4"]),
        f"{BASE}/product/A-1": product_html("A-1"),
        f"{BASE}/product/A-2": product_html("A-2"),
        f"{BASE}/product/A-3": product_html("A-3"),
        f"{BASE}/product/A-4": product_html("A-4"),
    }


class FakeFetcher:
    """Serves HTML from a dict, with scripted failures.

    ``fail_times`` maps a URL to how many times it should fail before it
    starts working - the flaky-page case that is almost impossible to
    reproduce on purpose against a live site.
    """

    def __init__(
        self,
        pages: dict[str, str],
        *,
        fail_times: dict[str, int] | None = None,
        always_fail: set[str] | None = None,
    ) -> None:
        self.pages = pages
        self.fail_times = dict(fail_times or {})
        self.always_fail = set(always_fail or ())
        self.calls: list[str] = []

    async def __aenter__(self) -> FakeFetcher:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def fetch(self, url: str) -> Response:
        self.calls.append(url)

        if url in self.always_fail:
            raise FetchError(f"{url}: permanently broken")

        remaining = self.fail_times.get(url, 0)
        if remaining > 0:
            self.fail_times[url] = remaining - 1
            raise FetchError(f"{url}: transient http-429")

        if url not in self.pages:
            raise FetchError(f"{url}: 404")
        return Response(url, 200, self.pages[url], "http")


def fast_queue(**kwargs: object) -> CrawlQueue:
    # Tiny backoff so retry paths run in milliseconds instead of minutes.
    kwargs.setdefault("backoff_base", 0.001)
    return CrawlQueue(":memory:", **kwargs)  # type: ignore[arg-type]


def fast_config(**kwargs: object) -> CrawlConfig:
    base: dict[str, object] = {
        "workers": 2,
        "idle_poll_seconds": 0.005,
        "heartbeat_seconds": 0.05,
        "lease_seconds": 30.0,
    }
    base.update(kwargs)
    return CrawlConfig(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------- happy path


async def test_crawls_a_whole_category_including_pagination() -> None:
    queue = fast_queue()
    queue.add(f"{BASE}/catalog/1", kind="category")
    sink = MemorySink()

    report = await Crawler(queue, FakeFetcher(tiny_site()), sink, fast_config()).run()

    assert {p.sku for p in sink.products} == {"A-1", "A-2", "A-3", "A-4"}
    assert report.products == 4
    assert report.failures == 0
    assert queue.stats().remaining == 0
    assert queue.stats().done == 6  # 2 category pages + 4 products


async def test_discovery_context_is_kept() -> None:
    queue = fast_queue()
    queue.add(f"{BASE}/catalog/1", kind="category")
    sink = MemorySink()

    await Crawler(queue, FakeFetcher(tiny_site()), sink, fast_config()).run()

    found_on = {p.sku: p.category_path for p in sink.products}
    assert found_on["A-1"] == [f"{BASE}/catalog/1"]
    assert found_on["A-3"] == [f"{BASE}/catalog/1/2"]


async def test_a_product_linked_twice_is_fetched_once() -> None:
    pages = {
        f"{BASE}/catalog/1": category_html(["SHARED", "A-1"]),
        f"{BASE}/catalog/2": category_html(["SHARED", "A-2"]),
        f"{BASE}/product/SHARED": product_html("SHARED"),
        f"{BASE}/product/A-1": product_html("A-1"),
        f"{BASE}/product/A-2": product_html("A-2"),
    }
    queue = fast_queue()
    queue.add_many([f"{BASE}/catalog/1", f"{BASE}/catalog/2"], kind="category")
    fetcher = FakeFetcher(pages)
    sink = MemorySink()

    await Crawler(queue, fetcher, sink, fast_config()).run()

    assert fetcher.calls.count(f"{BASE}/product/SHARED") == 1
    assert len(sink.products) == 3


async def test_one_seed_discovers_the_whole_tree() -> None:
    """An index page leads to categories, which lead to products."""
    pages = {
        f"{BASE}/": (
            '<html><body><a class="category-link" href="/catalog/1">one</a>'
            '<a class="category-link" href="/catalog/2">two</a></body></html>'
        ),
        f"{BASE}/catalog/1": category_html(["A-1"]),
        f"{BASE}/catalog/2": category_html(["A-2"]),
        f"{BASE}/product/A-1": product_html("A-1"),
        f"{BASE}/product/A-2": product_html("A-2"),
    }
    queue = fast_queue()
    queue.add(f"{BASE}/", kind="category")
    sink = MemorySink()

    await Crawler(queue, FakeFetcher(pages), sink, fast_config()).run()

    assert {p.sku for p in sink.products} == {"A-1", "A-2"}


async def test_navigation_cycles_do_not_loop_forever() -> None:
    """Two categories linking to each other is normal navigation, not a trap."""
    pages = {
        f"{BASE}/catalog/1": (
            '<html><body><a class="product-link" href="/product/A-1">p</a>'
            f'<a class="category-link" href="/catalog/2">two</a></body></html>'
        ),
        f"{BASE}/catalog/2": (
            '<html><body><a class="product-link" href="/product/A-2">p</a>'
            f'<a class="category-link" href="/catalog/1">one</a></body></html>'
        ),
        f"{BASE}/product/A-1": product_html("A-1"),
        f"{BASE}/product/A-2": product_html("A-2"),
    }
    queue = fast_queue()
    queue.add(f"{BASE}/catalog/1", kind="category")
    fetcher = FakeFetcher(pages)

    await Crawler(queue, fetcher, MemorySink(), fast_config()).run()

    assert fetcher.calls.count(f"{BASE}/catalog/1") == 1
    assert fetcher.calls.count(f"{BASE}/catalog/2") == 1


async def test_max_items_stops_the_crawl_early() -> None:
    queue = fast_queue()
    queue.add(f"{BASE}/catalog/1", kind="category")
    sink = MemorySink()

    report = await Crawler(
        queue, FakeFetcher(tiny_site()), sink, fast_config(workers=1, max_items=2)
    ).run()

    assert report.products == 2
    assert queue.stats().remaining > 0  # work is left in the queue, not lost


# ------------------------------------------------------------------ failures


async def test_transient_failure_is_retried_and_then_succeeds() -> None:
    queue = fast_queue(max_attempts=4)
    queue.add(f"{BASE}/catalog/1", kind="category")
    fetcher = FakeFetcher(tiny_site(), fail_times={f"{BASE}/product/A-2": 2})
    sink = MemorySink()

    report = await Crawler(queue, fetcher, sink, fast_config()).run()

    assert {p.sku for p in sink.products} == {"A-1", "A-2", "A-3", "A-4"}
    assert report.failures == 2
    assert queue.stats().dead == 0
    assert fetcher.calls.count(f"{BASE}/product/A-2") == 3


async def test_permanent_failure_dies_without_stalling_the_crawl() -> None:
    queue = fast_queue(max_attempts=3)
    queue.add(f"{BASE}/catalog/1", kind="category")
    sink = MemorySink()

    report = await Crawler(
        queue,
        FakeFetcher(tiny_site(), always_fail={f"{BASE}/product/A-2"}),
        sink,
        fast_config(),
    ).run()

    assert {p.sku for p in sink.products} == {"A-1", "A-3", "A-4"}
    assert report.dead == 1
    assert queue.stats().remaining == 0

    dead = queue.dead_letters()
    assert dead[0]["url"] == f"{BASE}/product/A-2"
    assert "permanently broken" in dead[0]["last_error"]


async def test_unparseable_product_is_reported_not_written_blank() -> None:
    """A page that returns 200 but yields no product must not become a row."""
    pages = dict(tiny_site())
    pages[f"{BASE}/product/A-2"] = "<html><body>maintenance</body></html>"

    queue = fast_queue(max_attempts=2)
    queue.add(f"{BASE}/catalog/1", kind="category")
    sink = MemorySink()

    await Crawler(queue, FakeFetcher(pages), sink, fast_config()).run()

    assert {p.sku for p in sink.products} == {"A-1", "A-3", "A-4"}
    assert queue.stats().dead == 1


# ------------------------------------------------------------------ resuming


async def test_interrupted_crawl_resumes_without_refetching(tmp_path) -> None:
    db = tmp_path / "queue.db"
    out = tmp_path / "products.jsonl"
    pages = tiny_site()

    # First run: stop after two products.
    with CrawlQueue(db, backoff_base=0.001) as queue:
        queue.add(f"{BASE}/catalog/1", kind="category")
        first = FakeFetcher(pages)
        with JsonlSink(out) as sink:
            await Crawler(queue, first, sink, fast_config(workers=1, max_items=2)).run()

    # Second run: same database, same output file, fresh fetcher.
    with CrawlQueue(db, backoff_base=0.001) as queue:
        second = FakeFetcher(pages)
        with JsonlSink(out) as sink:
            report = await Crawler(queue, second, sink, fast_config(workers=1)).run()
            assert sink.duplicates == 0

    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert {row["sku"] for row in lines} == {"A-1", "A-2", "A-3", "A-4"}
    assert len(lines) == 4  # nothing written twice

    # The point of the queue: the second run does not touch what the first
    # already finished.
    assert f"{BASE}/catalog/1" in first.calls
    assert f"{BASE}/catalog/1" not in second.calls
    assert f"{BASE}/product/A-1" not in second.calls
    assert report.products == 2


async def test_stop_prevents_new_work_being_claimed() -> None:
    queue = fast_queue()
    queue.add_many([f"{BASE}/product/A-{i}" for i in (1, 2, 3, 4)], kind="product")
    pages = {f"{BASE}/product/A-{i}": product_html(f"A-{i}") for i in (1, 2, 3, 4)}

    crawler = Crawler(queue, FakeFetcher(pages), MemorySink(), fast_config(workers=1))
    crawler.stop()
    report = await crawler.run()

    assert report.products == 0
    assert report.failures == 0
    assert queue.stats().pending == 4  # all work still available


# -------------------------------------------------------------------- export


def test_jsonl_sink_skips_duplicate_skus(tmp_path) -> None:
    from parser.extract import Product

    out = tmp_path / "out.jsonl"
    with JsonlSink(out) as sink:
        sink.write(Product(url="u1", sku="A-1", title="one", price=1.0))
        sink.write(Product(url="u2", sku="A-1", title="same part, other url", price=1.0))
        sink.write(Product(url="u3", sku="A-2", title="two", price=2.0))

    assert sink.written == 2
    assert sink.duplicates == 1
    assert len(out.read_text(encoding="utf-8").strip().splitlines()) == 2


def test_jsonl_sink_remembers_skus_across_restarts(tmp_path) -> None:
    from parser.extract import Product

    out = tmp_path / "out.jsonl"
    with JsonlSink(out) as sink:
        sink.write(Product(url="u1", sku="A-1", title="one", price=1.0))

    with JsonlSink(out) as sink:
        sink.write(Product(url="u1", sku="A-1", title="one", price=1.0))
        assert sink.duplicates == 1
        assert sink.written == 0


def test_jsonl_sink_survives_a_truncated_last_line(tmp_path) -> None:
    """A run killed mid-write leaves half a line. It must not break the resume."""
    out = tmp_path / "out.jsonl"
    out.write_text('{"sku": "A-1"}\n{"sku": "A-2", "pri', encoding="utf-8")

    with JsonlSink(out) as sink:
        from parser.extract import Product

        sink.write(Product(url="u", sku="A-1", title="one", price=1.0))
        assert sink.duplicates == 1


@pytest.mark.parametrize("workers", [1, 4, 8])
async def test_result_is_the_same_at_any_concurrency(workers: int) -> None:
    queue = fast_queue()
    queue.add(f"{BASE}/catalog/1", kind="category")
    sink = MemorySink()

    await Crawler(queue, FakeFetcher(tiny_site()), sink, fast_config(workers=workers)).run()

    assert {p.sku for p in sink.products} == {"A-1", "A-2", "A-3", "A-4"}
