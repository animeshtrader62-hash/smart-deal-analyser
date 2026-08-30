"""RapidAPI Real-Time Product Search adapter (primary provider)."""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from .base import (
    Provider,
    ProviderResult,
    ProviderStatus,
    extract_price,
    map_source_to_platform,
    normalize_product,
    parse_retry_after,
)

logger = logging.getLogger(__name__)

RAPIDAPI_HOST = "real-time-product-search.p.rapidapi.com"
RAPIDAPI_BASE = f"https://{RAPIDAPI_HOST}"

# Several credentials may exist for this same RapidAPI endpoint. When one key
# exhausts its quota we cool it down and continue with the next one, instead of
# failing the whole provider or hammering a key that is already limited.
DEFAULT_KEY_COOLDOWN_SECONDS = 300.0
AUTH_KEY_COOLDOWN_SECONDS = 600.0
MAX_KEY_COOLDOWN_SECONDS = 24 * 60 * 60
MAX_KEY_SUFFIX = 10

# Live product-detail responses can take almost six seconds. These limits stay
# dynamically clamped by the manager's eight-second attempt deadline, with a
# response reserve, while still allowing one bounded concurrency wave to finish.
DETAIL_CONCURRENCY = 5
MAX_DETAIL_REQUESTS = 20
DETAIL_ENRICHMENT_BUDGET_SECONDS = 6.25
DETAIL_REQUEST_TIMEOUT_SECONDS = 6.0
DETAIL_RESPONSE_RESERVE_SECONDS = 0.25
DETAIL_CACHE_TTL_SECONDS = 10 * 60
MAX_DETAIL_CACHE_SIZE = 500


def _load_keys_from_env() -> List[str]:
    """Collect RapidAPI keys for the same endpoint, in deterministic order.

    Supported names (all optional except the first):

    * ``RAPIDAPI_KEY``            - primary key, existing convention
    * ``RAPIDAPI_KEY_2`` ... ``RAPIDAPI_KEY_10``
    * ``RAPIDAPI_KEYS``           - comma-separated convenience form
    """
    collected: List[str] = []

    primary = os.getenv("RAPIDAPI_KEY", "").strip()
    if primary:
        collected.append(primary)

    for index in range(2, MAX_KEY_SUFFIX + 1):
        value = os.getenv(f"RAPIDAPI_KEY_{index}", "").strip()
        if value:
            collected.append(value)

    for chunk in os.getenv("RAPIDAPI_KEYS", "").split(","):
        value = chunk.strip()
        if value:
            collected.append(value)

    unique: List[str] = []
    seen = set()
    for key in collected:
        if key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def _url_host(value: Any) -> str:
    try:
        parsed = urlsplit(str(value or "").strip())
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    return parsed.hostname.casefold().rstrip(".")


def _is_google_url(value: Any) -> bool:
    host = _url_host(value)
    return any(
        host == root or host.endswith(f".{root}")
        for root in ("google.com", "google.co.in")
    )


def _first_value(*values: Any) -> Any:
    """Return the first present value without treating numeric zero as absent."""
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _normalize_item_offer(
    item: Dict[str, Any],
    offer_data: Optional[Dict[str, Any]] = None,
    *,
    allow_product_price_fallback: bool = True,
) -> Optional[Dict[str, Any]]:
    offer = offer_data if isinstance(offer_data, dict) else {}
    merchant = item.get("merchant") or {}
    if not isinstance(merchant, dict):
        merchant = {}

    if allow_product_price_fallback:
        original_price = extract_price(
            _first_value(
                offer.get("original_price"),
                item.get("product_original_price"),
                item.get("original_price"),
            )
        )
        if original_price is None:
            typical_range = item.get("typical_price_range")
            if isinstance(typical_range, list) and len(typical_range) >= 2:
                original_price = extract_price(typical_range[1])
        price = _first_value(offer.get("price"), item.get("price"))
    else:
        # Product-level prices describe Google's headline offer and may belong
        # to a different merchant. Expanded offers use only their own prices.
        original_price = extract_price(offer.get("original_price"))
        price = offer.get("price")

    photos = item.get("product_photos")
    image = photos[0] if isinstance(photos, list) and photos else item.get("thumbnail", "")
    source = _first_value(
        offer.get("store_name"),
        item.get("store_name"),
        merchant.get("name"),
        item.get("source"),
        "",
    )
    link = _first_value(
        offer.get("offer_page_url"),
        item.get("product_page_url"),
        item.get("url"),
        "",
    )

    return normalize_product(
        title=str(
            _first_value(
                item.get("product_title"),
                item.get("title"),
                offer.get("offer_title"),
                "",
            )
        ),
        link=str(link or ""),
        source_provider="rapidapi",
        price=price,
        original_price=original_price,
        platform=map_source_to_platform(str(source or "")),
        category=str(item.get("product_category") or item.get("category") or "Unknown"),
        brand=str(item.get("product_brand") or item.get("brand") or ""),
        rating=item.get(
            "product_rating",
            item.get("product_star_rating", item.get("rating")),
        ),
        reviews=item.get(
            "product_num_reviews",
            item.get("product_num_ratings", item.get("reviews_count")),
        ),
        image=str(image or ""),
    )


