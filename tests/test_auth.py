from datetime import timedelta

from sqlalchemy import select

from app.core.security import hash_token
from app.db.types import utcnow
from app.models import EmailVerificationToken, PasswordResetToken, RefreshToken, User
from app.services.email_service import memory_outbox
from tests.helpers import (
    API,
    CLIENT_HEADERS,
    PASSWORD,
    auth_headers,
    login,
    register,
    register_and_verify,
    token_from_last_email,
)

COOKIE = "tripzy_refresh"


def use_refresh_cookie(client, value: str) -> None:
    """Replace the jar's refresh cookie with a specific (e.g. stolen) value."""
    client.cookies.clear()
    client.cookies.set(COOKIE, value, path="/api/v1/auth")


# --- Registration ---------------------------------------------------------


def test_register_creates_unverified_user_with_hashed_password(client, db):
    response = register(client, email="New.User@Example.com")
    assert response.status_code == 201
    assert response.json()["email"] == "new.user@example.com"

    user = db.scalar(select(User))
    assert user.email == "new.user@example.com"
    assert user.is_email_verified is False
    assert user.password_hash != PASSWORD
    assert user.password_hash.startswith("$argon2id$")
    assert PASSWORD not in response.text
    # Verification email sent, raw token not stored.
    assert len(memory_outbox) == 1 and "verify" in memory_outbox[0].subject.lower()
    raw = token_from_last_email("verify")
    stored = db.scalar(select(EmailVerificationToken))
    assert stored.token_hash == hash_token(raw) and stored.token_hash != raw


def test_register_duplicate_email_is_rejected_case_insensitively(client):
    assert register(client, email="dup@example.com").status_code == 201
    response = register(client, email="DUP@example.com")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_taken"


def test_register_validation_errors(client):
    response = client.post(
        f"{API}/auth/register",
        json={"full_name": "A", "email": "not-an-email", "password": "weak", "confirm_password": "weak"},
    )
    assert response.status_code == 422
    body = response.json()["error"]
    assert body["code"] == "validation_error"
    fields = {d["field"] for d in body["details"]}
    assert {"full_name", "email", "password"} <= fields


