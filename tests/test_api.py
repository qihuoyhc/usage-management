from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.parser import UsageEvent
from app.repository import AccountHealthResult


def usage_event(
    api_key: str,
    total: int,
    *,
    model: str,
    request_id: str,
    occurred_at: datetime,
) -> UsageEvent:
    return UsageEvent(
        api_key=api_key,
        request_id=request_id,
        model=model,
        input_tokens=total // 2,
        output_tokens=total - total // 2,
        total_tokens=total,
        occurred_at=occurred_at,
        ingested_at=occurred_at,
        raw_json='{"source":"test"}',
    )


def csrf_from(html: str) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match
    return match.group(1)


class FakeHealthChecker:
    def check_now(self):
        now = datetime.now(timezone.utc)
        return [
            AccountHealthResult(
                account_name="account-a",
                account_index=1,
                source="chatgpt",
                status="healthy",
                latency_ms=123,
                error_message=None,
                checked_at=now,
                raw_json="{}",
            )
        ]


@pytest.fixture
def app_settings(tmp_path):
    return Settings(
        CLIPROXY_MANAGEMENT_KEY="management-secret",
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="admin-secret",
        SESSION_SECRET="session-secret-with-at-least-32-characters",
        DATABASE_URL=f"sqlite:///{tmp_path / 'usage.db'}",
        CONSUMER_ENABLED=False,
        _env_file=None,
    )


@pytest.fixture
def anonymous_client(app_settings):
    with TestClient(create_app(app_settings)) as client:
        yield client


@pytest.fixture
def auth_client(app_settings):
    with TestClient(create_app(app_settings)) as client:
        client.post(
            "/login", data={"api_key": "admin-secret"}
        )
        client.csrf_token = csrf_from(client.get("/").text)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        repository = client.app.state.repository
        client.record_one = repository.record_event(
            usage_event(
                "sk-secret-alpha",
                120,
                model="gpt-x",
                request_id="req-1",
                occurred_at=now,
            )
        )
        repository.record_event(
            usage_event(
                "sk-secret-beta",
                30,
                model="gpt-y",
                request_id="req-2",
                occurred_at=now,
            )
        )
        client.key_one = 1
        client.key_two = 2
        yield client


def test_unauthenticated_api_returns_401(anonymous_client: TestClient):
    response = anonymous_client.get("/api/dashboard")

    assert response.status_code == 401
    assert response.json()["detail"] == "未登录"


def test_dashboard_returns_usage_and_consumer_state(auth_client: TestClient):
    response = auth_client.get("/api/dashboard")

    assert response.status_code == 200
    assert response.json()["current_month_tokens"] == 150
    assert response.json()["active_keys"] == 2
    assert response.json()["consumer"]["status"] == "starting"


def test_key_list_masks_values_and_detail_reveals_selected_key(auth_client: TestClient):
    listing = auth_client.get("/api/keys", params={"search": "alpha"})

    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["masked_key"] == "sk-se…lpha"
    assert "sk-secret-alpha" not in listing.text

    detail = auth_client.get(f"/api/keys/{auth_client.key_one}")
    assert detail.status_code == 200
    assert detail.json()["api_key"] == "sk-secret-alpha"


def test_update_quota_requires_csrf_and_recalculates_status(auth_client: TestClient):
    denied = auth_client.put(
        f"/api/keys/{auth_client.key_one}",
        json={"display_name": "研发组", "monthly_quota": 100},
    )
    assert denied.status_code == 403

    response = auth_client.put(
        f"/api/keys/{auth_client.key_one}",
        headers={"X-CSRF-Token": auth_client.csrf_token},
        json={"display_name": "研发组", "monthly_quota": 100},
    )

    assert response.status_code == 200
    assert response.json()["display_name"] == "研发组"
    assert response.json()["monthly_quota"] == 100
    assert response.json()["quota_reached"] is True


def test_update_quota_validates_input_and_missing_key(auth_client: TestClient):
    negative = auth_client.put(
        f"/api/keys/{auth_client.key_one}",
        headers={"X-CSRF-Token": auth_client.csrf_token},
        json={"monthly_quota": -1},
    )
    missing = auth_client.get("/api/keys/9999")

    assert negative.status_code == 422
    assert missing.status_code == 404


def test_records_filter_and_pagination(auth_client: TestClient):
    response = auth_client.get(
        "/api/records",
        params={
            "api_key_id": auth_client.key_one,
            "model": "gpt-x",
            "page": 1,
            "page_size": 20,
        },
    )

    body = response.json()
    assert response.status_code == 200
    assert body["page"] == 1
    assert body["page_size"] == 20
    assert body["total"] == 1
    assert body["items"][0]["request_id"] == "req-1"
    assert "raw_json" not in body["items"][0]