def _parse_products(raw_results: List[Any], limit: int) -> List[Dict[str, Any]]:
    """Normalize direct offers first, retaining Google only as a safe fallback."""
    products: List[Dict[str, Any]] = []
    maximum = max(1, limit)

    for item in raw_results:
        if len(products) >= maximum:
            break
        if not isinstance(item, dict):
            continue
        try:
            candidates: List[Tuple[Dict[str, Any], bool]] = []
            singular = item.get("offer")
            if isinstance(singular, dict):
                candidates.append((singular, True))
            nested = item.get("offers")
            if isinstance(nested, list):
                candidates.extend(
                    (offer, False) for offer in nested if isinstance(offer, dict)
                )

            offer_products: List[Dict[str, Any]] = []
            seen_links = set()
            for offer, allow_product_price_fallback in candidates:
                # A nested offer without its own URL must not create duplicate
                # copies of the product-level Google fallback.
                if not _url_host(offer.get("offer_page_url")):
                    continue
                normalized = _normalize_item_offer(
                    item,
                    offer,
                    allow_product_price_fallback=allow_product_price_fallback,
                )
                if not normalized:
                    continue
                identity = normalized["original_url"]
                if identity in seen_links:
                    continue
                seen_links.add(identity)
                offer_products.append(normalized)

            direct_products = [
                product
                for product in offer_products
                if not _is_google_url(product.get("original_url"))
            ]
            selected = direct_products or offer_products
            if not selected:
                # Preserve the old product-level link only when no trustworthy
                # offer URL was returned. This may legitimately be Google.
                fallback_offer = singular if isinstance(singular, dict) else None
                fallback = _normalize_item_offer(item, fallback_offer)
                selected = [fallback] if fallback else []

            for normalized in selected:
                if len(products) >= maximum:
                    break
                products.append(normalized)
        except Exception as exc:
            logger.debug("RapidAPI product parse error: %s", exc)
    return products


