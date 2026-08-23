from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.db import create_engine_and_session, init_db
from app.models import (
    AccountQuotaCycle,
    ApiKey,
    DailyUsageArchive,
    FiveMinuteUsageArchive,
    IngestError,
    UsageSummaryCursor,
)
from app.parser import UsageEvent
from app.repository import AccountHealthResult, UsageRepository, mask_api_key


SHANGHAI = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 7, 15, 4, 0, tzinfo=timezone.utc)


def event(
    api_key: str,
    total: int,
    *,
    at: str,
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    model: str | None = None,
    request_id: str | None = None,
    account_source: str | None = None,
    auth_index: int | str | None = None,
    primary_used_percent: float | None = None,
    secondary_used_percent: float | None = None,
    primary_reset_at: datetime | None = None,
    secondary_reset_at: datetime | None = None,
    raw_json: str = "{}",
    user_input: str | None = None,
) -> UsageEvent:
    occurred_at = datetime.fromisoformat(at.replace("Z", "+00:00"))
    return UsageEvent(
        api_key=api_key,
        request_id=request_id,
        model=model,
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=output_tokens,
        total_tokens=total,
        occurred_at=occurred_at,
        ingested_at=occurred_at,
        raw_json=raw_json,
        account_source=account_source,
        auth_index=auth_index,
        primary_used_percent=primary_used_percent,
        secondary_used_percent=secondary_used_percent,
        primary_reset_at=primary_reset_at,
        secondary_reset_at=secondary_reset_at,
        user_input=user_input,
    )


@pytest.fixture
def repository(sqlite_settings):
    engine, session_factory = create_engine_and_session(sqlite_settings)
    init_db(engine)
    return UsageRepository(session_factory)


def test_record_event_creates_key_and_updates_last_seen(repository: UsageRepository):
    repository.record_event(event("sk-a", 10, at="2026-07-01T00:00:00Z"))
    repository.record_event(event("sk-a", 20, at="2026-07-02T00:00:00Z"))

    detail = repository.get_key_detail(1, SHANGHAI, now=NOW)

    assert detail is not None
    assert detail.api_key == "sk-a"
    assert detail.total_requests == 2
    assert detail.total_tokens == 30
    assert detail.last_seen_at == datetime(2026, 7, 2, tzinfo=timezone.utc)


def test_key_detail_combines_archived_history_and_pending_raw_usage(
    repository: UsageRepository,
):
    repository.record_event(event("sk-history", 10, at="2026-07-01T00:00:00Z"))
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.archive_expired_usage_records(
        SHANGHAI, now=NOW, retention_days=7
    )

    # This event has arrived since the aggregation pass, so it remains raw.
    repository.record_event(event("sk-history", 5, at="2026-07-15T00:00:00Z"))

    detail = repository.get_key_detail(1, SHANGHAI, now=NOW)

    assert detail is not None
    assert detail.total_requests == 2
    assert detail.total_tokens == 15
    assert detail.current_month_requests == 2
    assert detail.current_month_tokens == 15
    assert detail.current_month_average_tokens == 7


def test_cached_tokens_backfill_archive_and_cost(repository: UsageRepository):
    repository.record_event(
        event(
            "sk-cache",
            1_000_000,
            at="2026-07-15T04:00:00Z",
            input_tokens=1_000_000,
            model="gpt-5",
            raw_json=(
                '{"tokens":{"input_tokens":1000000,'
                '"cached_tokens":900000,"output_tokens":0}}'
            ),
        )
    )

    assert repository.backfill_cached_input_tokens(SHANGHAI) == 1
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    record = repository.list_records(SHANGHAI).items[0]
    model = repository.model_usage(
        SHANGHAI, start=date(2026, 7, 15), end=date(2026, 7, 15)
    ).items[0]
    assert record.cached_input_tokens == 900_000
    assert record.estimated_cost_usd == "0.237500"
    assert model.cached_input_tokens == 900_000
    assert model.estimated_cost_usd == "0.237500"


def test_instance_filters_keep_aggregate_and_per_instance_views(
    repository: UsageRepository,
):
    repository.record_event(
        event("sk-a", 10, at="2026-07-01T00:00:00Z"),
        instance_id="instance1",
    )
    repository.record_event(
        event("sk-a", 25, at="2026-07-01T01:00:00Z"),
        instance_id="instance2",
    )

    aggregate = repository.get_key_detail(1, SHANGHAI, now=NOW)
    first = repository.get_key_detail(
        1, SHANGHAI, now=NOW, instance_id="instance1"
    )
    second_records = repository.list_records(
        SHANGHAI, instance_id="instance2"
    )

    assert aggregate is not None and aggregate.total_tokens == 35
    assert first is not None and first.total_tokens == 10
    assert second_records.total == 1
    assert second_records.items[0].instance_id == "instance2"


def test_user_input_audit_only_keeps_instance2_content(repository: UsageRepository):
    repository.record_event(
        event(
            "sk-first",
            10,
            at="2026-07-15T01:00:00Z",
            user_input="must not be stored",
        ),
        instance_id="instance1",
    )
    repository.record_event(
        event(
            "sk-second",
            20,
            at="2026-07-15T02:00:00Z",
            model="gpt-5",
            user_input="instance two prompt",
        ),
        instance_id="instance2",
    )

    page, summaries, today_total = repository.list_user_inputs(
        SHANGHAI, start=date(2026, 7, 15), end=date(2026, 7, 15)
    )

    assert page.total == 1
    assert page.items[0].content == "instance two prompt"
    assert page.items[0].model == "gpt-5"
    assert len(summaries) == 1
    assert today_total >= 0

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.archive_expired_usage_records(
        SHANGHAI,
        now=datetime(2026, 8, 15, 4, 0, tzinfo=timezone.utc),
        retention_days=7,
    )
    archived_page, _, _ = repository.list_user_inputs(SHANGHAI)
    assert archived_page.total == 1
    assert archived_page.items[0].content == "instance two prompt"


