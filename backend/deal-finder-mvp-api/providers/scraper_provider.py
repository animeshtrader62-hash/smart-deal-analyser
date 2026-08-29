"""Explicitly opt-in HTML scraper used only after documented API providers."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

from .base import Provider, ProviderResult, ProviderStatus, normalize_product

logger = logging.getLogger(__name__)
_TRUE_VALUES = {"1", "true", "yes", "on"}


class ScraperProvider(Provider):
    name = "scraper"
    default_timeout = 12.0

    def is_configured(self) -> bool:
        return os.getenv("ENABLE_SCRAPER", "0").strip().casefold() in _TRUE_VALUES

    async def search(
        self,
        query: str,
        *,
        limit: int = 20,
        country: str = "in",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        if not self.is_configured():
            return ProviderResult(self.name, ProviderStatus.SKIPPED, detail="scraper disabled")
        try:
            from scraper import scrape_all
        except Exception as exc:
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, detail=f"import failed: {type(exc).__name__}")

        try:
            scraped = await asyncio.wait_for(
                scrape_all(query, limit_per_platform=max(1, min(limit, 5))),
                timeout=timeout or self.default_timeout,
            )
        except asyncio.TimeoutError:
            return ProviderResult(self.name, ProviderStatus.TIMEOUT, detail="scrape timed out")
        except Exception as exc:
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, detail=type(exc).__name__)

        if not isinstance(scraped, list):
            return ProviderResult(self.name, ProviderStatus.PROVIDER_ERROR, detail="scraper returned an invalid payload")

        products: List[Dict[str, Any]] = []
        for item in scraped[:limit]:
            if not isinstance(item, dict):
                continue
            normalized = normalize_product(
                title=item.get("title") or "",
                link=item.get("affiliate_url") or "",
                source_provider="scraper",
                price=item.get("price"),
                original_price=item.get("original_price"),
                platform=item.get("platform"),
                brand=item.get("brand") or "",
                category=item.get("category") or "Unknown",
                rating=item.get("rating"),
                reviews=item.get("reviews"),
                image=item.get("image") or "",
            )
            if normalized:
                products.append(normalized)

        if not products:
            # The wrapped scrapers collapse blocked/failed stores to []; an empty
            # batch therefore cannot be claimed as a genuine zero-result search.
            return ProviderResult(
                self.name,
                ProviderStatus.PROVIDER_ERROR,
                detail="scraper produced no verifiable results",
            )
        return ProviderResult(self.name, ProviderStatus.SUCCESS, products=products)
