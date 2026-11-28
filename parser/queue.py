"""Persistent crawl queue backed by SQLite.

This module is the reason an interrupted crawl resumes instead of starting
over. Every URL is a row with an explicit state, so the process can be killed
at any moment without losing work::

    pending --claim--> leased --complete--> done
                          |
                          +--fail--> pending (backoff) --...--> dead

A lease is a deadline, not a lock. If a worker dies holding a URL, the lease
expires and the next ``claim()`` hands that URL to someone else. That single
decision is what makes the queue safe across restarts *and* across several
worker processes sharing one database file.

Design notes
------------
* Writes go through ``BEGIN IMMEDIATE`` so two workers never claim the same
  row. SQLite in WAL mode handles this fine at the concurrency a polite
  crawler needs (tens of workers, not thousands).
* ``next_attempt_at`` keeps retry backoff in the database rather than in a
  worker's memory, so a restart does not forget that a URL just failed.
* The clock is injectable. Lease-expiry behaviour is tested by moving a fake
  clock forward, not by sleeping.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

__all__ = ["CrawlQueue", "QueuedUrl", "QueueStats"]

PENDING = "pending"
LEASED = "leased"
DONE = "done"
DEAD = "dead"

SCHEMA = """
CREATE TABLE IF NOT EXISTS urls (
    id              INTEGER PRIMARY KEY,
    url             TEXT    NOT NULL UNIQUE,
    kind            TEXT    NOT NULL DEFAULT 'product',
    parent_url      TEXT,
    status          TEXT    NOT NULL DEFAULT 'pending',
    priority        INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL    NOT NULL DEFAULT 0,
    lease_until     REAL,
    worker          TEXT,
    last_error      TEXT,
    created_at      REAL    NOT NULL,
    updated_at      REAL    NOT NULL
);

-- The index the claim query actually uses. Without it, claim() degrades into
-- a full scan once the queue passes a few hundred thousand rows, which is
-- exactly when it starts to matter.
CREATE INDEX IF NOT EXISTS idx_urls_claimable
    ON urls (status, next_attempt_at, priority DESC, id);

CREATE INDEX IF NOT EXISTS idx_urls_lease
    ON urls (status, lease_until);
