"""GET /search integration tests with all external boundaries mocked."""

import copy
import time

import pytest
from fastapi.testclient import TestClient

import main
from providers.base import Provider, ProviderResult, ProviderStatus, normalize_product
from providers.manager import ProviderManager


class Clock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class ScriptedProvider(Provider):
    def __init__(self, name, script, *, configured=True):
        self.name = name
        self.script = list(script)
        self.configured = configured
        self.calls = 0
        self.queries = []
        self.limits = []

    def is_configured(self):
        return self.configured

    async def search(self, query, *, limit=20, country="in", timeout=None):
        self.calls += 1
        self.queries.append(query)
        self.limits.append(limit)
        response = self.script.pop(0) if self.script else ProviderResult(self.name, ProviderStatus.NO_PRODUCTS)
        response.provider = self.name
        return response


def product(
    title="Test Phone",
    link="https://www.amazon.in/dp/B0ABCDEFGH",
    price=1000,
    original=2000,
    *,
    platform="Amazon",
    category="Electronics",
    brand="Acme",
):
    return normalize_product(
        title=title,
        link=link,
        source_provider="fake",
        price=price,
        original_price=original,
        platform=platform,
        category=category,
        brand=brand,
        rating=4.0,
        reviews=10,
        image="https://img.example/p.jpg",
    )


def success(products):
    return ProviderResult("provider", ProviderStatus.SUCCESS, products=products)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "redis_get", lambda key: None)
    monkeypatch.setattr(main, "redis_set", lambda *args, **kwargs: None)

    class Rewriter:
        async def rewrite_async(self, query):
            return query

    class InputHandler:
        def process(self, query):
            return {"query_text": query, "input_type": "text"}

    monkeypatch.setattr(main, "get_rewriter", lambda: Rewriter())
    monkeypatch.setattr(main, "InputHandler", InputHandler)
    monkeypatch.setattr(main.db, "save_search_results", lambda *args, **kwargs: 0)
    monkeypatch.setattr(main.db, "get_recent_results_for_query", lambda *args, **kwargs: [])

    async def no_affiliate(products):
        return None

    monkeypatch.setattr(main, "_convert_affiliate_links", no_affiliate)
    return TestClient(main.app)


def install_manager(monkeypatch, providers, clock=None):
    manager = ProviderManager(providers, clock=clock or Clock())
    monkeypatch.setattr(main, "get_manager", lambda: manager)
    return manager


def test_success_contract_and_requested_overfetch(client, monkeypatch):
    provider = ScriptedProvider("primary", [success([product()])])
    install_manager(monkeypatch, [provider])
    response = client.get("/search", params={"q": "phone", "limit": 50})
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True and data["count"] == 1
    assert provider.limits == [100]
    required = {
        "id", "title", "platform", "price", "original_price", "discount",
        "rating", "reviews", "image", "original_url", "affiliate_url", "brand", "source", "live",
    }
    assert required <= data["products"][0].keys()


def test_category_only_request_calls_provider_and_returns_results(client, monkeypatch):
    provider = ScriptedProvider(
        "primary",
        [success([product(category="Unknown")])],
    )
    install_manager(monkeypatch, [provider])
    data = client.get("/search", params={"category": "Electronics"}).json()
    assert data["success"] is True and data["count"] == 1
    assert provider.queries == ["Electronics"]


def test_frontend_sort_aliases_and_nulls_last(client, monkeypatch):
    products = [
        product("Cheap", "https://shop.example/p/cheap", 100, 200),
        product("Unknown", "https://shop.example/p/unknown", None, None),
        product("Expensive", "https://shop.example/p/expensive", 500, 600),
    ]
    install_manager(monkeypatch, [ScriptedProvider("primary", [success(products)])])
    data = client.get("/search", params={"q": "phone", "sort_by": "price_desc"}).json()
    assert [item["title"] for item in data["products"]] == ["Expensive", "Cheap", "Unknown"]