def test_record_detail_contains_raw_json(auth_client: TestClient):
    response = auth_client.get(f"/api/records/{auth_client.record_one}")

    assert response.status_code == 200
    assert response.json()["api_key"] == "sk-secret-alpha"
    assert "cached_input_tokens" in response.json()
    assert response.json()["raw_json"] == '{"source":"test"}'


def test_daily_and_monthly_reports(auth_client: TestClient):
    today = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    daily = auth_client.get(
        "/api/reports/daily", params={"start": today, "end": today}
    )
    monthly = auth_client.get(
        "/api/reports/monthly", params={"start": today, "end": today}
    )

    assert daily.status_code == 200
    assert daily.json()["items"][0]["requests"] == 2
    assert daily.json()["items"][0]["total_tokens"] == 150
    assert monthly.status_code == 200
    assert monthly.json()["items"][0]["total_tokens"] == 150


def test_api_validates_pagination_and_date_range(auth_client: TestClient):
    oversized = auth_client.get("/api/records", params={"page_size": 101})
    reversed_dates = auth_client.get(
        "/api/reports/daily", params={"start": "2026-07-02", "end": "2026-07-01"}
    )

    assert oversized.status_code == 422
    assert reversed_dates.status_code == 422


def test_api_key_user_can_only_access_own_records_and_reports(
    auth_client: TestClient,
):
    auth_client.cookies.clear()
    login = auth_client.post(
        "/login",
        data={"login_mode": "api_key", "api_key": "sk-secret-alpha"},
        follow_redirects=False,
    )
    assert login.status_code == 303

    keys = auth_client.get("/api/keys")
    records = auth_client.get("/api/records", params={"api_key_id": 2})
    other_record = auth_client.get("/api/records/2")
    today = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    daily = auth_client.get(
        "/api/reports/daily",
        params={"start": today, "end": today, "api_key_id": 2},
    )

    assert keys.status_code == 401
    assert records.status_code == 200
    assert records.json()["total"] == 1
    assert records.json()["items"][0]["request_id"] == "req-1"
    assert other_record.status_code == 403
    assert daily.status_code == 200
    assert daily.json()["items"][0]["total_tokens"] == 120


def test_api_key_user_aggregates_keys_bound_to_same_username(
    auth_client: TestClient,
):
    auth_client.app.state.repository.update_key(
        auth_client.key_one,
        display_name="研发组",
        monthly_quota=None,
        timezone=ZoneInfo("Asia/Shanghai"),
        now=datetime.now(timezone.utc),
    )
    auth_client.app.state.repository.update_key(
        auth_client.key_two,
        display_name="研发组",
        monthly_quota=None,
        timezone=ZoneInfo("Asia/Shanghai"),
        now=datetime.now(timezone.utc),
    )
    auth_client.cookies.clear()
    auth_client.post(
        "/login",
        data={"login_mode": "api_key", "api_key": "sk-secret-alpha"},
        follow_redirects=False,
    )

    records = auth_client.get("/api/records")

    assert records.status_code == 200
    assert records.json()["total"] == 2
    assert {item["request_id"] for item in records.json()["items"]} == {
        "req-1",
        "req-2",
    }


def test_analysis_endpoints_and_delete_permissions(auth_client: TestClient):
    today = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()

    models = auth_client.get(
        "/api/analysis/models", params={"start": today, "end": today}
    )
    daily_by_key = auth_client.get(
        "/api/analysis/daily-by-key", params={"start": today, "end": today}
    )
    anomalies = auth_client.get(
        "/api/analysis/anomalies",
        params={
            "start": today,
            "end": today,
            "min_tokens": 1,
            "single_request_threshold": 1,
        },
    )
    denied = auth_client.delete(f"/api/records/{auth_client.record_one}")
    deleted = auth_client.delete(
        f"/api/records/{auth_client.record_one}",
        headers={"X-CSRF-Token": auth_client.csrf_token},
    )

    assert models.status_code == 200
    assert models.json()["items"][0]["model"] == "gpt-x"
    assert daily_by_key.status_code == 200
    assert daily_by_key.json()["items"][0]["points"][0]["total_tokens"] == 120
    assert anomalies.status_code == 200
    assert anomalies.json()["total"] >= 1
    assert denied.status_code == 403
    assert deleted.status_code == 200
    assert auth_client.get(f"/api/records/{auth_client.record_one}").status_code == 404


def test_pricing_api_and_estimated_record_cost(auth_client: TestClient):
    response = auth_client.get("/api/pricing")
    records = auth_client.get("/api/records")

    assert response.status_code == 200
    assert response.json()["source_url"] == "https://developers.openai.com/api/docs/pricing"
    assert any(item["model"] == "gpt-5" for item in response.json()["items"])
    assert any(item["model"] == "gpt-image-2" for item in response.json()["items"])
    assert any(item["model"] == "kimi-k2-thinking" for item in response.json()["items"])
    assert records.status_code == 200
    assert "estimated_cost_usd" in records.json()["items"][0]
    assert "cached_input_tokens" in records.json()["items"][0]


