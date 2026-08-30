"""Mocked adapter contract and classification tests; no live API calls."""

import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from providers import manager as provider_manager
from providers import rapidapi, searchapi
from providers.base import ProviderResult, ProviderStatus, parse_retry_after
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


# ── Multi-key rotation for the single RapidAPI shopping endpoint ──────────────

def _fake_clock():
    """Manually advanced monotonic clock for deterministic cooldown tests."""
    state = {"now": 1000.0}

    def clock() -> float:
        return state["now"]

    def advance(seconds: float) -> None:
        state["now"] += seconds

    clock.advance = advance  # type: ignore[attr-defined]
    return clock


def _keyring_env(monkeypatch, *keys):
    monkeypatch.delenv("RAPIDAPI_KEYS", raising=False)
    for index in range(1, rapidapi.MAX_KEY_SUFFIX + 1):
        name = "RAPIDAPI_KEY" if index == 1 else f"RAPIDAPI_KEY_{index}"
        monkeypatch.delenv(name, raising=False)
    for position, key in enumerate(keys, start=1):
        name = "RAPIDAPI_KEY" if position == 1 else f"RAPIDAPI_KEY_{position}"
        monkeypatch.setenv(name, key)


def test_four_numbered_keys_load_in_order(monkeypatch):
    _keyring_env(monkeypatch, "k1", "k2", "k3", "k4")
    assert rapidapi.RapidAPIProvider()._keys() == ["k1", "k2", "k3", "k4"]


def test_comma_separated_and_duplicate_keys_are_deduped(monkeypatch):
    _keyring_env(monkeypatch, "k1")
    monkeypatch.setenv("RAPIDAPI_KEYS", "k2, k1 ,k3")
    assert rapidapi.RapidAPIProvider()._keys() == ["k1", "k2", "k3"]


@pytest.mark.asyncio
async def test_rate_limited_key_rotates_to_next_key_and_succeeds(monkeypatch):
    _keyring_env(monkeypatch, "k1", "k2", "k3", "k4")
    used: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        used.append(request.headers["X-RapidAPI-Key"])
        if request.headers["X-RapidAPI-Key"] in {"k1", "k2"}:
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(
            200,
            json={
                "data": {
                    "products": [
                        {
                            "product_title": "Rotated phone",
                            "product_page_url": "https://www.flipkart.com/rotated",
                            "offer": {"price": "10999", "store_name": "Flipkart"},
                        }
                    ]
                }
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider()
    result = await provider.search("phone")

    assert result.status == ProviderStatus.SUCCESS
    assert result.products
    # Exhausted keys were tried once each, in order, then the third succeeded.
    assert used == ["k1", "k2", "k3"]
    health = {entry["index"]: entry["state"] for entry in provider.key_health()}
    assert health[1] == "COOLDOWN"
    assert health[2] == "COOLDOWN"
    assert health[3] == "AVAILABLE"
    assert health[4] == "AVAILABLE"


@pytest.mark.asyncio
async def test_key_rotation_consumes_shared_provider_timeout_budget(monkeypatch):
    import asyncio

    _keyring_env(monkeypatch, "k1", "k2", "k3", "k4")
    provider = rapidapi.RapidAPIProvider()
    budgets = []

    async def fake_search_with_key(
        api_key, query, *, limit, country, timeout
    ) -> ProviderResult:
        budgets.append(timeout)
        await asyncio.sleep(0.02)
        if api_key == "k1":
            return ProviderResult("rapidapi", ProviderStatus.AUTH_ERROR)
        return ProviderResult(
            "rapidapi",
            ProviderStatus.SUCCESS,
            products=[{"title": "Rotated within budget"}],
        )

    monkeypatch.setattr(provider, "_search_with_key", fake_search_with_key)
    result = await provider.search("phone", timeout=0.2)

    assert result.status == ProviderStatus.SUCCESS
    assert len(budgets) == 2
    assert budgets[0] <= 0.2
    assert 0 < budgets[1] < budgets[0] - 0.01


@pytest.mark.asyncio
async def test_all_four_keys_rate_limited_reports_rate_limited(monkeypatch):
    _keyring_env(monkeypatch, "k1", "k2", "k3", "k4")
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["X-RapidAPI-Key"])
        return httpx.Response(429, headers={"Retry-After": "60"})

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider()
    result = await provider.search("phone")

    assert result.status == ProviderStatus.RATE_LIMITED
    assert calls == ["k1", "k2", "k3", "k4"]
    assert all(entry["state"] == "COOLDOWN" for entry in provider.key_health())


@pytest.mark.asyncio
async def test_cooling_keys_are_not_retried_over_the_network(monkeypatch):
    _keyring_env(monkeypatch, "k1", "k2")
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["X-RapidAPI-Key"])
        return httpx.Response(429, headers={"Retry-After": "300"})

    _patch_transport(monkeypatch, rapidapi, handler)
    clock = _fake_clock()
    provider = rapidapi.RapidAPIProvider(clock=clock)

    first = await provider.search("phone")
    assert first.status == ProviderStatus.RATE_LIMITED
    assert calls == ["k1", "k2"]

    # Second search must not touch the network while both keys are cooling.
    second = await provider.search("phone")
    assert second.status == ProviderStatus.RATE_LIMITED
    assert calls == ["k1", "k2"]
    assert second.retry_after is not None


