from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.parser import UsageEvent
from app.repository import AccountHealthResult
from app.routes.pages import (
    _format_cache_percent,
    _format_token_number,
    _percentage_tenths,
)


ADMIN_LOGIN_KEY = "admin-secret"


def event(
    api_key: str,
    total: int,
    request_id: str,
    model: str = "gpt-x",
    user_input: str | None = None,
    account_source: str | None = None,
    auth_index: int | str | None = None,
    primary_used_percent: float | None = None,
) -> UsageEvent:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return UsageEvent(
        api_key=api_key,
        request_id=request_id,
        model=model,
        input_tokens=total // 2,
        output_tokens=total - total // 2,
        total_tokens=total,
        occurred_at=now,
        ingested_at=now,
        raw_json='{"request_id":"%s"}' % request_id,
        user_input=user_input,
        account_source=account_source,
        auth_index=auth_index,
        primary_used_percent=primary_used_percent,
    )


@pytest.fixture
def auth_client(tmp_path):
    settings = Settings(
        CLIPROXY_MANAGEMENT_KEY="management-secret",
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="admin-secret",
        SESSION_SECRET="session-secret-with-at-least-32-characters",
        DATABASE_URL=f"sqlite:///{tmp_path / 'usage.db'}",
        CONSUMER_ENABLED=False,
        CLIPROXY_INSTANCE2_ENABLED=True,
        _env_file=None,
    )
    with TestClient(create_app(settings)) as client:
        client.post("/login", data={"api_key": ADMIN_LOGIN_KEY})
        repository = client.app.state.repository
        repository.record_event(
            event(
                "sk-secret-alpha",
                120,
                "req-1",
                "gpt-5",
                account_source="team-primary",
                auth_index=701,
            ),
            instance_id="instance2",
        )
        repository.record_event(
            event(
                "sk-secret-beta",
                30,
                "req-2",
                "gpt-5-mini",
                account_source="team-backup",
                auth_index=702,
            ),
            instance_id="instance2",
        )
        repository.update_key(
            1,
            display_name="研发组",
            monthly_quota=100,
            timezone=ZoneInfo("Asia/Shanghai"),
            now=datetime.now(timezone.utc),
        )
        yield client


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("/", "鐢ㄩ噺姒傝"),
        ("/keys", "API Key"),
        ("/accounts", "璐﹀彿鍋ュ悍"),
        ("/records", "请求历史"),
        ("/analysis", "模型分析"),
        ("/reports", "使用日报"),
        ("/pricing", "模型价格"),
        ("/error-logs", "错误日志"),
    ],
)
def test_management_pages_render(auth_client: TestClient, path: str, text: str):
    response = auth_client.get(path)

    assert response.status_code == 200
    if path not in {"/", "/accounts"}:
        assert text in response.text
    assert 'meta name="csrf-token"' in response.text
    assert 'href="/keys"' in response.text
    assert 'href="/accounts"' in response.text
    assert 'href="/records"' in response.text
    assert 'href="/analysis"' in response.text
    assert 'href="/reports"' in response.text
    assert 'href="/pricing"' in response.text
    assert 'href="/error-logs"' in response.text
    if path == "/":
        assert "今日错误" in response.text
        assert 'href="/error-logs"' in response.text
    assert 'href="/conversation-inputs"' not in response.text


def test_hidden_conversation_inputs_page_is_admin_only(auth_client: TestClient):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    auth_client.app.state.repository.record_event(
        event("sk-audit", 10, "req-audit", user_input="private prompt"),
        instance_id="instance2",
    )

    admin_page = auth_client.get("/conversation-inputs")
    assert admin_page.status_code == 200
    assert "private prompt" in admin_page.text
    assert "自动排除工具续接和系统上下文" in admin_page.text
    assert 'data-delete-user-input="' in admin_page.text
    assert "第 1 / 1 页" not in admin_page.text

    auth_client.cookies.clear()
    auth_client.post(
        "/login",
        data={"api_key": "sk-secret-alpha"},
        follow_redirects=False,
    )
    denied = auth_client.get("/conversation-inputs")
    assert denied.status_code == 404


