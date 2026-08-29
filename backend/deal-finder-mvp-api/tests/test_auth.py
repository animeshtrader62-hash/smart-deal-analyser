"""Auth dependency tests. No real Firebase or network access occurs here."""

import pytest
from fastapi import HTTPException

import auth


def test_guest_user_passes_without_token():
    assert auth.require_matching_user(user_id="guest_abc123", authorization=None) == "guest_abc123"


def test_guest_uid_passes_without_token():
    assert auth.require_matching_uid(uid="guest_xyz", authorization=None) == "guest_xyz"


def test_real_user_without_token_is_rejected():
    with pytest.raises(HTTPException) as exc:
        auth.require_matching_user(user_id="firebaseUid123", authorization=None)
    assert exc.value.status_code == 401


def test_real_user_with_malformed_header_is_rejected():
    with pytest.raises(HTTPException) as exc:
        auth.require_matching_user(user_id="firebaseUid123", authorization="Token abc")
    assert exc.value.status_code == 401


def test_verification_unavailable_returns_503(monkeypatch):
    # Simulate firebase-admin present but verification not initialized.
    monkeypatch.setattr(auth, "_initialize", lambda: False)
    with pytest.raises(HTTPException) as exc:
        auth.require_matching_user(user_id="firebaseUid123", authorization="Bearer sometoken")
    assert exc.value.status_code == 503


def test_valid_token_matching_uid_is_allowed(monkeypatch):
    monkeypatch.setattr(auth, "_initialize", lambda: True)

    class _FakeAuthModule:
        @staticmethod
        def verify_id_token(token):
            assert token == "good-token"
            return {"uid": "firebaseUid123"}

    monkeypatch.setattr(auth, "_auth_module", _FakeAuthModule)
    assert (
        auth.require_matching_user(user_id="firebaseUid123", authorization="Bearer good-token")
        == "firebaseUid123"
    )


def test_valid_token_wrong_uid_is_forbidden(monkeypatch):
    monkeypatch.setattr(auth, "_initialize", lambda: True)

    class _FakeAuthModule:
        @staticmethod
        def verify_id_token(token):
            return {"uid": "someoneElse"}

    monkeypatch.setattr(auth, "_auth_module", _FakeAuthModule)
    with pytest.raises(HTTPException) as exc:
        auth.require_matching_user(user_id="firebaseUid123", authorization="Bearer good-token")
    assert exc.value.status_code == 403


def test_invalid_token_is_rejected(monkeypatch):
    monkeypatch.setattr(auth, "_initialize", lambda: True)

    class _FakeAuthModule:
        @staticmethod
        def verify_id_token(token):
            raise ValueError("bad token")

    monkeypatch.setattr(auth, "_auth_module", _FakeAuthModule)
    with pytest.raises(HTTPException) as exc:
        auth.require_matching_user(user_id="firebaseUid123", authorization="Bearer bad")
    assert exc.value.status_code == 401


def test_verified_uid_from_header_requires_token():
    with pytest.raises(HTTPException) as exc:
        auth.verified_uid_from_header(authorization=None)
    assert exc.value.status_code == 401
