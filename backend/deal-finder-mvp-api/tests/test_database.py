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
                "affiliate_url": "https://amazon.in/dp/B0ABCDEFGH",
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
