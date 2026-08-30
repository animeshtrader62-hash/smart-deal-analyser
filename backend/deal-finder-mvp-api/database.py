"""PostgreSQL database for storing search results and top deals."""

import hashlib
import logging
import os
from pathlib import Path
from typing import Any, List, Optional

from dotenv import load_dotenv

# Load .env before reading DATABASE_URL
_env_path = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=_env_path)

import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool

logger = logging.getLogger(__name__)

_pool: Optional[ThreadedConnectionPool] = None
MAX_TOP_DEALS = int(os.environ.get("MAX_SEARCH_RESULTS", "50000"))
SEARCH_RESULT_RETENTION_DAYS = int(os.environ.get("SEARCH_RESULT_RETENTION_DAYS", "30"))
MAX_HISTORY_PER_USER = int(os.environ.get("MAX_HISTORY_PER_USER", "100"))


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is None:
        dsn = os.environ.get("DATABASE_URL")
        if not dsn:
            logger.error("DATABASE_URL not set")
            raise RuntimeError("DATABASE_URL not set")
        _pool = ThreadedConnectionPool(1, 5, dsn)
        logger.info("PostgreSQL threaded pool created")
    return _pool


def get_conn():
    return _get_pool().getconn()


def release_conn(conn):
    if conn is not None:
        _get_pool().putconn(conn)


