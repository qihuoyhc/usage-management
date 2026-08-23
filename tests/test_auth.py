from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.parser import UsageEvent


def extract_csrf(html: str) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match is not None
    return match.group(1)


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        CLIPROXY_MANAGEMENT_KEY="management-secret",
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="admin-secret",
        SESSION_SECRET="session-secret-with-at-least-32-characters",
        DATABASE_URL=f"sqlite:///{tmp_path / 'usage.db'}",
        CONSUMER_ENABLED=False,
        _env_file=None,
    )
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def login(client: TestClient):
    return client.post(
        "/login",
        data={"api_key": "admin-secret"},
        follow_redirects=False,
    )


def add_api_key_user(client: TestClient, api_key: str = "sk-user-login") -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    client.app.state.repository.record_event(
        UsageEvent(
            api_key=api_key,
            request_id="login-request",
            model="gpt-x",
            input_tokens=40,
            output_tokens=60,
            total_tokens=100,
            occurred_at=now,
            ingested_at=now,
            raw_json="{}",
        )
    )


def test_protected_page_redirects_to_login(client: TestClient):
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_login_sets_session_and_logout_clears_it(client: TestClient):
    response = login(client)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    page = client.get("/")
    assert page.status_code == 200
    assert "用量概览" in page.text
    csrf = extract_csrf(page.text)
    logout = client.post(
        "/logout", data={"csrf_token": csrf}, follow_redirects=False
    )
    assert logout.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 303


def test_invalid_login_uses_generic_message(client: TestClient):
    response = client.post(
        "/login", data={"api_key": "sk-not-found"}
    )

    assert response.status_code == 401
    assert "API Key 或姓名首字母无效" in response.text
    assert 'name="api_key"' in response.text
    assert 'name="username"' not in response.text
    assert "admin-secret" not in response.text


def test_api_key_login_uses_post_body_and_opens_personal_dashboard(
    client: TestClient,
):
    add_api_key_user(client)

    response = client.post(
        "/login",
        data={"api_key": "sk-user-login"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "我的用量" in dashboard.text
    assert "100" in dashboard.text
    assert "sk-user-login" not in dashboard.text
    assert "sk-user-login" not in response.headers.get("location", "")


def test_api_key_login_accepts_unique_name_initials(client: TestClient):
    add_api_key_user(client, api_key="sk-user-cy")

    response = client.post(
        "/login",
        data={"api_key": "CY"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert client.get("/").status_code == 200


def test_invalid_api_key_login_is_rejected(client: TestClient):
    response = client.post(
        "/login",
        data={"api_key": "sk-not-found"},
    )

    assert response.status_code == 401
    assert "API Key 或姓名首字母无效" in response.text


def test_logout_rejects_missing_or_wrong_csrf(client: TestClient):
    login(client)

    assert client.post("/logout", data={}).status_code == 403
    assert client.post("/logout", data={"csrf_token": "wrong"}).status_code == 403


def test_healthz_needs_no_login_and_reports_database(client: TestClient):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["database"] == "ok"
    assert response.json()["consumer"]["status"] == "starting"


def test_session_cookie_has_security_flags(client: TestClient):
    response = login(client)
    cookie = response.headers["set-cookie"].lower()

    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "max-age=28800" in cookie


def test_authenticated_page_contains_csrf_but_not_password(client: TestClient):
    login(client)
    response = client.get("/")

    assert 'meta name="csrf-token"' in response.text
    assert "admin-secret" not in response.text
    assert "management-secret" not in response.text