def test_register_password_mismatch(client):
    response = client.post(
        f"{API}/auth/register",
        json={"full_name": "Alex", "email": "a@example.com", "password": PASSWORD, "confirm_password": PASSWORD + "x"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["message"] == "Passwords do not match"


def test_register_rejects_unknown_fields(client):
    response = client.post(
        f"{API}/auth/register",
        json={"full_name": "Alex", "email": "a@example.com", "password": PASSWORD,
              "confirm_password": PASSWORD, "is_email_verified": True},
    )
    assert response.status_code == 422


# --- Email verification ----------------------------------------------------


def test_unverified_user_cannot_log_in(client):
    register(client)
    response = login(client)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "email_not_verified"
    assert COOKIE not in response.cookies


def test_verify_email_is_single_use(client, db):
    register(client)
    token = token_from_last_email("verify")
    first = client.post(f"{API}/auth/verify-email", json={"token": token})
    assert first.status_code == 200
    assert db.scalar(select(User)).is_email_verified is True
    second = client.post(f"{API}/auth/verify-email", json={"token": token})
    assert second.status_code == 400
    assert second.json()["error"]["code"] == "token_used"


def test_verify_email_expired_token(client, db):
    register(client)
    token = token_from_last_email("verify")
    record = db.scalar(select(EmailVerificationToken))
    record.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    response = client.post(f"{API}/auth/verify-email", json={"token": token})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "token_expired"
    db.expire_all()
    assert db.scalar(select(User)).is_email_verified is False


def test_verify_email_invalid_token(client):
    response = client.post(f"{API}/auth/verify-email", json={"token": "x" * 43})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_token"


def test_resend_verification_invalidates_previous_link(client):
    register(client)
    old_token = token_from_last_email("verify")
    response = client.post(f"{API}/auth/resend-verification", json={"email": "alex@example.com"})
    assert response.status_code == 202
    new_token = token_from_last_email("verify")
    assert new_token != old_token
    assert client.post(f"{API}/auth/verify-email", json={"token": old_token}).status_code == 400
    assert client.post(f"{API}/auth/verify-email", json={"token": new_token}).status_code == 200


def test_resend_verification_does_not_reveal_registration(client):
    register_and_verify(client)
    memory_outbox.clear()
    unknown = client.post(f"{API}/auth/resend-verification", json={"email": "nobody@example.com"})
    verified = client.post(f"{API}/auth/resend-verification", json={"email": "alex@example.com"})
    assert unknown.status_code == verified.status_code == 202
    assert unknown.json() == verified.json()
    assert memory_outbox == []


# --- Login ------------------------------------------------------------------


def test_login_success_sets_httponly_refresh_cookie(client):
    register_and_verify(client)
    response = login(client)
    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer" and body["access_token"]
    assert body["expires_in"] == 15 * 60
    assert body["user"]["email"] == "alex@example.com"
    assert "password_hash" not in response.text and "token_version" not in response.text
    set_cookie = response.headers["set-cookie"]
    assert f"{COOKIE}=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "Path=/api/v1/auth" in set_cookie
    assert "samesite=strict" in set_cookie.lower()
    # Without "Remember me" the cookie is a browser-session cookie.
    assert "Max-Age" not in set_cookie


def test_login_remember_me_sets_persistent_cookie(client, db):
    register_and_verify(client)
    response = login(client, remember_me=True)
    assert response.status_code == 200
    assert f"Max-Age={30 * 24 * 3600}" in response.headers["set-cookie"]
    token = db.scalar(select(RefreshToken))
    assert token.remember_me is True
    assert token.expires_at > utcnow() + timedelta(days=29)


def test_login_invalid_credentials_are_indistinguishable(client):
    register_and_verify(client)
    wrong_password = login(client, password="Wrong$Pass123")
    unknown_email = login(client, email="ghost@example.com")
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()
    assert wrong_password.json()["error"]["code"] == "invalid_credentials"


def test_login_is_case_insensitive_on_email(client):
    register_and_verify(client)
    assert login(client, email="ALEX@Example.COM").status_code == 200


def test_login_rate_limited(client):
    register_and_verify(client)
    responses = [login(client, password="Wrong$Pass123") for _ in range(11)]
    assert responses[-1].status_code == 429
    assert "Retry-After" in responses[-1].headers


def test_suspended_account_cannot_log_in(client, db):
    register_and_verify(client)
    user = db.scalar(select(User))
    user.status = "suspended"
    db.commit()
    response = login(client)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "account_inactive"


# --- Refresh -----------------------------------------------------------------


def test_refresh_rotates_token(client, db):
    register_and_verify(client)
    login(client)
    old_cookie = client.cookies.get(COOKIE)
    response = client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS)
    assert response.status_code == 200
    new_cookie = client.cookies.get(COOKIE)
    assert new_cookie and new_cookie != old_cookie
    assert client.get(f"{API}/users/me", headers=auth_headers(response.json()["access_token"])).status_code == 200
    old = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(old_cookie)))
    assert old.revoked_at is not None and old.replaced_by_id is not None


def test_refresh_requires_csrf_header(client):
    register_and_verify(client)
    login(client)
    response = client.post(f"{API}/auth/refresh")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_check_failed"


def test_refresh_without_cookie(client):
    response = client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "session_expired"


def test_refresh_token_reuse_revokes_family(client, db):
    register_and_verify(client)
    login(client)
    stolen = client.cookies.get(COOKIE)
    assert client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 200
    legit = client.cookies.get(COOKIE)

    # Push the rotation outside the grace window, then replay the old token.
    old = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(stolen)))
    old.rotated_at = utcnow() - timedelta(minutes=5)
    db.commit()
    use_refresh_cookie(client, stolen)
    replay = client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS)
    assert replay.status_code == 401

    # The legitimate token of the same family was revoked as well.
    use_refresh_cookie(client, legit)
    assert client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 401


def test_refresh_concurrent_reuse_within_grace_is_soft_error(client):
    register_and_verify(client)
    login(client)
    first = client.cookies.get(COOKIE)
    assert client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 200
    current = client.cookies.get(COOKIE)
    use_refresh_cookie(client, first)
    race = client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS)
    assert race.status_code == 401 and race.json()["error"]["code"] == "refresh_conflict"
    use_refresh_cookie(client, current)
    assert client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 200


