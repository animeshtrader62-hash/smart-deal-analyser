"""End-to-end auth enforcement on user-scoped routes via ASGI, DB mocked."""

import asyncio

import pytest
from fastapi.testclient import TestClient

import auth
import database as db
import main


@pytest.fixture()
def client(monkeypatch):
    # Stub all DB access so no PostgreSQL connection is needed.
    main.rate_limiter.requests.clear()
    monkeypatch.setattr(db, "get_wishlist", lambda uid: [])
    monkeypatch.setattr(db, "add_to_wishlist", lambda uid, product: True)
    monkeypatch.setattr(db, "remove_from_wishlist", lambda uid, pid: True)
    monkeypatch.setattr(db, "get_search_history", lambda uid, limit=20: [])
    monkeypatch.setattr(db, "add_search_history", lambda uid, entry: True)
    monkeypatch.setattr(db, "clear_search_history", lambda uid: True)
    monkeypatch.setattr(db, "get_user", lambda uid: {"uid": uid})
    monkeypatch.setattr(db, "sync_user", lambda data: True)
    return TestClient(main.app)


def test_guest_history_allowed_without_token(client):
    r = client.get("/history/guest_abc")
    assert r.status_code == 200
    assert r.json()["success"] is True


def test_guest_wishlist_allowed_without_token(client):
    r = client.get("/wishlist/guest_abc")
    assert r.status_code == 200


def test_real_user_wishlist_requires_token(client):
    r = client.get("/wishlist/realUid1")
    assert r.status_code == 401


def test_real_user_wishlist_forbidden_for_other_uid(client, monkeypatch):
    monkeypatch.setattr(auth, "_initialize", lambda: True)

    class _FakeAuthModule:
        @staticmethod
        def verify_id_token(token):
            return {"uid": "attacker"}

    monkeypatch.setattr(auth, "_auth_module", _FakeAuthModule)
    r = client.get("/wishlist/victimUid", headers={"Authorization": "Bearer x"})
    assert r.status_code == 403


def test_real_user_wishlist_allowed_for_matching_uid(client, monkeypatch):
    monkeypatch.setattr(auth, "_initialize", lambda: True)

    class _FakeAuthModule:
        @staticmethod
        def verify_id_token(token):
            return {"uid": "victimUid"}

    monkeypatch.setattr(auth, "_auth_module", _FakeAuthModule)
    r = client.get("/wishlist/victimUid", headers={"Authorization": "Bearer good"})
    assert r.status_code == 200
    assert r.json()["success"] is True


def test_auth_user_route_requires_matching_token(client, monkeypatch):
    monkeypatch.setattr(auth, "_initialize", lambda: True)

    class _FakeAuthModule:
        @staticmethod
        def verify_id_token(token):
            return {"uid": "someone"}

    monkeypatch.setattr(auth, "_auth_module", _FakeAuthModule)
    r = client.get("/auth/user/other", headers={"Authorization": "Bearer good"})
    assert r.status_code == 403


def _mock_verified_uid(monkeypatch, uid):
    monkeypatch.setattr(auth, "_initialize", lambda: True)

    class _FakeAuthModule:
        @staticmethod
        def verify_id_token(token):
            return {"uid": uid}

    monkeypatch.setattr(auth, "_auth_module", _FakeAuthModule)


USER_SCOPED_ROUTES = [
    ("GET", "/wishlist/victimUid", None),
    ("POST", "/wishlist/victimUid", {"product": {"id": "p1", "title": "Item"}}),
    ("DELETE", "/wishlist/victimUid/p1", None),
    ("GET", "/history/victimUid", None),
    ("POST", "/history/victimUid", {"query": "phone"}),
    ("DELETE", "/history/victimUid", None),
    ("GET", "/auth/user/victimUid", None),
]


@pytest.mark.parametrize(("method", "path", "payload"), USER_SCOPED_ROUTES)
def test_all_real_user_routes_require_token(client, method, path, payload):
    kwargs = {"json": payload} if payload is not None else {}
    response = client.request(method, path, **kwargs)
    assert response.status_code == 401


@pytest.mark.parametrize(("method", "path", "payload"), USER_SCOPED_ROUTES)
def test_all_real_user_routes_accept_matching_token(
    client, monkeypatch, method, path, payload
):
    _mock_verified_uid(monkeypatch, "victimUid")
    kwargs = {"json": payload} if payload is not None else {}
    response = client.request(
        method,
        path,
        headers={"Authorization": "Bearer valid-token"},
        **kwargs,
    )
    assert response.status_code == 200


def test_auth_sync_requires_token(client):
    response = client.post("/auth/sync", json={"uid": "victimUid"})
    assert response.status_code == 401


def test_auth_sync_rejects_other_users_token(client, monkeypatch):
    _mock_verified_uid(monkeypatch, "attackerUid")
    response = client.post(
        "/auth/sync",
        json={"uid": "victimUid"},
        headers={"Authorization": "Bearer valid-token"},
    )
    assert response.status_code == 403


def test_auth_sync_accepts_matching_token(client, monkeypatch):
    _mock_verified_uid(monkeypatch, "victimUid")
    response = client.post(
        "/auth/sync",
        json={"uid": "victimUid"},
        headers={"Authorization": "Bearer valid-token"},
    )
    assert response.status_code == 200
    assert response.json()["success"] is True