def test_user_input_audit_filters_related_keys_and_paginates(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-user-first",
            10,
            at="2026-07-15T01:00:00Z",
            request_id="user-input-1",
            user_input="first input",
        ),
        instance_id="instance2",
    )
    repository.record_event(
        event(
            "sk-user-second",
            10,
            at="2026-07-15T02:00:00Z",
            request_id="user-input-2",
            user_input="second input",
        ),
        instance_id="instance2",
    )
    repository.update_key(
        1,
        display_name="同一用户",
        monthly_quota=None,
        timezone=SHANGHAI,
        now=NOW,
    )
    repository.update_key(
        2,
        display_name="同一用户",
        monthly_quota=None,
        timezone=SHANGHAI,
        now=NOW,
    )

    key_scope = repository.related_key_ids(1)
    first_page, summaries, _ = repository.list_user_inputs(
        SHANGHAI, api_key_id=key_scope, page=1, page_size=1
    )
    second_page, _, _ = repository.list_user_inputs(
        SHANGHAI, api_key_id=key_scope, page=2, page_size=1
    )

    assert first_page.total == 2
    assert first_page.items[0].content == "second input"
    assert second_page.items[0].content == "first input"
    assert len(summaries) == 1
    assert summaries[0].input_count == 2


def test_user_input_page_trims_synthetic_context_and_collapses_duplicates(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-user",
            10,
            at="2026-07-15T01:00:00Z",
            request_id="context-input-1",
            user_input="真实提问\n<app-context>generated operation details</app-context>",
        ),
        instance_id="instance2",
    )
    repository.record_event(
        event(
            "sk-user",
            10,
            at="2026-07-15T01:05:00Z",
            request_id="context-input-2",
            user_input="真实提问\n<app-context>generated operation details</app-context>",
        ),
        instance_id="instance2",
    )
    repository.record_event(
        event(
            "sk-user",
            10,
            at="2026-07-15T01:06:00Z",
            request_id="context-only",
            user_input="<environment_context>generated operation details</environment_context>",
        ),
        instance_id="instance2",
    )

    page, summaries, _ = repository.list_user_inputs(
        SHANGHAI, start=date(2026, 7, 15), end=date(2026, 7, 15)
    )

    assert page.total == 1
    assert page.items[0].content == "真实提问"
    assert summaries[0].input_count == 1


def test_delete_user_input_does_not_change_usage_totals(repository: UsageRepository):
    repository.record_event(
        event(
            "sk-user",
            25,
            at="2026-07-15T01:00:00Z",
            request_id="delete-input",
            user_input="待删除输入",
        ),
        instance_id="instance2",
    )
    repository.record_event(
        event(
            "sk-user",
            25,
            at="2026-07-15T01:05:00Z",
            request_id="delete-input-duplicate",
            user_input="待删除输入\n<app-context>generated details</app-context>",
        ),
        instance_id="instance2",
    )
    before = repository.get_key_detail(1, SHANGHAI, now=NOW)
    input_page, _, _ = repository.list_user_inputs(SHANGHAI)

    assert before is not None
    assert repository.delete_user_input(input_page.items[0].id) is True
    assert repository.delete_user_input(input_page.items[0].id) is False

    after = repository.get_key_detail(1, SHANGHAI, now=NOW)
    remaining, _, _ = repository.list_user_inputs(SHANGHAI)
    assert after is not None and after.total_tokens == before.total_tokens == 50
    assert remaining.total == 0


def test_find_key_id_authenticates_exact_key_without_exposing_it(
    repository: UsageRepository,
):
    repository.record_event(event("sk-login-user", 10, at="2026-07-01T00:00:00Z"))

    assert repository.find_key_id(" sk-login-user ") == 1
    assert repository.find_key_id("sk-wrong") is None
    assert repository.find_key_id("") is None


def test_find_key_id_accepts_unique_name_initials_but_rejects_duplicates(
    repository: UsageRepository,
):
    repository.record_event(event("sk-login-cy", 10, at="2026-07-01T00:00:00Z"))
    repository.record_event(event("sk-login-zsy", 10, at="2026-07-01T00:00:00Z"))

    assert repository.find_key_id("CY") == 1
    assert repository.find_key_id(" zsy ") == 2

    repository.record_event(event("sk-another-cy", 10, at="2026-07-01T00:00:00Z"))

    assert repository.find_key_id("cy") is None


def test_monthly_quota_uses_shanghai_month_boundary(repository: UsageRepository):
    repository.record_event(event("sk-a", 40, at="2026-06-30T15:59:59Z"))
    repository.record_event(event("sk-a", 100, at="2026-06-30T16:00:00Z"))
    repository.update_key(1, display_name=None, monthly_quota=100, timezone=SHANGHAI, now=NOW)

    detail = repository.get_key_detail(1, SHANGHAI, now=NOW)

    assert detail is not None
    assert detail.current_month_tokens == 100
    assert detail.quota_reached is True


