"""RapidAPI Real-Time Product Search adapter (primary provider)."""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional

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


def _parse_products(raw_results: List[Any], limit: int) -> List[Dict[str, Any]]:
    products: List[Dict[str, Any]] = []
    for item in raw_results[:limit]:
        if not isinstance(item, dict):
            continue
        try:
            offer_data = item.get("offer") or {}
            if not isinstance(offer_data, dict):
                offer_data = {}
            merchant = item.get("merchant") or {}
            if not isinstance(merchant, dict):
                merchant = {}
            original_price = extract_price(
                offer_data.get("original_price")
                or item.get("product_original_price")
                or item.get("original_price")
            )
            if original_price is None:
                typical_range = item.get("typical_price_range")
                if isinstance(typical_range, list) and len(typical_range) >= 2:
                    original_price = extract_price(typical_range[1])
            photos = item.get("product_photos")
            image = photos[0] if isinstance(photos, list) and photos else item.get("thumbnail", "")
            source = (
                offer_data.get("store_name")
                or item.get("store_name")
                or item.get("source")
                or merchant.get("name")
                or ""
            )
            normalized = normalize_product(
                title=item.get("product_title") or item.get("title") or "",
                link=(
                    offer_data.get("offer_page_url")
                    or item.get("product_page_url")
                    or item.get("url")
                    or ""
                ),
                source_provider="rapidapi",
                price=offer_data.get("price") or item.get("price"),
                original_price=original_price,
                platform=map_source_to_platform(str(source)),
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
            if normalized:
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
        # key -> monotonic timestamp until which the key must not be used
        self._key_cooldowns: Dict[str, float] = {}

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
            return ProviderResult(self.name, ProviderStatus.SKIPPED, detail="RAPIDAPI_KEY not set")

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

        last: Optional[ProviderResult] = None
        for position, api_key in enumerate(usable, start=1):
            result = await self._search_with_key(
                api_key, query, limit=limit, country=country, timeout=timeout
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
            self.name, ProviderStatus.PROVIDER_ERROR, detail="no RapidAPI key produced a result"
        )

    async def _search_with_key(
        self,
        api_key: str,
        query: str,
        *,
        limit: int = 20,
        country: str = "in",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        headers = {"X-RapidAPI-Key": api_key, "X-RapidAPI-Host": RAPIDAPI_HOST}
        params = {
            "q": query,
            "country": country,
            "language": "en",
            "limit": str(min(max(1, limit), 20)),
        }
        try:
            async with httpx.AsyncClient(timeout=timeout or self.default_timeout) as client:
                response = await client.get(f"{RAPIDAPI_BASE}/search", headers=headers, params=params)
        except httpx.TimeoutException:
            return ProviderResult(self.name, ProviderStatus.TIMEOUT, detail="request timed out")
        except httpx.RequestError as exc:
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, detail=type(exc).__name__)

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
            return ProviderResult(self.name, ProviderStatus.AUTH_ERROR, http_status=status, detail="auth rejected")
        if status >= 400:
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, http_status=status, detail="upstream HTTP error")

        try:
            data = response.json()
        except ValueError:
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, http_status=status, detail="non-JSON response")
        if not isinstance(data, dict):
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, http_status=status, detail="JSON root is not an object")

        raw: Any = None
        nested = data.get("data")
        if isinstance(nested, dict) and "products" in nested:
            raw = nested.get("products")
        elif "products" in data:
            raw = data.get("products")
        if not isinstance(raw, list):
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, http_status=status, detail="missing products array")
        if not raw:
            return ProviderResult(self.name, ProviderStatus.NO_PRODUCTS, http_status=status)

        products = _parse_products(raw, limit)
        if not products:
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, http_status=status, detail="products array contained no usable records")
        return ProviderResult(self.name, ProviderStatus.SUCCESS, products=products, http_status=status)
