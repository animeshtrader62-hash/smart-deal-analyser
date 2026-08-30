"""EarnKaro conversion semantics with all network boundaries mocked."""

import httpx
import pytest

import affiliate


@pytest.fixture(autouse=True)
def clear_affiliate_state():
    affiliate.affiliate_cache.clear()
    affiliate._request_times.clear()
    yield
    affiliate.affiliate_cache.clear()
    affiliate._request_times.clear()


@pytest.mark.asyncio
async def test_unconfigured_converter_preserves_exact_original_url(monkeypatch):
    monkeypatch.delenv("EARNKARO_API_KEY", raising=False)
    original = "https://www.flipkart.com/item?pid=PHONE1"
    assert await affiliate.convert_to_affiliate(original) == original


@pytest.mark.asyncio
async def test_converter_failure_preserves_exact_original_url(monkeypatch):
    monkeypatch.setenv("EARNKARO_API_KEY", "configured-test-value")

    class Client:
        async def post(self, *args, **kwargs):
            return httpx.Response(400)

    async def client():
        return Client()

    monkeypatch.setattr(affiliate, "_get_http_client", client)
    original = "https://merchant.example/product"
    assert await affiliate.convert_to_affiliate(original) == original


@pytest.mark.asyncio
async def test_converter_success_returns_valid_affiliate_redirect(monkeypatch):
    monkeypatch.setenv("EARNKARO_API_KEY", "configured-test-value")

    class Client:
        async def post(self, *args, **kwargs):
            return httpx.Response(200, json={"success": 1, "data": "https://fktr.in/example"})

    async def client():
        return Client()

    monkeypatch.setattr(affiliate, "_get_http_client", client)
    converted = await affiliate.convert_to_affiliate(
        "https://www.flipkart.com/item?pid=PHONE1"
    )
    assert converted == "https://fktr.in/example"


@pytest.mark.asyncio
async def test_unconfigured_result_is_not_cached_and_can_recover(monkeypatch):
    original = "https://www.flipkart.com/item?pid=RECOVER1"
    monkeypatch.delenv("EARNKARO_API_KEY", raising=False)
    assert await affiliate.convert_to_affiliate(original) == original
    assert original not in affiliate.affiliate_cache

    monkeypatch.setenv("EARNKARO_API_KEY", "configured-test-value")

    class Client:
        async def post(self, *args, **kwargs):
            return httpx.Response(
                200, json={"success": 1, "data": "https://fktr.in/recovered"}
            )

    async def client():
        return Client()

    monkeypatch.setattr(affiliate, "_get_http_client", client)
    assert await affiliate.convert_to_affiliate(original) == "https://fktr.in/recovered"
    assert affiliate.affiliate_cache[original] == "https://fktr.in/recovered"


@pytest.mark.asyncio
async def test_failed_result_is_not_cached_and_can_recover(monkeypatch):
    original = "https://www.flipkart.com/item?pid=RECOVER2"
    monkeypatch.setenv("EARNKARO_API_KEY", "configured-test-value")
    responses = [
        httpx.Response(400),
        httpx.Response(200, json={"success": 1, "data": "https://fktr.in/recovered2"}),
    ]

    class Client:
        async def post(self, *args, **kwargs):
            return responses.pop(0)

    async def client():
        return Client()

    monkeypatch.setattr(affiliate, "_get_http_client", client)
    assert await affiliate.convert_to_affiliate(original) == original
    assert original not in affiliate.affiliate_cache
    assert await affiliate.convert_to_affiliate(original) == "https://fktr.in/recovered2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host", ["127.0.0.1", "10.0.0.5", "169.254.10.2", "192.0.2.4"]
)
async def test_nonpublic_ip_literal_is_rejected_before_converter(monkeypatch, host):
    monkeypatch.setenv("EARNKARO_API_KEY", "configured-test-value")

    async def should_not_get_client():
        raise AssertionError("unsafe destinations must not reach the converter")

    monkeypatch.setattr(affiliate, "_get_http_client", should_not_get_client)
    original = f"https://{host}/deal"
    assert await affiliate.convert_to_affiliate(original) == original
    assert original not in affiliate.affiliate_cache