class RapidAPIProvider(Provider):
    name = "rapidapi"
    default_timeout = 30.0

    def __init__(self, api_key: Optional[str] = None, clock=time.monotonic):
        self._api_key_override = api_key
        self._clock = clock
        # Core search and optional detail enrichment have independent health.
        # A product-details quota/auth failure must never disable `/search`.
        self._key_cooldowns: Dict[str, float] = {}
        self._detail_key_cooldowns: Dict[str, float] = {}
        self._detail_semaphore = asyncio.Semaphore(DETAIL_CONCURRENCY)
        self._detail_cache: "OrderedDict[Tuple[str, str], Tuple[float, Dict[str, Any]]]" = OrderedDict()

    def _keys(self) -> List[str]:
        """Ordered keys for this provider. An explicit override wins."""
        if self._api_key_override is not None:
            single = self._api_key_override.strip()
            return [single] if single else []
        return _load_keys_from_env()

    def _key(self) -> str:
        """First configured key. Retained for backwards compatibility."""
        keys = self._keys()
        return keys[0] if keys else ""

    def is_configured(self) -> bool:
        return bool(self._keys())

    def _cooldown_remaining(self, key: str) -> float:
        return max(0.0, self._key_cooldowns.get(key, 0.0) - self._clock())

    def _mark_key_cooldown(self, key: str, seconds: Optional[float]) -> None:
        duration = seconds if seconds and seconds > 0 else DEFAULT_KEY_COOLDOWN_SECONDS
        duration = min(float(duration), MAX_KEY_COOLDOWN_SECONDS)
        self._key_cooldowns[key] = self._clock() + duration

    def _detail_cooldown_remaining(self, key: str) -> float:
        return max(
            0.0,
            self._detail_key_cooldowns.get(key, 0.0) - self._clock(),
        )

    def _mark_detail_key_cooldown(
        self, key: str, seconds: Optional[float]
    ) -> None:
        duration = seconds if seconds and seconds > 0 else DEFAULT_KEY_COOLDOWN_SECONDS
        duration = min(float(duration), MAX_KEY_COOLDOWN_SECONDS)
        self._detail_key_cooldowns[key] = self._clock() + duration

    def _read_detail_cache(self, product_id: str, country: str) -> Optional[Dict[str, Any]]:
        cache_key = (product_id, country.casefold())
        cached = self._detail_cache.get(cache_key)
        if cached is None:
            return None
        cached_at, detail = cached
        if self._clock() - cached_at >= DETAIL_CACHE_TTL_SECONDS:
            self._detail_cache.pop(cache_key, None)
            return None
        self._detail_cache.move_to_end(cache_key)
        return copy.deepcopy(detail)

    def _write_detail_cache(
        self, product_id: str, country: str, detail: Dict[str, Any]
    ) -> None:
        cache_key = (product_id, country.casefold())
        self._detail_cache[cache_key] = (self._clock(), copy.deepcopy(detail))
        self._detail_cache.move_to_end(cache_key)
        while len(self._detail_cache) > MAX_DETAIL_CACHE_SIZE:
            self._detail_cache.popitem(last=False)

    def key_health(self) -> List[Dict[str, Any]]:
        """Per-key availability for observability. Never exposes key values."""
        return [
            {
                "index": position,
                "state": "COOLDOWN" if self._cooldown_remaining(key) > 0 else "AVAILABLE",
                "cooldown_remaining": round(self._cooldown_remaining(key), 1),
            }
            for position, key in enumerate(self._keys(), start=1)
        ]

    async def search(
        self,
        query: str,
        *,
        limit: int = 20,
        country: str = "in",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        keys = self._keys()
        if not keys:
            return ProviderResult(
                self.name, ProviderStatus.SKIPPED, detail="RAPIDAPI_KEY not set"
            )

        usable = [key for key in keys if self._cooldown_remaining(key) <= 0]
        if not usable:
            # Every credential is still cooling down; do not retry them.
            soonest = min(self._cooldown_remaining(key) for key in keys)
            return ProviderResult(
                self.name,
                ProviderStatus.RATE_LIMITED,
                retry_after=soonest if soonest > 0 else None,
                detail=f"all {len(keys)} RapidAPI keys are cooling down",
            )

        provider_started = time.monotonic()
        provider_timeout = (
            self.default_timeout if timeout is None else max(0.0, float(timeout))
        )
        last: Optional[ProviderResult] = None
        for position, api_key in enumerate(usable, start=1):
            remaining = provider_timeout - (time.monotonic() - provider_started)
            if remaining <= 0:
                return ProviderResult(
                    self.name,
                    ProviderStatus.TIMEOUT,
                    detail="key rotation exhausted provider timeout budget",
                )
            result = await self._search_with_key(
                api_key,
                query,
                limit=limit,
                country=country,
                timeout=remaining,
            )
            last = result

            if result.status == ProviderStatus.RATE_LIMITED:
                self._mark_key_cooldown(api_key, result.retry_after)
                logger.warning(
                    "RapidAPI key %d/%d rate limited; rotating to next key",
                    position,
                    len(usable),
                )
                continue
            if result.status == ProviderStatus.AUTH_ERROR:
                self._mark_key_cooldown(api_key, AUTH_KEY_COOLDOWN_SECONDS)
                logger.warning(
                    "RapidAPI key %d/%d rejected (auth); rotating to next key",
                    position,
                    len(usable),
                )
                continue
            return result

        return last if last is not None else ProviderResult(
            self.name,
            ProviderStatus.PROVIDER_ERROR,
            detail="no RapidAPI key produced a result",
        )

    async def _enrich_google_products(
        self,
        raw_results: List[Any],
        *,
        api_key: str,
        country: str,
        timeout: Optional[float],
        budget_seconds: Optional[float] = None,
    ) -> List[Any]:
        """Resolve Google wrappers through bounded product-detail lookups.

        ``offers[].offer_page_url`` is the only observed trustworthy merchant
        destination. Detail key failures rotate independently; any timeout or
        upstream failure leaves the original Google row untouched.
        """
        targets: List[Tuple[int, Dict[str, Any]]] = []
        enriched = [dict(item) if isinstance(item, dict) else item for item in raw_results]
        for index, item in enumerate(enriched):
            if not isinstance(item, dict) or len(targets) >= MAX_DETAIL_REQUESTS:
                continue
            product_id = str(item.get("product_id") or "").strip()
            singular = item.get("offer") if isinstance(item.get("offer"), dict) else {}
            selected_url = _first_value(
                singular.get("offer_page_url"),
                item.get("product_page_url"),
                item.get("url"),
            )
            if product_id and (
                _is_google_url(selected_url)
                or not _url_host(selected_url)
                or item.get("has_multiple_offers") is True
            ):
                targets.append((index, item))

        if not targets:
            return enriched

        requested_budget = (
            DETAIL_ENRICHMENT_BUDGET_SECONDS
            if budget_seconds is None
            else max(0.0, float(budget_seconds))
        )
        aggregate_budget = min(DETAIL_ENRICHMENT_BUDGET_SECONDS, requested_budget)
        if aggregate_budget <= 0:
            return enriched

        request_timeout = max(
            0.05,
            min(
                DETAIL_REQUEST_TIMEOUT_SECONDS,
                timeout or self.default_timeout,
                aggregate_budget,
            ),
        )
        ordered_keys = [api_key] + [key for key in self._keys() if key != api_key]

        async def fetch_detail(
            index: int, item: Dict[str, Any], client: httpx.AsyncClient
        ) -> Tuple[int, Optional[Dict[str, Any]], str]:
            product_id = str(item.get("product_id") or "").strip()
            cached = self._read_detail_cache(product_id, country)
            if cached is not None:
                return index, cached, "cached"

            async with self._detail_semaphore:
                # Another task may have filled the cache while this one waited.
                cached = self._read_detail_cache(product_id, country)
                if cached is not None:
                    return index, cached, "cached"

                attempted = set()
                while True:
                    key = next(
                        (
                            candidate
                            for candidate in ordered_keys
                            if candidate not in attempted
                            and self._cooldown_remaining(candidate) <= 0
                            and self._detail_cooldown_remaining(candidate) <= 0
                        ),
                        None,
                    )
                    if key is None:
                        return index, None, "no_healthy_key"
                    attempted.add(key)

                    headers = {
                        "X-RapidAPI-Key": key,
                        "X-RapidAPI-Host": RAPIDAPI_HOST,
                    }
                    try:
                        response = await client.get(
                            f"{RAPIDAPI_BASE}/product-details",
                            headers=headers,
                            params={
                                "product_id": product_id,
                                "country": country,
                                "language": "en",
                            },
                            timeout=request_timeout,
                        )
                    except (httpx.TimeoutException, httpx.RequestError):
                        return index, None, "request_error"

                    if response.status_code == 429:
                        retry_after = parse_retry_after(
                            response.headers,
                            additional_headers=("X-RateLimit-Requests-Reset",),
                        )
                        self._mark_detail_key_cooldown(key, retry_after)
                        continue
                    if response.status_code in (401, 403):
                        self._mark_detail_key_cooldown(
                            key, AUTH_KEY_COOLDOWN_SECONDS
                        )
                        continue
                    if response.status_code >= 400:
                        return index, None, "provider_error"
                    try:
                        payload = response.json()
                    except ValueError:
                        return index, None, "provider_error"
                    detail = payload.get("data") if isinstance(payload, dict) else None
                    if not isinstance(detail, dict):
                        return index, None, "provider_error"
                    self._write_detail_cache(product_id, country, detail)
                    return index, detail, "success"

        async with httpx.AsyncClient(timeout=request_timeout) as client:
            tasks = [
                asyncio.create_task(fetch_detail(index, item, client))
                for index, item in targets
            ]
            done = set()
            try:
                done, _ = await asyncio.wait(tasks, timeout=aggregate_budget)
            finally:
                # The provider manager can cancel this enrichment before its
                # local budget expires. Always tear down owned HTTP tasks so
                # they release semaphore permits and cannot mutate cache/key
                # health after the parent request has ended.
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        results: List[Tuple[int, Optional[Dict[str, Any]], str]] = []
        for task in done:
            try:
                results.append(task.result())
            except (asyncio.CancelledError, Exception) as exc:
                logger.debug("RapidAPI detail task failed: %s", type(exc).__name__)

        enriched_count = 0
        for index, detail, _state in results:
            if not detail:
                continue
            offers = detail.get("offers")
            if not isinstance(offers, list) or not offers:
                continue
            merged = dict(enriched[index])
            for field in (
                "product_title",
                "product_photos",
                "product_rating",
                "product_num_reviews",
                "typical_price_range",
                "product_brand",
                "product_category",
            ):
                if detail.get(field) not in (None, "", []):
                    merged[field] = detail[field]
            merged["offers"] = offers
            enriched[index] = merged
            enriched_count += 1

        logger.info(
            "RapidAPI detail enrichment completed rows=%d/%d timed_out=%d",
            enriched_count,
            len(targets),
            len(tasks) - len(done),
        )
        return enriched

    async def _search_with_key(
        self,
        api_key: str,
        query: str,
        *,
        limit: int = 20,
        country: str = "in",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        attempt_started = time.monotonic()
        attempt_timeout = timeout or self.default_timeout
        headers = {"X-RapidAPI-Key": api_key, "X-RapidAPI-Host": RAPIDAPI_HOST}
        params = {
            "q": query,
            "country": country,
            "language": "en",
            "limit": str(min(max(1, limit), 20)),
        }
        try:
            async with httpx.AsyncClient(timeout=attempt_timeout) as client:
                response = await client.get(
                    f"{RAPIDAPI_BASE}/search", headers=headers, params=params
                )
        except httpx.TimeoutException:
            return ProviderResult(
                self.name, ProviderStatus.TIMEOUT, detail="request timed out"
            )
        except httpx.RequestError as exc:
            return ProviderResult(
                self.name, ProviderStatus.PROVIDER_ERROR, detail=type(exc).__name__
            )

        status = response.status_code
        if status == 429:
            return ProviderResult(
                self.name,
                ProviderStatus.RATE_LIMITED,
                retry_after=parse_retry_after(
                    response.headers,
                    additional_headers=("X-RateLimit-Requests-Reset",),
                ),
                http_status=status,
                detail="quota/rate limit",
            )
        if status in (401, 403):
            return ProviderResult(
                self.name,
                ProviderStatus.AUTH_ERROR,
                http_status=status,
                detail="auth rejected",
            )
        if status >= 400:
            return ProviderResult(
                self.name,
                ProviderStatus.PROVIDER_ERROR,
                http_status=status,
                detail="upstream HTTP error",
            )

        try:
            data = response.json()
        except ValueError:
            return ProviderResult(
                self.name,
                ProviderStatus.PROVIDER_ERROR,
                http_status=status,
                detail="non-JSON response",
            )
        if not isinstance(data, dict):
            return ProviderResult(
                self.name,
                ProviderStatus.PROVIDER_ERROR,
                http_status=status,
                detail="JSON root is not an object",
            )

        raw: Any = None
        nested = data.get("data")
        if isinstance(nested, dict) and "products" in nested:
            raw = nested.get("products")
        elif "products" in data:
            raw = data.get("products")
        if not isinstance(raw, list):
            return ProviderResult(
                self.name,
                ProviderStatus.PROVIDER_ERROR,
                http_status=status,
                detail="missing products array",
            )
        if not raw:
            return ProviderResult(
                self.name, ProviderStatus.NO_PRODUCTS, http_status=status
            )

        # Parse the successful core-search payload before optional enrichment.
        # Keep it as a fallback, but still allow detail enrichment to rescue a
        # product_id row whose core payload has no usable URL.
        base_products = _parse_products(raw, limit)

        remaining = max(
            0.0,
            attempt_timeout
            - (time.monotonic() - attempt_started)
            - DETAIL_RESPONSE_RESERVE_SECONDS,
        )
        try:
            enriched_raw = await self._enrich_google_products(
                raw,
                api_key=api_key,
                country=country,
                timeout=timeout,
                budget_seconds=min(DETAIL_ENRICHMENT_BUDGET_SECONDS, remaining),
            )
        except Exception as exc:
            logger.warning(
                "RapidAPI detail enrichment failed; preserving search rows (%s)",
                type(exc).__name__,
            )
            enriched_raw = raw

        products = _parse_products(enriched_raw, limit) or base_products
        if not products:
            return ProviderResult(
                self.name,
                ProviderStatus.PROVIDER_ERROR,
                http_status=status,
                detail="products array contained no usable records",
            )
        return ProviderResult(
            self.name,
            ProviderStatus.SUCCESS,
            products=products,
            http_status=status,
        )
