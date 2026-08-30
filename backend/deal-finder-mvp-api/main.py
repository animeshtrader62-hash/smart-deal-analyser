import asyncio
import copy
import hashlib
import logging
import os
import time
from collections import defaultdict
from typing import List, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from affiliate import close_affiliate_http_client, convert_to_affiliate
from cache import get_cache, set_cache
from redis_cache import get_cache as redis_get, set_cache as redis_set
from product_search import search_deals_api, search_products_api
from search import fetch_cheaper_alternatives, fallback_discovery_results
from utils import (
    build_ajio_url,
    build_flipkart_url,
    build_myntra_url,
    estimate_reference_price,
    load_products,
    normalize_search_input,
    sanitize_input,
)
from preprocess import InputHandler, get_rewriter
from providers import ProviderResult, ProviderStatus, deduplicate, get_manager
import database as db
from auth import (
    require_matching_uid,
    require_matching_user,
    verified_uid_from_header,
)
from fastapi import Depends

# Configure app-level logging so INFO messages are visible
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Deal Finder API",
    description="API for finding deals from Flipkart, Myntra, Amazon with affiliate links",
    version="2.0.0",
)

# ═══════════════════════════════════════════════════════════════
# RATE LIMITING
# ═══════════════════════════════════════════════════════════════
class RateLimiter:
    def __init__(self, requests_per_minute: int = 60):
        self.requests_per_minute = requests_per_minute
        self.requests = defaultdict(list)

    def is_allowed(self, client_ip: str) -> bool:
        now = time.time()
        minute_ago = now - 60
        self.requests[client_ip] = [t for t in self.requests[client_ip] if t > minute_ago]
        if len(self.requests[client_ip]) >= self.requests_per_minute:
            return False
        self.requests[client_ip].append(now)
        return True

    def cleanup(self):
        now = time.time()
        minute_ago = now - 60
        to_delete = [ip for ip, times in self.requests.items() if all(t < minute_ago for t in times)]
        for ip in to_delete:
            del self.requests[ip]


rate_limiter = RateLimiter(requests_per_minute=60)


# ═══════════════════════════════════════════════════════════════
# SEARCH RESULT HELPERS (shared filter / sort / affiliate conversion)
# ═══════════════════════════════════════════════════════════════
def _apply_filters(
    products: List[dict],
    *,
    platform: Optional[str] = None,
    category: Optional[str] = None,
    brand: Optional[str] = None,
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    min_discount: Optional[int] = None,
    min_rating: Optional[float] = None,
) -> List[dict]:
    """Filter products without treating unavailable numeric values as zero."""
    results = list(products)
    if platform:
        results = [
            product
            for product in results
            if str(product.get("platform") or "").casefold() == platform.casefold()
        ]
    if category:
        results = [
            product
            for product in results
            if category.casefold() in str(product.get("category") or "").casefold()
        ]
    if brand:
        results = [
            product
            for product in results
            if brand.casefold() in str(product.get("brand") or "").casefold()
        ]

    def available_number(product: dict, field: str):
        value = product.get(field)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    if min_price is not None:
        results = [p for p in results if (available_number(p, "price") is not None and available_number(p, "price") >= min_price)]
    if max_price is not None:
        results = [p for p in results if (available_number(p, "price") is not None and available_number(p, "price") <= max_price)]
    if min_discount is not None:
        results = [p for p in results if (available_number(p, "discount") is not None and available_number(p, "discount") >= min_discount)]
    if min_rating is not None:
        results = [p for p in results if (available_number(p, "rating") is not None and available_number(p, "rating") >= min_rating)]
    return results


def _apply_sort(products: List[dict], sort_by: Optional[str]) -> List[dict]:
    """Sort known values while consistently placing unavailable values last."""
    aliases = {"price_asc": "price_low", "price_desc": "price_high"}
    normalized_sort = aliases.get(sort_by, sort_by)
    field_and_reverse = {
        "price_low": ("price", False),
        "price_high": ("price", True),
        "discount": ("discount", True),
        "rating": ("rating", True),
    }
    if normalized_sort not in field_and_reverse:
        return list(products)
    field, reverse = field_and_reverse[normalized_sort]
    available = [p for p in products if isinstance(p.get(field), (int, float)) and not isinstance(p.get(field), bool)]
    unavailable = [p for p in products if not (isinstance(p.get(field), (int, float)) and not isinstance(p.get(field), bool))]
    available.sort(key=lambda product: product[field], reverse=reverse)
    return available + unavailable


