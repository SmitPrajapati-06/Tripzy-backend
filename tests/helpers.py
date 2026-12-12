"""Shared test helpers (imported after conftest has configured the environment)."""

import re
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app.services.email_service import memory_outbox

API = "/api/v1"
CLIENT_HEADERS = {"X-Tripzy-Client": "web"}
PASSWORD = "Sup3r$ecret!"



def token_from_last_email(subject_contains: str | None = None, to: str | None = None) -> str:
    for mail in reversed(memory_outbox):
        if subject_contains and subject_contains.lower() not in mail.subject.lower():
            continue
        if to and mail.to != to:
            continue
        url = re.search(r"https?://\S+\?token=[\w\-]+", mail.text).group(0)
        return parse_qs(urlparse(url).query)["token"][0]
    raise AssertionError("No matching email in outbox")


def register(client: TestClient, email: str = "alex@example.com", name: str = "Alex Rivera", password: str = PASSWORD):
    return client.post(
        f"{API}/auth/register",
        json={"full_name": name, "email": email, "password": password, "confirm_password": password},
    )


def register_and_verify(client: TestClient, email: str = "alex@example.com", password: str = PASSWORD) -> None:
    assert register(client, email=email, password=password).status_code == 201
    token = token_from_last_email("verify", to=email)
    assert client.post(f"{API}/auth/verify-email", json={"token": token}).status_code == 200


def login(client: TestClient, email: str = "alex@example.com", password: str = PASSWORD, remember_me: bool = False):
    return client.post(f"{API}/auth/login", json={"email": email, "password": password, "remember_me": remember_me})


def auth_headers(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


def signup(client: TestClient, email: str, name: str = "Sam Taylor") -> dict[str, str]:
    """Register, verify and sign in a user; return Authorization headers."""
    register_and_verify(client, email=email)
    response = login(client, email=email)
    assert response.status_code == 200, response.text
    return auth_headers(response.json()["access_token"])
