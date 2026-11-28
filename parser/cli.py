"""Command line entry point.

``crawl`` is idempotent: run it again after an interruption and it continues
from the queue instead of starting over. There is no separate ``resume``
command because resuming is the normal case, not a special mode.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from .browser import BrowserFetcher, DomainRateLimiter, HttpFetcher
from .export import JsonlSink
from .pipeline import CrawlConfig, Crawler
from .queue import CrawlQueue


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="parser", description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    crawl = sub.add_parser("crawl", help="crawl, or continue a crawl")
    crawl.add_argument("--seed", action="append", default=[], help="category URL (repeatable)")
    crawl.add_argument("--db", default="data/queue.db")
    crawl.add_argument("--out", default="data/products.jsonl")
    crawl.add_argument("--workers", type=int, default=4)
    crawl.add_argument("--rps", type=float, default=2.0, help="requests per second, per host")
    crawl.add_argument("--max-items", type=int, default=None)
    crawl.add_argument("--fetcher", choices=["http", "browser"], default="http")
    crawl.add_argument("--proxy", default=None)
    crawl.add_argument("--wait-for", default=None, help="browser: selector to wait for")
    crawl.add_argument("--verbose", action="store_true")

    stats = sub.add_parser("stats", help="queue state and dead letters")
    stats.add_argument("--db", default="data/queue.db")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.command == "stats":
        return _stats(args)
    return asyncio.run(_crawl(args))


def _stats(args: argparse.Namespace) -> int:
    with CrawlQueue(args.db) as queue:
        stats = queue.stats()
        print(
            f"pending {stats.pending} | leased {stats.leased} | "
            f"done {stats.done} | dead {stats.dead} | total {stats.total}"
        )
        dead = queue.dead_letters(limit=10)
        if dead:
            print(f"\nlast {len(dead)} dead letters:")
            for row in dead:
                print(f"  {row['url']}  ({row['attempts']} attempts)  {row['last_error']}")
    return 0


async def _crawl(args: argparse.Namespace) -> int:
    limiter = DomainRateLimiter(min_interval=1.0 / max(args.rps, 0.01))

    if args.fetcher == "browser":
        fetcher = BrowserFetcher(limiter=limiter, proxy=args.proxy, wait_for=args.wait_for)
    else:
        fetcher = HttpFetcher(limiter=limiter, proxy=args.proxy)

    config = CrawlConfig(workers=args.workers, max_items=args.max_items)

    with CrawlQueue(args.db) as queue:
        added = queue.add_many(args.seed, kind="category")
        if args.seed:
            logging.info("seeded %d new category urls", added)

        if not queue.has_work():
            logging.error("queue is empty - pass --seed to start a crawl")
            return 2

        with JsonlSink(args.out) as sink:
            async with fetcher:
                crawler = Crawler(queue, fetcher, sink, config)
                _install_signal_handlers(crawler)
                report = await crawler.run()

        logging.info("%s", report)
        if sink.duplicates:
            logging.info("skipped %d duplicate skus", sink.duplicates)

        stats = queue.stats()
        logging.info(
            "queue: done %d, pending %d, dead %d", stats.done, stats.pending, stats.dead
        )
        return 1 if stats.dead else 0


def _install_signal_handlers(crawler: Crawler) -> None:
    """Ctrl-C asks workers to stop; a second one lets Python raise.

    In-flight URLs are released rather than failed, so interrupting a crawl
    never costs a URL one of its retry attempts.
    """
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, crawler.stop)
        except NotImplementedError:
            # Windows: add_signal_handler is not supported on ProactorEventLoop.
            signal.signal(sig, lambda *_: crawler.stop())


if __name__ == "__main__":
    sys.exit(main())
