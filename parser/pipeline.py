"""The asyncio worker pool that drives the crawl.

Workers are deliberately boring: claim a URL, fetch it, write the result,
mark it done or failed. All of the interesting state lives in
:class:`~parser.queue.CrawlQueue`, which means a worker crashing, the process
being killed, or the machine rebooting are the same event as far as the crawl
is concerned - work in flight returns to the queue when its lease expires.

Two behaviours worth noting:

* **Lease renewal.** A slow page keeps its lease alive with a heartbeat, so a
  page that legitimately takes three minutes is not stolen by another worker
  halfway through.
* **Graceful shutdown.** On Ctrl-C in-flight URLs are *released*, not failed,
  so stopping a crawl politely costs nothing. Only real errors consume an
  attempt.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Protocol

from .extract import ExtractionError, Product, extract_links, extract_product
from .queue import CrawlQueue, QueuedUrl

__all__ = ["Crawler", "CrawlConfig", "CrawlReport", "Fetcher", "Sink"]

log = logging.getLogger("parser.pipeline")


class Fetcher(Protocol):
    """Anything that can turn a URL into HTML - see :mod:`parser.browser`."""

    async def fetch(self, url: str) -> object: ...


class Sink(Protocol):
    """Anything that can persist a product - see :mod:`parser.export`."""

    def write(self, product: Product) -> None: ...


@dataclass(slots=True)
class CrawlConfig:
    workers: int = 4
    lease_seconds: float = 120.0
    heartbeat_seconds: float = 30.0
    idle_poll_seconds: float = 0.5
    max_items: int | None = None
    product_link_selector: str = "a.product-link"
    pagination_link_selector: str = "a.next-page"
    category_link_selector: str = "a.category-link"


@dataclass(slots=True)
class CrawlReport:
    products: int = 0
    urls_discovered: int = 0
    failures: int = 0
    dead: int = 0
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None

    @property
    def duration(self) -> float:
        return (self.finished_at or time.monotonic()) - self.started_at

    def __str__(self) -> str:
        rate = self.products / self.duration if self.duration else 0.0
        return (
            f"{self.products} products, {self.urls_discovered} urls discovered, "
            f"{self.failures} failures ({self.dead} dead) "
            f"in {self.duration:.1f}s - {rate:.1f} products/s"
        )


class Crawler:
    """Runs ``config.workers`` coroutines against a shared queue."""

    def __init__(
        self,
        queue: CrawlQueue,
        fetcher: Fetcher,
        sink: Sink,
        config: CrawlConfig | None = None,
    ) -> None:
        self.queue = queue
        self.fetcher = fetcher
        self.sink = sink
        self.config = config or CrawlConfig()
        self.report = CrawlReport()
        self._stop = asyncio.Event()

    def stop(self) -> None:
        """Ask every worker to finish the current URL and exit."""
        self._stop.set()

    async def run(self) -> CrawlReport:
        workers = [
            asyncio.create_task(self._worker(f"w{i}"), name=f"worker-{i}")
            for i in range(self.config.workers)
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            self.report.finished_at = time.monotonic()
            self.report.dead = self.queue.stats().dead
        return self.report

    async def _worker(self, name: str) -> None:
        while not self._stop.is_set():
            if self.config.max_items and self.report.products >= self.config.max_items:
                return

            claimed = self.queue.claim(
                name, limit=1, lease_seconds=self.config.lease_seconds
            )
            if not claimed:
                # Nothing claimable. Either the crawl is finished, or other
                # workers still hold leases and may yet discover more URLs.
                if self.queue.stats().remaining == 0:
                    return
                await asyncio.sleep(self.config.idle_poll_seconds)
                continue

            await self._process(claimed[0])

    async def _process(self, item: QueuedUrl) -> None:
        heartbeat = asyncio.create_task(self._heartbeat(item.id))
        try:
            response = await self.fetcher.fetch(item.url)
            if item.kind == "category":
                self._handle_category(item, response.html)
            else:
                self._handle_product(item, response.html)
        except asyncio.CancelledError:
            self.queue.release(item.id)
            raise
        except ExtractionError as exc:
            # A page that parsed but yielded nothing usable. Retried, because
            # the usual cause is a bot check that slipped past detection.
            self.report.failures += 1
            status = self.queue.fail(item.id, f"extract: {exc}")
            log.warning("extract failed (%s): %s - %s", status, item.url, exc)
        except Exception as exc:
            self.report.failures += 1
            status = self.queue.fail(item.id, f"{type(exc).__name__}: {exc}")
            log.warning("fetch failed (%s): %s - %s", status, item.url, exc)
        else:
            self.queue.complete(item.id)
        finally:
            heartbeat.cancel()

    def _handle_category(self, item: QueuedUrl, html: str) -> None:
        products = extract_links(html, item.url, self.config.product_link_selector)
        added = self.queue.add_many(products, kind="product", parent_url=item.url)

        # Pagination is queued as another category page rather than followed in
        # a loop, so a crawl interrupted on page 40 of 200 resumes on page 40.
        next_pages = extract_links(html, item.url, self.config.pagination_link_selector)
        added += self.queue.add_many(next_pages, kind="category", parent_url=item.url)

        # Sub-categories, so one seed URL can discover the whole tree. Cycles
        # in the navigation are harmless: the queue dedupes by URL.
        subcategories = extract_links(html, item.url, self.config.category_link_selector)
        added += self.queue.add_many(subcategories, kind="category", parent_url=item.url)

        self.report.urls_discovered += added
        log.info("category %s: +%d new urls", item.url, added)

    def _handle_product(self, item: QueuedUrl, html: str) -> None:
        product = extract_product(html, item.url)
        if item.parent_url and not product.category_path:
            # Keep the hierarchy the product was found in, so the export can
            # be mapped onto the store's category tree later.
            product.category_path = [item.parent_url]
        self.sink.write(product)
        self.report.products += 1

    async def _heartbeat(self, url_id: int) -> None:
        """Renew the lease while a page is still being worked on."""
        try:
            while True:
                await asyncio.sleep(self.config.heartbeat_seconds)
                self.queue.renew(url_id, lease_seconds=self.config.lease_seconds)
        except asyncio.CancelledError:
            pass
