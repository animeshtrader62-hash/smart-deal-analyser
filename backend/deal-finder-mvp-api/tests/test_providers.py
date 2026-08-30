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