@pytest.mark.asyncio
async def test_key_recovers_after_cooldown_expires(monkeypatch):
    _keyring_env(monkeypatch, "k1")
    responses = {"limited": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if responses["limited"]:
            return httpx.Response(429, headers={"Retry-After": "100"})
        return httpx.Response(
            200,
            json={
                "products": [
                    {
                        "product_title": "Recovered phone",
                        "product_page_url": "https://www.flipkart.com/recovered",
                        "offer": {"price": "8999", "store_name": "Flipkart"},
                    }
                ]
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    clock = _fake_clock()
    provider = rapidapi.RapidAPIProvider(clock=clock)

    assert (await provider.search("phone")).status == ProviderStatus.RATE_LIMITED
    assert provider.key_health()[0]["state"] == "COOLDOWN"

    clock.advance(101)
    responses["limited"] = False
    recovered = await provider.search("phone")
    assert recovered.status == ProviderStatus.SUCCESS
    assert provider.key_health()[0]["state"] == "AVAILABLE"


@pytest.mark.asyncio
async def test_auth_rejected_key_rotates_and_does_not_disable_provider(monkeypatch):
    _keyring_env(monkeypatch, "k1", "k2")
    used: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["X-RapidAPI-Key"]
        used.append(key)
        if key == "k1":
            return httpx.Response(403)
        return httpx.Response(
            200,
            json={
                "products": [
                    {
                        "product_title": "Second key phone",
                        "product_page_url": "https://www.amazon.in/second",
                        "offer": {"price": "7999", "store_name": "Amazon"},
                    }
                ]
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider()
    result = await provider.search("phone")

    assert result.status == ProviderStatus.SUCCESS
    assert used == ["k1", "k2"]


@pytest.mark.asyncio
async def test_transport_failure_does_not_burn_remaining_keys(monkeypatch):
    _keyring_env(monkeypatch, "k1", "k2", "k3", "k4")
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["X-RapidAPI-Key"])
        return httpx.Response(503)

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider()
    result = await provider.search("phone")

    # A server-side outage is not a key problem, so only one key is consumed.
    assert result.status == ProviderStatus.PROVIDER_ERROR
    assert calls == ["k1"]
    assert all(entry["state"] == "AVAILABLE" for entry in provider.key_health())


def test_key_health_never_exposes_key_values(monkeypatch):
    _keyring_env(monkeypatch, "supersecret1", "supersecret2")
    serialized = repr(rapidapi.RapidAPIProvider().key_health())
    assert "supersecret1" not in serialized
    assert "supersecret2" not in serialized


# ── Direct merchant offer enrichment ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_google_search_row_expands_direct_product_detail_offers(monkeypatch):
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "products": [
                            {
                                "product_id": "google-product-1",
                                "product_title": "Nike Air Max",
                                "product_page_url": "https://www.google.com/search?ibp=shop&q=nike",
                                "store_name": "Google",
                                # Live payloads can return null despite multiple offers.
                                "has_multiple_offers": None,
                                "product_photos": ["https://img.example/nike.jpg"],
                            }
                        ]
                    }
                },
            )
        assert request.url.path == "/product-details"
        assert request.url.params["product_id"] == "google-product-1"
        return httpx.Response(
            200,
            json={
                "data": {
                    "product_title": "Nike Air Max",
                    "offers": [
                        {
                            "store_name": "amazon.in",
                            "price": "₹8,999",
                            "original_price": "₹10,999",
                            "offer_page_url": "https://www.amazon.in/dp/B0ABCDEFGH",
                        },
                        {
                            "store_name": "Myntra",
                            "price": "₹7,999",
                            "offer_page_url": "https://www.myntra.com/shoes/123456/buy",
                        },
                    ],
                }
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    result = await rapidapi.RapidAPIProvider(api_key="test-key").search(
        "nike shoes", limit=50
    )

    assert result.status == ProviderStatus.SUCCESS
    assert paths == ["/search", "/product-details"]
    assert [product["platform"] for product in result.products] == ["Amazon", "Myntra"]
    assert [product["price"] for product in result.products] == [8999, 7999]
    assert all("google.com" not in product["affiliate_url"] for product in result.products)


@pytest.mark.asyncio
async def test_detail_can_rescue_core_row_without_a_usable_url(monkeypatch):
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "product_id": "detail-only-url-1",
                            "product_title": "Soap",
                            "price": "₹100",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "offers": [
                        {
                            "store_name": "Amazon",
                            "price": "₹100",
                            "offer_page_url": "https://www.amazon.in/dp/SOAPDETAIL1",
                        }
                    ]
                }
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    result = await rapidapi.RapidAPIProvider(api_key="test-key").search("soap")

    assert result.status == ProviderStatus.SUCCESS
    assert paths == ["/search", "/product-details"]
    assert len(result.products) == 1
    assert result.products[0]["original_url"] == "https://www.amazon.in/dp/SOAPDETAIL1"


@pytest.mark.asyncio
async def test_detail_request_budget_accepts_multi_second_upstream_within_manager_deadline(
    monkeypatch,
):
    import asyncio
    import time

    observed = {}
    detail_delay = 2.05

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "product_id": "slow-but-valid-detail-1",
                            "product_title": "Slow valid phone",
                            "product_page_url": "https://www.google.com/search?q=phone",
                        }
                    ]
                },
            )

        read_timeout = request.extensions["timeout"]["read"]
        observed["read_timeout"] = read_timeout
        await asyncio.sleep(min(detail_delay, read_timeout))
        if read_timeout < detail_delay:
            raise httpx.ReadTimeout("simulated detail timeout", request=request)
        return httpx.Response(
            200,
            json={
                "data": {
                    "offers": [
                        {
                            "store_name": "Amazon",
                            "price": "₹19,999",
                            "offer_page_url": "https://www.amazon.in/dp/SLOWVALID1",
                        }
                    ]
                }
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider(api_key="test-key")
    manager = provider_manager.ProviderManager(
        [provider],
        search_budget=provider_manager.DEFAULT_ATTEMPT_TIMEOUT_SECONDS,
        max_attempt_timeout=provider_manager.DEFAULT_ATTEMPT_TIMEOUT_SECONDS,
    )

    started = time.monotonic()
    result = await manager.search("phone")
    elapsed = time.monotonic() - started

    assert result.status == ProviderStatus.SUCCESS
    assert result.products[0]["original_url"] == "https://www.amazon.in/dp/SLOWVALID1"
    assert 2.0 < elapsed < provider_manager.DEFAULT_ATTEMPT_TIMEOUT_SECONDS
    assert observed["read_timeout"] == pytest.approx(
        rapidapi.DETAIL_REQUEST_TIMEOUT_SECONDS
    )
    assert observed["read_timeout"] > 2.0
    assert (
        rapidapi.DETAIL_ENRICHMENT_BUDGET_SECONDS
        + rapidapi.DETAIL_RESPONSE_RESERVE_SECONDS
        < provider_manager.DEFAULT_ATTEMPT_TIMEOUT_SECONDS
    )
    assert provider._detail_semaphore._value == rapidapi.DETAIL_CONCURRENCY


@pytest.mark.asyncio
async def test_google_only_row_is_kept_when_details_have_no_usable_offer(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "product_id": "google-product-2",
                            "product_title": "Stored Phone",
                            "product_page_url": "https://www.google.com/search?ibp=shop&q=phone",
                            "store_name": "Vijay Sales",
                            "price": "₹20,000",
                        }
                    ]
                },
            )
        return httpx.Response(503)

    _patch_transport(monkeypatch, rapidapi, handler)
    result = await rapidapi.RapidAPIProvider(api_key="test-key").search("phone")

    assert result.status == ProviderStatus.SUCCESS
    assert len(result.products) == 1
    assert result.products[0]["platform"] == "Vijay sales"
    assert result.products[0]["affiliate_url"].startswith("https://www.google.com/")