def test_unlimited_and_zero_quota_status(repository: UsageRepository):
    repository.record_event(event("sk-unlimited", 1, at="2026-07-01T00:00:00Z"))
    repository.record_event(event("sk-zero", 0, at="2026-07-01T00:00:00Z"))
    repository.update_key(2, display_name=None, monthly_quota=0, timezone=SHANGHAI, now=NOW)

    unlimited = repository.get_key_detail(1, SHANGHAI, now=NOW)
    zero = repository.get_key_detail(2, SHANGHAI, now=NOW)

    assert unlimited is not None and unlimited.quota_reached is False
    assert zero is not None and zero.quota_reached is True


def test_update_key_trims_name_and_rejects_negative_quota(repository: UsageRepository):
    repository.record_event(event("sk-a", 1, at="2026-07-01T00:00:00Z"))

    detail = repository.update_key(
        1, display_name="  研发组  ", monthly_quota=500, timezone=SHANGHAI, now=NOW
    )

    assert detail is not None
    assert detail.display_name == "研发组"
    assert detail.monthly_quota == 500
    with pytest.raises(ValueError, match="monthly_quota must be non-negative"):
        repository.update_key(
            1, display_name=None, monthly_quota=-1, timezone=SHANGHAI, now=NOW
        )


def test_list_keys_masks_searches_and_paginates(repository: UsageRepository):
    for index in range(3):
        repository.record_event(
            event(f"sk-secret-{index}", index + 1, at="2026-07-01T00:00:00Z")
        )
    repository.update_key(
        2, display_name="研发组", monthly_quota=None, timezone=SHANGHAI, now=NOW
    )

    page = repository.list_keys(
        SHANGHAI, now=NOW, search="研发", page=1, page_size=1
    )

    assert page.total == 1
    assert page.items[0].masked_key == "sk-se…et-1"
    assert "sk-secret-1" not in page.items[0].masked_key
    assert page.items[0].current_month_average_tokens == 2


def test_history_filters_model_date_and_paginates(repository: UsageRepository):
    repository.record_event(
        event("sk-a", 10, at="2026-07-01T01:00:00Z", model="gpt-x", request_id="r1")
    )
    repository.record_event(
        event("sk-a", 20, at="2026-07-02T01:00:00Z", model="gpt-y", request_id="r2")
    )
    repository.record_event(
        event("sk-b", 30, at="2026-07-03T01:00:00Z", model="gpt-x", request_id="r3")
    )

    page = repository.list_records(
        SHANGHAI,
        api_key_id=1,
        model="gpt-x",
        start=date(2026, 7, 1),
        end=date(2026, 7, 1),
        page=1,
        page_size=20,
    )

    assert page.total == 1
    assert page.items[0].request_id == "r1"
    assert page.items[0].api_key_id == 1


def test_history_filters_request_account_source_or_index(repository: UsageRepository):
    repository.record_event(
        event(
            "sk-a",
            10,
            at="2026-07-01T01:00:00Z",
            account_source="team-primary",
            auth_index=701,
        )
    )
    repository.record_event(
        event(
            "sk-b",
            20,
            at="2026-07-02T01:00:00Z",
            account_source="team-backup",
            auth_index=702,
        )
    )

    source_page = repository.list_records(SHANGHAI, account="PRIMARY")
    index_page = repository.list_records(SHANGHAI, account="702")

    assert source_page.total == 1
    assert source_page.items[0].account_source == "team-primary"
    assert index_page.total == 1
    assert index_page.items[0].auth_index == "702"


def test_record_detail_contains_full_key_and_raw_json(repository: UsageRepository):
    record_id = repository.record_event(
        event(
            "sk-secret-value",
            10,
            at="2026-07-01T01:00:00Z",
            input_tokens=7,
            cached_input_tokens=3,
            output_tokens=3,
            request_id="r1",
        )
    )

    detail = repository.get_record(record_id)

    assert detail is not None
    assert detail.api_key == "sk-secret-value"
    assert detail.masked_key == "sk-se…alue"
    assert detail.cached_input_tokens == 3
    assert detail.raw_json == "{}"


def test_daily_and_monthly_reports_use_local_dates(repository: UsageRepository):
    repository.record_event(
        event("sk-a", 10, input_tokens=4, output_tokens=6, at="2026-06-30T16:30:00Z")
    )
    repository.record_event(
        event("sk-a", 20, input_tokens=8, output_tokens=12, at="2026-07-01T16:30:00Z")
    )

    daily = repository.daily_report(
        SHANGHAI, start=date(2026, 7, 1), end=date(2026, 7, 2), api_key_id=1
    )
    monthly = repository.monthly_report(
        SHANGHAI, start=date(2026, 7, 1), end=date(2026, 7, 31), api_key_id=1
    )

    assert [(row.period, row.requests, row.total_tokens) for row in daily] == [
        ("2026-07-01", 1, 10),
        ("2026-07-02", 1, 20),
    ]
    assert monthly[0].period == "2026-07"
    assert monthly[0].input_tokens == 12
    assert monthly[0].output_tokens == 18
    assert monthly[0].total_tokens == 30


def test_dashboard_counts_active_and_reached_keys(repository: UsageRepository):
    repository.record_event(event("sk-a", 100, at="2026-07-01T00:00:00Z"))
    repository.record_event(event("sk-b", 20, at="2026-07-01T00:00:00Z"))
    repository.update_key(1, display_name=None, monthly_quota=100, timezone=SHANGHAI, now=NOW)

    dashboard = repository.dashboard(SHANGHAI, now=NOW)

    assert dashboard.current_month_requests == 2
    assert dashboard.current_month_tokens == 120
    assert dashboard.current_week_tokens == 0
    assert dashboard.historical_total_tokens == 120
    assert dashboard.active_keys == 2
    assert dashboard.quota_reached_keys == 1


