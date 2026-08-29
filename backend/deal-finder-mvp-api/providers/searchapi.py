"""SearchApi.io Google Shopping adapter (documented fallback provider).

Official contract: https://www.searchapi.io/docs/google-shopping
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

import httpx

from .base import Provider, ProviderResult, ProviderStatus, normalize_product, parse_retry_after

logger = logging.getLogger(__name__)
SEARCHAPI_BASE = "https://www.searchapi.io/api/v1/search"


def _parse(raw: List[Any], limit: int) -> List[Dict[str, Any]]:
    products: List[Dict[str, Any]] = []
    for item in raw[:limit]:
        if not isinstance(item, dict):
            continue
        try:
            normalized = normalize_product(
                title=item.get("title") or "",
                link=item.get("product_link") or item.get("link") or item.get("offers_link") or "",
                source_provider="searchapi",
                price=item.get("extracted_price", item.get("price")),
                original_price=item.get(
                    "extracted_original_price",
                    item.get("original_price", item.get("old_price")),
                ),
                store_name=str(item.get("seller") or item.get("source") or ""),
                category=str(item.get("category") or "Unknown"),
                brand=str(item.get("brand") or ""),
                rating=item.get("rating"),
                reviews=item.get("reviews"),
                image=item.get("thumbnail") or item.get("image") or "",
            )
            if normalized:
                products.append(normalized)
        except Exception as exc:
            logger.debug("SearchApi product parse error: %s", exc)
    return products


class SearchApiProvider(Provider):
    name = "searchapi"
    default_timeout = 12.0

    def __init__(self, api_key: Optional[str] = None):
        self._api_key_override = api_key

    def _key(self) -> str:
        return self._api_key_override if self._api_key_override is not None else os.getenv("SEARCHAPI_KEY", "")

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
            return ProviderResult(self.name, ProviderStatus.SKIPPED, detail="SEARCHAPI_KEY not set")

        params = {
            "engine": "google_shopping",
            "q": query,
            "gl": country,
            "hl": "en",
            "num": str(min(max(1, limit), 100)),
        }
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            async with httpx.AsyncClient(timeout=timeout or self.default_timeout) as client:
                response = await client.get(SEARCHAPI_BASE, params=params, headers=headers)
        except httpx.TimeoutException:
            return ProviderResult(self.name, ProviderStatus.TIMEOUT, detail="request timed out")
        except httpx.RequestError as exc:
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, detail=type(exc).__name__)

        status = response.status_code
        if status == 429:
            return ProviderResult(
                self.name,
                ProviderStatus.RATE_LIMITED,
                retry_after=parse_retry_after(response.headers),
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
        raw = data.get("shopping_results")
        if not isinstance(raw, list):
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, http_status=status, detail="missing shopping_results array")
        if not raw:
            return ProviderResult(self.name, ProviderStatus.NO_PRODUCTS, http_status=status)

        products = _parse(raw, limit)
        if not products:
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, http_status=status, detail="shopping_results contained no usable records")
        return ProviderResult(self.name, ProviderStatus.SUCCESS, products=products, http_status=status)