def test_concrete_merchant_metadata_wins_over_google_source_label():
    products = rapidapi._parse_products(
        [
            {
                "product_title": "Phone",
                "product_page_url": "https://www.google.com/search?ibp=shop&q=phone",
                "source": "Google",
                "merchant": {"name": "Croma"},
                "price": 100,
            }
        ],
        20,
    )
    assert len(products) == 1
    assert products[0]["platform"] == "Croma"


@pytest.mark.asyncio
async def test_detail_rate_limit_rotates_to_another_healthy_key(monkeypatch):
    _keyring_env(monkeypatch, "k1", "k2", "k3", "k4")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["X-RapidAPI-Key"]
        calls.append((request.url.path, key))
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "product_id": "detail-rotation-1",
                            "product_title": "Rotated detail phone",
                            "product_page_url": "https://www.google.co.in/search?q=phone",
                            "store_name": "Google",
                        }
                    ]
                },
            )
        if key == "k1":
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(
            200,
            json={
                "data": {
                    "offers": [
                        {
                            "store_name": "Croma",
                            "price": "₹19,999",
                            "offer_page_url": "https://www.croma.com/phone/p/1",
                        }
                    ]
                }
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider()
    result = await provider.search("phone")

    assert result.status == ProviderStatus.SUCCESS
    assert result.products[0]["original_url"] == "https://www.croma.com/phone/p/1"
    assert calls == [
        ("/search", "k1"),
        ("/product-details", "k1"),
        ("/product-details", "k2"),
    ]
    # Detail quota state is isolated: core search may still use k1, while
    # subsequent optional detail calls skip it until the detail cooldown ends.
    assert provider.key_health()[0]["state"] == "AVAILABLE"
    assert provider._detail_cooldown_remaining("k1") > 0
    assert provider.key_health()[1]["state"] == "AVAILABLE"


@pytest.mark.asyncio
async def test_all_detail_keys_cooling_does_not_disable_core_search(monkeypatch):
    _keyring_env(monkeypatch, "k1", "k2", "k3", "k4")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["X-RapidAPI-Key"]
        calls.append((request.url.path, key))
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "product_id": "detail-outage-1",
                            "product_title": "Soap",
                            "product_page_url": "https://www.google.com/search?q=soap",
                            "price": "₹100",
                        }
                    ]
                },
            )
        return httpx.Response(429, headers={"Retry-After": "3600"})

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider()

    first = await provider.search("soap")
    second = await provider.search("soap")

    assert first.status == ProviderStatus.SUCCESS
    assert second.status == ProviderStatus.SUCCESS
    assert all(
        result.products[0]["original_url"].startswith("https://www.google.com/")
        for result in (first, second)
    )
    assert calls == [
        ("/search", "k1"),
        ("/product-details", "k1"),
        ("/product-details", "k2"),
        ("/product-details", "k3"),
        ("/product-details", "k4"),
        ("/search", "k1"),
    ]
    assert all(entry["state"] == "AVAILABLE" for entry in provider.key_health())
    assert all(provider._detail_cooldown_remaining(key) > 0 for key in provider._keys())


