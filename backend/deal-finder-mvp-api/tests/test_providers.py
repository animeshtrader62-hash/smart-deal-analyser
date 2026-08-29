"""Mocked adapter contract and classification tests; no live API calls."""

import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from providers import rapidapi, searchapi
from providers.base import ProviderStatus, parse_retry_after
from providers.scraper_provider import ScraperProvider

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _patch_transport(monkeypatch, module, handler):
    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_rapidapi_exact_outbound_contract_and_success(monkeypatch):
    captured = {}

    def handler(request):
        captured["request"] = request
        return httpx.Response(
            200,
            json={
                "data": {
                    "products": [
                        {
                            "product_title": "Nike Air",
                            "offer": {
                                "price": "Rs. 4,999",
                                "original_price": "Rs. 9,999",
                                "offer_page_url": "https://www.flipkart.com/nike/p/itm123?pid=SHOE1",
                                "store_name": "Flipkart",
                            },
                            "product_photos": ["https://img.example/x.jpg"],
                            "product_rating": 4.3,
                            "product_num_reviews": 120,
                        }
                    ]
                }
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    response = await rapidapi.RapidAPIProvider(api_key="test-key").search(
        "nike shoes", limit=50, country="in", timeout=7.0
    )
    request = captured["request"]
    assert request.method == "GET"
    assert str(request.url).startswith(f"{rapidapi.RAPIDAPI_BASE}/search?")
    assert request.headers["x-rapidapi-key"] == "test-key"
    assert request.headers["x-rapidapi-host"] == rapidapi.RAPIDAPI_HOST
    assert request.url.params["q"] == "nike shoes"
    assert request.url.params["country"] == "in"
    assert request.url.params["language"] == "en"
    assert request.url.params["limit"] == "20"
    assert response.status == ProviderStatus.SUCCESS
    assert response.products[0]["price"] == 4999
    assert response.products[0]["discount"] == 50


@pytest.mark.asyncio
async def test_searchapi_exact_documented_contract_and_success(monkeypatch):
    captured = {}

    def handler(request):
        captured["request"] = request
        return httpx.Response(
            200,
            json={
                "shopping_results": [
                    {
                        "title": "boAt Airdopes",
                        "product_link": "https://www.amazon.in/dp/B0ABCDEFGH",
                        "extracted_price": 1299,
                        "extracted_original_price": 2999,
                        "seller": "Amazon",
                    }
                ]
            },
        )

    _patch_transport(monkeypatch, searchapi, handler)
    response = await searchapi.SearchApiProvider(api_key="test-key").search(
        "earbuds", limit=75, country="in", timeout=4.0
    )
    request = captured["request"]
    assert request.method == "GET"
    assert str(request.url).startswith(f"{searchapi.SEARCHAPI_BASE}?")
    assert request.headers["authorization"] == "Bearer test-key"
    assert request.url.params["engine"] == "google_shopping"
    assert request.url.params["q"] == "earbuds"
    assert request.url.params["gl"] == "in"
    assert request.url.params["hl"] == "en"
    assert request.url.params["num"] == "75"
    assert response.status == ProviderStatus.SUCCESS
    assert response.products[0]["platform"] == "Amazon"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], None, {"data": None}, {"data": []}, {}])
async def test_rapidapi_structurally_wrong_json_is_provider_error(monkeypatch, payload):
    _patch_transport(monkeypatch, rapidapi, lambda request: httpx.Response(200, json=payload))
    response = await rapidapi.RapidAPIProvider(api_key="test-key").search("phone")
    assert response.status == ProviderStatus.PROVIDER_ERROR


@pytest.mark.asyncio
async def test_nonempty_unusable_product_array_is_provider_error(monkeypatch):
    _patch_transport(
        monkeypatch,
        rapidapi,
        lambda request: httpx.Response(200, json={"data": {"products": [None, {"title": "No URL"}]}}),
    )
    response = await rapidapi.RapidAPIProvider(api_key="test-key").search("phone")
    assert response.status == ProviderStatus.PROVIDER_ERROR


@pytest.mark.asyncio
async def test_valid_empty_arrays_are_no_products(monkeypatch):
    _patch_transport(
        monkeypatch,
        rapidapi,
        lambda request: httpx.Response(200, json={"data": {"products": []}}),
    )
    assert (await rapidapi.RapidAPIProvider(api_key="key").search("none")).status == ProviderStatus.NO_PRODUCTS

    _patch_transport(
        monkeypatch,
        searchapi,
        lambda request: httpx.Response(200, json={"shopping_results": []}),
    )
    assert (await searchapi.SearchApiProvider(api_key="key").search("none")).status == ProviderStatus.NO_PRODUCTS


@pytest.mark.asyncio
async def test_http_classification_and_retry_after(monkeypatch):
    _patch_transport(
        monkeypatch,
        rapidapi,
        lambda request: httpx.Response(429, headers={"Retry-After": "42"}),
    )
    limited = await rapidapi.RapidAPIProvider(api_key="key").search("phone")
    assert limited.status == ProviderStatus.RATE_LIMITED
    assert limited.retry_after == 42.0

    _patch_transport(monkeypatch, rapidapi, lambda request: httpx.Response(401))
    assert (await rapidapi.RapidAPIProvider(api_key="key").search("phone")).status == ProviderStatus.AUTH_ERROR

    _patch_transport(monkeypatch, rapidapi, lambda request: httpx.Response(503))
    assert (await rapidapi.RapidAPIProvider(api_key="key").search("phone")).status == ProviderStatus.PROVIDER_ERROR


@pytest.mark.asyncio
async def test_missing_keys_are_skipped():
    assert (await rapidapi.RapidAPIProvider(api_key="").search("phone")).status == ProviderStatus.SKIPPED
    assert (await searchapi.SearchApiProvider(api_key="").search("phone")).status == ProviderStatus.SKIPPED


def test_retry_after_supports_http_date_and_rejects_nonfinite_values():
    now = datetime.now(timezone.utc)
    header = format_datetime(now + timedelta(seconds=90), usegmt=True)
    parsed = parse_retry_after({"Retry-After": header}, now_epoch=now.timestamp())
    assert 89 <= parsed <= 91
    assert parse_retry_after({"Retry-After": "nan"}) is None
    assert parse_retry_after({"Retry-After": "inf"}) is None


@pytest.mark.asyncio
async def test_scraper_is_opt_in_and_empty_is_not_claimed_as_no_products(monkeypatch):
    monkeypatch.setenv("ENABLE_SCRAPER", "off")
    provider = ScraperProvider()
    assert not provider.is_configured()
    assert (await provider.search("phone")).status == ProviderStatus.SKIPPED

    async def empty_scrape(query, limit_per_platform=5):
        return []

    monkeypatch.setenv("ENABLE_SCRAPER", "YES")
    monkeypatch.setitem(sys.modules, "scraper", SimpleNamespace(scrape_all=empty_scrape))
    assert provider.is_configured()
    response = await provider.search("phone")
    assert response.status == ProviderStatus.PROVIDER_ERROR


def test_legacy_scraper_does_not_fabricate_missing_title():
    from scraper import _clean_title

    assert _clean_title("") == ""
