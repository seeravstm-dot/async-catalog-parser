"""A local catalog that fights back. No external site is ever touched.

Public scraper repositories have an awkward problem: the interesting code is
about getting past someone else's defences, and demonstrating it against their
live site is neither legal nor reproducible. So the demo ships its own target.

This server reproduces the three things that actually break crawlers:

1. **A cookie gate.** The first request to any page gets HTTP 403 and a
   "Checking your browser" interstitial that sets a cookie. Requests carrying
   the cookie are served normally. A fetcher that does not keep a session
   never sees a single product.
2. **Throttling.** Every ``--every`` requests returns HTTP 429 with
   ``Retry-After``. A crawler that ignores the header gets 429 forever.
3. **Data in an embedded blob.** Prices live in ``application/ld+json``, the
   way most real catalogs ship them - which is why the HTTP fetcher can read
   this site without a browser.

Run it::

    python -m demo.site --port 8099 --categories 5 --per-category 20

Then crawl it::

    python -m parser.cli crawl --seed http://127.0.0.1:8099/catalog/1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

GATE_COOKIE = "gate"
GATE_VALUE = "passed"

CHALLENGE_PAGE = """<!doctype html>
<html><head><title>Just a moment...</title></head>
<body><h1>Checking your browser before accessing the catalog</h1>
<p>Enable JavaScript and cookies to continue.</p></body></html>
"""


class Catalog:
    """Deterministic synthetic catalog. Same seed, same data, every run."""

    def __init__(self, categories: int, per_category: int) -> None:
        self.categories = categories
        self.per_category = per_category

    def skus(self, category: int) -> list[str]:
        return [f"PN-{category:02d}-{i:04d}" for i in range(1, self.per_category + 1)]

    def product(self, sku: str) -> dict[str, object] | None:
        if not sku.startswith("PN-"):
            return None
        digest = hashlib.sha256(sku.encode()).hexdigest()
        price = 25.0 + int(digest[:4], 16) % 90_000 / 100
        return {
            "sku": sku,
            "name": f"Hydraulic filter element {sku}",
            "price": round(price, 2),
            "currency": "USD",
            "in_stock": int(digest[4], 16) % 4 != 0,
            "specs": {
                "Thread": f"M{20 + int(digest[5], 16) % 12}x1.5",
                "Micron rating": f"{10 + int(digest[6], 16) % 15}",
                "Height, mm": f"{80 + int(digest[7:9], 16) % 180}",
            },
        }


class Handler(BaseHTTPRequestHandler):
    catalog: Catalog
    every: int
    _counter = 0
    _lock = threading.Lock()

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[site] {self.address_string()} {fmt % args}")

    # ------------------------------------------------------------- defences

    def _has_gate_cookie(self) -> bool:
        cookies = self.headers.get("Cookie", "")
        return f"{GATE_COOKIE}={GATE_VALUE}" in cookies

    def _should_throttle(self) -> bool:
        if self.every <= 0:
            return False
        with Handler._lock:
            Handler._counter += 1
            return Handler._counter % self.every == 0

    # ---------------------------------------------------------------- routes

    def do_GET(self) -> None:  # noqa: N802 - http.server's required name
        path = urlparse(self.path).path

        if self._should_throttle():
            self._send(429, "Too many requests", extra={"Retry-After": "1"})
            return

        if not self._has_gate_cookie():
            self._send(
                403,
                CHALLENGE_PAGE,
                extra={"Set-Cookie": f"{GATE_COOKIE}={GATE_VALUE}; Path=/"},
            )
            return

        if path in ("/", "/catalog"):
            self._send(200, self._index())
        elif path.startswith("/catalog/"):
            self._category(path)
        elif path.startswith("/product/"):
            self._product(path)
        else:
            self._send(404, "not found")

    def _index(self) -> str:
        links = "\n".join(
            f'<li><a class="category-link" href="/catalog/{c}">Category {c}</a></li>'
            for c in range(1, self.catalog.categories + 1)
        )
        return f"<!doctype html><html><body><ul>{links}</ul></body></html>"

    def _category(self, path: str) -> None:
        parts = path.strip("/").split("/")
        try:
            category = int(parts[1])
        except (IndexError, ValueError):
            self._send(404, "not found")
            return
        if not 1 <= category <= self.catalog.categories:
            self._send(404, "not found")
            return

        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
        skus = self.catalog.skus(category)
        per_page = 8
        chunk = skus[(page - 1) * per_page : page * per_page]

        items = "\n".join(
            f'<li><a class="product-link" href="/product/{sku}">{sku}</a></li>'
            for sku in chunk
        )
        has_next = page * per_page < len(skus)
        nav = (
            f'<a class="next-page" href="/catalog/{category}/{page + 1}">Next</a>'
            if has_next
            else ""
        )
        self._send(
            200,
            f"<!doctype html><html><body><h1>Category {category}</h1>"
            f"<ul>{items}</ul>{nav}</body></html>",
        )

    def _product(self, path: str) -> None:
        sku = path.rsplit("/", 1)[-1]
        data = self.catalog.product(sku)
        if data is None:
            self._send(404, "not found")
            return

        ld = {
            "@context": "https://schema.org",
            "@type": "Product",
            "sku": data["sku"],
            "name": data["name"],
            "offers": {
                "@type": "Offer",
                "price": data["price"],
                "priceCurrency": data["currency"],
                "availability": (
                    "https://schema.org/InStock"
                    if data["in_stock"]
                    else "https://schema.org/OutOfStock"
                ),
            },
            "additionalProperty": [
                {"name": key, "value": value}
                for key, value in data["specs"].items()  # type: ignore[union-attr]
            ],
        }
        self._send(
            200,
            "<!doctype html><html><head>"
            f'<script type="application/ld+json">{json.dumps(ld)}</script>'
            f"</head><body><h1>{data['name']}</h1></body></html>",
        )

    def _send(self, status: int, body: str, *, extra: dict[str, str] | None = None) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)


def serve(host: str, port: int, categories: int, per_category: int, every: int) -> None:
    Handler.catalog = Catalog(categories, per_category)
    Handler.every = every
    total = categories * per_category
    print(
        f"[site] serving {total} products on http://{host}:{port}  "
        f"(cookie gate on, 429 every {every} requests)"
    )
    ThreadingHTTPServer((host, port), Handler).serve_forever()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--categories", type=int, default=5)
    ap.add_argument("--per-category", type=int, default=20)
    ap.add_argument(
        "--every",
        type=int,
        default=11,
        help="return HTTP 429 on every Nth request (0 disables throttling)",
    )
    args = ap.parse_args()
    serve(args.host, args.port, args.categories, args.per_category, args.every)


if __name__ == "__main__":
    main()