@pytest.mark.asyncio
async def test_successful_product_detail_is_cached_per_provider(monkeypatch):
    detail_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal detail_calls
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "product_id": "cached-detail-1",
                            "product_title": "Cached detail phone",
                            "product_page_url": "https://www.google.com/search?q=phone",
                        }
                    ]
                },
            )
        detail_calls += 1
        return httpx.Response(
            200,
            json={
                "data": {
                    "offers": [
                        {
                            "store_name": "Amazon",
                            "price": 100,
                            "offer_page_url": "https://www.amazon.in/dp/CACHED001",
                        }
                    ]
                }
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider(api_key="test-key")
    first = await provider.search("phone")
    second = await provider.search("phone")

    assert first.status == ProviderStatus.SUCCESS
    assert second.status == ProviderStatus.SUCCESS
    assert detail_calls == 1
    assert second.products[0]["platform"] == "Amazon"


@pytest.mark.asyncio
async def test_detail_budget_timeout_preserves_base_google_row(monkeypatch):
    import asyncio

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "product_id": "slow-detail-1",
                            "product_title": "Slow detail phone",
                            "product_page_url": "https://www.google.com/search?q=phone",
                            "price": 500,
                        }
                    ]
                },
            )
        await asyncio.sleep(0.1)
        return httpx.Response(200, json={"data": {"offers": []}})

    monkeypatch.setattr(rapidapi, "DETAIL_ENRICHMENT_BUDGET_SECONDS", 0.01)
    _patch_transport(monkeypatch, rapidapi, handler)
    result = await rapidapi.RapidAPIProvider(api_key="test-key").search("phone")

    assert result.status == ProviderStatus.SUCCESS
    assert len(result.products) == 1
    assert result.products[0]["original_url"].startswith("https://www.google.com/")


