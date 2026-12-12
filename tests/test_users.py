from datetime import timedelta

import jwt
from sqlalchemy import select

from app.db.types import utcnow
from app.models import User
from tests.helpers import API, CLIENT_HEADERS, PASSWORD, auth_headers, login, token_from_last_email

COOKIE = "tripzy_refresh"


# --- Unauthorized access ------------------------------------------------------------


def test_me_requires_authentication(client):
    response = client.get(f"{API}/users/me")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "not_authenticated"
    assert response.headers["www-authenticate"] == "Bearer"


def test_me_rejects_garbage_token(client):
    response = client.get(f"{API}/users/me", headers=auth_headers("not.a.jwt"))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"


def test_me_rejects_forged_token(client, logged_in):
    claims = jwt.decode(logged_in["access_token"], options={"verify_signature": False})
    forged = jwt.encode(claims, "attacker-secret-attacker-secret-1234567890", algorithm="HS256")
    assert client.get(f"{API}/users/me", headers=auth_headers(forged)).status_code == 401


def test_me_rejects_alg_none_token(client, logged_in):
    claims = jwt.decode(logged_in["access_token"], options={"verify_signature": False})
    unsigned = jwt.encode(claims, None, algorithm="none")
    assert client.get(f"{API}/users/me", headers=auth_headers(unsigned)).status_code == 401


def test_me_rejects_expired_token(client, logged_in):
    claims = jwt.decode(logged_in["access_token"], options={"verify_signature": False})
    claims["exp"] = int((utcnow() - timedelta(minutes=1)).timestamp())
    expired = jwt.encode(claims, "test-secret-key-that-is-long-enough-1234567890", algorithm="HS256")
    response = client.get(f"{API}/users/me", headers=auth_headers(expired))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_expired"


def test_unverified_user_token_is_rejected(client, db, logged_in):
    user = db.scalar(select(User))
    user.is_email_verified = False
    db.commit()
    response = client.get(f"{API}/users/me", headers=auth_headers(logged_in["access_token"]))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "email_not_verified"


def test_profile_endpoints_reject_anonymous(client):
    assert client.patch(f"{API}/users/me", json={"full_name": "X Y"}).status_code == 401
    assert client.post(f"{API}/users/me/change-password", json={}).status_code == 401
    assert client.post(f"{API}/users/me/email-change", json={}).status_code == 401


# --- Profile ------------------------------------------------------------------------


def test_get_me(client, logged_in):
    response = client.get(f"{API}/users/me", headers=auth_headers(logged_in["access_token"]))
    assert response.status_code == 200
    body = response.json()
    assert body["full_name"] == "Alex Rivera"
    assert body["is_email_verified"] is True
    assert body["status"] == "active"
    assert body["avatar_id"] is None
    assert "created_at" in body
    assert "password_hash" not in body


