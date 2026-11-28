"""Extraction and, mostly, validation.

The price-parsing cases are taken from real catalogs: the same number is
written at least five different ways depending on the locale, and a parser
that guesses wrong turns 1 234,56 into 123456.
"""

from __future__ import annotations

import json

import pytest

from parser.extract import (
    ExtractionError,
    Product,
    extract_links,
    extract_product,
    parse_price,
    validate,
)


def ld_page(**overrides: object) -> str:
    payload: dict[str, object] = {
        "@context": "https://schema.org",
        "@type": "Product",
        "sku": "PN-01-0001",
        "name": "Hydraulic filter element",
        "offers": {
            "@type": "Offer",
            "price": 149.9,
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
        },
        "additionalProperty": [{"name": "Thread", "value": "M22x1.5"}],
    }
    payload.update(overrides)
    return (
        "<html><head>"
        f'<script type="application/ld+json">{json.dumps(payload)}</script>'
        "</head><body><h1>Hydraulic filter element</h1></body></html>"
    )


# ------------------------------------------------------------- price parsing


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("149.90", 149.90),
        ("1,234.56", 1234.56),  # en-US thousands
        ("1.234,56", 1234.56),  # de/ru thousands
        ("1 234,56", 1234.56),  # space thousands
        ("1\xa0234,56", 1234.56),  # non-breaking space, what sites emit
        ("$1,234", 1234.0),
        ("12 345 ₽", 12345.0),
        ("1,50", 1.50),  # decimal comma
        ("1,500", 1500.0),  # thousands comma
        ("0.01", 0.01),
        (149.9, 149.9),
        (150, 150.0),
    ],
)
def test_parse_price_handles_real_world_formats(raw: object, expected: float) -> None:
    assert parse_price(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", [None, "", "  ", "POA", "call for price", "-"])
def test_parse_price_returns_none_rather_than_guessing(raw: object) -> None:
    assert parse_price(raw) is None


# ------------------------------------------------------------- ld+json first


def test_extracts_from_ld_json() -> None:
    product = extract_product(ld_page(), "https://x.test/product/PN-01-0001")
    assert product.sku == "PN-01-0001"
    assert product.price == pytest.approx(149.9)
    assert product.currency == "USD"
    assert product.availability == "InStock"
    assert product.specs["Thread"] == "M22x1.5"


def test_ld_json_graph_form_is_supported() -> None:
    """Many CMSes wrap everything in @graph instead of emitting a bare node."""
    graph = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "BreadcrumbList", "itemListElement": []},
            {
                "@type": "Product",
                "sku": "PN-01-0001",
                "name": "Hydraulic filter element",
                "offers": {"@type": "Offer", "price": "149.90", "priceCurrency": "USD"},
            },
        ],
    }
    html = (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(graph)}</script></head><body></body></html>"
    )
    product = extract_product(html, "https://x.test/p")
    assert product.sku == "PN-01-0001"
    assert product.price == pytest.approx(149.90)


def test_ld_json_list_form_is_supported() -> None:
    nodes = [
        {"@type": "Organization", "name": "Dealer"},
        {
            "@type": "Product",
            "sku": "PN-02-0002",
            "name": "Bucket tooth",
            "offers": [{"@type": "Offer", "price": 75.0, "priceCurrency": "EUR"}],
        },
    ]
    html = (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(nodes)}</script></head><body></body></html>"
    )
    product = extract_product(html, "https://x.test/p")
    assert (product.sku, product.currency) == ("PN-02-0002", "EUR")


def test_broken_ld_json_falls_through_to_selectors() -> None:
    html = """
    <html><head><script type="application/ld+json">{not json</script></head>
    <body>
      <h1>Bucket tooth</h1>
      <span data-sku="PN-99-0001"></span>
      <span class="price" data-price="75.50"></span>
    </body></html>
    """
    product = extract_product(html, "https://x.test/p")
    assert (product.sku, product.price) == ("PN-99-0001", 75.50)