def init_db() -> None:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS search_results (
                    id SERIAL PRIMARY KEY,
                    product_id TEXT NOT NULL,
                    query TEXT NOT NULL,
                    title TEXT NOT NULL,
                    brand TEXT,
                    platform TEXT NOT NULL,
                    category TEXT,
                    description TEXT,
                    original_price INTEGER,
                    price INTEGER,
                    discount INTEGER,
                    rating REAL,
                    reviews INTEGER,
                    image TEXT,
                    original_url TEXT,
                    affiliate_url TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            # Existing installations may still carry the old fabricated-zero
            # defaults and NOT NULL price constraint.
            cur.execute(
                """
                ALTER TABLE search_results ADD COLUMN IF NOT EXISTS product_id TEXT;
                ALTER TABLE search_results ADD COLUMN IF NOT EXISTS original_url TEXT;
                UPDATE search_results
                SET product_id = 'legacy-' || id::text
                WHERE product_id IS NULL OR product_id = '';
                ALTER TABLE search_results ALTER COLUMN product_id SET NOT NULL;
                ALTER TABLE search_results ALTER COLUMN price DROP NOT NULL;
                ALTER TABLE search_results ALTER COLUMN original_price DROP DEFAULT;
                ALTER TABLE search_results ALTER COLUMN price DROP DEFAULT;
                ALTER TABLE search_results ALTER COLUMN discount DROP DEFAULT;
                ALTER TABLE search_results ALTER COLUMN rating DROP DEFAULT;
                ALTER TABLE search_results ALTER COLUMN reviews DROP DEFAULT;
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sr_platform ON search_results(platform)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sr_created ON search_results(created_at DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sr_discount ON search_results(discount DESC NULLS LAST)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sr_query_created ON search_results(LOWER(query), created_at DESC)"
            )
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_sr_query_product ON search_results(LOWER(query), product_id)"
            )

            # Wishlist table
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS wishlists (
                    id SERIAL PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    brand TEXT,
                    platform TEXT,
                    category TEXT,
                    original_price INTEGER,
                    price INTEGER,
                    discount INTEGER,
                    rating REAL,
                    reviews INTEGER,
                    image TEXT,
                    original_url TEXT,
                    affiliate_url TEXT,
                    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE(user_id, product_id)
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE wishlists ADD COLUMN IF NOT EXISTS original_url TEXT;
                ALTER TABLE wishlists ALTER COLUMN original_price DROP DEFAULT;
                ALTER TABLE wishlists ALTER COLUMN price DROP DEFAULT;
                ALTER TABLE wishlists ALTER COLUMN discount DROP DEFAULT;
                ALTER TABLE wishlists ALTER COLUMN rating DROP DEFAULT;
                ALTER TABLE wishlists ALTER COLUMN reviews DROP DEFAULT;
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_wl_user ON wishlists(user_id)"
            )

            # Search history table
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS search_history (
                    id SERIAL PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    query TEXT NOT NULL,
                    platform TEXT,
                    category TEXT,
                    brand TEXT,
                    min_price INTEGER,
                    max_price INTEGER,
                    min_discount INTEGER,
                    sort_by TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE search_history ADD COLUMN IF NOT EXISTS min_price INTEGER;
                ALTER TABLE search_history ADD COLUMN IF NOT EXISTS max_price INTEGER;
                ALTER TABLE search_history ADD COLUMN IF NOT EXISTS sort_by TEXT;
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sh_user ON search_history(user_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sh_created ON search_history(created_at DESC)"
            )

            # Users table (synced from Firebase Auth)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    uid TEXT PRIMARY KEY,
                    email TEXT,
                    display_name TEXT,
                    photo_url TEXT,
                    provider TEXT DEFAULT 'firebase',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            conn.commit()
        logger.info("Database initialized")
    except Exception as exc:
        conn.rollback()
        logger.error("DB init failed: %s", exc)
        raise
    finally:
        release_conn(conn)


def save_search_results(query: str, products: List[dict]) -> int:
    """Persist the latest normalized batch, replacing recent duplicates.

    Unknown numeric values stay NULL. Retention is enforced in the same
    transaction so repeated searches cannot grow the table without bound.
    """
    if not query or not query.strip() or not products:
        return 0
    conn = None
    inserted = 0
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            for product in products:
                title = product.get("title", "")
                platform = product.get("platform", "Unknown")
                product_id = str(product.get("id") or "").strip()
                if not product_id:
                    identity = "|".join(
                        (
                            platform,
                            str(
                                product.get("original_url")
                                or product.get("affiliate_url")
                                or ""
                            ),
                            title,
                        )
                    )
                    product_id = "fallback-" + hashlib.sha256(
                        identity.encode("utf-8")
                    ).hexdigest()[:24]
                cur.execute(
                    """
                    INSERT INTO search_results
                    (product_id, query, title, brand, platform, category, description,
                     original_price, price, discount, rating, reviews, image,
                     original_url, affiliate_url)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (LOWER(query), product_id) DO UPDATE SET
                        query = EXCLUDED.query,
                        title = EXCLUDED.title,
                        brand = EXCLUDED.brand,
                        platform = EXCLUDED.platform,
                        category = EXCLUDED.category,
                        description = EXCLUDED.description,
                        original_price = EXCLUDED.original_price,
                        price = EXCLUDED.price,
                        discount = EXCLUDED.discount,
                        rating = EXCLUDED.rating,
                        reviews = EXCLUDED.reviews,
                        image = EXCLUDED.image,
                        original_url = COALESCE(EXCLUDED.original_url, search_results.original_url),
                        affiliate_url = CASE
                            WHEN EXCLUDED.affiliate_url IS NOT NULL
                                 AND EXCLUDED.affiliate_url IS DISTINCT FROM EXCLUDED.original_url
                                THEN EXCLUDED.affiliate_url
                            WHEN search_results.affiliate_url IS NOT NULL
                                 AND search_results.affiliate_url IS DISTINCT FROM search_results.original_url
                                THEN search_results.affiliate_url
                            ELSE COALESCE(EXCLUDED.affiliate_url, search_results.affiliate_url)
                        END,
                        created_at = NOW()
                    """,
                    (
                        product_id,
                        query.strip(),
                        title,
                        product.get("brand", ""),
                        platform,
                        product.get("category", ""),
                        product.get("description", ""),
                        product.get("original_price"),
                        product.get("price"),
                        product.get("discount"),
                        product.get("rating"),
                        product.get("reviews"),
                        product.get("image", ""),
                        product.get("original_url"),
                        product.get("affiliate_url"),
                    ),
                )
                inserted += cur.rowcount

            cur.execute(
                "DELETE FROM search_results WHERE created_at < NOW() - (%s * INTERVAL '1 day')",
                (SEARCH_RESULT_RETENTION_DAYS,),
            )
            cur.execute(
                """
                DELETE FROM search_results
                WHERE id IN (
                    SELECT id FROM search_results
                    ORDER BY created_at DESC
                    OFFSET %s
                )
                """,
                (MAX_TOP_DEALS,),
            )
            conn.commit()
        logger.info("Saved %d products for query '%s'", inserted, query)
        return inserted
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        logger.error("Save search results failed: %s", exc)
        return 0
    finally:
        release_conn(conn)


def get_top_deals(page: int = 1, per_page: int = 30) -> dict:
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Total count (no cap)
            cur.execute("SELECT COUNT(*) FROM search_results")
            total = cur.fetchone()["count"]

            # Paginated results, ordered by discount desc (best deals first)
            offset = (page - 1) * per_page
            cur.execute(
                """
                SELECT product_id AS id, title, brand, platform, category, description,
                       original_price, price, discount, rating, reviews, image,
                       original_url, affiliate_url
                FROM search_results
                ORDER BY discount DESC NULLS LAST, price ASC NULLS LAST
                LIMIT %s OFFSET %s
                """,
                (per_page, offset),
            )
            rows = cur.fetchall()

        products = [dict(r) for r in rows]
        return {
            "success": True,
            "count": len(products),
            "total": total,
            "page": page,
            "per_page": per_page,
            "products": products,
        }
    except Exception as exc:
        logger.error("Get top deals failed: %s", exc)
        return {
            "success": False,
            "count": 0,
            "total": 0,
            "page": page,
            "per_page": per_page,
            "products": [],
        }
    finally:
        release_conn(conn)


def trim_old_results() -> int:
    """Keep only the best MAX_TOP_DEALS results. Returns rows deleted."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM search_results
                WHERE id NOT IN (
                    SELECT id FROM search_results
                    ORDER BY discount DESC, price ASC
                    LIMIT %s
                )
                """,
                (MAX_TOP_DEALS,),
            )
            deleted = cur.rowcount
            conn.commit()
        logger.info("Trimmed %d old results, keeping top %d", deleted, MAX_TOP_DEALS)
        return deleted
    except Exception as exc:
        conn.rollback()
        logger.error("Trim failed: %s", exc)
        return 0
    finally:
        release_conn(conn)


# ═══════════════════════════════════════════════════════════════
# WISHLIST
# ═══════════════════════════════════════════════════════════════

def get_wishlist(user_id: str) -> List[dict]:
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT product_id, title, brand, platform, category,
                       original_price, price, discount, rating, reviews, image,
                       original_url, affiliate_url, added_at
                FROM wishlists
                WHERE user_id = %s
                ORDER BY added_at DESC
                """,
                (user_id,),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as exc:
        logger.error("Get wishlist failed: %s", exc)
        return []
    finally:
        release_conn(conn)


def add_to_wishlist(user_id: str, product: dict) -> bool:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO wishlists
                (user_id, product_id, title, brand, platform, category,
                 original_price, price, discount, rating, reviews, image,
                 original_url, affiliate_url)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, product_id) DO UPDATE SET
                    original_url = COALESCE(EXCLUDED.original_url, wishlists.original_url),
                    affiliate_url = CASE
                        WHEN EXCLUDED.affiliate_url IS NOT NULL
                             AND EXCLUDED.affiliate_url IS DISTINCT FROM EXCLUDED.original_url
                            THEN EXCLUDED.affiliate_url
                        WHEN wishlists.affiliate_url IS NOT NULL
                             AND wishlists.affiliate_url IS DISTINCT FROM wishlists.original_url
                            THEN wishlists.affiliate_url
                        ELSE COALESCE(EXCLUDED.affiliate_url, wishlists.affiliate_url)
                    END
                """,
                (
                    user_id,
                    product.get("id", ""),
                    product.get("title", ""),
                    product.get("brand", ""),
                    product.get("platform", ""),
                    product.get("category", ""),
                    product.get("original_price"),
                    product.get("price"),
                    product.get("discount"),
                    product.get("rating"),
                    product.get("reviews"),
                    product.get("image", ""),
                    product.get("original_url"),
                    product.get("affiliate_url"),
                ),
            )
            conn.commit()
        return True
    except Exception as exc:
        logger.error("Add to wishlist failed: %s", exc)
        return False
    finally:
        release_conn(conn)


def remove_from_wishlist(user_id: str, product_id: str) -> bool:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM wishlists WHERE user_id = %s AND product_id = %s",
                (user_id, product_id),
            )
            conn.commit()
        return True
    except Exception as exc:
        logger.error("Remove from wishlist failed: %s", exc)
        return False
    finally:
        release_conn(conn)


# ═══════════════════════════════════════════════════════════════
# SEARCH HISTORY
# ═══════════════════════════════════════════════════════════════

def get_search_history(user_id: str, limit: int = 20) -> List[dict]:
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, query, platform, category, brand, min_price,
                       max_price, min_discount, sort_by, created_at
                FROM search_history
                WHERE user_id = %s
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (user_id, limit),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as exc:
        logger.error("Get search history failed: %s", exc)
        return []
    finally:
        release_conn(conn)


def add_search_history(user_id: str, entry: dict) -> bool:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO search_history
                (user_id, query, platform, category, brand, min_price,
                 max_price, min_discount, sort_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    user_id,
                    entry.get("query", ""),
                    entry.get("platform") or None,
                    entry.get("category") or None,
                    entry.get("brand") or None,
                    entry.get("minPrice"),
                    entry.get("maxPrice"),
                    entry.get("minDiscount"),
                    entry.get("sortBy") or None,
                ),
            )
            # Bound per-user history in the same transaction so repeated
            # searches cannot grow the table without limit.
            cur.execute(
                """
                DELETE FROM search_history
                WHERE user_id = %s
                  AND id NOT IN (
                      SELECT id FROM search_history
                      WHERE user_id = %s
                      ORDER BY created_at DESC
                      LIMIT %s
                  )
                """,
                (user_id, user_id, MAX_HISTORY_PER_USER),
            )
            conn.commit()
        return True
    except Exception as exc:
        logger.error("Add search history failed: %s", exc)
        return False
    finally:
        release_conn(conn)


def clear_search_history(user_id: str) -> bool:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM search_history WHERE user_id = %s",
                (user_id,),
            )
            conn.commit()
        return True
    except Exception as exc:
        logger.error("Clear search history failed: %s", exc)
        return False
    finally:
        release_conn(conn)


# ═══════════════════════════════════════════════════════════════
# USERS (synced from Firebase Auth)
# ═══════════════════════════════════════════════════════════════

def sync_user(user_data: dict) -> bool:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (uid, email, display_name, photo_url, provider, updated_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (uid) DO UPDATE SET
                    email = EXCLUDED.email,
                    display_name = EXCLUDED.display_name,
                    photo_url = EXCLUDED.photo_url,
                    updated_at = NOW()
                """,
                (
                    user_data.get("uid"),
                    user_data.get("email"),
                    user_data.get("display_name"),
                    user_data.get("photo_url"),
                    user_data.get("provider", "firebase"),
                ),
            )
            conn.commit()
        return True
    except Exception as exc:
        logger.error("Sync user failed: %s", exc)
        return False
    finally:
        release_conn(conn)


