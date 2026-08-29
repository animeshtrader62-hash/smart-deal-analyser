"""Cache backend for Deal Finder API.

Prefers Redis (shared, survives restarts). When Redis is unavailable it now
falls back to a real in-memory TTL cache instead of silently doing nothing.
The previous behavior was a no-op fallback: get always returned None and set
did nothing, so search/deals results were never cached without Redis. This
module keeps the same public API (get_cache / set_cache / delete_cache) so no
callers change.

Rules:
  * Never cache empty/error payloads as if they were successful results
    (callers decide what to store; helpers below refuse falsy values).
  * TTLs are provided by callers; sensible defaults live in main.py.
"""

import json
import logging
import os
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
# In-memory fallback (thread-safe TTL cache with simple LRU-ish eviction)
# ─────────────────────────────────────────────────────────────
_MEM_MAX_ENTRIES = 500
_mem_lock = threading.Lock()
_mem_store: "dict[str, dict]" = {}


def _mem_get(key: str) -> Optional[Any]:
    now = time.time()
    with _mem_lock:
        entry = _mem_store.get(key)
        if not entry:
            return None
        if entry["expires_at"] <= now:
            _mem_store.pop(key, None)
            return None
        entry["last_access"] = now
        return entry["value"]


def _mem_set(key: str, value: Any, ttl_seconds: int) -> None:
    now = time.time()
    with _mem_lock:
        # Opportunistic cleanup of expired entries.
        expired = [k for k, v in _mem_store.items() if v["expires_at"] <= now]
        for k in expired:
            _mem_store.pop(k, None)
        # Evict least-recently-accessed if over capacity.
        while len(_mem_store) >= _MEM_MAX_ENTRIES:
            oldest = min(_mem_store, key=lambda k: _mem_store[k]["last_access"])
            _mem_store.pop(oldest, None)
        _mem_store[key] = {
            "value": value,
            "expires_at": now + ttl_seconds,
            "last_access": now,
        }


def _mem_delete(key: str) -> None:
    with _mem_lock:
        _mem_store.pop(key, None)


# ─────────────────────────────────────────────────────────────
# Redis backend (optional)
# ─────────────────────────────────────────────────────────────
redis_client = None
_redis_available = False

try:
    import redis

    REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    redis_client = redis.from_url(
        REDIS_URL, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
    )
    redis_client.ping()
    _redis_available = True
    logger.info("Redis cache connected")
except Exception as exc:
    logger.warning(
        "Redis unavailable; using in-memory cache fallback (%s)",
        type(exc).__name__,
    )
    redis_client = None
    _redis_available = False


def backend_name() -> str:
    """Return which backend is active (useful for logging/observability)."""
    return "redis" if _redis_available and redis_client else "memory"


def get_cache(key: str) -> Optional[Any]:
    """Get cached value from Redis, else the in-memory fallback."""
    if _redis_available and redis_client:
        try:
            data = redis_client.get(key)
            if data:
                return json.loads(data)
            return None
        except Exception as exc:
            logger.debug("Redis get failed, falling back to memory: %s", exc)
    return _mem_get(key)


def _is_cacheable(data: Any) -> bool:
    """Reject failed and empty product envelopes while allowing scalar caches."""
    if data is None or data == "":
        return False
    if isinstance(data, (list, tuple, set)):
        return bool(data)
    if isinstance(data, dict):
        if data.get("success") is False:
            return False
        if "products" in data:
            products = data.get("products")
            return isinstance(products, list) and bool(products)
        return bool(data)
    return True


def set_cache(key: str, data: Any, ttl_seconds: int = 3600) -> None:
    """Cache a value with TTL unless it is a failed/empty product response."""
    if not _is_cacheable(data) or ttl_seconds <= 0:
        return
    if _redis_available and redis_client:
        try:
            redis_client.setex(key, ttl_seconds, json.dumps(data))
            return
        except Exception as exc:
            logger.debug("Redis set failed, falling back to memory: %s", exc)
    _mem_set(key, data, ttl_seconds)


def delete_cache(key: str) -> None:
    """Delete a cache key from whichever backend holds it."""
    if _redis_available and redis_client:
        try:
            redis_client.delete(key)
        except Exception:
            pass
    _mem_delete(key)