def test_dashboard_lifetime_cost_combines_archive_and_pending_usage(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-priced",
            400,
            at="2026-07-01T00:00:00Z",
            input_tokens=400,
            model="gpt-5",
        )
    )
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.archive_expired_usage_records(SHANGHAI, now=NOW, retention_days=7)
    repository.record_event(
        event(
            "sk-priced",
            600,
            at="2026-07-15T00:00:00Z",
            input_tokens=600,
            model="gpt-5",
        )
    )

    dashboard = repository.dashboard(SHANGHAI, now=NOW)

    assert dashboard.historical_total_tokens == 1_000
    assert dashboard.historical_cost_usd == "0.001250"
    key_tokens, key_cost = repository.lifetime_usage_and_cost(api_key_id=1)
    assert key_tokens == 1_000
    assert key_cost == "0.001250"


def test_key_period_usage_uses_natural_day_week_and_month(repository: UsageRepository):
    repository.record_event(event("sk-a", 10, at="2026-07-14T15:59:59Z"))
    repository.record_event(event("sk-a", 20, at="2026-07-14T16:00:00Z"))
    repository.record_event(event("sk-b", 30, at="2026-07-13T16:00:00Z"))
    repository.record_event(event("sk-b", 40, at="2026-07-01T00:00:00Z"))

    rows = repository.key_period_usage(SHANGHAI, now=NOW)

    by_id = {row.id: row for row in rows}
    assert by_id[1].today_tokens == 20
    assert by_id[1].current_week_tokens == 30
    assert by_id[1].total_tokens == 30
    assert by_id[1].current_month_average_tokens == 15
    assert by_id[2].today_tokens == 0
    assert by_id[2].current_week_tokens == 30
    assert by_id[2].total_tokens == 70
    assert by_id[2].current_month_average_tokens == 35
    assert sum(row.today_tokens for row in rows) == 20
    assert sum(row.current_week_tokens for row in rows) == 60
    assert sum(row.current_month_tokens for row in rows) == 100


def test_model_anomalies_key_models_daily_series_and_deletes(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-a",
            100,
            at="2026-07-01T00:00:00Z",
            input_tokens=40,
            output_tokens=60,
            model="gpt-x",
        )
    )
    first_large = repository.record_event(
        event(
            "sk-a",
            1_600_000,
            at="2026-07-01T00:10:00Z",
            input_tokens=600_000,
            output_tokens=1_000_000,
            model="gpt-x",
        )
    )
    repository.record_event(
        event("sk-a", 10_100_000, at="2026-07-01T00:40:00Z", model="gpt-y")
    )

    models = repository.model_usage(
        SHANGHAI, start=date(2026, 7, 1), end=date(2026, 7, 1)
    )
    key_models = repository.key_model_usage(
        SHANGHAI, start=date(2026, 7, 1), end=date(2026, 7, 1)
    )
    daily_series = repository.daily_usage_by_key(
        SHANGHAI, start=date(2026, 7, 1), end=date(2026, 7, 1)
    )
    anomalies = repository.anomalies(
        SHANGHAI,
        start=date(2026, 7, 1),
        end=date(2026, 7, 1),
    )

    assert models.total == 2
    assert models.items[0].model == "gpt-y"
    assert models.items[0].total_tokens == 10_100_000
    assert key_models[0].models[0].model == "gpt-y"
    assert daily_series[0].points[0].total_tokens == 11_700_100
    assert any("单次大请求" in row.reason for row in anomalies.items)
    assert any("短时突增" in row.reason for row in anomalies.items)

    assert repository.delete_record(first_large) is True
    assert repository.get_record(first_large) is None
    assert repository.delete_key(1) is True
    assert repository.get_key_detail(1, SHANGHAI, now=NOW) is None


def test_anomalies_use_previous_window_outside_requested_day(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-a",
            100,
            at="2026-07-14T15:30:00Z",
            model="gpt-x",
        )
    )
    repository.record_event(
        event(
            "sk-a",
            110,
            at="2026-07-14T16:00:00Z",
            model="gpt-x",
        )
    )
    repository.record_event(
        event(
            "sk-a",
            20,
            at="2026-07-14T15:30:00Z",
            model="gpt-y",
        )
    )
    repository.record_event(
        event(
            "sk-a",
            100,
            at="2026-07-14T16:00:00Z",
            model="gpt-y",
        )
    )

    anomalies = repository.anomalies(
        SHANGHAI,
        start=date(2026, 7, 15),
        end=date(2026, 7, 15),
        min_tokens=100,
        ratio_threshold=3.0,
        single_request_threshold=1_000,
    )

    assert anomalies.total == 1
    assert anomalies.items[0].model == "gpt-y"
    assert anomalies.items[0].previous_tokens == 20
    assert anomalies.items[0].ratio == 5.0