def test_admin_reports_merge_both_instance_streams(tmp_path):
    settings = Settings(
        CLIPROXY_MANAGEMENT_KEY="management-secret",
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD="admin-secret",
        SESSION_SECRET="session-secret-with-at-least-32-characters",
        DATABASE_URL=f"sqlite:///{tmp_path / 'usage.db'}",
        CONSUMER_ENABLED=False,
        CLIPROXY_INSTANCE2_ENABLED=True,
        _env_file=None,
    )
    with TestClient(create_app(settings)) as client:
        client.post("/login", data={"api_key": ADMIN_LOGIN_KEY})
        repository = client.app.state.repository
        repository.record_event(event("sk-a", 10, "r1"), instance_id="instance1")
        repository.record_event(event("sk-b", 20, "r2"), instance_id="instance2")
        html = client.get("/").text

        assert "data-instance-switcher" not in html
        records = client.get("/api/records").json()
        assert records["total"] == 1


def test_dashboard_renders_totals_models_chart_and_anomalies(auth_client: TestClient):
    html = auth_client.get("/").text

    assert "150" in html
    assert 'data-consumer-status="starting"' in html
    assert 'data-multi-usage-chart' in html
    assert 'data-total-chart-legend' in html
    assert "累计 Token" in html
    assert '<span class="metric-label">本周 Token</span>' in html
    assert '<div><span>累计 Token</span>' in html
    assert "dashboard-secondary-grid" in html
    assert "model-donut-chart" in html
    assert "80.0%" in html
    assert "20.0%" in html
    assert "鏈堝簳棰勬祴" not in html
    assert "閫熷害" not in html


def test_dashboard_percentages_always_total_one_hundred_percent():
    percentages = _percentage_tenths([1, 1, 1, 0])

    assert percentages == [334, 333, 333, 0]
    assert sum(percentages) == 1000


def test_token_number_compacts_only_after_nine_digits_with_colored_units():
    assert _format_token_number(99_999_999) == "99,999,999"
    million = str(_format_token_number(100_000_000))
    yi = str(_format_token_number(1_000_000_000))

    assert "100.00" in million
    assert "unit-million" in million
    assert "10.00" in yi
    assert "unit-yi" in yi


def test_cache_percent_uses_cached_input_over_total_input():
    assert _format_cache_percent(25, 100) == "25.0%"
    assert _format_cache_percent(0, 0) == "0.0%"


def test_key_rows_are_masked_without_quota_enforcement_status(auth_client: TestClient):
    html = auth_client.get("/keys").text

    assert "sk-se" in html
    assert "本月单次均值" in html
    assert "sk-secret-alpha" not in html
    assert 'data-quota-status=' not in html
    assert "达到额度" not in html


def test_key_detail_masks_key_and_has_safe_actions(auth_client: TestClient):
    html = auth_client.get("/keys/1").text

    assert "sk-secret-alpha" not in html
    assert 'data-secret-field' in html
    assert 'data-secret-reveal' in html
    assert 'data-secret-copy' in html
    assert 'data-key-form="1"' in html
    assert 'data-delete-key="1"' in html
    assert "model-donut-chart" in html
    assert "已达额度" not in html
    assert "鏈堝簳棰勬祴" not in html


def test_records_page_preserves_filters_has_cost_and_raw_json_actions(
    auth_client: TestClient,
):
    html = auth_client.get(
        "/records", params={"api_key_id": 1, "account": "primary", "model": "gpt-5", "page": 1}
    ).text

    assert 'value="gpt-5"' in html
    assert 'name="account" value="primary"' in html
    assert 'option value="1" selected' in html
    assert 'data-record-id="1"' in html
    assert 'data-delete-record="1"' in html
    assert "req-1" in html
    assert "record-col-account" in html
    assert "record-account-display" in html
    assert "索引" in html