"""


@dataclass(frozen=True, slots=True)
class QueuedUrl:
    """A URL handed to a worker, with the context it was discovered in."""

    id: int
    url: str
    kind: str
    parent_url: str | None
    attempts: int


@dataclass(frozen=True, slots=True)
class QueueStats:
    pending: int = 0
    leased: int = 0
    done: int = 0
    dead: int = 0

    @property
    def total(self) -> int:
        return self.pending + self.leased + self.done + self.dead

    @property
    def remaining(self) -> int:
        return self.pending + self.leased


class CrawlQueue:
    """A resumable, multi-worker URL queue stored in one SQLite file.

    Parameters
    ----------
    path:
        Database file. ``":memory:"`` is accepted for tests.
    max_attempts:
        After this many failed attempts a URL becomes ``dead`` and is never
        handed out again. The row stays in the table so the run can be audited.
    backoff_base:
        Retry delay is ``backoff_base ** attempts`` seconds, capped by
        ``backoff_cap``.
    clock:
        Returns epoch seconds. Injected so tests can move time forward.
    """

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        max_attempts: int = 4,
        backoff_base: float = 3.0,
        backoff_cap: float = 600.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._now = clock

        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)

        self._db = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> CrawlQueue:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --------------------------------------------------------------- writing

    def add(
        self,
        url: str,
        *,
        kind: str = "product",
        parent_url: str | None = None,
        priority: int = 0,
    ) -> bool:
        """Add one URL. Returns ``False`` if it was already known."""
        added = self.add_many(
            [url], kind=kind, parent_url=parent_url, priority=priority
        )
        return added == 1

    def add_many(
        self,
        urls: Iterable[str],
        *,
        kind: str = "product",
        parent_url: str | None = None,
        priority: int = 0,
    ) -> int:
        """Add many URLs, skipping any already in the queue.

        Deduplication is the ``UNIQUE`` constraint on ``url``, not a Python
        ``set``: a crawl that runs for days across restarts cannot keep the
        seen-set in memory, and two workers discovering the same product from
        different categories must not create two rows.

        Returns the number of rows actually inserted.
        """
        now = self._now()
        rows = [(u, kind, parent_url, priority, now, now) for u in urls if u]
        if not rows:
            return 0

        with self._transaction() as db:
            before = db.total_changes
            db.executemany(
                "INSERT OR IGNORE INTO urls "
                "(url, kind, parent_url, priority, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            return db.total_changes - before

    def claim(
        self,
        worker: str,
        *,
        limit: int = 1,
        lease_seconds: float = 120.0,
    ) -> list[QueuedUrl]:
        """Atomically take up to ``limit`` URLs for ``worker``.

        A URL is claimable when it is ``pending`` and its backoff has elapsed,
        or when it is ``leased`` but the lease expired - the dead-worker case.

        ``attempts`` is incremented at claim time, not at failure time, so a
        URL that reliably kills its worker still runs out of attempts and goes
        ``dead`` instead of looping forever.
        """
        now = self._now()
        with self._transaction() as db:
            candidates = db.execute(
                "SELECT id, url, kind, parent_url, attempts FROM urls "
                " WHERE (status = ? AND next_attempt_at <= ?) "
                "    OR (status = ? AND lease_until <= ?) "
                " ORDER BY priority DESC, id ASC LIMIT ?",
                (PENDING, now, LEASED, now, limit),
            ).fetchall()

            if not candidates:
                return []

            ids = [row["id"] for row in candidates]
            placeholders = ",".join("?" * len(ids))
            db.execute(
                "UPDATE urls SET status = ?, lease_until = ?, worker = ?, "
                "       attempts = attempts + 1, updated_at = ? "
                f" WHERE id IN ({placeholders})",
                (LEASED, now + lease_seconds, worker, now, *ids),
            )

        return [
            QueuedUrl(
                id=row["id"],
                url=row["url"],
                kind=row["kind"],
                parent_url=row["parent_url"],
                attempts=row["attempts"] + 1,
            )
            for row in candidates
        ]

    def renew(self, url_id: int, *, lease_seconds: float = 120.0) -> None:
        """Extend a lease. Called from a slow page so it is not stolen."""
        now = self._now()
        with self._transaction() as db:
            db.execute(
                "UPDATE urls SET lease_until = ?, updated_at = ? "
                " WHERE id = ? AND status = ?",
                (now + lease_seconds, now, url_id, LEASED),
            )

    def complete(self, url_id: int) -> None:
        now = self._now()
        with self._transaction() as db:
            db.execute(
                "UPDATE urls SET status = ?, lease_until = NULL, worker = NULL, "
                "       last_error = NULL, updated_at = ? WHERE id = ?",
                (DONE, now, url_id),
            )

    def fail(self, url_id: int, error: str) -> str:
        """Record a failure and decide the URL's next state.

        Returns the new status: ``pending`` if it will be retried after a
        backoff, ``dead`` if it has exhausted ``max_attempts``.
        """
        now = self._now()
        with self._transaction() as db:
            row = db.execute(
                "SELECT attempts FROM urls WHERE id = ?", (url_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown url id: {url_id}")

            attempts = row["attempts"]
            if attempts >= self.max_attempts:
                status, next_at = DEAD, 0.0
            else:
                status = PENDING
                next_at = now + min(self.backoff_base**attempts, self.backoff_cap)

            db.execute(
                "UPDATE urls SET status = ?, next_attempt_at = ?, "
                "       lease_until = NULL, worker = NULL, last_error = ?, "
                "       updated_at = ? WHERE id = ?",
                (status, next_at, error[:2000], now, url_id),
            )
        return status

    def release(self, url_id: int) -> None:
        """Hand a claimed URL back without counting it as a failure.

        Used on graceful shutdown, so stopping a crawl politely does not cost
        every in-flight URL one of its attempts.
        """
        now = self._now()
        with self._transaction() as db:
            db.execute(
                "UPDATE urls SET status = ?, lease_until = NULL, worker = NULL, "
                "       attempts = MAX(attempts - 1, 0), updated_at = ? "
                " WHERE id = ? AND status = ?",
                (PENDING, now, url_id, LEASED),
            )

    # --------------------------------------------------------------- reading

    def stats(self) -> QueueStats:
        rows = self._db.execute(
            "SELECT status, COUNT(*) AS n FROM urls GROUP BY status"
        ).fetchall()
        counts = {row["status"]: row["n"] for row in rows}
        return QueueStats(
            pending=counts.get(PENDING, 0),
            leased=counts.get(LEASED, 0),
            done=counts.get(DONE, 0),
            dead=counts.get(DEAD, 0),
        )

    def dead_letters(self, limit: int = 100) -> list[sqlite3.Row]:
        """URLs that gave up, with their last error.

        The first thing to read after a long crawl: it usually tells you the
        target changed its layout rather than that the network was flaky.
        """
        return self._db.execute(
            "SELECT url, attempts, last_error FROM urls WHERE status = ? "
            " ORDER BY updated_at DESC LIMIT ?",
            (DEAD, limit),
        ).fetchall()

    def has_work(self) -> bool:
        return self.stats().remaining > 0

    # --------------------------------------------------------------- private

    class _Tx:
        """``BEGIN IMMEDIATE`` context manager.

        IMMEDIATE takes the write lock up front, so two workers calling
        ``claim()`` at the same moment serialise here instead of one of them
        failing later, mid-transaction, with "database is locked".
        """

        def __init__(self, db: sqlite3.Connection) -> None:
            self._db = db

        def __enter__(self) -> sqlite3.Connection:
            self._db.execute("BEGIN IMMEDIATE")
            return self._db

        def __exit__(self, exc_type: object, *_: object) -> None:
            self._db.execute("ROLLBACK" if exc_type else "COMMIT")

    def _transaction(self) -> CrawlQueue._Tx:
        return CrawlQueue._Tx(self._db)
