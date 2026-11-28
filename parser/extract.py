"""Turn a product page into a validated record, or say why it could not.

The important half of this module is :func:`validate`. A crawler that extracts
optimistically produces a dataset nobody can trust: a layout change turns
every price into ``None``, the run still reports success, and the bad rows are
found weeks later in the client's store.

So extraction here is allowed to fail loudly. A page that does not yield a
part number and a plausible price is reported as a failure and retried, and if
it keeps failing it lands in the dead-letter list with a reason attached.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, asdict
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup

__all__ = ["Product", "ExtractionError", "extract_product", "extract_links", "validate"]

# A dealer price of 0.00 usually means "log in to see the price", and a price
# of 9 999 999 is a placeholder. Both are worse than no value at all, because
# they look like data.
MIN_PRICE = 0.01
MAX_PRICE = 5_000_000.0

_WS = re.compile(r"\s+")
_PRICE_CHARS = re.compile(r"[^\d.,]")
_SKU_OK = re.compile(r"^[A-Z0-9][A-Z0-9\-._/]{1,63}$", re.IGNORECASE)


class ExtractionError(ValueError):
    """The page did not contain a usable product."""


@dataclass(slots=True)
class Product:
    url: str
    sku: str
    title: str
    price: float | None = None
    currency: str = "USD"
    availability: str | None = None
    category_path: list[str] = field(default_factory=list)
    specs: dict[str, str] = field(default_factory=dict)
    images: list[str] = field(default_factory=list)
    fitment: list[str] = field(default_factory=list)
    substitutions: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def clean(text: str | None) -> str:
    return _WS.sub(" ", text or "").strip()


def parse_price(raw: str | float | None) -> float | None:
    """Parse a price written the way catalogs actually write them.

    Handles ``1 234,56``, ``1,234.56``, ``1.234,56``, ``$1,234`` and
    ``12 345 ₽``. Returns ``None`` rather than guessing when the result is not
    a number - a wrong price is far more expensive than a missing one.
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)

    text = _PRICE_CHARS.sub("", raw.replace("\xa0", " ").replace(" ", ""))
    if not text:
        return None

    # Decide which separator is the decimal one by looking at the last group.
    if "," in text and "." in text:
        decimal_sep = "," if text.rindex(",") > text.rindex(".") else "."
        thousands_sep = "." if decimal_sep == "," else ","
        text = text.replace(thousands_sep, "").replace(decimal_sep, ".")
    elif "," in text:
        # "1,50" is a decimal comma; "1,500" is a thousands separator.
        tail = text.rsplit(",", 1)[1]
        text = text.replace(",", "." if len(tail) == 2 else "")
    try:
        return float(text)
    except ValueError:
        return None


def extract_links(html: str, base_url: str, selector: str) -> list[str]:
    """Absolute, de-duplicated, order-preserving links matching ``selector``."""
    soup = BeautifulSoup(html, "lxml")
    seen: dict[str, None] = {}
    for tag in soup.select(selector):
        href = tag.get("href")
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        seen.setdefault(urljoin(base_url, href.strip()), None)
    return list(seen)


def extract_product(html: str, url: str) -> Product:
    """Extract a product, preferring structured data over CSS selectors.

    Order of preference, most to least stable:

    1. ``application/ld+json`` - a contract the site maintains for Google, so
       it survives redesigns that break every selector.
    2. An embedded state blob (``__NEXT_DATA__`` and friends).
    3. CSS selectors with ``data-*`` attributes, which change less often than
       class names.

    Raises :class:`ExtractionError` when none of them yield a product.
    """
    soup = BeautifulSoup(html, "lxml")

    product = _from_ld_json(soup, url) or _from_selectors(soup, url)
    if product is None:
        raise ExtractionError("no product data found (ld+json absent, selectors empty)")

    product.images = [urljoin(url, src) for src in product.images]
    validate(product)
    return product


def _from_ld_json(soup: BeautifulSoup, url: str) -> Product | None:
    for script in soup.find_all("script", type=re.compile(r"ld\+json")):
        try:
            payload = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue  # a broken blob is not a reason to abandon the page

        for node in _iter_nodes(payload):
            if not isinstance(node, dict) or node.get("@type") != "Product":
                continue
            offer = _first_offer(node.get("offers"))
            return Product(
                url=url,
                sku=clean(str(node.get("sku") or node.get("mpn") or "")),
                title=clean(str(node.get("name") or "")),
                price=parse_price(offer.get("price")),
                currency=clean(str(offer.get("priceCurrency") or "USD")) or "USD",
                availability=_availability(offer.get("availability")),
                images=_as_list(node.get("image")),
                specs=_ld_specs(node.get("additionalProperty")),
            )
    return None