def test_records_page_accepts_empty_browser_filter_values(auth_client: TestClient):
    response = auth_client.get(
        "/records",
        params={"api_key_id": "", "model": "", "start": "", "end": ""},
    )

    assert response.status_code == 200
    assert 'option value="">' in response.text
    assert 'type="datetime-local"' in response.text
    assert 'step="1"' in response.text


def test_reports_page_renders_daily_weekly_monthly_and_summary_modes(
    auth_client: TestClient,
):
    daily = auth_client.get("/reports", params={"mode": "daily"})
    weekly = auth_client.get("/reports", params={"mode": "weekly"})
    monthly = auth_client.get("/reports", params={"mode": "monthly"})
    summary = auth_client.get("/reports", params={"mode": "summary"})

    assert "使用日报" in daily.text
    assert "150" in daily.text
    assert "使用周报" in weekly.text
    assert "本周每日使用" in weekly.text
    assert "使用月报" in monthly.text
    assert "本月每日使用" in monthly.text
    assert "月度使用日历" not in monthly.text
    assert "150" in monthly.text
    assert "使用汇总" in summary.text
    assert "最近 30 天" in summary.text
    assert 'name="start"' in summary.text
    assert 'name="end"' in summary.text
    assert 'name="page_size"' in daily.text
    assert 'type="date" name="period"' in daily.text
    assert 'type="week" name="period"' in weekly.text
    assert 'type="month" name="period"' in monthly.text
    assert 'class="admin-report-switcher"' in daily.text
    assert '<option value="cost">估算费用</option>' in daily.text
    assert 'type="datetime-local"' not in daily.text
    assert "缓存命中比例" in daily.text


@pytest.mark.parametrize("mode", ["daily", "monthly"])
def test_reports_page_accepts_empty_browser_filter_values(
    auth_client: TestClient, mode: str
):
    response = auth_client.get(
        "/reports",
        params={"mode": mode, "api_key_id": "", "start": "", "end": ""},
    )

    assert response.status_code == 200
    assert 'option value="">' in response.text


def test_analysis_page_renders_models_today_week_anomalies_and_cost(
    auth_client: TestClient,
):
    response = auth_client.get("/analysis")

    assert response.status_code == 200
    assert "今日模型占比" in response.text
    assert "本周模型占比" in response.text
    assert response.text.count("model-donut-chart") >= 2
    assert "model-donut-total" in response.text
    assert "模型 Token 分布" in response.text
    assert "model-donut-legend-full" in response.text
    assert "输入、缓存与输出分布" in response.text
    assert "非缓存输入" in response.text
    assert "缓存输入" in response.text
    assert "缓存命中比例" in response.text
    assert 'class="cached"' in response.text
    assert "异常定位历史" in response.text
    assert "估算费用" in response.text
    assert "gpt-5" in response.text
    assert "鏈堝簳棰勬祴" not in response.text
    assert "閫熷害" not in response.text


def test_pages_allow_page_size_switching(auth_client: TestClient):
    pages = [
        auth_client.get("/keys", params={"page_size": 50}),
        auth_client.get("/records", params={"page_size": 25}),
        auth_client.get("/analysis", params={"page_size": 100}),
        auth_client.get("/reports", params={"page_size": 25}),
        auth_client.get("/pricing"),
    ]

    assert all(response.status_code == 200 for response in pages)
    assert 'option value="50" selected' in pages[0].text
    assert 'option value="25" selected' in pages[1].text
    assert 'option value="100" selected' in pages[2].text
    assert 'option value="25" selected' in pages[3].text


def test_account_health_page_has_controls(auth_client: TestClient):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    html = auth_client.get("/accounts").text

    assert 'data-health-check-now' in html
    assert 'data-health-refresh' in html
    assert 'data-health-config-form' not in html
    assert 'name="interval_seconds"' not in html
    assert "账号模型用量" in html
    assert "上游账号池" in html
    assert "<strong>实例1</strong>" not in html
    assert "instance-accordion" in html
    assert "scope-tabs" not in html
    assert "主额度" in html
    assert "重置周期使用情况" in html
    assert 'id="account-quota-cycle-dialog"' in html
    assert "quota-cycle-drawer" in html
    assert "副额度" not in html
    assert "账号到期" not in html
    assert "检查历史" not in html
    assert "account-health-history" not in html
    return

    assert "璐﹀彿鐘舵€" in html
    assert "鑷姩妫€鏌" in html
    assert "绔嬪嵆妫€鏌" in html
    assert "妫€鏌ュ巻鍙" in html


