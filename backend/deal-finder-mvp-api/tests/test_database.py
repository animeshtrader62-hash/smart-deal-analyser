"""Database search-path safety tests without a PostgreSQL connection."""

import database


def test_save_search_results_contains_connection_acquisition_failure(monkeypatch):
    monkeypatch.setattr(database, "get_conn", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert database.save_search_results("phone", [{"title": "Phone", "platform": "Amazon"}]) == 0


def test_recent_results_contains_connection_acquisition_failure(monkeypatch):
    monkeypatch.setattr(database, "get_conn", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert database.get_recent_results_for_query("phone") == []


class Cursor:
    def __init__(self):
        self.statement = ""
        self.params = ()
        self.statements = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, statement, params):
        self.statement = statement
        self.params = params
        self.statements.append((statement, params))

    def fetchall(self):
        return []


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False

    def cursor(self, **kwargs):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def test_stale_filters_are_applied_in_sql_before_limit(monkeypatch):
    cursor = Cursor()
    connection = Connection(cursor)
    monkeypatch.setattr(database, "get_conn", lambda: connection)
    monkeypatch.setattr(database, "release_conn", lambda conn: None)
    result = database.get_recent_results_for_query(
        "phone",
        limit=7,
        platform="Amazon",
        category="Electronics",
        brand="Acme",
        min_price=100,
        max_price=1000,
        min_discount=10,
        min_rating=4,
    )
    assert result == []
    normalized_sql = " ".join(cursor.statement.split())
    assert normalized_sql.index("LOWER(platform)") < normalized_sql.index("LIMIT %s")
    assert normalized_sql.index("price >= %s") < normalized_sql.index("LIMIT %s")
    assert "product_id AS id" in normalized_sql
    assert "original_url" in normalized_sql
    assert "LOWER(COALESCE(category, '')) LIKE" in normalized_sql
    assert cursor.params[-1] == 7


def test_save_uses_canonical_id_and_atomic_upsert(monkeypatch):
    cursor = Cursor()
    connection = Connection(cursor)
    monkeypatch.setattr(database, "get_conn", lambda: connection)
    monkeypatch.setattr(database, "release_conn", lambda conn: None)
    saved = database.save_search_results(
        "phone",
        [
            {
                "id": "rapidapi-stable-id",
                "title": "Phone",
                "platform": "Amazon",
                "original_url": "https://www.amazon.in/dp/B0ABCDEFGH",
                "affiliate_url": "https://amzn.to/example",
                "original_price": None,
                "discount": None,
            }
        ],
    )
    insert_statement, insert_params = next(
        (statement, params)
        for statement, params in cursor.statements
        if "INSERT INTO search_results" in statement
    )
    assert saved == 1
    assert insert_params[0] == "rapidapi-stable-id"
    assert insert_params[-2] == "https://www.amazon.in/dp/B0ABCDEFGH"
    assert insert_params[-1] == "https://amzn.to/example"
    assert "original_url" in insert_statement
    assert "ON CONFLICT (LOWER(query), product_id) DO UPDATE" in insert_statement
    assert "DELETE FROM search_results\n                    WHERE LOWER(query)" not in insert_statement
    assert connection.committed is True


def test_add_search_history_bounds_rows_per_user(monkeypatch):
    cursor = Cursor()
    connection = Connection(cursor)
    monkeypatch.setattr(database, "get_conn", lambda: connection)
    monkeypatch.setattr(database, "release_conn", lambda conn: None)
    ok = database.add_search_history("guest_abc", {"query": "iphone 15"})
    assert ok is True
    insert_statement, insert_params = next(
        (statement, params)
        for statement, params in cursor.statements
        if "INSERT INTO search_history" in statement
    )
    assert insert_params[0] == "guest_abc"
    prune_statement, prune_params = next(
        (statement, params)
        for statement, params in cursor.statements
        if "DELETE FROM search_history" in statement
    )
    normalized_prune = " ".join(prune_statement.split())
    assert "id NOT IN" in normalized_prune
    assert "ORDER BY created_at DESC" in normalized_prune
    assert prune_params == ("guest_abc", "guest_abc", database.MAX_HISTORY_PER_USER)
    assert connection.committed is True


def test_history_persists_price_discount_store_and_sort_filters(monkeypatch):
    cursor = Cursor()
    connection = Connection(cursor)
    monkeypatch.setattr(database, "get_conn", lambda: connection)
    monkeypatch.setattr(database, "release_conn", lambda conn: None)

    assert database.add_search_history(
        "guest_filters",
        {
            "query": "laptop",
            "platform": "Amazon",
            "category": "Laptops",
            "brand": "Lenovo",
            "minPrice": 1000,
            "maxPrice": 50000,
            "minDiscount": 0,
            "sortBy": "price_asc",
        },
    )
    statement, params = next(
        (statement, params)
        for statement, params in cursor.statements
        if "INSERT INTO search_history" in statement
    )
    assert "min_price" in statement and "max_price" in statement and "sort_by" in statement
    assert params == (
        "guest_filters",
        "laptop",
        "Amazon",
        "Laptops",
        "Lenovo",
        1000,
        50000,
        0,
        "price_asc",
    )


def test_wishlist_persists_original_and_affiliate_urls(monkeypatch):
    cursor = Cursor()
    connection = Connection(cursor)
    monkeypatch.setattr(database, "get_conn", lambda: connection)
    monkeypatch.setattr(database, "release_conn", lambda conn: None)

    assert database.add_to_wishlist(
        "guest_urls",
        {
            "id": "p1",
            "title": "Phone",
            "original_url": "https://www.flipkart.com/item?pid=P1",
            "affiliate_url": "https://fktr.in/example",
        },
    )
    statement, params = next(
        (statement, params)
        for statement, params in cursor.statements
        if "INSERT INTO wishlists" in statement
    )
    assert "original_url" in statement
    assert params[-2:] == (
        "https://www.flipkart.com/item?pid=P1",
        "https://fktr.in/example",
    )


def test_url_upserts_preserve_verified_redirect_from_source_fallback(monkeypatch):
    direct_url = "https://www.flipkart.com/item?pid=P-FALLBACK"
    search_cursor = Cursor()
    search_connection = Connection(search_cursor)
    monkeypatch.setattr(database, "get_conn", lambda: search_connection)
    monkeypatch.setattr(database, "release_conn", lambda conn: None)

    assert database.save_search_results(
        "phone",
        [
            {
                "id": "p-fallback",
                "title": "Phone",
                "platform": "Flipkart",
                "original_url": direct_url,
                # Production represents an EarnKaro miss with the same direct
                # URL in both fields for rollback compatibility.
                "affiliate_url": direct_url,
            }
        ],
    ) == 1
    search_statement = next(
        statement
        for statement, _ in search_cursor.statements
        if "INSERT INTO search_results" in statement
    )
    normalized_search = " ".join(search_statement.split())
    assert (
        "original_url = COALESCE(EXCLUDED.original_url, search_results.original_url)"
        in normalized_search
    )
    assert (
        "WHEN EXCLUDED.affiliate_url IS NOT NULL AND EXCLUDED.affiliate_url IS DISTINCT FROM EXCLUDED.original_url THEN EXCLUDED.affiliate_url"
        in normalized_search
    )
    assert (
        "WHEN search_results.affiliate_url IS NOT NULL AND search_results.affiliate_url IS DISTINCT FROM search_results.original_url THEN search_results.affiliate_url"
        in normalized_search
    )
    assert (
        "ELSE COALESCE(EXCLUDED.affiliate_url, search_results.affiliate_url)"
        in normalized_search
    )

    wishlist_cursor = Cursor()
    wishlist_connection = Connection(wishlist_cursor)
    monkeypatch.setattr(database, "get_conn", lambda: wishlist_connection)
    assert database.add_to_wishlist(
        "guest_fallback",
        {
            "id": "p-fallback",
            "title": "Phone",
            "original_url": direct_url,
            "affiliate_url": direct_url,
        },
    )
    wishlist_statement = next(
        statement
        for statement, _ in wishlist_cursor.statements
        if "INSERT INTO wishlists" in statement
    )
    normalized_wishlist = " ".join(wishlist_statement.split())
    assert (
        "original_url = COALESCE(EXCLUDED.original_url, wishlists.original_url)"
        in normalized_wishlist
    )
    assert (
        "WHEN EXCLUDED.affiliate_url IS NOT NULL AND EXCLUDED.affiliate_url IS DISTINCT FROM EXCLUDED.original_url THEN EXCLUDED.affiliate_url"
        in normalized_wishlist
    )
    assert (
        "WHEN wishlists.affiliate_url IS NOT NULL AND wishlists.affiliate_url IS DISTINCT FROM wishlists.original_url THEN wishlists.affiliate_url"
        in normalized_wishlist
    )
    assert (
        "ELSE COALESCE(EXCLUDED.affiliate_url, wishlists.affiliate_url)"
        in normalized_wishlist
    )
