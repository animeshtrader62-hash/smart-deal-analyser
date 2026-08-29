"""Normalization, conservative deduplication, and cache policy tests."""

import time

from providers.base import normalize_product
from providers.dedup import deduplicate


def test_normalize_requires_title_and_http_url():
    assert normalize_product(title="", link="https://a.example", source_provider="x") is None
    assert normalize_product(title="Thing", link="", source_provider="x") is None
    assert normalize_product(title="Thing", link="javascript:alert(1)", source_provider="x") is None
    assert normalize_product(title="Thing", link="ftp://a.example/p", source_provider="x") is None


def test_normalize_preserves_full_schema_and_calculates_reliable_discount():
    product = normalize_product(
        title="Watch",
        link="https://a.example/dp/AAAAAAAAAA#fragment",
        source_provider="rapidapi",
        price="Rs. 1,500",
        original_price="Rs. 2,000",
        store_name="Flipkart",
        rating="4.2",
        reviews="88",
    )
    expected = {
        "id", "platform", "category", "brand", "title", "description",
        "original_price", "price", "discount", "rating", "reviews", "image",
        "affiliate_url", "source", "live",
    }
    assert expected <= product.keys()
    assert product["price"] == 1500
    assert product["original_price"] == 2000
    assert product["discount"] == 25
    assert product["affiliate_url"] == "https://a.example/dp/AAAAAAAAAA"


def test_missing_values_are_null_and_id_is_stable():
    first = normalize_product(title="X", link="https://a.example/p", source_provider="x")
    second = normalize_product(title="X", link="https://a.example/p", source_provider="x")
    assert first["id"] == second["id"]
    assert first["price"] is None
    assert first["original_price"] is None
    assert first["discount"] is None
    assert first["rating"] is None
    assert first["reviews"] is None


def test_dedup_by_amazon_asin_keeps_more_complete_record():
    first = normalize_product(
        title="Phone", link="https://amazon.in/dp/B0ABCDEFGH", source_provider="a", price=100
    )
    second = normalize_product(
        title="Phone alternate", link="https://amazon.in/gp/dp/B0ABCDEFGH?ref=x",
        source_provider="b", price=100, image="https://img.example/p.jpg",
    )
    output = deduplicate([first, second])
    assert len(output) == 1
    assert output[0]["image"] == "https://img.example/p.jpg"


def test_tracking_parameters_do_not_prevent_url_dedup():
    first = normalize_product(
        title="T", link="https://shop.example/item/ABC?utm_source=x", source_provider="a", price=10
    )
    second = normalize_product(
        title="T", link="https://www.shop.example/item/ABC/?ref=y", source_provider="b", price=10
    )
    assert len(deduplicate([first, second])) == 1


def test_distinct_flipkart_pids_never_merge_even_with_same_path_and_title():
    first = normalize_product(
        title="Same Shoe", link="https://flipkart.com/shoe/p/item?pid=RED123", source_provider="a", price=10
    )
    second = normalize_product(
        title="Same Shoe", link="https://flipkart.com/shoe/p/item?pid=BLUE456", source_provider="b", price=10
    )
    assert len(deduplicate([first, second])) == 2


def test_unknown_variant_parameters_and_same_titles_remain_distinct():
    red = normalize_product(
        title="Same Shoe",
        link="https://shop.example/item/1?variant=red",
        source_provider="a",
        price=10,
    )
    blue = normalize_product(
        title="Same Shoe",
        link="https://shop.example/item/1?variant=blue",
        source_provider="b",
        price=10,
    )
    other_seller = normalize_product(
        title="Same Shoe",
        link="https://other.example/item/9",
        source_provider="c",
        price=10,
    )
    assert len(deduplicate([red, blue, other_seller])) == 3


def _memory_cache(monkeypatch):
    import redis_cache

    monkeypatch.setattr(redis_cache, "_redis_available", False)
    monkeypatch.setattr(redis_cache, "redis_client", None)
    return redis_cache


def test_memory_cache_stores_successful_nonempty_response(monkeypatch):
    cache = _memory_cache(monkeypatch)
    key = f"success:{time.time_ns()}"
    payload = {"success": True, "products": [{"id": 1}]}
    cache.set_cache(key, payload, ttl_seconds=60)
    assert cache.get_cache(key) == payload


def test_cache_rejects_empty_and_failed_product_envelopes(monkeypatch):
    cache = _memory_cache(monkeypatch)
    for suffix, payload in (
        ("empty", {"success": True, "count": 0, "products": []}),
        ("failed", {"success": False, "products": [{"id": 1}]}),
        ("list", []),
        ("none", None),
    ):
        key = f"{suffix}:{time.time_ns()}"
        cache.set_cache(key, payload, ttl_seconds=60)
        assert cache.get_cache(key) is None


def test_scalar_query_transform_can_still_be_cached(monkeypatch):
    cache = _memory_cache(monkeypatch)
    key = f"transform:{time.time_ns()}"
    cache.set_cache(key, "iphone 15", ttl_seconds=60)
    assert cache.get_cache(key) == "iphone 15"


def test_memory_cache_expiry(monkeypatch):
    cache = _memory_cache(monkeypatch)
    key = f"expiry:{time.time_ns()}"
    cache.set_cache(key, {"x": 1}, ttl_seconds=1)
    with cache._mem_lock:
        cache._mem_store[key]["expires_at"] = time.time() - 1
    assert cache.get_cache(key) is None