AFFILIATE_CONCURRENCY = 6
AFFILIATE_CONVERSION_TIMEOUT_SECONDS = 5.0
AFFILIATE_BATCH_TIMEOUT_SECONDS = 6.0
_affiliate_semaphore = asyncio.Semaphore(AFFILIATE_CONCURRENCY)


def _url_host(value: str) -> str:
    """Return a host only for syntactically valid, public web destinations."""
    import ipaddress

    try:
        parsed = urlsplit((value or "").strip())
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    if parsed.username or parsed.password:
        return ""

    host = parsed.hostname.casefold().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    return host if address.is_global else ""


def _is_google_url(value: str) -> bool:
    host = _url_host(value)
    return any(
        host == root or host.endswith(f".{root}")
        for root in ("google.com", "google.co.in")
    )


async def _convert_affiliate_links(products: List[dict]) -> None:
    """Convert a bounded batch while keeping every validated source clickable."""

    async def _convert(url: str) -> tuple[str, str]:
        try:
            async with _affiliate_semaphore:
                result = await asyncio.wait_for(
                    convert_to_affiliate(url),
                    timeout=AFFILIATE_CONVERSION_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError:
            logger.debug("Affiliate conversion timed out for host=%s", _url_host(url))
            return url, "timeout"
        except Exception:
            return url, "error"

        converted = (result or "").strip() if isinstance(result, str) else ""
        if _url_host(converted) and converted != url:
            return converted, "converted"
        return url, "unavailable"

    targets = []
    for item in products:
        candidates = (item.get("original_url"), item.get("affiliate_url"))
        original = next(
            (
                str(candidate).strip()
                for candidate in candidates
                if candidate and _url_host(str(candidate).strip())
            ),
            "",
        )
        if not original:
            item["original_url"] = None
            item["affiliate_url"] = None
            item["affiliate_status"] = "unavailable"
            continue

        item["original_url"] = original
        # Keep the best pre-rollout-compatible click target unless and until a
        # verified EarnKaro redirect replaces it.
        item["affiliate_url"] = original
        if _is_google_url(original):
            item["affiliate_status"] = "google_only"
            continue
        item["affiliate_status"] = "pending"
        targets.append((item, original))

    if not targets:
        return

    queue: asyncio.Queue = asyncio.Queue()
    for target in targets:
        queue.put_nowait(target)

    async def worker() -> None:
        while True:
            try:
                item, original = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                affiliate_url, status = await _convert(original)
                item["affiliate_url"] = affiliate_url
                item["affiliate_status"] = status
            finally:
                queue.task_done()

    workers = [
        asyncio.create_task(worker())
        for _ in range(min(AFFILIATE_CONCURRENCY, len(targets)))
    ]
    try:
        await asyncio.wait_for(
            asyncio.gather(*workers), timeout=AFFILIATE_BATCH_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        for worker_task in workers:
            worker_task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    for item, original in targets:
        if item.get("affiliate_status") == "pending":
            item["affiliate_url"] = original
            item["affiliate_status"] = "timeout"


# ═══════════════════════════════════════════════════════════════
# CORS
# ═══════════════════════════════════════════════════════════════
ALLOWED_ORIGINS = [
    "https://animeshtrader62-hash.github.io",
    "http://localhost:3000",
    "http://localhost:8000",
    "http://localhost:8080",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8080",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:59014",
    "http://localhost:59014",
    "https://smart-deal-finder.netlify.app",
    "https://*.trycloudflare.com",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "Accept", "Authorization"],
)

# ═══════════════════════════════════════════════════════════════
# RATE LIMIT MIDDLEWARE
# ═══════════════════════════════════════════════════════════════
@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    client_ip = request.client.host if request.client else "unknown"
    if not rate_limiter.is_allowed(client_ip):
        return JSONResponse(
            status_code=429,
            content={"success": False, "message": "Too many requests. Please wait."},
        )
    response = await call_next(request)
    return response


class SearchRequest(BaseModel):
    query: Optional[str] = None
    url: Optional[str] = None


class DealItem(BaseModel):
    name: str
    platform: str
    price: int
    price_difference: int
    link: str


class ConvertRequest(BaseModel):
    url: str


class DirectLinkRequest(BaseModel):
    store: str  # flipkart or myntra
    query: str
    brand: Optional[str] = None
    price_min: Optional[int] = 0
    price_max: Optional[int] = 999999
    discount: Optional[int] = 0
    color: Optional[str] = None


# ═══════════════════════════════════════════════════════════════
# HEALTH
# ═══════════════════════════════════════════════════════════════
@app.get("/")
async def health() -> dict:
    products = load_products()
    return {
        "status": "ok",
        "service": "deal-finder-api",
        "version": "2.0.0",
        "total_products": len(products),
        "endpoints": {
            "search": "/search",
            "categories": "/categories",
            "platforms": "/platforms",
            "brands": "/brands",
            "deals": "/deals",
            "convert": "/convert",
            "generate-link": "/generate-link",
            "docs": "/docs",
        },
    }


# ═══════════════════════════════════════════════════════════════
# STARTUP
# ═══════════════════════════════════════════════════════════════
@app.on_event("startup")
async def startup_event() -> None:
    db.init_db()


# ═══════════════════════════════════════════════════════════════
# SHUTDOWN
# ═══════════════════════════════════════════════════════════════
@app.on_event("shutdown")
async def shutdown_event() -> None:
    await close_affiliate_http_client()


@app.post("/search", response_model=List[DealItem])
async def search_deals(payload: SearchRequest) -> List[DealItem]:
    user_input = payload.query or payload.url or ""
    try:
        normalized_input = normalize_search_input(user_input)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cache_key = f"search:v3:{normalized_input.lower()}"

    cached_result = get_cache(cache_key)
    if cached_result is not None:
        return cached_result

    from utils import is_probable_url
    is_direct_url = is_probable_url(normalized_input)

    reference_price = estimate_reference_price(normalized_input)
    results = await fetch_cheaper_alternatives(
        reference_price,
        original_url=normalized_input,
        limit=8,
        is_direct_url=is_direct_url,
    )
    if not results:
        if is_direct_url:
            raise HTTPException(
                status_code=400,
                detail="Product from this URL not found in our catalog. Try searching by product name instead."
            )
        results = fallback_discovery_results(limit=5)
        if not results:
            raise HTTPException(status_code=400, detail="No relevant products found. Try a more specific keyword or product URL.")

    for item in results:
        if item["link"]:
            item["link"] = await convert_to_affiliate(item["link"])

    set_cache(cache_key, results, ttl_seconds=600)
    return results


# ═══════════════════════════════════════════════════════════════
# CATALOG ENDPOINTS (ported from smart-product-finder-api)
# ═══════════════════════════════════════════════════════════════
@app.get("/search-catalog")
def search_catalog(
    q: Optional[str] = Query(None, description="Full text search query", max_length=200),
    platform: Optional[str] = Query(None, description="Platform: Flipkart, Myntra, Ajio"),
    category: Optional[str] = Query(None, description="Category: Smartphones, Laptops, Shoes, etc.", max_length=100),
    brand: Optional[str] = Query(None, description="Brand name", max_length=100),
    min_price: Optional[int] = Query(None, description="Minimum price", ge=0),
    max_price: Optional[int] = Query(None, description="Maximum price", ge=0),
    min_discount: Optional[int] = Query(None, description="Minimum discount percentage", ge=0, le=100),
    min_rating: Optional[float] = Query(None, description="Minimum rating", ge=0, le=5),
    sort_by: Optional[str] = Query(None, description="Sort by: price_low, price_high, discount, rating"),
    limit: Optional[int] = Query(50, description="Maximum results to return", ge=1, le=100),
):
    """
    Search products with multiple filters and full-text search.
    Returns matching products with affiliate links.
    """
    products = load_products()
    results = products.copy()

    q = sanitize_input(q) if q else None
    platform = sanitize_input(platform, 20) if platform else None
    category = sanitize_input(category, 100) if category else None
    brand = sanitize_input(brand, 100) if brand else None

    valid_sorts = ["price_low", "price_high", "discount", "rating", None]
    if sort_by not in valid_sorts:
        sort_by = None

    if q:
        q_lower = q.lower()
        results = [
            p for p in results
            if q_lower in p.get("title", "").lower()
            or q_lower in p.get("brand", "").lower()
            or q_lower in p.get("category", "").lower()
            or q_lower in p.get("description", "").lower()
        ]

    if platform:
        results = [p for p in results if p["platform"].lower() == platform.lower()]

    if category:
        results = [p for p in results if category.lower() in p["category"].lower()]

    if brand:
        results = [p for p in results if brand.lower() in p["brand"].lower()]

    if min_price is not None:
        results = [p for p in results if p["price"] >= min_price]

    if max_price is not None:
        results = [p for p in results if p["price"] <= max_price]

    if min_discount is not None:
        results = [p for p in results if p["discount"] >= min_discount]

    if min_rating is not None:
        results = [p for p in results if p["rating"] >= min_rating]

    if sort_by:
        if sort_by == "price_low":
            results.sort(key=lambda x: x["price"])
        elif sort_by == "price_high":
            results.sort(key=lambda x: x["price"], reverse=True)
        elif sort_by == "discount":
            results.sort(key=lambda x: x["discount"], reverse=True)
        elif sort_by == "rating":
            results.sort(key=lambda x: x["rating"], reverse=True)

    results = results[:limit]

    return {
        "success": True,
        "count": len(results),
        "filters_applied": {
            "q": q,
            "platform": platform,
            "category": category,
            "brand": brand,
            "min_price": min_price,
            "max_price": max_price,
            "min_discount": min_discount,
            "min_rating": min_rating,
            "sort_by": sort_by,
        },
        "products": results,
    }


@app.get("/search")
async def search_products(
    q: Optional[str] = Query(None, description="Search query", max_length=200),
    platform: Optional[str] = Query(None, description="Platform filter"),
    category: Optional[str] = Query(None, description="Category filter", max_length=100),
    brand: Optional[str] = Query(None, description="Brand filter", max_length=100),
    min_price: Optional[int] = Query(None, description="Minimum price", ge=0),
    max_price: Optional[int] = Query(None, description="Maximum price", ge=0),
    min_discount: Optional[int] = Query(None, description="Minimum discount %", ge=0, le=100),
    min_rating: Optional[float] = Query(None, description="Minimum rating", ge=0, le=5),
    sort_by: Optional[str] = Query(None, description="Sort by: price_asc, price_desc, discount, rating"),
    limit: Optional[int] = Query(50, ge=1, le=100),
):
    """Search documented providers in priority order, then recent PostgreSQL data."""
    q = sanitize_input(q) if q else None
    platform = sanitize_input(platform, 20) if platform else None
    category = sanitize_input(category, 100) if category else None
    brand = sanitize_input(brand, 100) if brand else None
    sort_aliases = {"price_low": "price_asc", "price_high": "price_desc"}
    sort_by = sort_aliases.get(sort_by, sort_by)
    if sort_by not in {"price_asc", "price_desc", "discount", "rating", None}:
        sort_by = None

    search_start = time.time()
    transformed_query = q
    if q:
        transform_key = f"query_transform:{q}"
        cached_transform = redis_get(transform_key)
        if isinstance(cached_transform, str) and cached_transform:
            transformed_query = cached_transform
        else:
            try:
                input_result = InputHandler().process(q)
                extracted_query = input_result.get("query_text", q)
                rewritten = await get_rewriter().rewrite_async(extracted_query)
                transformed_query = rewritten or extracted_query
                redis_set(transform_key, transformed_query, ttl_seconds=36000)
            except Exception as exc:
                logger.warning("Preprocessing failed: %s", exc)
                transformed_query = q

    query_parts = [part for part in (transformed_query, category, brand) if part]
    search_query = " ".join(dict.fromkeys(query_parts)) if query_parts else None
    requested_limit = limit or 50
    provider_key_fingerprint = hashlib.sha256(
        f"{os.getenv('RAPIDAPI_KEY', '')}|{os.getenv('SEARCHAPI_KEY', '')}".encode()
    ).hexdigest()[:12]
    cache_key = (
        f"search:v2:{provider_key_fingerprint}:{search_query}:{platform}:{category}:{brand}:"
        f"{min_price}:{max_price}:{min_discount}:{min_rating}:{sort_by}:{requested_limit}"
    )

    cached = redis_get(cache_key)
    if (
        isinstance(cached, dict)
        and cached.get("success") is True
        and isinstance(cached.get("products"), list)
        and cached["products"]
    ):
        response = copy.deepcopy(cached)
        cached_at = response.pop("_cached_at", None)
        response["cached"] = True
        response["cache_age_seconds"] = (
            max(0, int(time.time() - cached_at)) if isinstance(cached_at, (int, float)) else None
        )
        for product in response["products"]:
            product["live"] = False
        logger.info(
            "search cache hit query=%r duration=%.0fms",
            search_query,
            (time.time() - search_start) * 1000,
        )
        return response

    if not search_query:
        return {"success": True, "count": 0, "products": []}

    fetch_limit = min(max(requested_limit * 2, 20), 100)
    try:
        result = await get_manager().search(search_query, limit=fetch_limit, country="in")
    except Exception:
        logger.exception("Provider manager failed unexpectedly")
        result = ProviderResult(
            "manager", ProviderStatus.PROVIDER_ERROR, detail="provider manager failure"
        )

    if result.ok:
        normalized_products = deduplicate(result.products)
        try:
            await _convert_affiliate_links(normalized_products)
        except Exception as exc:
            # Provider products already carry their validated original URL in
            # both URL fields. Unexpected EarnKaro pipeline failures must not
            # turn a successful product search into an outage.
            logger.warning(
                "Affiliate pipeline failed; preserving merchant URLs (%s)",
                type(exc).__name__,
            )
        effective_category = category if q else None
        effective_brand = brand if q or category else None
        products = _apply_filters(
            normalized_products,
            platform=platform,
            category=effective_category,
            brand=effective_brand,
            min_price=min_price,
            max_price=max_price,
            min_discount=min_discount,
            min_rating=min_rating,
        )
        products = _apply_sort(products, sort_by)[:requested_limit]

        try:
            await asyncio.to_thread(db.save_search_results, search_query, normalized_products)
        except Exception:
            logger.exception("Search-result persistence failed")

        response = {"success": True, "count": len(products), "products": products}
        if products:
            cached_response = copy.deepcopy(response)
            cached_response["_cached_at"] = time.time()
            redis_set(cache_key, cached_response, ttl_seconds=600)
        logger.info(
            "search ok query=%r provider=%s count=%d duration=%.0fms",
            search_query,
            result.provider,
            len(products),
            (time.time() - search_start) * 1000,
        )
        return response

    provider_failure = result.status in {
        ProviderStatus.RATE_LIMITED,
        ProviderStatus.PROVIDER_ERROR,
        ProviderStatus.TIMEOUT,
        ProviderStatus.AUTH_ERROR,
    }
    if provider_failure:
        try:
            stale = await asyncio.to_thread(
                db.get_recent_results_for_query,
                search_query,
                requested_limit,
                72,
                platform=platform,
                category=category if q else None,
                brand=brand if q or category else None,
                min_price=min_price,
                max_price=max_price,
                min_discount=min_discount,
                min_rating=min_rating,
            )
        except Exception:
            logger.exception("Stale database fallback failed")
            stale = []
        if stale:
            for row in stale:
                row["live"] = False
                row["source"] = "database"
            stale = _apply_sort(stale, sort_by)[:requested_limit]
            logger.warning(
                "search stale-fallback query=%r reason=%s count=%d duration=%.0fms",
                search_query,
                result.status.value,
                len(stale),
                (time.time() - search_start) * 1000,
            )
            return {
                "success": True,
                "count": len(stale),
                "products": stale,
                "stale": True,
                "message": "Live providers are temporarily unavailable. Showing recent stored results; prices may be outdated.",
            }

    logger.info(
        "search empty query=%r reason=%s duration=%.0fms",
        search_query,
        result.status.value,
        (time.time() - search_start) * 1000,
    )
    if provider_failure:
        return {
            "success": False,
            "count": 0,
            "products": [],
            "message": "Product search is temporarily unavailable. Please try again shortly.",
        }
    return {"success": True, "count": 0, "products": []}


@app.get("/providers/health")
def providers_health():
    """Provider health snapshot (state, cooldown, failures). No secrets exposed."""
    return {"providers": get_manager().health_snapshot()}


@app.get("/categories")
def get_categories():
    """Get all available categories"""
    products = load_products()
    categories = list(set(p["category"] for p in products))
    categories.sort()
    return {"categories": categories, "count": len(categories)}


@app.get("/platforms")
def get_platforms():
    """Get all available platforms"""
    products = load_products()
    platforms = list(set(p["platform"] for p in products))
    platforms.sort()
    return {"platforms": platforms, "count": len(platforms)}


@app.get("/brands")
def get_brands(category: Optional[str] = None):
    """Get all available brands, optionally filtered by category"""
    products = load_products()
    filtered = products
    if category:
        filtered = [p for p in products if category.lower() in p["category"].lower()]

    brands = list(set(p["brand"] for p in filtered))
    brands.sort()
    return {"brands": brands, "count": len(brands)}


@app.get("/deals")
async def get_top_deals(
    page: int = Query(1, ge=1, description="Page number"),
    per_page: int = Query(30, ge=1, le=30, description="Items per page"),
):
    """Get top deals from PostgreSQL database with pagination (cached 5 min in Redis)"""
    cache_key = f"deals:page{page}:pp{per_page}"
    cached = redis_get(cache_key)
    if cached:
        return cached

    response = await asyncio.to_thread(db.get_top_deals, page, per_page)
    redis_set(cache_key, response, ttl_seconds=300)  # 5 minutes
    return response


@app.get("/product/{product_id}")
def get_product(product_id: int):
    """Get a specific product by ID"""
    products = load_products()
    for product in products:
        if product["id"] == product_id:
            return {"success": True, "product": product}
    return {"success": False, "message": "Product not found"}


# ═══════════════════════════════════════════════════════════════
# AUTH (Firebase -> Supabase sync)
# ═══════════════════════════════════════════════════════════════
class UserSyncRequest(BaseModel):
    uid: str
    email: Optional[str] = None
    display_name: Optional[str] = None
    photo_url: Optional[str] = None
    provider: str = "firebase"

@app.post("/auth/sync")
async def sync_user_data(
    req: UserSyncRequest,
    verified_uid: str = Depends(verified_uid_from_header),
):
    # Bind the synced record to the verified token uid so a caller cannot
    # create or update another Firebase user's profile.
    payload = req.model_dump()
    if verified_uid != req.uid:
        raise HTTPException(status_code=403, detail="Token does not match the submitted uid.")
    ok = await asyncio.to_thread(db.sync_user, payload)
    return {"success": ok}

@app.get("/auth/user/{uid}")
async def get_user_data(uid: str = Depends(require_matching_uid)):
    user = await asyncio.to_thread(db.get_user, uid)
    return {"success": True, "user": user} if user else {"success": False, "user": None}


# ═══════════════════════════════════════════════════════════════
# WISHLIST
# ═══════════════════════════════════════════════════════════════
class WishlistItem(BaseModel):
    product: dict

@app.get("/wishlist/{user_id}")
async def get_user_wishlist(user_id: str = Depends(require_matching_user)):
    items = await asyncio.to_thread(db.get_wishlist, user_id)
    return {"success": True, "count": len(items), "items": items}

@app.post("/wishlist/{user_id}")
async def add_user_wishlist(item: WishlistItem, user_id: str = Depends(require_matching_user)):
    ok = await asyncio.to_thread(db.add_to_wishlist, user_id, item.product)
    return {"success": ok}

@app.delete("/wishlist/{user_id}/{product_id}")
async def delete_user_wishlist(product_id: str, user_id: str = Depends(require_matching_user)):
    ok = await asyncio.to_thread(db.remove_from_wishlist, user_id, product_id)
    return {"success": ok}


# ═══════════════════════════════════════════════════════════════
# SEARCH HISTORY
# ═══════════════════════════════════════════════════════════════
class HistoryEntry(BaseModel):
    query: str
    platform: Optional[str] = None
    category: Optional[str] = None
    brand: Optional[str] = None
    minPrice: Optional[int] = None
    maxPrice: Optional[int] = None
    minDiscount: Optional[int] = None
    sortBy: Optional[str] = None

@app.get("/history/{user_id}")
async def get_user_history(
    limit: int = Query(20, ge=1, le=100),
    user_id: str = Depends(require_matching_user),
):
    items = await asyncio.to_thread(db.get_search_history, user_id, limit)
    return {"success": True, "count": len(items), "history": items}

@app.post("/history/{user_id}")
async def add_user_history(entry: HistoryEntry, user_id: str = Depends(require_matching_user)):
    ok = await asyncio.to_thread(db.add_search_history, user_id, entry.model_dump())
    return {"success": ok}

@app.delete("/history/{user_id}")
async def clear_user_history(user_id: str = Depends(require_matching_user)):
    ok = await asyncio.to_thread(db.clear_search_history, user_id)
    return {"success": ok}


# ═══════════════════════════════════════════════════════════════
# AFFILIATE & LINK GENERATION
# ═══════════════════════════════════════════════════════════════
@app.post("/convert")
async def convert_url_to_affiliate(request: ConvertRequest):
    """Convert any URL to EarnKaro affiliate link"""
    try:
        affiliate_url = await convert_to_affiliate(request.url)
        return {
            "success": True,
            "converted": bool(affiliate_url and affiliate_url.strip() != request.url.strip()),
            "affiliate_url": affiliate_url,
            "original_url": request.url,
        }
    except Exception as e:
        return {
            "success": False,
            "message": str(e),
            "original_url": request.url,
        }


@app.get("/convert")
async def convert_url_to_affiliate_get(url: str = Query(..., description="URL to convert")):
    """Convert any URL to EarnKaro affiliate link (GET version)"""
    request = ConvertRequest(url=url)
    return await convert_url_to_affiliate(request)


@app.post("/generate-link")
async def generate_direct_link(request: DirectLinkRequest):
    """Generate direct product link with filters (same as bot)"""
    try:
        store = request.store.lower()

        if store == "myntra":
            url = build_myntra_url(
                search=request.query,
                brand=request.brand,
                price_min=request.price_min,
                price_max=request.price_max,
                discount=request.discount,
                color=request.color,
            )
        elif store == "ajio":
            url = build_ajio_url(
                query=request.query,
                brand=request.brand,
                price_min=request.price_min,
                price_max=request.price_max,
                discount=request.discount,
            )
        else:  # flipkart (default)
            url = build_flipkart_url(
                query=request.query,
                brand=request.brand,
                price_min=request.price_min,
                price_max=request.price_max,
                discount=request.discount,
            )

        affiliate_url = await convert_to_affiliate(url)

        return {
            "success": True,
            "original_url": url,
            "affiliate_url": affiliate_url,
            "store": request.store,
        }
    except Exception as e:
        return {"success": False, "message": str(e)}


@app.get("/generate-link")
async def generate_direct_link_get(
    store: str = Query(..., description="Store: flipkart or myntra"),
    query: str = Query(..., description="Search query"),
    brand: Optional[str] = Query(None, description="Brand filter"),
    price_min: Optional[int] = Query(0, description="Minimum price"),
    price_max: Optional[int] = Query(999999, description="Maximum price"),
    discount: Optional[int] = Query(0, description="Minimum discount"),
    color: Optional[str] = Query(None, description="Color filter (Myntra only)"),
):
    """Generate direct product link with filters - GET version"""
    request = DirectLinkRequest(
        store=store,
        query=query,
        brand=brand,
        price_min=price_min,
        price_max=price_max,
        discount=discount,
        color=color,
    )
    return await generate_direct_link(request)