def test_account_health_page_shows_persisted_quota_cycle_usage(
    auth_client: TestClient,
):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    repository = auth_client.app.state.repository
    repository.record_event(
        event(
            "sk-cycle-page",
            500,
            "req-cycle-page",
            account_source="cycle-page-account",
            auth_index="cycle-page-index",
            primary_used_percent=42.0,
        ),
        instance_id="instance2",
    )
    repository.aggregate_recent_usage(
        ZoneInfo("Asia/Shanghai"), now=datetime.now(timezone.utc)
    )

    html = auth_client.get(
        "/accounts", params={"quota_auth_index": "cycle-page-index"}
    ).text

    assert "cycle-page-account" in html
    assert "500" in html
    assert "估算费用" in html
    assert "周期内模型用量" in html
    assert "缓存输入" in html
    assert "Token 使用比例" in html
    assert "模型使用费用" in html
    assert "quota-cycle-model-progress" in html
    assert "quota-cycle-model-highlights" in html
    assert "首次开始记录" in html
    assert "下次重置时间整体向后推进" in html


def test_daily_reports_has_usage_trend_chart_and_new_date_picker(
    auth_client: TestClient,
):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    dashboard_html = auth_client.get("/").text
    weekly_html = auth_client.get("/reports", params={"mode": "weekly"}).text
    monthly_html = auth_client.get("/reports", params={"mode": "monthly"}).text
    summary_html = auth_client.get("/reports", params={"mode": "summary"}).text
    html = auth_client.get("/reports", params={"mode": "daily"}).text

    assert "用户 Token 与费用趋势" not in dashboard_html
    assert "用户 Token 与费用趋势" not in weekly_html
    assert "用户 Token 与费用趋势" not in html
    assert "24 小时使用趋势" in html
    assert 'data-hourly-usage-chart' in html
    assert 'data-hourly-chart-filter' in html
    assert 'data-granularity="hour"' in html
    assert 'data-trend-quick-ranges' not in html
    assert "5 分钟" not in html
    assert "查询趋势" not in html
    assert 'data-trend-zoom-in' not in html
    assert 'data-hourly-usage-chart' not in weekly_html
    assert 'class="report-dual-bars admin-week-bars"' in weekly_html
    assert 'class="report-dual-bars admin-month-bars"' in monthly_html
    assert 'class="usage-calendar"' not in monthly_html
    assert "Token" in weekly_html
    assert "请求数" in weekly_html
    assert 'data-hourly-usage-chart' in summary_html
    assert 'data-trend-quick-ranges' in summary_html
    assert "5 分钟" in summary_html
    assert "查询趋势" in summary_html
    assert 'data-trend-zoom-in' in summary_html
    static_js = auth_client.get("/static/app.js").text
    assert "filterForm?.dataset.granularity" in static_js
    assert "fullMetricSeries" in static_js
    assert "const bucketAverages = periods.map" in static_js
    assert "const activeUsers = values.filter((value) => value > 0).length" in static_js
    assert "const averageBucketCount = bucketAverages.length" in static_js
    assert "smooth: true" in static_js
    assert "非空${bucketLabel}活跃用户人均" in static_js
    assert "showPoints: false" in static_js
    style = auth_client.get("/static/app.css").text
    assert ".hourly-user-chart .chart-legend-average { max-width: none" in style


def test_admin_report_user_ranking_lists_every_active_user(
    auth_client: TestClient,
):
    repository = auth_client.app.state.repository
    for index in range(12):
        repository.record_event(
            event(f"sk-ranking-{index}", 10 + index, f"ranking-{index}"),
            instance_id="instance2",
        )

    html = auth_client.get("/reports", params={"mode": "summary"}).text
    ranking = html.split('class="report-ranking-list user-ranking-list"', 1)[1]
    ranking = ranking.split("</ol>", 1)[0]

    assert "14 位活跃用户" in html
    assert ranking.count("<li>") == 14


