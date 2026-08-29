"""Public multi-provider search surface (RapidAPI -> SearchApi -> opt-in scraper)."""

from .base import Provider, ProviderResult, ProviderStatus, normalize_product
from .dedup import deduplicate
from .manager import ProviderHealth, ProviderManager, get_manager

__all__ = [
    "Provider",
    "ProviderResult",
    "ProviderStatus",
    "normalize_product",
    "deduplicate",
    "ProviderManager",
    "ProviderHealth",
    "get_manager",
]
