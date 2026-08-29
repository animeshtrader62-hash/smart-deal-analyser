"""Server-side Firebase ID-token verification for user-scoped endpoints.

Design
------
The app supports two kinds of callers:

* Authenticated Firebase users, whose ``uid`` is a Firebase account id.
* Anonymous guests, whose id is an opaque ``guest_...`` value generated in the
  browser and never tied to a real account.

To close the cross-user (IDOR) hole without breaking the existing guest
experience, we require a verified Firebase ID token whenever the target id is a
real Firebase uid, and we require the token's uid to match the path id. Guest
ids are allowed without a token but can only ever address their own opaque id.

The Firebase web ``apiKey`` shipped in the frontend is public client
configuration. The private material used here is the Admin service account,
supplied only via environment/secret:

* ``FIREBASE_CREDENTIALS``            - the service-account JSON (inline), or
* ``GOOGLE_APPLICATION_CREDENTIALS``  - a path to the service-account JSON, or
* application default credentials on the platform.

If the Admin SDK is not installed or no credential is configured, token
verification is unavailable; requests that require verification are then
rejected with HTTP 503 rather than silently trusting the caller.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Optional

from fastapi import Header, HTTPException, Path

logger = logging.getLogger(__name__)

GUEST_PREFIX = "guest_"

_init_lock = threading.Lock()
_initialized = False
_admin_available = False
_auth_module = None


def _initialize() -> bool:
    """Initialize firebase-admin once. Returns True when verification works."""
    global _initialized, _admin_available, _auth_module
    if _initialized:
        return _admin_available

    with _init_lock:
        if _initialized:
            return _admin_available
        _initialized = True
        try:
            import firebase_admin
            from firebase_admin import auth as admin_auth
            from firebase_admin import credentials
        except Exception as exc:  # firebase-admin not installed
            logger.warning("firebase-admin unavailable; token verification disabled: %s", exc)
            _admin_available = False
            return False

        try:
            if not firebase_admin._apps:
                inline = os.getenv("FIREBASE_CREDENTIALS", "").strip()
                cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
                if inline:
                    cred = credentials.Certificate(json.loads(inline))
                    firebase_admin.initialize_app(cred)
                elif cred_path and os.path.isfile(cred_path):
                    cred = credentials.Certificate(cred_path)
                    firebase_admin.initialize_app(cred)
                else:
                    # Application default credentials (e.g. platform-provided).
                    firebase_admin.initialize_app()
            _auth_module = admin_auth
            _admin_available = True
            logger.info("Firebase Admin initialized; ID-token verification enabled")
        except Exception as exc:
            logger.warning("Firebase Admin initialization failed; verification disabled: %s", exc)
            _admin_available = False
        return _admin_available


def verification_available() -> bool:
    return _initialize()


def _is_guest(identifier: str) -> bool:
    return identifier.startswith(GUEST_PREFIX)


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


def _verify_token_uid(token: str) -> str:
    if not _initialize():
        # We cannot verify tokens, so we must not trust the caller.
        raise HTTPException(
            status_code=503,
            detail="Authentication is temporarily unavailable.",
        )
    try:
        decoded = _auth_module.verify_id_token(token)
    except Exception as exc:
        logger.info("ID token verification failed: %s", type(exc).__name__)
        raise HTTPException(status_code=401, detail="Invalid or expired authentication token.")
    uid = decoded.get("uid")
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication token missing uid.")
    return uid


def require_matching_user(
    user_id: str = Path(...),
    authorization: Optional[str] = Header(default=None),
) -> str:
    """FastAPI dependency enforcing ownership of ``user_id``.

    * Guest ids pass through (they are opaque and self-scoped).
    * Real Firebase ids require a valid Bearer token whose uid matches.
    """
    if _is_guest(user_id):
        return user_id

    token = _extract_bearer(authorization)
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Authorization: Bearer <Firebase ID token> is required.",
        )
    token_uid = _verify_token_uid(token)
    if token_uid != user_id:
        raise HTTPException(status_code=403, detail="Token does not match the requested user.")
    return user_id


def require_matching_uid(
    uid: str = Path(...),
    authorization: Optional[str] = Header(default=None),
) -> str:
    """Same as :func:`require_matching_user` for routes whose path param is ``uid``."""
    if _is_guest(uid):
        return uid
    token = _extract_bearer(authorization)
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Authorization: Bearer <Firebase ID token> is required.",
        )
    token_uid = _verify_token_uid(token)
    if token_uid != uid:
        raise HTTPException(status_code=403, detail="Token does not match the requested user.")
    return uid


def verified_uid_from_header(
    authorization: Optional[str] = Header(default=None),
) -> str:
    """Return the verified Firebase uid for ``/auth/sync``.

    User synchronization writes authenticated profile data, so an absent or
    malformed Bearer header must be rejected rather than allowing an arbitrary
    submitted uid. Guest callers do not use this endpoint.
    """
    token = _extract_bearer(authorization)
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Authorization: Bearer <Firebase ID token> is required.",
        )
    return _verify_token_uid(token)