def test_account_model_usage_groups_by_upstream_account(repository: UsageRepository):
    first_at = datetime(2026, 7, 1, tzinfo=timezone.utc)
    repository.record_event(
        UsageEvent(
            api_key="sk-a",
            request_id="req-1",
            model="gpt-5",
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            occurred_at=first_at,
            ingested_at=first_at,
            raw_json="{}",
            account_source="codex",
            auth_index=1,
            primary_used_percent=25.0,
        )
    )
    repository.record_event(
        UsageEvent(
            api_key="sk-b",
            request_id="req-2",
            model="gpt-5-mini",
            input_tokens=30,
            output_tokens=20,
            total_tokens=50,
            occurred_at=datetime(2026, 7, 2, tzinfo=timezone.utc),
            ingested_at=datetime(2026, 7, 2, tzinfo=timezone.utc),
            raw_json="{}",
            account_source="codex",
            auth_index=1,
            primary_used_percent=30.0,
            secondary_used_percent=10.0,
        )
    )

    accounts = repository.account_model_usage(
        SHANGHAI,
        start=date(2026, 7, 1),
        end=date(2026, 7, 2),
        instance_id="instance1",
    )

    assert len(accounts) == 1
    assert accounts[0].auth_index == "1"
    assert accounts[0].total_tokens == 200
    assert accounts[0].primary_used_percent == 30.0
    assert accounts[0].secondary_used_percent == 10.0
    assert [row.model for row in accounts[0].models] == ["gpt-5", "gpt-5-mini"]
    assert accounts[0].models[0].percent == 75.0


def test_account_period_usage_combines_archive_and_pending_rows(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-a",
            100,
            at="2026-07-05T00:00:00Z",
            input_tokens=100,
            model="gpt-5",
            account_source="codex",
            auth_index=1,
        )
    )
    repository.record_event(
        event(
            "sk-a",
            200,
            at="2026-07-12T16:00:00Z",
            input_tokens=200,
            model="gpt-5",
            account_source="codex",
            auth_index=1,
        )
    )
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.record_event(
        event(
            "sk-a",
            300,
            at="2026-07-15T00:00:00Z",
            input_tokens=300,
            model="gpt-5",
            account_source="codex",
            auth_index=1,
        )
    )

    rows = repository.account_period_usage(SHANGHAI, now=NOW)

    usage = rows[("instance1", "1")]
    assert usage.today_requests == 1
    assert usage.today_tokens == 300
    assert usage.week_requests == 2
    assert usage.week_tokens == 500
    assert usage.month_requests == 3
    assert usage.month_tokens == 600
    assert usage.today_cost_usd == "0.000375"
    assert usage.week_cost_usd == "0.000625"
    assert usage.month_cost_usd == "0.000750"


def test_account_model_usage_merges_same_source_and_prefers_instance2_index(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-a",
            100,
            at="2026-07-15T00:00:00Z",
            input_tokens=100,
            model="gpt-5",
            account_source="same-account",
            auth_index="old-index",
        ),
        instance_id="instance1",
    )
    repository.record_event(
        event(
            "sk-a",
            200,
            at="2026-07-15T00:01:00Z",
            input_tokens=200,
            model="gpt-5",
            account_source="same-account",
            auth_index="current-index",
        ),
        instance_id="instance2",
    )

    accounts = repository.account_model_usage(SHANGHAI)
    selected = repository.account_model_usage(
        SHANGHAI, auth_index="current-index"
    )

    assert len(accounts) == 1
    assert accounts[0].auth_index == "current-index"
    assert accounts[0].total_tokens == 300
    assert accounts[0].models[0].requests == 2
    assert accounts[0].models[0].total_tokens == 300
    assert [row.total_tokens for row in selected] == [300]


def test_quota_cycles_persist_usage_and_detect_sudden_reset(
    repository: UsageRepository,
):
    for total, at, used_percent, model in (
        (100, "2026-07-15T00:00:00Z", 10.0, "gpt-5"),
        (200, "2026-07-15T00:01:00Z", None, "gpt-5-mini"),
        (300, "2026-07-15T00:02:00Z", 95.0, "gpt-5"),
        (400, "2026-07-15T00:03:00Z", 3.0, "gpt-5-mini"),
    ):
        repository.record_event(
            event(
                "sk-cycle",
                total,
                at=at,
                input_tokens=total,
                model=model,
                account_source="cycle-account",
                auth_index="cycle-index",
                primary_used_percent=used_percent,
            ),
            instance_id="instance2",
        )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    history = repository.account_quota_cycle_history(
        instance_id="instance2", auth_index="cycle-index"
    )
    current = repository.current_account_quota_cycles(instance_id="instance2")

    assert history.total == 2
    assert history.items[0].is_open is True
    assert history.items[0].requests == 1
    assert history.items[0].total_tokens == 400
    assert history.items[0].last_used_percent == 3.0
    assert history.items[0].start_reason == "high_to_low"
    assert history.items[0].reset_confidence == "high"
    assert history.items[0].estimated_cost_usd is not None
    assert history.items[1].is_open is False
    assert history.items[1].requests == 3
    assert history.items[1].total_tokens == 600
    assert history.items[1].peak_used_percent == 95.0
    assert [item.model for item in history.items[1].models] == [
        "gpt-5",
        "gpt-5-mini",
    ]
    assert history.items[1].models[0].input_tokens == 400
    assert history.items[1].models[0].percent == pytest.approx(66.666, rel=0.01)
    assert history.items[1].models[1].input_tokens == 200
    assert current[("cycle-index", "primary")].id == history.items[0].id
    with repository.session_factory() as session:
        assert len(session.scalars(select(AccountQuotaCycle)).all()) == 2


