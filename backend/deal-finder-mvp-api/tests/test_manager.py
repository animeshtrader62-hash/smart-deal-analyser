"""Provider manager priority, failover, health, and concurrency tests."""

import asyncio
import time

import pytest

from providers.base import Provider, ProviderResult, ProviderStatus, normalize_product
from providers.manager import ProviderManager


def _product(title="Phone", link="https://shop.example/p/1"):
    return normalize_product(title=title, link=link, source_provider="fake", price=100)


class Clock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class FakeProvider(Provider):
    def __init__(self, name, script, *, configured=True):
        self.name = name
        self.script = list(script)
        self.configured = configured
        self.calls = 0
        self.timeouts = []

    def is_configured(self):
        return self.configured

    async def search(self, query, *, limit=20, country="in", timeout=None):
        self.calls += 1
        self.timeouts.append(timeout)
        item = self.script.pop(0) if self.script else ProviderResult(self.name, ProviderStatus.NO_PRODUCTS)
        if isinstance(item, Exception):
            raise item
        item.provider = self.name
        return item


def result(status, *, retry_after=None, products=None):
    return ProviderResult("fake", status, products=products or [], retry_after=retry_after)


def success(title="Phone"):
    return result(ProviderStatus.SUCCESS, products=[_product(title)])


@pytest.mark.asyncio
async def test_primary_success_short_circuits_fallback():
    primary = FakeProvider("primary", [success()])
    fallback = FakeProvider("fallback", [success()])
    response = await ProviderManager([primary, fallback], clock=Clock()).search("phone")
    assert response.ok and response.provider == "primary"
    assert primary.calls == 1 and fallback.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [ProviderStatus.RATE_LIMITED, ProviderStatus.TIMEOUT, ProviderStatus.PROVIDER_ERROR],
)
async def test_temporary_failure_fails_over(failure):
    primary = FakeProvider("primary", [result(failure)])
    fallback = FakeProvider("fallback", [success("Fallback")])
    response = await ProviderManager([primary, fallback], clock=Clock()).search("phone")
    assert response.ok and response.provider == "fallback"


@pytest.mark.asyncio
async def test_unexpected_provider_exception_is_contained_and_fails_over():
    primary = FakeProvider("primary", [ValueError("bad valid JSON shape")])
    fallback = FakeProvider("fallback", [success()])
    manager = ProviderManager([primary, fallback], clock=Clock())
    response = await manager.search("phone")
    assert response.ok and response.provider == "fallback"
    snapshot = {item["provider"]: item for item in manager.health_snapshot()}
    assert snapshot["primary"]["last_status"] == "provider_error"


@pytest.mark.asyncio
async def test_identical_concurrent_searches_share_one_provider_task_and_cleanup():
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingProvider(Provider):
        name = "blocking"

        def __init__(self):
            self.calls = 0

        async def search(self, query, *, limit=20, country="in", timeout=None):
            self.calls += 1
            started.set()
            await release.wait()
            return success()

    provider = BlockingProvider()
    manager = ProviderManager([provider], clock=Clock())
    tasks = [asyncio.create_task(manager.search("Same Phone", limit=40)) for _ in range(12)]
    await started.wait()
    await asyncio.sleep(0)
    assert provider.calls == 1
    release.set()
    responses = await asyncio.gather(*tasks)
    await asyncio.sleep(0)
    assert all(response.ok for response in responses)
    assert provider.calls == 1
    assert manager._inflight == {}
    assert responses[0] is not responses[1]
    assert responses[0].products is not responses[1].products
    assert manager.health_snapshot()[0]["total_calls"] == 1


@pytest.mark.asyncio
async def test_rate_limit_cause_survives_cooldown_when_fallback_is_empty():
    clock = Clock()
    primary = FakeProvider(
        "primary", [result(ProviderStatus.RATE_LIMITED, retry_after=300)]
    )
    fallback = FakeProvider(
        "fallback",
        [result(ProviderStatus.NO_PRODUCTS), result(ProviderStatus.NO_PRODUCTS)],
    )
    manager = ProviderManager([primary, fallback], clock=clock)
    first = await manager.search("phone")
    second = await manager.search("phone")
    assert first.status == ProviderStatus.RATE_LIMITED
    assert second.status == ProviderStatus.RATE_LIMITED
    assert primary.calls == 1
    assert fallback.calls == 2


@pytest.mark.asyncio
async def test_cooldown_expires_and_primary_recovers():
    clock = Clock()
    primary = FakeProvider(
        "primary",
        [result(ProviderStatus.RATE_LIMITED, retry_after=60), success("Recovered")],
    )
    fallback = FakeProvider("fallback", [success("Fallback")])
    manager = ProviderManager([primary, fallback], clock=clock)
    assert (await manager.search("phone")).provider == "fallback"
    clock.advance(61)
    recovered = await manager.search("phone")
    assert recovered.provider == "primary"
    assert recovered.products[0]["title"] == "Recovered"


@pytest.mark.asyncio
async def test_no_products_resets_consecutive_failures():
    clock = Clock()
    provider = FakeProvider(
        "provider",
        [result(ProviderStatus.PROVIDER_ERROR), result(ProviderStatus.NO_PRODUCTS)],
    )
    manager = ProviderManager([provider], clock=clock)
    await manager.search("phone")
    assert manager.health_snapshot()[0]["consecutive_failures"] == 1
    clock.advance(121)
    response = await manager.search("phone")
    assert response.status == ProviderStatus.NO_PRODUCTS
    assert manager.health_snapshot()[0]["consecutive_failures"] == 0


@pytest.mark.asyncio
async def test_health_states_and_call_counters_are_truthful():
    clock = Clock()
    limited = FakeProvider(
        "limited", [result(ProviderStatus.RATE_LIMITED, retry_after=120)]
    )
    healthy = FakeProvider("healthy", [success()])
    unconfigured = FakeProvider("off", [], configured=False)
    manager = ProviderManager([limited, healthy, unconfigured], clock=clock)
    await manager.search("phone")
    snapshot = {item["provider"]: item for item in manager.health_snapshot()}
    assert snapshot["limited"]["state"] == "RATE_LIMITED"
    assert snapshot["limited"]["total_calls"] == 1
    assert snapshot["healthy"]["state"] == "ACTIVE"
    assert snapshot["healthy"]["total_calls"] == 1
    assert snapshot["healthy"]["total_successes"] == 1
    assert snapshot["off"]["state"] == "UNCONFIGURED"
    assert snapshot["off"]["total_calls"] == 0


@pytest.mark.asyncio
async def test_auth_error_reports_failed_health_state():
    provider = FakeProvider("auth", [result(ProviderStatus.AUTH_ERROR)])
    manager = ProviderManager([provider], clock=Clock())
    response = await manager.search("phone")
    assert response.status == ProviderStatus.PROVIDER_ERROR
    assert manager.health_snapshot()[0]["state"] == "FAILED"


@pytest.mark.asyncio
async def test_primary_timeout_leaves_budget_for_fallback():
    class HangingProvider(Provider):
        name = "primary"
        default_timeout = 30.0

        async def search(self, query, *, limit=20, country="in", timeout=None):
            await asyncio.sleep(1)
            return success("Too late")

    fallback = FakeProvider("fallback", [success("Fallback")])
    manager = ProviderManager(
        [HangingProvider(), fallback],
        search_budget=0.35,
        max_attempt_timeout=0.1,
    )
    started = time.monotonic()
    response = await manager.search("phone")
    elapsed = time.monotonic() - started
    assert response.ok and response.provider == "fallback"
    assert elapsed < 0.3
    assert fallback.timeouts[0] <= 0.1
