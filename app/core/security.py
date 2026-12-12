"""Cryptographic primitives: password hashing, JWT access tokens and opaque tokens."""

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import get_settings

# Argon2id with the library's RFC 9106 "low memory" defaults.
_password_hasher = PasswordHasher()

# Used to equalise timing when a login email does not exist.
_DUMMY_HASH = _password_hasher.hash("tripzy-timing-equaliser")

ACCESS_TOKEN_TYPE = "access"


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    try:
        return _password_hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def burn_password_check(password: str) -> None:
    """Spend the same time as a real verification (unknown-email logins)."""
    verify_password(password, _DUMMY_HASH)


# --- Opaque tokens (refresh, verification, reset) ---------------------------


def generate_opaque_token() -> str:
    """256 bits of randomness, URL-safe."""
    return secrets.token_urlsafe(32)


def hash_token(raw_token: str) -> str:
    """SHA-256 digest of an opaque token. The tokens are high-entropy random
    values, so a fast unsalted hash is appropriate (no brute-force risk)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# --- JWT access tokens ------------------------------------------------------


class InvalidAccessToken(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def create_access_token(*, user_id: uuid.UUID, token_version: int, session_id: uuid.UUID) -> tuple[str, int]:
    """Return ``(token, expires_in_seconds)``."""
    settings = get_settings()
    now = datetime.now(UTC)
    lifetime = timedelta(minutes=settings.access_token_expire_minutes)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "type": ACCESS_TOKEN_TYPE,
        "ver": token_version,
        "sid": str(session_id),
        "iss": settings.jwt_issuer,
        "iat": now,
        "nbf": now,
        "exp": now + lifetime,
        "jti": uuid.uuid4().hex,
    }
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return token, int(lifetime.total_seconds())


def decode_access_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],  # never accept "none" or other algs
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "type", "ver", "sid"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise InvalidAccessToken("token_expired") from exc
    except jwt.PyJWTError as exc:
        raise InvalidAccessToken("invalid_token") from exc
    if payload.get("type") != ACCESS_TOKEN_TYPE:
        raise InvalidAccessToken("invalid_token")
    return payload