def test_selector_fallback_reads_breadcrumbs_and_spec_table() -> None:
    html = """
    <html><body>
      <nav class="breadcrumb"><a href="/">Home</a><a href="/c/1">Filters</a>
        <a href="/c/1/2">Hydraulic</a></nav>
      <h1>Filter element</h1>
      <span class="product-sku">PN-07-0042</span>
      <div class="price">1 299,00</div>
      <table class="specs">
        <tr><th>Thread</th><td>M20x1.5</td></tr>
        <tr><th>Height, mm</th><td>120</td></tr>
        <tr><td>broken row</td></tr>
      </table>
      <div class="product-gallery"><img src="/img/a.jpg"></div>
    </body></html>
    """
    product = extract_product(html, "https://x.test/product/42")
    assert product.category_path == ["Filters", "Hydraulic"]
    assert product.specs == {"Thread": "M20x1.5", "Height, mm": "120"}
    assert product.images == ["https://x.test/img/a.jpg"]
    assert product.price == pytest.approx(1299.0)


def test_page_without_any_product_data_raises() -> None:
    with pytest.raises(ExtractionError, match="no product data"):
        extract_product("<html><body><p>Page not found</p></body></html>", "https://x.test/p")


# ----------------------------------------------------------------- validation


def test_missing_sku_is_rejected() -> None:
    with pytest.raises(ExtractionError, match="missing sku"):
        validate(Product(url="u", sku="", title="Filter"))


def test_missing_title_is_rejected() -> None:
    with pytest.raises(ExtractionError, match="missing title"):
        validate(Product(url="u", sku="PN-1", title=""))


@pytest.mark.parametrize("sku", ["<div>", "n/a!", "a", "sku with spaces", "-leading"])
def test_implausible_sku_is_rejected(sku: str) -> None:
    with pytest.raises(ExtractionError, match="implausible sku"):
        validate(Product(url="u", sku=sku, title="Filter"))


def test_zero_price_is_rejected_as_a_lost_dealer_session() -> None:
    """0.00 means "log in to see the price". It must not reach the export."""
    with pytest.raises(ExtractionError, match="dealer session"):
        validate(Product(url="u", sku="PN-1", title="Filter", price=0.0))


def test_absurd_price_is_rejected() -> None:
    with pytest.raises(ExtractionError, match="outside plausible range"):
        validate(Product(url="u", sku="PN-1", title="Filter", price=9_999_999.0))


def test_missing_price_is_allowed() -> None:
    """A genuinely price-on-request part is data; a zero price is a bug."""
    validate(Product(url="u", sku="PN-1", title="Filter", price=None))


def test_bad_currency_is_rejected() -> None:
    with pytest.raises(ExtractionError, match="3-letter"):
        validate(Product(url="u", sku="PN-1", title="Filter", price=10.0, currency="dollars"))


def test_extraction_runs_validation() -> None:
    page = ld_page(offers={"@type": "Offer", "price": 0, "priceCurrency": "USD"})
    with pytest.raises(ExtractionError):
        extract_product(page, "https://x.test/p")


# ---------------------------------------------------------------------- links


def test_links_are_absolute_and_deduplicated() -> None:
    html = """
    <ul>
      <li><a class="product-link" href="/product/1">one</a></li>
      <li><a class="product-link" href="/product/1">one again</a></li>
      <li><a class="product-link" href="product/2">two</a></li>
      <li><a class="other" href="/product/3">not selected</a></li>
    </ul>
    """
    links = extract_links(html, "https://x.test/catalog/5", "a.product-link")
    assert links == ["https://x.test/product/1", "https://x.test/catalog/product/2"]


def test_junk_hrefs_are_skipped() -> None:
    html = """
    <a class="product-link" href="#">anchor</a>
    <a class="product-link" href="javascript:void(0)">js</a>
    <a class="product-link" href="mailto:a@b.c">mail</a>
    <a class="product-link">no href</a>
    <a class="product-link" href="/product/9">real</a>
    """
    assert extract_links(html, "https://x.test/", "a.product-link") == [
        "https://x.test/product/9"
    ]