@pytest.mark.asyncio
async def test_unexpected_detail_failure_preserves_valid_search_products(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/search"
        return httpx.Response(
            200,
            json={
                "products": [
                    {
                        "product_id": "detail-exception-1",
                        "product_title": "Soap",
                        "product_page_url": "https://www.google.com/search?q=soap",
                        "price": 100,
                    }
                ]
            },
        )

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider(api_key="test-key")

    async def fail_enrichment(*args, **kwargs):
        raise RuntimeError("simulated optional enrichment failure")

    monkeypatch.setattr(provider, "_enrich_google_products", fail_enrichment)
    result = await provider.search("soap")

    assert result.status == ProviderStatus.SUCCESS
    assert len(result.products) == 1
    assert result.products[0]["original_url"].startswith("https://www.google.com/")


@pytest.mark.asyncio
async def test_manager_returns_base_products_before_slow_detail_budget(monkeypatch):
    import asyncio

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "product_id": "manager-detail-timeout-1",
                            "product_title": "Soap",
                            "product_page_url": "https://www.google.com/search?q=soap",
                            "price": 100,
                        }
                    ]
                },
            )
        await asyncio.sleep(1)
        return httpx.Response(200, json={"data": {"offers": []}})

    monkeypatch.setattr(rapidapi, "DETAIL_ENRICHMENT_BUDGET_SECONDS", 0.03)
    monkeypatch.setattr(rapidapi, "DETAIL_REQUEST_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(rapidapi, "DETAIL_RESPONSE_RESERVE_SECONDS", 0.05)
    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider(api_key="test-key")
    manager = provider_manager.ProviderManager(
        [provider], search_budget=0.2, max_attempt_timeout=0.15
    )

    result = await manager.search("soap")

    assert result.status == ProviderStatus.SUCCESS
    assert len(result.products) == 1
    assert result.products[0]["original_url"].startswith("https://www.google.com/")
    assert provider._detail_semaphore._value == rapidapi.DETAIL_CONCURRENCY


def test_expanded_offer_never_inherits_another_merchants_headline_price():
    products = rapidapi._parse_products(
        [
            {
                "product_title": "Shared phone",
                "price": "₹99,999",
                "product_original_price": "₹109,999",
                "offers": [
                    {
                        "store_name": "Croma",
                        "offer_page_url": "https://www.croma.com/shared/p/1",
                    },
                    {
                        "store_name": "Amazon",
                        "price": "₹89,999",
                        "original_price": "₹99,999",
                        "offer_page_url": "https://www.amazon.in/dp/SHARED001",
                    },
                ],
            }
        ],
        20,
    )

    assert [product["platform"] for product in products] == ["Croma", "Amazon"]
    assert products[0]["price"] is None
    assert products[0]["original_price"] is None
    assert products[1]["price"] == 89999
    assert products[1]["original_price"] == 99999


def test_google_country_host_and_nonpublic_ip_destinations_are_handled_safely():
    from providers.base import normalize_product

    assert rapidapi._is_google_url("https://www.google.co.in/search?q=phone")
    assert not rapidapi._is_google_url("https://google.co.in.evil.example/phone")

    for host in ("127.0.0.1", "10.0.0.8", "169.254.1.2", "192.0.2.10"):
        assert normalize_product(
            title="Unsafe",
            link=f"https://{host}/deal",
            source_provider="test",
        ) is None

    assert normalize_product(
        title="Public literal",
        link="https://8.8.8.8/deal",
        source_provider="test",
    ) is not None


@pytest.mark.asyncio
async def test_cancelled_detail_enrichment_cleans_children_and_semaphore(monkeypatch):
    import asyncio

    request_started = asyncio.Event()
    request_finished = asyncio.Event()
    never_release = asyncio.Event()
    state = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/product-details"
        state["detail_task"] = asyncio.current_task()
        request_started.set()
        try:
            await never_release.wait()
        finally:
            request_finished.set()
        return httpx.Response(200, json={"data": {"offers": []}})

    _patch_transport(monkeypatch, rapidapi, handler)
    provider = rapidapi.RapidAPIProvider(api_key="test-key")
    enrichment = asyncio.create_task(
        provider._enrich_google_products(
            [
                {
                    "product_id": "cancel-detail-1",
                    "product_title": "Canceled detail phone",
                    "product_page_url": "https://www.google.com/search?q=phone",
                }
            ],
            api_key="test-key",
            country="in",
            timeout=30.0,
            budget_seconds=10.0,
        )
    )

    await asyncio.wait_for(request_started.wait(), timeout=1.0)
    enrichment.cancel()
    with pytest.raises(asyncio.CancelledError):
        await enrichment

    assert request_finished.is_set()
    assert state["detail_task"].done()
    assert provider._detail_semaphore._value == rapidapi.DETAIL_CONCURRENCY