def test_expired_refresh_token(client, db):
    register_and_verify(client)
    login(client)
    token = db.scalar(select(RefreshToken))
    token.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    response = client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS)
    assert response.status_code == 401
    assert 'tripzy_refresh=""' in response.headers.get("set-cookie", "")


# --- Logout -----------------------------------------------------------------


def test_logout_revokes_session_and_access_token(client, logged_in):
    access = logged_in["access_token"]
    response = client.post(f"{API}/auth/logout", headers=CLIENT_HEADERS)
    assert response.status_code == 200
    assert COOKIE not in client.cookies
    # Access tokens of the revoked session stop working immediately.
    me = client.get(f"{API}/users/me", headers=auth_headers(access))
    assert me.status_code == 401
    assert client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 401


def test_logout_is_idempotent(client):
    assert client.post(f"{API}/auth/logout", headers=CLIENT_HEADERS).status_code == 200


# --- Forgot / reset password ------------------------------------------------------


def test_forgot_password_does_not_reveal_registration(client):
    register_and_verify(client)
    memory_outbox.clear()
    known = client.post(f"{API}/auth/forgot-password", json={"email": "alex@example.com"})
    unknown = client.post(f"{API}/auth/forgot-password", json={"email": "ghost@example.com"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert len(memory_outbox) == 1 and memory_outbox[0].to == "alex@example.com"


def test_password_reset_flow(client, db, logged_in):
    client.post(f"{API}/auth/forgot-password", json={"email": "alex@example.com"})
    token = token_from_last_email("reset")
    assert db.scalar(select(PasswordResetToken)).token_hash == hash_token(token)

    new_password = "N3w$Password!"
    response = client.post(
        f"{API}/auth/reset-password",
        json={"token": token, "new_password": new_password, "confirm_password": new_password},
    )
    assert response.status_code == 200
    # All sessions revoked, old access token invalid, old password rejected.
    assert client.get(f"{API}/users/me", headers=auth_headers(logged_in["access_token"])).status_code == 401
    assert login(client).status_code == 401
    assert login(client, password=new_password).status_code == 200
    # Token is single-use.
    reuse = client.post(
        f"{API}/auth/reset-password",
        json={"token": token, "new_password": "An0ther$Pass", "confirm_password": "An0ther$Pass"},
    )
    assert reuse.status_code == 400
    assert reuse.json()["error"]["code"] == "invalid_or_expired_token"


def test_new_reset_request_invalidates_older_link(client):
    register_and_verify(client)
    client.post(f"{API}/auth/forgot-password", json={"email": "alex@example.com"})
    first = token_from_last_email("reset")
    client.post(f"{API}/auth/forgot-password", json={"email": "alex@example.com"})
    body = {"token": first, "new_password": "N3w$Password!", "confirm_password": "N3w$Password!"}
    assert client.post(f"{API}/auth/reset-password", json=body).status_code == 400


def test_expired_reset_token(client, db):
    register_and_verify(client)
    client.post(f"{API}/auth/forgot-password", json={"email": "alex@example.com"})
    token = token_from_last_email("reset")
    record = db.scalar(select(PasswordResetToken))
    record.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    body = {"token": token, "new_password": "N3w$Password!", "confirm_password": "N3w$Password!"}
    assert client.post(f"{API}/auth/reset-password", json=body).status_code == 400


def test_reset_password_enforces_policy(client):
    register_and_verify(client)
    client.post(f"{API}/auth/forgot-password", json={"email": "alex@example.com"})
    token = token_from_last_email("reset")
    body = {"token": token, "new_password": "password", "confirm_password": "password"}
    assert client.post(f"{API}/auth/reset-password", json=body).status_code == 422


# --- Misc ---------------------------------------------------------------------


def test_cors_preflight_allows_frontend_origin_only(client):
    ok = client.options(
        f"{API}/auth/refresh",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "x-tripzy-client"},
    )
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert ok.headers.get("access-control-allow-credentials") == "true"
    evil = client.options(
        f"{API}/auth/refresh",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in evil.headers


def test_security_headers_present(client):
    response = client.get(f"{API}/health")
    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"


def test_openapi_docs_available(client):
    assert client.get("/docs").status_code == 200
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/v1/auth/login" in paths and "/api/v1/users/me" in paths
