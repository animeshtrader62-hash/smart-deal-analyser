"""Shared provider contract and product normalization helpers."""

from __future__ import annotations

import enum
import hashlib
import math
import re
import time
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence
from urllib.parse import urlsplit, urlunsplit


class ProviderStatus(str, enum.Enum):
    """Outcome of one provider request."""

    SUCCESS = "success"
    NO_PRODUCTS = "no_products"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    AUTH_ERROR = "auth_error"
    PROVIDER_ERROR = "provider_error"
    SKIPPED = "skipped"


COOLDOWN_STATUSES = frozenset(
    {ProviderStatus.RATE_LIMITED, ProviderStatus.TIMEOUT, ProviderStatus.PROVIDER_ERROR}
)


@dataclass
class ProviderResult:
    provider: str
    status: ProviderStatus
    products: List[Dict[str, Any]] = field(default_factory=list)
    retry_after: Optional[float] = None
    http_status: Optional[int] = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == ProviderStatus.SUCCESS and bool(self.products)


def extract_price(value: Any) -> Optional[int]:
    """Return a non-negative integer price, or ``None`` when unavailable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return int(number) if math.isfinite(number) and number >= 0 else None
    if value is None or value == "":
        return None
    match = re.search(r"\d+(?:\.\d+)?", str(value).replace(",", ""))
    if not match:
        return None
    try:
        number = float(match.group())
    except (ValueError, OverflowError):
        return None
    return int(number) if math.isfinite(number) and number >= 0 else None


def map_source_to_platform(source: str) -> str:
    s = (source or "").lower()
    if "flipkart" in s:
        return "Flipkart"
    if "amazon" in s:
        return "Amazon"
    if "myntra" in s:
        return "Myntra"
    if "ajio" in s:
        return "Ajio"
    if "tatacliq" in s or "tata cliq" in s:
        return "TataCliq"
    if "reliance" in s:
        return "RelianceDigital"
    return source.strip().capitalize() if source and source.strip() else "Unknown"


def compute_discount(original_price: Optional[int], price: Optional[int]) -> Optional[int]:
    """Calculate a discount only when both prices are actually available."""
    if original_price is None or price is None or original_price <= 0 or price < 0:
        return None
    if original_price <= price:
        return 0
    return int(round((original_price - price) / original_price * 100))


def _optional_float(value: Any, *, minimum: float, maximum: float) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and minimum <= result <= maximum else None


def _optional_int(value: Any, *, minimum: int = 0) -> Optional[int]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = int(str(value).replace(",", ""))
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result >= minimum else None


def _validated_url(value: str) -> Optional[str]:
    """Return a normalized web URL only when its literal host is public."""
    import ipaddress

    try:
        parsed = urlsplit((value or "").strip())
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
    ):
        return None
    if parsed.username or parsed.password:
        return None

    host = parsed.hostname.casefold().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not address.is_global:
            return None

    return urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or "/", parsed.query, "")
    )


def normalize_product(
    *,
    title: str,
    link: str,
    source_provider: str,
    price: Any = None,
    original_price: Any = None,
    platform: Optional[str] = None,
    store_name: str = "",
    brand: str = "",
    category: str = "Unknown",
    description: str = "",
    rating: Any = None,
    reviews: Any = None,
    image: str = "",
) -> Optional[Dict[str, Any]]:
    """Build the canonical product schema without inventing unavailable data."""
    clean_title = (title or "").strip()
    clean_link = _validated_url(link)
    if not clean_title or not clean_link:
        return None

    parsed_price = extract_price(price)
    parsed_original = extract_price(original_price)
    discount = compute_discount(parsed_original, parsed_price)
    resolved_platform = (platform or "").strip() or map_source_to_platform(store_name)
    stable_id = hashlib.sha256(
        f"{source_provider.casefold()}|{clean_link}".encode("utf-8")
    ).hexdigest()[:24]

    return {
        "id": f"{source_provider}-{stable_id}",
        "platform": resolved_platform,
        "category": (category or "Unknown").strip() or "Unknown",
        "brand": (brand or "").strip(),
        "title": clean_title,
        "description": (description or "").strip(),
        "original_price": parsed_original,
        "price": parsed_price,
        "discount": discount,
        "rating": _optional_float(rating, minimum=0.0, maximum=5.0),
        "reviews": _optional_int(reviews),
        "image": (image or "").strip(),
        "original_url": clean_link,
        # Providers initially place the source URL here for backwards
        # compatibility. The search pipeline replaces it only when EarnKaro
        # returns a real conversion and otherwise serves ``original_url``.
        "affiliate_url": clean_link,
        "source": source_provider,
        "live": True,
    }


def parse_retry_after(
    headers: Mapping[str, str],
    *,
    additional_headers: Sequence[str] = (),
    now_epoch: Optional[float] = None,
) -> Optional[float]:
    """Parse Retry-After seconds/HTTP-date and finite numeric reset headers."""
    value = headers.get("Retry-After")
    if value:
        try:
            seconds = float(value)
            if math.isfinite(seconds) and seconds > 0:
                return seconds
        except (TypeError, ValueError, OverflowError):
            try:
                parsed = parsedate_to_datetime(value)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                seconds = parsed.timestamp() - (time.time() if now_epoch is None else now_epoch)
                if math.isfinite(seconds) and seconds > 0:
                    return seconds
            except (TypeError, ValueError, OverflowError):
                pass

    for name in additional_headers:
        value = headers.get(name)
        if not value:
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    return None


class Provider:
    name: str = "base"
    default_timeout: float = 10.0

    def is_configured(self) -> bool:
        return True

    async def search(
        self,
        query: str,
        *,
        limit: int = 20,
        country: str = "in",
        timeout: Optional[float] = None,
    ) -> ProviderResult:
        raise NotImplementedError