def get_user(uid: str) -> Optional[dict]:
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT uid, email, display_name, photo_url, provider, created_at, updated_at FROM users WHERE uid = %s",
                (uid,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as exc:
        logger.error("Get user failed: %s", exc)
        return None
    finally:
        release_conn(conn)


# ═══════════════════════════════════════════════════════════════
# STALE FALLBACK (used when all live providers are unavailable)
# ═══════════════════════════════════════════════════════════════

def get_recent_results_for_query(
    query: str,
    limit: int = 20,
    max_age_hours: int = 72,
    *,
    platform: Optional[str] = None,
    category: Optional[str] = None,
    brand: Optional[str] = None,
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    min_discount: Optional[int] = None,
    min_rating: Optional[float] = None,
) -> List[dict]:
    """Return recent query results with filters applied before ``LIMIT``."""
    if not query or not query.strip():
        return []
    conn = None
    try:
        conn = get_conn()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT product_id AS id, title, brand, platform, category, description,
                       original_price, price, discount, rating, reviews, image,
                       original_url, affiliate_url, created_at
                FROM search_results
                WHERE LOWER(query) = LOWER(%s)
                  AND created_at >= NOW() - (%s * INTERVAL '1 hour')
                  AND (%s IS NULL OR LOWER(platform) = LOWER(%s))
                  AND (%s IS NULL OR LOWER(COALESCE(category, '')) LIKE '%%' || LOWER(%s) || '%%')
                  AND (%s IS NULL OR LOWER(COALESCE(brand, '')) LIKE '%%' || LOWER(%s) || '%%')
                  AND (%s IS NULL OR price >= %s)
                  AND (%s IS NULL OR price <= %s)
                  AND (%s IS NULL OR discount >= %s)
                  AND (%s IS NULL OR rating >= %s)
                ORDER BY created_at DESC, discount DESC NULLS LAST
                LIMIT %s
                """,
                (
                    query.strip(),
                    max_age_hours,
                    platform,
                    platform,
                    category,
                    category,
                    brand,
                    brand,
                    min_price,
                    min_price,
                    max_price,
                    max_price,
                    min_discount,
                    min_discount,
                    min_rating,
                    min_rating,
                    max(1, limit),
                ),
            )
            rows = cur.fetchall()
        return [dict(row) for row in rows]
    except Exception as exc:
        logger.error("Get recent results for query failed: %s", exc)
        return []
    finally:
        release_conn(conn)
