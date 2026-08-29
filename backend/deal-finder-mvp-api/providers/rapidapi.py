"""RapidAPI Real-Time Product Search adapter (primary provider)."""

from __future__ import annotations

import logging
import os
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

    def __init__(self, api_key: Optional[str] = None):
        self._api_key_override = api_key

    def _key(self) -> str:
        return self._api_key_override if self._api_key_override is not None else os.getenv("RAPIDAPI_KEY", "")

    def is_configured(self) -> bool:
        return bool(self._key().strip())

    async def search(
        self,
        query: str,
        *,
        limit: int = 20,
        country: str = "in",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        api_key = self._key().strip()
        if not api_key:
            return ProviderResult(self.name, ProviderStatus.SKIPPED, detail="RAPIDAPI_KEY not set")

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
