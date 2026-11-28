"""Output sinks.

JSONL rather than one big JSON array, for one reason: a crawl that is killed
at hour 40 leaves a readable file either way. A 2 GB JSON array truncated
mid-write is unparseable; JSONL loses at most its last line.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import TracebackType

from .extract import Product

__all__ = ["JsonlSink", "MemorySink"]


class JsonlSink:
    """Append-only JSONL writer with a SKU guard.

    The duplicate check is a safety net, not the main defence - deduplication
    belongs in the queue, which dedupes by URL before a page is ever fetched.
    This catches the other case: two distinct URLs that turn out to describe
    the same part.
    """

    def __init__(self, path: str | Path, *, flush_every: int = 50) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.flush_every = flush_every
        self.written = 0
        self.duplicates = 0
        self._seen: set[str] = set()
        self._fh = None

    def __enter__(self) -> JsonlSink:
        # Resuming appends, so previously written SKUs have to be remembered
        # or a resumed crawl would report every earlier product as a new one.
        if self.path.exists():
            self._load_seen()
        self._fh = self.path.open("a", encoding="utf-8")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _load_seen(self) -> None:
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._seen.add(json.loads(line)["sku"])
                except (json.JSONDecodeError, KeyError):
                    continue  # a half-written last line from a killed run

    def write(self, product: Product) -> None:
        if product.sku in self._seen:
            self.duplicates += 1
            return
        self._seen.add(product.sku)

        assert self._fh is not None, "use JsonlSink as a context manager"
        self._fh.write(json.dumps(product.as_dict(), ensure_ascii=False) + "\n")
        self.written += 1
        if self.written % self.flush_every == 0:
            self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            self._fh.close()
            self._fh = None


class MemorySink:
    """Collects products in a list. Used by the tests."""

    def __init__(self) -> None:
        self.products: list[Product] = []

    def write(self, product: Product) -> None:
        self.products.append(product)

    def __len__(self) -> int:
        return len(self.products)