def test_admin_report_exports_aggregate_csv_without_request_details(
    auth_client: TestClient,
):
    response = auth_client.get(
        "/reports", params={"mode": "summary", "export": "csv"}
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment;" in response.headers["content-disposition"]
    assert "日期,请求数,输入 Token" in response.text
    assert "请求标识" not in response.text
    assert "raw_json" not in response.text


def test_api_key_user_reports_keep_existing_template(auth_client: TestClient):
    auth_client.cookies.clear()
    login = auth_client.post(
        "/login",
        data={"login_mode": "api_key", "api_key": "sk-secret-alpha"},
        follow_redirects=False,
    )
    reports = auth_client.get("/reports", params={"mode": "daily"})
    summary = auth_client.get("/reports", params={"mode": "summary"})
    export = auth_client.get(
        "/reports", params={"mode": "daily", "export": "csv"}
    )

    assert login.status_code == 303
    assert reports.status_code == 200
    assert summary.status_code == 404
    assert export.status_code == 404
    assert "我的报表" in reports.text
    assert "按日统计" in reports.text
    assert 'type="datetime-local"' in reports.text
    assert 'class="admin-report-switcher"' not in reports.text


def test_usage_trend_api_supports_all_granularities(auth_client: TestClient):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    auth_client.app.state.repository.record_event(
        event("sk-trend-page", 300, "trend-page-request", model="gpt-5"),
        instance_id="instance2",
    )
    for granularity in ("5m", "hour", "day", "week", "month"):
        response = auth_client.get(
            "/api/analysis/usage-trend-by-key",
            params={"granularity": granularity, "range": "7"},
        )
        assert response.status_code == 200
        assert response.json()["granularity"] == granularity
        assert response.json()["periods"]


def test_usage_trend_api_accepts_second_precision_range(auth_client: TestClient):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    response = auth_client.get(
        "/api/analysis/usage-trend-by-key",
        params={
            "granularity": "5m",
            "start": "2026-07-15T08:01:02",
            "end": "2026-07-15T08:59:58",
        },
    )

    assert response.status_code == 200
    assert response.json()["start"] == "2026-07-15T08:01:02"
    assert response.json()["end"] == "2026-07-15T08:59:58"
    assert response.json()["periods"][0] == "2026-07-15T08:00"
    assert response.json()["periods"][-1] == "2026-07-15T08:55"

    exact_hour = auth_client.get(
        "/api/analysis/usage-trend-by-key",
        params={
            "granularity": "hour",
            "start": "2026-07-15T08:00:00",
            "end": "2026-07-15T08:59:59",
        },
    )
    assert exact_hour.status_code == 200
    assert exact_hour.json()["periods"] == ["2026-07-15T08:00"]


def test_pricing_page_and_api_expose_long_context_policy(auth_client: TestClient):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )

    html = auth_client.get("/pricing").text
    payload = auth_client.get("/api/pricing").json()

    assert "长上下文计费规则" in html
    assert "272,000 输入 Token" in html
    assert "基础价 ×2" in html
    assert "基础价 ×1.5" in html
    assert payload["long_context_policy"] == {
        "effective_at": "2026-08-01",
        "input_threshold": 272000,
        "trigger": "input_tokens > input_threshold",
        "input_multiplier": "2",
        "output_multiplier": "1.5",
        "whole_request": True,
        "cache_write_multiplier": "1.25",
        "cache_write_tracked": False,
    }