def test_rate_limit_uses_filtered_stale_database_results(client, monkeypatch):
    install_manager(
        monkeypatch,
        [ScriptedProvider("primary", [ProviderResult("primary", ProviderStatus.RATE_LIMITED, retry_after=60)])],
    )
    captured = {}
    stale = product("Stored Phone")
    stale.pop("live")

    def get_stale(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return [copy.deepcopy(stale)]

    monkeypatch.setattr(main.db, "get_recent_results_for_query", get_stale)
    data = client.get(
        "/search",
        params={"q": "phone", "platform": "Amazon", "category": "Electronics", "min_price": 10},
    ).json()
    assert data["success"] is True and data["stale"] is True
    assert data["products"][0]["live"] is False
    assert data["products"][0]["source"] == "database"
    assert captured["kwargs"]["platform"] == "Amazon"
    assert captured["kwargs"]["category"] == "Electronics"
    assert captured["kwargs"]["min_price"] == 10


def test_provider_outage_and_db_failure_returns_clean_error(client, monkeypatch):
    install_manager(
        monkeypatch,
        [ScriptedProvider("primary", [ProviderResult("primary", ProviderStatus.PROVIDER_ERROR)])],
    )

    def db_failure(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(main.db, "get_recent_results_for_query", db_failure)
    data = client.get("/search", params={"q": "phone"}).json()
    assert data["success"] is False
    assert data["products"] == []
    assert "unavailable" in data["message"].lower()


def test_manager_boundary_exception_is_contained(client, monkeypatch):
    class BrokenManager:
        async def search(self, *args, **kwargs):
            raise RuntimeError("manager broke")

    monkeypatch.setattr(main, "get_manager", lambda: BrokenManager())
    data = client.get("/search", params={"q": "phone"}).json()
    assert data["success"] is False
    assert data["count"] == 0


def test_genuine_no_products_is_successful_empty(client, monkeypatch):
    install_manager(
        monkeypatch,
        [ScriptedProvider("primary", [ProviderResult("primary", ProviderStatus.NO_PRODUCTS)])],
    )
    data = client.get("/search", params={"q": "nothing"}).json()
    assert data == {"success": True, "count": 0, "products": []}


def test_cache_hit_is_labeled_non_live_with_age(client, monkeypatch):
    cached = {
        "success": True,
        "count": 1,
        "products": [product()],
        "_cached_at": time.time() - 5,
    }
    monkeypatch.setattr(
        main,
        "redis_get",
        lambda key: copy.deepcopy(cached) if key.startswith("search:") else None,
    )

    class NeverCalled(Provider):
        name = "never"

        def is_configured(self):
            raise AssertionError("cache hit must skip providers")

    install_manager(monkeypatch, [NeverCalled()])
    data = client.get("/search", params={"q": "phone"}).json()
    assert data["cached"] is True
    assert data["cache_age_seconds"] >= 4
    assert data["products"][0]["live"] is False
    assert "_cached_at" not in data


def test_filtered_empty_response_is_not_cached(client, monkeypatch):
    writes = []
    monkeypatch.setattr(main, "redis_set", lambda key, data, **kwargs: writes.append((key, data)))
    install_manager(
        monkeypatch,
        [ScriptedProvider("primary", [success([product(platform="Amazon")])])],
    )
    data = client.get(
        "/search", params={"q": "phone", "platform": "Flipkart"}
    ).json()
    assert data["success"] is True and data["count"] == 0
    assert not any(key.startswith("search:") for key, _ in writes)


def test_affiliate_conversion_is_preserved_and_full_batch_is_persisted(client, monkeypatch):
    first = product("One", "https://shop.example/p/1", 100, 200)
    second = product("Two", "https://shop.example/p/2", 200, 300)
    install_manager(monkeypatch, [ScriptedProvider("primary", [success([first, second])])])

    async def convert(products):
        for item in products:
            item["affiliate_url"] += "?affiliate=test"

    saved = {}

    def save(query, products):
        saved["query"] = query
        saved["products"] = copy.deepcopy(products)
        return len(products)

    monkeypatch.setattr(main, "_convert_affiliate_links", convert)
    monkeypatch.setattr(main.db, "save_search_results", save)
    data = client.get("/search", params={"q": "phone", "limit": 1}).json()
    assert data["count"] == 1
    assert data["products"][0]["affiliate_url"].endswith("affiliate=test")
    assert len(saved["products"]) == 2
    assert all(item["affiliate_url"].endswith("affiliate=test") for item in saved["products"])


def test_db_save_failure_does_not_break_live_response(client, monkeypatch):
    install_manager(monkeypatch, [ScriptedProvider("primary", [success([product()])])])

    def save_failure(*args, **kwargs):
        raise RuntimeError("write unavailable")

    monkeypatch.setattr(main.db, "save_search_results", save_failure)
    data = client.get("/search", params={"q": "phone"}).json()
    assert data["success"] is True and data["count"] == 1


def test_unexpected_affiliate_pipeline_failure_preserves_search(client, monkeypatch):
    item = product(link="https://www.flipkart.com/item?pid=SOAP1")
    install_manager(monkeypatch, [ScriptedProvider("primary", [success([item])])])

    async def fail_affiliate_pipeline(products):
        raise RuntimeError("simulated EarnKaro outage")

    monkeypatch.setattr(main, "_convert_affiliate_links", fail_affiliate_pipeline)
    data = client.get("/search", params={"q": "soap"}).json()

    assert data["success"] is True
    assert data["count"] == 1
    assert data["products"][0]["original_url"] == item["original_url"]
    assert data["products"][0]["affiliate_url"] == item["original_url"]


def test_rate_limit_cooldown_then_reset(client, monkeypatch):
    clock = Clock()
    primary = ScriptedProvider(
        "primary",
        [
            ProviderResult("primary", ProviderStatus.RATE_LIMITED, retry_after=60),
            success([product("Primary recovered")]),
        ],
    )
    fallback = ScriptedProvider("fallback", [success([product("Fallback")])])
    install_manager(monkeypatch, [primary, fallback], clock=clock)
    assert client.get("/search", params={"q": "phone"}).json()["products"][0]["title"] == "Fallback"
    clock.advance(61)
    assert client.get("/search", params={"q": "phone"}).json()["products"][0]["title"] == "Primary recovered"


def test_provider_health_endpoint_exposes_no_credentials(client, monkeypatch):
    install_manager(monkeypatch, [ScriptedProvider("primary", [success([product()])])])
    response = client.get("/providers/health")
    assert response.status_code == 200
    text = response.text.lower()
    assert "providers" in response.json()
    assert "api_key" not in text and "test-key" not in text


@pytest.mark.asyncio
async def test_affiliate_conversion_preserves_original_and_stores_real_redirect(monkeypatch):
    item = product(link="https://www.flipkart.com/item?pid=PHONE1")

    async def convert(url):
        assert url == "https://www.flipkart.com/item?pid=PHONE1"
        return "https://fktr.in/example"

    monkeypatch.setattr(main, "convert_to_affiliate", convert)
    await main._convert_affiliate_links([item])

    assert item["original_url"] == "https://www.flipkart.com/item?pid=PHONE1"
    assert item["affiliate_url"] == "https://fktr.in/example"
    assert item["affiliate_status"] == "converted"


@pytest.mark.asyncio
async def test_affiliate_failure_uses_original_url_fallback(monkeypatch):
    item = product(link="https://merchant.example/item")

    async def unsupported(url):
        return url

    monkeypatch.setattr(main, "convert_to_affiliate", unsupported)
    await main._convert_affiliate_links([item])

    assert item["original_url"] == "https://merchant.example/item"
    assert item["affiliate_url"] == "https://merchant.example/item"
    assert item["affiliate_status"] == "unavailable"


@pytest.mark.asyncio
async def test_google_fallback_is_not_sent_to_earnkaro(monkeypatch):
    item = product(link="https://www.google.com/search?ibp=shop&q=phone")

    async def should_not_run(url):
        raise AssertionError("Google Shopping wrappers must not be converted")

    monkeypatch.setattr(main, "convert_to_affiliate", should_not_run)
    await main._convert_affiliate_links([item])

    assert item["original_url"].startswith("https://www.google.com/")
    assert item["affiliate_url"] == item["original_url"]
    assert item["affiliate_status"] == "google_only"


@pytest.mark.asyncio
async def test_google_co_in_fallback_is_not_sent_to_earnkaro(monkeypatch):
    item = product(link="https://www.google.co.in/search?ibp=shop&q=phone")

    async def should_not_run(url):
        raise AssertionError("Google country-domain wrappers must not be converted")

    monkeypatch.setattr(main, "convert_to_affiliate", should_not_run)
    await main._convert_affiliate_links([item])

    assert item["affiliate_url"] == item["original_url"]
    assert item["affiliate_status"] == "google_only"


@pytest.mark.asyncio
async def test_affiliate_pipeline_rejects_nonpublic_ip_literal(monkeypatch):
    item = {
        "original_url": "https://127.0.0.1/private",
        "affiliate_url": "https://127.0.0.1/private",
    }

    async def should_not_run(url):
        raise AssertionError("unsafe literal must never reach EarnKaro")

    monkeypatch.setattr(main, "convert_to_affiliate", should_not_run)
    await main._convert_affiliate_links([item])

    assert item["original_url"] is None
    assert item["affiliate_url"] is None
    assert item["affiliate_status"] == "unavailable"


@pytest.mark.asyncio
async def test_affiliate_conversion_workers_bound_network_concurrency(monkeypatch):
    import asyncio

    state = {"active": 0, "maximum": 0}

    async def convert(url):
        state["active"] += 1
        state["maximum"] = max(state["maximum"], state["active"])
        try:
            await asyncio.sleep(0.01)
            return url.replace("merchant.example", "affiliate.example")
        finally:
            state["active"] -= 1

    items = [
        {
            "original_url": f"https://merchant.example/item/{index}",
            "affiliate_url": f"https://merchant.example/item/{index}",
        }
        for index in range(20)
    ]
    monkeypatch.setattr(main, "convert_to_affiliate", convert)
    await main._convert_affiliate_links(items)

    assert state["maximum"] <= main.AFFILIATE_CONCURRENCY
    assert all(item["affiliate_status"] == "converted" for item in items)
    assert all(
        item["affiliate_url"].startswith("https://affiliate.example/")
        for item in items
    )