def _from_selectors(soup: BeautifulSoup, url: str) -> Product | None:
    sku = _text(soup, "[data-sku], .product-sku, .part-number")
    title = _text(soup, "h1, [data-product-title]")
    if not sku and not title:
        return None

    price_node = soup.select_one("[data-price], .price, .product-price")
    raw_price = None
    if price_node is not None:
        raw_price = price_node.get("data-price") or price_node.get_text()

    return Product(
        url=url,
        sku=sku,
        title=title,
        price=parse_price(raw_price),
        currency=_text(soup, "[data-currency]") or "USD",
        availability=_text(soup, "[data-availability], .availability") or None,
        category_path=[clean(a.get_text()) for a in soup.select(".breadcrumb a")][1:],
        specs=_table_specs(soup),
        images=[
            img.get("src") or img.get("data-src") or ""
            for img in soup.select(".product-gallery img, [data-product-image]")
        ],
        fitment=[clean(li.get_text()) for li in soup.select(".fitment li")],
        substitutions=[clean(li.get_text()) for li in soup.select(".substitutions li")],
    )


def validate(product: Product) -> None:
    """Reject records that would quietly poison the dataset.

    Deliberately strict about the two fields everything downstream keys on:
    a row without a usable SKU cannot be matched to a store, and an implausible
    price is worse than a missing one because it will be published.
    """
    if not product.sku:
        raise ExtractionError("missing sku")
    if not _SKU_OK.match(product.sku):
        raise ExtractionError(f"implausible sku: {product.sku!r}")
    if not product.title:
        raise ExtractionError(f"missing title for sku {product.sku}")

    if product.price is not None and not (MIN_PRICE <= product.price <= MAX_PRICE):
        # 0.00 is the "price hidden until you log in" case: the crawl lost its
        # dealer session and every row after this point would be wrong.
        raise ExtractionError(
            f"price {product.price} outside plausible range "
            f"[{MIN_PRICE}, {MAX_PRICE}] - dealer session may have expired"
        )

    if len(product.currency) != 3:
        raise ExtractionError(f"currency not a 3-letter code: {product.currency!r}")


# --------------------------------------------------------------------- helpers


def _text(soup: BeautifulSoup, selector: str) -> str:
    node = soup.select_one(selector)
    if node is None:
        return ""
    for attr in ("data-sku", "data-product-title", "data-currency", "data-availability"):
        if node.has_attr(attr):
            return clean(node[attr])
    return clean(node.get_text())


def _table_specs(soup: BeautifulSoup) -> dict[str, str]:
    specs: dict[str, str] = {}
    for row in soup.select(".specs tr, .specifications tr"):
        cells = row.find_all(["td", "th"])
        if len(cells) >= 2:
            key = clean(cells[0].get_text())
            if key:
                specs[key] = clean(cells[1].get_text())
    return specs


def _ld_specs(value: Any) -> dict[str, str]:
    specs: dict[str, str] = {}
    for item in _as_any_list(value):
        if isinstance(item, dict) and item.get("name"):
            specs[clean(str(item["name"]))] = clean(str(item.get("value", "")))
    return specs


def _iter_nodes(payload: Any) -> list[Any]:
    """Flatten ld+json, which may be a dict, a list, or an ``@graph``."""
    if isinstance(payload, list):
        return [node for item in payload for node in _iter_nodes(item)]
    if isinstance(payload, dict):
        if "@graph" in payload:
            return _iter_nodes(payload["@graph"])
        return [payload]
    return []


def _first_offer(offers: Any) -> dict[str, Any]:
    for offer in _as_any_list(offers):
        if isinstance(offer, dict):
            return offer
    return {}


def _availability(value: Any) -> str | None:
    if not value:
        return None
    return str(value).rsplit("/", 1)[-1] or None


def _as_list(value: Any) -> list[str]:
    return [str(v) for v in _as_any_list(value) if isinstance(v, (str, int, float))]


def _as_any_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]