def test_quota_cycle_reset_time_advance_starts_new_cycle_without_percent_drop(
    repository: UsageRepository,
):
    first_reset = datetime(2026, 7, 20, tzinfo=timezone.utc)
    second_reset = datetime(2026, 7, 27, tzinfo=timezone.utc)
    for at, used_percent, reset_at in (
        ("2026-07-15T00:00:00Z", 20.0, first_reset),
        ("2026-07-15T01:00:00Z", 25.0, second_reset),
    ):
        repository.record_event(
            event(
                "sk-no-reset",
                100,
                at=at,
                account_source="steady-account",
                auth_index="steady-index",
                primary_used_percent=used_percent,
                primary_reset_at=reset_at,
            ),
            instance_id="instance2",
        )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    history = repository.account_quota_cycle_history(
        instance_id="instance2", auth_index="steady-index"
    )
    assert history.total == 2
    assert history.items[0].requests == 1
    assert history.items[0].last_used_percent == 25.0
    assert history.items[0].start_reason == "reset_time_advanced"
    assert history.items[0].reset_confidence == "high"


def test_quota_cycle_reset_time_jitter_does_not_start_new_cycle(
    repository: UsageRepository,
):
    first_reset = datetime(2026, 7, 20, tzinfo=timezone.utc)
    jittered_reset = first_reset + timedelta(seconds=90)
    for at, reset_at in (
        ("2026-07-15T00:00:00Z", first_reset),
        ("2026-07-15T01:00:00Z", jittered_reset),
    ):
        repository.record_event(
            event(
                "sk-jitter",
                100,
                at=at,
                account_source="jitter-account",
                auth_index="jitter-index",
                primary_used_percent=98.0,
                primary_reset_at=reset_at,
            ),
            instance_id="instance2",
        )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    history = repository.account_quota_cycle_history(
        instance_id="instance2", auth_index="jitter-index"
    )
    assert history.total == 1
    assert history.items[0].requests == 2


def test_quota_cycle_reset_time_advance_works_when_percent_is_missing(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-missing-percent",
            100,
            at="2026-07-15T00:00:00Z",
            account_source="missing-percent-account",
            auth_index="missing-percent-index",
            primary_used_percent=98.0,
            primary_reset_at=datetime(2026, 7, 20, tzinfo=timezone.utc),
        ),
        instance_id="instance2",
    )
    repository.record_event(
        event(
            "sk-missing-percent",
            200,
            at="2026-07-20T00:00:00Z",
            account_source="missing-percent-account",
            auth_index="missing-percent-index",
            primary_used_percent=None,
            primary_reset_at=datetime(2026, 7, 27, tzinfo=timezone.utc),
        ),
        instance_id="instance2",
    )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    history = repository.account_quota_cycle_history(
        instance_id="instance2", auth_index="missing-percent-index"
    )
    assert history.total == 2
    assert history.items[0].start_reason == "reset_time_advanced"
    assert history.items[0].last_used_percent is None


def test_quota_cycle_debounces_stale_headers_after_reset(
    repository: UsageRepository,
):
    for minute, used_percent in enumerate((79.0, 0.0, 79.0, 0.0)):
        repository.record_event(
            event(
                "sk-bounce",
                10,
                at=f"2026-07-15T00:0{minute}:00Z",
                account_source="bounce-account",
                auth_index="bounce-index",
                primary_used_percent=used_percent,
            ),
            instance_id="instance2",
        )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    history = repository.account_quota_cycle_history(
        instance_id="instance2", auth_index="bounce-index"
    )
    assert history.total == 2
    assert history.items[0].is_open is True
    assert history.items[0].requests == 3
    assert history.items[0].last_used_percent == 0.0


def test_quota_cycles_merge_rotated_indexes_for_the_same_account_source(
    repository: UsageRepository,
):
    first_reset = datetime(2026, 7, 20, tzinfo=timezone.utc)
    second_reset = datetime(2026, 7, 27, tzinfo=timezone.utc)
    for auth_index, total, at, used_percent, reset_at in (
        ("old-index", 100, "2026-07-15T00:00:00Z", 80.0, first_reset),
        ("old-index", 200, "2026-07-15T01:00:00Z", 98.0, first_reset),
        ("new-index", 300, "2026-07-15T02:00:00Z", 98.0, first_reset),
        ("new-index", 400, "2026-07-15T03:00:00Z", 2.0, second_reset),
    ):
        repository.record_event(
            event(
                "sk-rotated",
                total,
                at=at,
                input_tokens=total,
                model="gpt-5",
                account_source="merged@example.com",
                auth_index=auth_index,
                primary_used_percent=used_percent,
                primary_reset_at=reset_at,
            ),
            instance_id="instance2",
        )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    old_history = repository.account_quota_cycle_history(
        instance_id="instance2", auth_index="old-index"
    )
    new_history = repository.account_quota_cycle_history(
        instance_id="instance2", auth_index="new-index"
    )
    current = repository.current_account_quota_cycles(instance_id="instance2")

    assert old_history.total == 2
    assert [row.id for row in old_history.items] == [
        row.id for row in new_history.items
    ]
    assert old_history.items[1].requests == 3
    assert old_history.items[1].total_tokens == 600
    assert old_history.items[0].requests == 1
    assert old_history.items[0].total_tokens == 400
    assert current[("old-index", "primary")].id == old_history.items[0].id
    assert current[("new-index", "primary")].id == old_history.items[0].id