def test_update_name_and_avatar(client, logged_in):
    headers = auth_headers(logged_in["access_token"])
    response = client.patch(f"{API}/users/me", json={"full_name": "  Alex   R.  ", "avatar_id": "avatar-07"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["full_name"] == "Alex R."
    assert response.json()["avatar_id"] == "avatar-07"
    # Change the avatar later.
    response = client.patch(f"{API}/users/me", json={"avatar_id": "avatar-25"}, headers=headers)
    assert response.json()["avatar_id"] == "avatar-25"
    assert response.json()["full_name"] == "Alex R."


def test_update_rejects_unknown_avatar_and_bad_name(client, logged_in):
    headers = auth_headers(logged_in["access_token"])
    assert client.patch(f"{API}/users/me", json={"avatar_id": "avatar-99"}, headers=headers).status_code == 422
    assert client.patch(f"{API}/users/me", json={"full_name": "1"}, headers=headers).status_code == 422
    assert client.patch(f"{API}/users/me", json={}, headers=headers).status_code == 422
    # Email and protected fields cannot be changed through this endpoint.
    assert client.patch(f"{API}/users/me", json={"email": "x@example.com"}, headers=headers).status_code == 422
    assert client.patch(f"{API}/users/me", json={"status": "active"}, headers=headers).status_code == 422


# --- Change password ----------------------------------------------------------------------


def test_change_password(client, logged_in):
    old_access = logged_in["access_token"]
    new_password = "Fr3sh$Password"
    response = client.post(
        f"{API}/users/me/change-password",
        json={"current_password": PASSWORD, "new_password": new_password, "confirm_password": new_password},
        headers=auth_headers(old_access),
    )
    assert response.status_code == 200
    new_access = response.json()["access_token"]
    # Old access token is invalidated; the fresh one works; refresh cookie still works.
    assert client.get(f"{API}/users/me", headers=auth_headers(old_access)).status_code == 401
    assert client.get(f"{API}/users/me", headers=auth_headers(new_access)).status_code == 200
    assert client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 200
    assert login(client).status_code == 401
    assert login(client, password=new_password).status_code == 200


def test_change_password_signs_out_other_devices(client, logged_in):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as other_device:
        assert login(other_device).status_code == 200
        new_password = "Fr3sh$Password"
        client.post(
            f"{API}/users/me/change-password",
            json={"current_password": PASSWORD, "new_password": new_password, "confirm_password": new_password},
            headers=auth_headers(logged_in["access_token"]),
        )
        assert other_device.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 401


def test_change_password_wrong_current(client, logged_in):
    response = client.post(
        f"{API}/users/me/change-password",
        json={"current_password": "Wrong$123abc", "new_password": "Fr3sh$Password", "confirm_password": "Fr3sh$Password"},
        headers=auth_headers(logged_in["access_token"]),
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_current_password"


def test_change_password_validation(client, logged_in):
    headers = auth_headers(logged_in["access_token"])
    weak = client.post(
        f"{API}/users/me/change-password",
        json={"current_password": PASSWORD, "new_password": "short", "confirm_password": "short"},
        headers=headers,
    )
    assert weak.status_code == 422
    same = client.post(
        f"{API}/users/me/change-password",
        json={"current_password": PASSWORD, "new_password": PASSWORD, "confirm_password": PASSWORD},
        headers=headers,
    )
    assert same.status_code == 422


# --- Email change (requires verification) -----------------------------------------------------


def test_email_change_requires_verification(client, db, logged_in):
    headers = auth_headers(logged_in["access_token"])
    response = client.post(
        f"{API}/users/me/email-change",
        json={"new_email": "Alex.New@Example.com", "current_password": PASSWORD},
        headers=headers,
    )
    assert response.status_code == 202
    assert response.json()["pending_email"] == "alex.new@example.com"
    # Not changed until the link is opened.
    assert client.get(f"{API}/users/me", headers=headers).json()["email"] == "alex@example.com"

    token = token_from_last_email("new tripzy email", to="alex.new@example.com")
    verify = client.post(f"{API}/auth/verify-email", json={"token": token})
    assert verify.status_code == 200 and verify.json()["email_changed"] is True
    assert client.get(f"{API}/users/me", headers=headers).json()["email"] == "alex.new@example.com"
    assert login(client, email="alex.new@example.com").status_code == 200
    assert login(client, email="alex@example.com").status_code == 401


def test_email_change_rejects_taken_email_and_wrong_password(client, logged_in):
    from tests.helpers import register

    register(client, email="taken@example.com")
    headers = auth_headers(logged_in["access_token"])
    taken = client.post(
        f"{API}/users/me/email-change",
        json={"new_email": "taken@example.com", "current_password": PASSWORD},
        headers=headers,
    )
    assert taken.status_code == 409
    wrong = client.post(
        f"{API}/users/me/email-change",
        json={"new_email": "free@example.com", "current_password": "Wrong$123abc"},
        headers=headers,
    )
    assert wrong.status_code == 400