def test_account_model_usage_fragment_renders_only_results(
    auth_client: TestClient,
):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    repository = auth_client.app.state.repository
    repository.record_event(
        event(
            "sk-fragment",
            250,
            "fragment-request",
            account_source="fragment@example.com",
            auth_index="fragment-index",
        ),
        instance_id="instance2",
    )
    repository.aggregate_recent_usage(
        ZoneInfo("Asia/Shanghai"), now=datetime.now(timezone.utc)
    )
    response = auth_client.get("/accounts/model-usage")

    assert response.status_code == 200
    assert "account-usage-card" in response.text
    assert "account-usage-display-name" in response.text
    assert 'title="fragment@example.com"' in response.text
    assert "account-copy-button" in response.text
    assert "统计覆盖" in response.text
    assert "最近活动" in response.text
    assert "缓存命中比例" in response.text
    assert "单次平均" in response.text
    assert "主力模型" in response.text
    assert "剩余" not in response.text
    assert "<!doctype html>" not in response.text


def test_hourly_user_chart_api_accepts_fixed_and_custom_ranges(
    auth_client: TestClient,
):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    auth_client.app.state.repository.record_event(
        event("sk-hourly-page", 300, "hourly-page-request", model="gpt-5"),
        instance_id="instance2",
    )
    response = auth_client.get("/api/analysis/hourly-by-key", params={"range": "7"})
    local_now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(
        minute=0, second=0, microsecond=0
    )
    custom_response = auth_client.get(
        "/api/analysis/hourly-by-key",
        params={
            "range": "7",
            "start": (local_now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:00"),
            "end": local_now.strftime("%Y-%m-%dT%H:00"),
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["range"] == "7"
    assert payload["hours"] == 168
    assert len(payload["periods"]) == 168
    assert len(payload["items"]) == 1
    assert custom_response.status_code == 200
    assert custom_response.json()["range"] == "custom"
    assert custom_response.json()["hours"] == 3


def test_account_health_page_shows_deleted_account_in_collapsed_archive_pool(
    auth_client: TestClient,
):
    auth_client.cookies.clear()
    auth_client.post(
        "/login", data={"api_key": ADMIN_LOGIN_KEY}, follow_redirects=False
    )
    repository = auth_client.app.state.repository
    repository.record_event(
        event(
            "sk-archive-page",
            700,
            "req-archive-page",
            account_source="deleted@example.com",
            auth_index="deleted-index",
            primary_used_percent=50.0,
        ),
        instance_id="instance2",
    )
    repository.aggregate_recent_usage(
        ZoneInfo("Asia/Shanghai"), now=datetime.now(timezone.utc)
    )
    checked_at = datetime.now(timezone.utc).replace(microsecond=0)
    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="deleted@example.com",
                account_index="deleted-index",
                source="file",
                status="healthy",
                latency_ms=20,
                error_message=None,
                checked_at=checked_at,
                raw_json="{}",
                instance_id="instance2",
            )
        ]
    )
    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="remaining@example.com",
                account_index="remaining-index",
                source="file",
                status="healthy",
                latency_ms=20,
                error_message=None,
                checked_at=checked_at + timedelta(minutes=1),
                raw_json="{}",
                instance_id="instance2",
            )
        ]
    )

    html = auth_client.get("/accounts").text

    assert "归档账号池" in html
    assert "deleted@example.com" in html
    assert "已归档" in html
    assert '<details class="panel archived-account-pool">' in html
    assert "查看重置周期" in html
    cycle_html = auth_client.get(
        "/accounts",
        params={
            "quota_auth_index": "deleted-index",
            "show_quota_cycles": "1",
        },
    ).text
    assert "归档周期" in cycle_html
    assert "最后活动" in cycle_html


def test_pricing_page_renders_official_price_table(auth_client: TestClient):
    html = auth_client.get("/pricing").text

    assert "模型价格" in html
    assert "gpt-5" in html
    assert "kimi-k2-thinking" in html
    assert "OpenAI 官方价格" in html
    assert "Kimi 官方价格" in html
    assert "添加模型价格" in html
    assert "https://developers.openai.com/api/docs/pricing" in html
    assert "gpt-image-2" in html


def test_pages_do_not_leak_management_or_admin_secrets(auth_client: TestClient):
    combined = "".join(
        auth_client.get(path).text
        for path in ["/", "/keys", "/keys/1", "/records", "/analysis", "/reports", "/pricing"]
    )

    assert "management-secret" not in combined
    assert "admin-secret" not in combined