def test_historical_unallocated_reconciles_archives_and_is_idempotent(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-history-gap",
            400,
            at="2026-07-15T00:00:00Z",
            input_tokens=250,
            cached_input_tokens=50,
            output_tokens=150,
            model="gpt-5",
            account_source="history@example.com",
            auth_index="current-index",
            primary_used_percent=40.0,
        ),
        instance_id="instance2",
    )
    with repository.session_factory.begin() as session:
        api_key = session.scalar(select(ApiKey).where(ApiKey.api_key == "sk-history-gap"))
        assert api_key is not None
        session.add(
            DailyUsageArchive(
                usage_date=datetime(2026, 7, 14, tzinfo=timezone.utc),
                instance_id="instance2",
                api_key_id=api_key.id,
                model="gpt-5",
                account_source="history@example.com",
                auth_index="old-index",
                requests=2,
                input_tokens=350,
                cached_input_tokens=100,
                output_tokens=250,
                total_tokens=600,
            )
        )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    history = repository.account_quota_cycle_history(
        instance_id="instance2", auth_index="current-index"
    )
    historical = next(
        row for row in history.items if row.quota_window == "historical"
    )
    primary = next(row for row in history.items if row.quota_window == "primary")

    assert historical.start_reason == "historical_unallocated"
    assert historical.reset_confidence == "imported"
    assert historical.requests == 2
    assert historical.input_tokens == 350
    assert historical.cached_input_tokens == 100
    assert historical.output_tokens == 250
    assert historical.total_tokens == 600
    assert historical.models[0].total_tokens == 600
    assert historical.models[0].percent == 100.0
    assert historical.estimated_cost_usd is not None
    assert primary.total_tokens + historical.total_tokens == 1_000
    with repository.session_factory() as session:
        assert session.scalar(
            select(func.count(AccountQuotaCycle.id)).where(
                AccountQuotaCycle.quota_window == "historical"
            )
        ) == 1
        cursor = session.get(UsageSummaryCursor, 1)
        assert cursor is not None
        assert cursor.quota_cycles_history_reconciled is True


def test_hourly_usage_archive_tracks_each_user_tokens_and_cost(
    repository: UsageRepository,
):
    for api_key, total, at in (
        ("sk-hour-a", 100, "2026-07-15T00:10:00Z"),
        ("sk-hour-a", 200, "2026-07-15T00:50:00Z"),
        ("sk-hour-b", 400, "2026-07-15T01:05:00Z"),
    ):
        repository.record_event(
            event(
                api_key,
                total,
                at=at,
                input_tokens=total,
                model="gpt-5",
            ),
            instance_id="instance2",
        )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    rows = repository.hourly_usage_by_key(
        SHANGHAI,
        start=datetime(2026, 7, 15, 8, 0, tzinfo=SHANGHAI),
        end=datetime(2026, 7, 15, 11, 0, tzinfo=SHANGHAI),
        instance_id="instance2",
    )

    assert [row.label for row in rows] == ["sk-ho…ur-b", "sk-ho…ur-a"]
    assert rows[0].points[0].period == "2026-07-15T09:00"
    assert rows[0].points[0].total_tokens == 400
    assert rows[0].points[0].estimated_cost_usd is not None
    assert rows[1].points[0].period == "2026-07-15T08:00"
    assert rows[1].points[0].total_tokens == 300
    with repository.session_factory() as session:
        cursor = session.get(UsageSummaryCursor, 1)
        assert cursor is not None
        assert cursor.hourly_summary_ready is True


def test_five_minute_usage_archive_merges_rows_and_supports_trend_query(
    repository: UsageRepository,
):
    for total, at in (
        (100, "2026-07-15T00:01:00Z"),
        (200, "2026-07-15T00:04:59Z"),
        (400, "2026-07-15T00:05:00Z"),
    ):
        repository.record_event(
            event(
                "sk-five-minute",
                total,
                at=at,
                input_tokens=total,
                model="gpt-5",
            ),
            instance_id="instance2",
        )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    rows = repository.usage_trend_by_key(
        SHANGHAI,
        start=datetime(2026, 7, 15, 8, 0, tzinfo=SHANGHAI),
        end=datetime(2026, 7, 15, 8, 10, tzinfo=SHANGHAI),
        granularity="5m",
        instance_id="instance2",
    )

    assert [point.period for point in rows[0].points] == [
        "2026-07-15T08:00",
        "2026-07-15T08:05",
    ]
    assert [point.total_tokens for point in rows[0].points] == [300, 400]
    with repository.session_factory() as session:
        assert session.scalar(select(func.count(FiveMinuteUsageArchive.id))) == 2
        cursor = session.get(UsageSummaryCursor, 1)
        assert cursor is not None
        assert cursor.five_minute_summary_ready is True


def test_long_context_tokens_are_persisted_per_request_in_all_summaries(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-long-context",
            301_000,
            at="2026-08-15T00:01:00Z",
            input_tokens=300_000,
            cached_input_tokens=100_000,
            output_tokens=1_000,
            model="gpt-5.6-sol",
        ),
        instance_id="instance2",
    )
    repository.record_event(
        event(
            "sk-long-context",
            201_000,
            at="2026-08-15T00:02:00Z",
            input_tokens=200_000,
            output_tokens=1_000,
            model="gpt-5.6-sol",
        ),
        instance_id="instance2",
    )

    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)

    with repository.session_factory() as session:
        daily = session.scalar(select(DailyUsageArchive))
        five_minute = session.scalar(select(FiveMinuteUsageArchive))
        assert daily.long_context_input_tokens == 300_000
        assert daily.long_context_cached_input_tokens == 100_000
        assert daily.long_context_output_tokens == 1_000
        assert five_minute.long_context_input_tokens == 300_000

    totals = repository.lifetime_report_totals(instance_id="instance2")
    assert totals.estimated_cost_usd == "3.175000"