def test_price_override_crud(auth_client: TestClient):
    denied = auth_client.put(
        "/api/pricing/overrides",
        json={"model": "kimi-k2", "input_per_million": "0.10", "output_per_million": "0.20"},
    )
    saved = auth_client.put(
        "/api/pricing/overrides",
        json={
            "model": "Kimi-K2",
            "input_per_million": "0.10",
            "output_per_million": "0.20",
            "cached_input_per_million": "0.05",
        },
        headers={"X-CSRF-Token": auth_client.csrf_token},
    )

    assert denied.status_code == 403
    assert saved.status_code == 200
    assert saved.json()["model"] == "kimi-k2"
    assert saved.json()["custom"] is True

    items = auth_client.get("/api/pricing").json()["items"]
    overridden = next(item for item in items if item["model"] == "kimi-k2")
    assert overridden["input_per_million"] == "0.10"
    assert overridden["custom"] is True

    deleted = auth_client.delete(
        "/api/pricing/overrides/kimi-k2",
        headers={"X-CSRF-Token": auth_client.csrf_token},
    )
    assert deleted.status_code == 200

    restored = next(
        item
        for item in auth_client.get("/api/pricing").json()["items"]
        if item["model"] == "kimi-k2"
    )
    assert restored["input_per_million"] == "0.60"
    assert restored["custom"] is False


def test_price_override_for_new_model(auth_client: TestClient):
    saved = auth_client.put(
        "/api/pricing/overrides",
        json={"model": "my-brand-model", "input_per_million": "1.5", "output_per_million": "3"},
        headers={"X-CSRF-Token": auth_client.csrf_token},
    )
    assert saved.status_code == 200
    assert saved.json()["source"] == "自定义"
    assert saved.json()["cached_input_per_million"] is None

    deleted = auth_client.delete(
        "/api/pricing/overrides/my-brand-model",
        headers={"X-CSRF-Token": auth_client.csrf_token},
    )
    assert deleted.status_code == 200
    missing = auth_client.delete(
        "/api/pricing/overrides/my-brand-model",
        headers={"X-CSRF-Token": auth_client.csrf_token},
    )
    assert missing.status_code == 404


def test_delete_key_requires_admin_and_csrf(auth_client: TestClient):
    denied = auth_client.delete(f"/api/keys/{auth_client.key_two}")
    deleted = auth_client.delete(
        f"/api/keys/{auth_client.key_two}",
        headers={"X-CSRF-Token": auth_client.csrf_token},
    )

    assert denied.status_code == 403
    assert deleted.status_code == 200
    assert auth_client.get(f"/api/keys/{auth_client.key_two}").status_code == 404


def test_api_key_user_cannot_delete_or_view_global_analysis(auth_client: TestClient):
    auth_client.cookies.clear()
    auth_client.post(
        "/login",
        data={"login_mode": "api_key", "api_key": "sk-secret-alpha"},
        follow_redirects=False,
    )
    today = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()

    delete_record = auth_client.delete(f"/api/records/{auth_client.record_one}")
    delete_key = auth_client.delete(f"/api/keys/{auth_client.key_one}")
    models = auth_client.get(
        "/api/analysis/models",
        params={"start": today, "end": today, "api_key_id": auth_client.key_two},
    )
    daily_by_key = auth_client.get(
        "/api/analysis/daily-by-key", params={"start": today, "end": today}
    )

    assert delete_record.status_code == 401
    assert delete_key.status_code == 401
    assert daily_by_key.status_code == 401
    assert models.status_code == 200
    assert models.json()["total"] == 1
    assert models.json()["items"][0]["total_tokens"] == 120


def test_account_health_check_and_history_require_admin(
    auth_client: TestClient,
):
    auth_client.app.state.account_health_checker = FakeHealthChecker()

    denied = auth_client.post("/api/accounts/health/check-now")
    checked = auth_client.post(
        "/api/accounts/health/check-now",
        headers={"X-CSRF-Token": auth_client.csrf_token},
    )
    listing = auth_client.get("/api/accounts/health")
    history = auth_client.get("/api/accounts/health/history")

    assert denied.status_code == 403
    assert checked.status_code == 200
    assert checked.json()["items"][0]["account_name"] == "account-a"
    assert listing.status_code == 200
    assert history.status_code == 200

    auth_client.cookies.clear()
    auth_client.post(
        "/login",
        data={"login_mode": "api_key", "api_key": "sk-secret-alpha"},
        follow_redirects=False,
    )
    assert auth_client.get("/api/accounts/health").status_code == 401