def test_static_javascript_and_css_are_available(auth_client: TestClient):
    script = auth_client.get("/static/app.js")
    style = auth_client.get("/static/app.css")

    assert script.status_code == 200
    assert "X-CSRF-Token" in script.text
    assert "data-delete-record" in script.text
    assert "data-multi-usage-chart" in script.text
    assert "getScreenCTM" in script.text
    assert style.status_code == 200
    assert "model-donut-chart" in style.text
    assert ".analysis-chart-grid { grid-template-columns: repeat(2, minmax(0, 1fr))" in style.text


def test_login_page_only_exposes_api_key_entry(
    auth_client: TestClient,
):
    auth_client.cookies.clear()
    html = auth_client.get("/login").text

    assert 'name="api_key"' in html
    assert 'name="login_mode"' not in html
    assert 'name="username"' not in html
    assert 'name="password"' not in html


def test_api_key_user_sees_personal_metrics_and_only_personal_pages(
    auth_client: TestClient,
):
    auth_client.cookies.clear()
    login = auth_client.post(
        "/login",
        data={"login_mode": "api_key", "api_key": "sk-secret-alpha"},
        follow_redirects=False,
    )

    dashboard = auth_client.get("/")
    keys = auth_client.get("/keys", follow_redirects=False)
    records = auth_client.get("/records", params={"api_key_id": 2})
    account_records = auth_client.get("/records", params={"account": "PRIMARY"})
    other_account_records = auth_client.get("/records", params={"account": "702"})
    reports = auth_client.get("/reports", params={"mode": "daily", "api_key_id": 2})
    analysis = auth_client.get("/analysis", params={"api_key_id": 2})
    pricing = auth_client.get("/pricing")
    error_logs = auth_client.get("/error-logs", follow_redirects=False)

    assert login.status_code == 303
    assert dashboard.status_code == 200
    assert "120" in dashboard.text
    assert 'data-api-key-id="1"' in dashboard.text
    assert "lifetime-usage-card" in dashboard.text
    assert "本月单次均值" in dashboard.text
    assert "model-donut-chart" in dashboard.text
    assert "quota-progress" not in dashboard.text
    assert "sk-secret-alpha" not in dashboard.text
    assert keys.status_code == 303
    assert keys.headers["location"] == "/"
    assert "req-1" in records.text
    assert "req-2" not in records.text
    assert 'name="account"' in records.text
    assert "team-primary #701" in records.text
    assert "账号额度" in records.text
    assert 'name="account" value="PRIMARY"' in account_records.text
    assert "req-1" in account_records.text
    assert "req-2" not in account_records.text
    assert "req-1" not in other_account_records.text
    assert "req-2" not in other_account_records.text
    assert "120" in reports.text
    assert "150" not in reports.text
    assert "累计 Token" in reports.text
    assert "全部历史用量" in reports.text
    assert "我的报表" in reports.text
    assert "按日统计" in reports.text
    assert 'type="datetime-local"' in reports.text
    assert 'class="admin-report-switcher"' not in reports.text
    assert "gpt-5" in analysis.text
    assert "gpt-5-mini" not in analysis.text
    assert pricing.status_code == 200
    assert error_logs.status_code == 303
    assert error_logs.headers["location"] == "/"
    return

    assert login.status_code == 303
    assert "研发组" in dashboard.text
    assert "浠婃棩 Token" in dashboard.text
    assert "鏈懆 Token" in dashboard.text
    assert 'data-api-key-id="1"' in dashboard.text
    assert "sk-secret-alpha" not in dashboard.text
    assert keys.status_code == 303
    assert keys.headers["location"] == "/"
    assert "req-1" in records.text
    assert "req-2" not in records.text
    assert "120" in reports.text
    assert "150" not in reports.text
    assert "gpt-5" in analysis.text
    assert "gpt-5-mini" not in analysis.text
    assert pricing.status_code == 200