def test_record_time_range_is_inclusive_to_the_selected_second(
    repository: UsageRepository,
):
    repository.record_event(
        event("sk-a", 10, at="2026-07-15T04:00:00Z", request_id="inside")
    )
    repository.record_event(
        event("sk-a", 20, at="2026-07-15T04:00:01Z", request_id="outside")
    )

    result = repository.list_records(
        SHANGHAI,
        start=datetime(2026, 7, 15, 4, 0, 0, tzinfo=timezone.utc),
        end=datetime(2026, 7, 15, 4, 0, 0, tzinfo=timezone.utc),
    )

    assert [row.request_id for row in result.items] == ["inside"]


def test_ingest_error_is_truncated(repository: UsageRepository):
    repository.record_ingest_error("invalid_json", "x" * 2000, "y" * 20000, NOW)

    with repository.session_factory() as session:
        stored = session.scalar(select(IngestError))

    assert stored is not None
    assert len(stored.error_message) == 1000
    assert len(stored.raw_payload) == 10000


def test_account_health_config_summary_and_history(repository: UsageRepository):
    config = repository.get_account_health_config()
    assert config.auto_check_enabled is False

    updated = repository.update_account_health_config(
        auto_check_enabled=True,
        interval_seconds=600,
        timeout_seconds=20,
        now=NOW,
    )
    assert updated.auto_check_enabled is True
    assert updated.interval_seconds == 600

    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="account-a",
                account_index=1,
                source="chatgpt",
                status="healthy",
                latency_ms=120,
                error_message=None,
                checked_at=NOW,
                raw_json="{}",
            ),
            AccountHealthResult(
                account_name="account-a",
                account_index=1,
                source="chatgpt",
                status="rate_limited",
                latency_ms=900,
                error_message="429",
                checked_at=NOW.replace(minute=1),
                raw_json="{}",
            ),
        ]
    )

    summary = repository.account_health_summaries()[0]
    history = repository.account_health_history(account_index=1, page=1, page_size=10)

    assert summary.status == "rate_limited"
    assert summary.success_count == 1
    assert summary.failed_count == 1
    assert history.total == 2
    assert history.items[0].status == "rate_limited"


def test_account_health_summary_only_uses_each_instances_latest_batch(repository: UsageRepository):
    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="old-account",
                account_index="old-index",
                source="file",
                status="healthy",
                latency_ms=20,
                error_message=None,
                checked_at=NOW,
                raw_json="{}",
                instance_id="instance1",
            )
        ]
    )
    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="current-account",
                account_index="current-index",
                source="file",
                status="healthy",
                latency_ms=20,
                error_message=None,
                checked_at=NOW + timedelta(minutes=1),
                raw_json="{}",
                instance_id="instance1",
            )
        ]
    )

    summaries = repository.account_health_summaries(instance_id="instance1")

    assert [summary.account_index for summary in summaries] == ["current-index"]


def test_deleted_account_moves_to_derived_archive_with_history(
    repository: UsageRepository,
):
    repository.record_event(
        event(
            "sk-archived",
            500,
            at="2026-07-15T03:00:00Z",
            input_tokens=300,
            output_tokens=200,
            model="gpt-5",
            account_source="archived@example.com",
            auth_index="archived-index",
            primary_used_percent=98.0,
        ),
        instance_id="instance2",
    )
    repository.aggregate_recent_usage(SHANGHAI, now=NOW)
    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="archived@example.com",
                account_index="archived-index",
                source="file",
                status="healthy",
                latency_ms=20,
                error_message=None,
                checked_at=NOW,
                raw_json="{}",
                instance_id="instance2",
            ),
            AccountHealthResult(
                account_name="active@example.com",
                account_index="active-index",
                source="file",
                status="healthy",
                latency_ms=20,
                error_message=None,
                checked_at=NOW,
                raw_json="{}",
                instance_id="instance2",
            ),
        ]
    )
    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="active@example.com",
                account_index="active-index",
                source="file",
                status="healthy",
                latency_ms=20,
                error_message=None,
                checked_at=NOW + timedelta(minutes=1),
                raw_json="{}",
                instance_id="instance2",
            )
        ]
    )

    archived = repository.archived_account_summaries(
        instance_id="instance2",
        active_account_indexes={"active-index"},
    )

    assert [item.account_index for item in archived] == ["archived-index"]
    assert archived[0].account_name == "archived@example.com"
    assert archived[0].cycle_count == 1
    assert archived[0].requests == 1
    assert archived[0].total_tokens == 500
    assert archived[0].estimated_cost_usd is not None


def test_management_failure_does_not_archive_all_current_accounts(
    repository: UsageRepository,
):
    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="kept-account",
                account_index="kept-index",
                source="file",
                status="healthy",
                latency_ms=20,
                error_message=None,
                checked_at=NOW,
                raw_json="{}",
                instance_id="instance2",
            )
        ]
    )
    repository.record_account_health_checks(
        [
            AccountHealthResult(
                account_name="CLIProxyAPI 管理接口",
                account_index="0",
                source=None,
                status="timeout",
                latency_ms=None,
                error_message="timeout",
                checked_at=NOW + timedelta(minutes=1),
                raw_json="{}",
                instance_id="instance2",
            )
        ]
    )

    summaries = repository.account_health_summaries(instance_id="instance2")

    assert [item.account_index for item in summaries] == ["kept-index"]


def test_mask_api_key_handles_short_values():
    assert mask_api_key("short") == "*****"
    assert mask_api_key("sk-123456789") == "sk-12…6789"
