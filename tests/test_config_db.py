from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError
from sqlalchemy import inspect, text

from app.config import Settings
from app.db import create_engine_and_session, init_db


def test_settings_defaults(required_env: None):
    settings = Settings(_env_file=None)

    assert settings.cliproxy_host == "host.docker.internal"
    assert settings.cliproxy_port == 8317
    assert settings.cliproxy_queue == "queue"
    assert settings.database_url == "sqlite:////data/usage.db"
    assert settings.api_error_log_directory == "/upstream-logs/instance2"
    assert settings.app_timezone == "Asia/Shanghai"
    assert settings.admin_username == "admin"
    assert settings.port == 9000
    assert settings.consumer_enabled is True
    assert settings.consumer_idle_seconds == 0.5


def test_instance1_channel_can_write_to_consolidated_instance2_stream(
    required_env: None, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CLIPROXY_INSTANCE1_ENABLED", "true")
    monkeypatch.setenv("CLIPROXY_INSTANCE1_NAME", "示例实例")
    monkeypatch.setenv("CLIPROXY_HOST", "proxy.internal.example")
    monkeypatch.setenv("CLIPROXY_PORT", "8318")
    monkeypatch.setenv("CLIPROXY_QUEUE", "usage")
    monkeypatch.setenv("CLIPROXY_INSTANCE1_USAGE_INSTANCE_ID", "instance2")
    monkeypatch.setenv("CLIPROXY_INSTANCE2_ENABLED", "true")

    settings = Settings(_env_file=None)
    instances = {instance.id: instance for instance in settings.proxy_instances()}

    assert set(instances) == {"instance1", "instance2"}
    assert instances["instance1"].host == "proxy.internal.example"
    assert instances["instance1"].port == 8318
    assert instances["instance1"].queue == "usage"
    assert instances["instance1"].usage_instance_id == "instance2"
    assert instances["instance2"].usage_instance_id == "instance2"


def test_required_secrets_are_validated(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CLIPROXY_MANAGEMENT_KEY", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)

    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)

    missing = {item["loc"][0] for item in error.value.errors()}
    assert missing == {
        "CLIPROXY_MANAGEMENT_KEY",
        "ADMIN_PASSWORD",
        "SESSION_SECRET",
    }


def test_session_secret_must_be_at_least_32_characters(
    required_env: None, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SESSION_SECRET", "too-short")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_init_db_creates_required_tables(sqlite_settings):
    engine, _ = create_engine_and_session(sqlite_settings)
    init_db(engine)

    assert set(inspect(engine).get_table_names()) == {
        "api_keys",
        "usage_records",
        "conversation_input_records",
        "daily_usage_archives",
        "five_minute_usage_archives",
        "hourly_usage_archives",
        "usage_summary_cursor",
        "account_quota_snapshots",
        "account_quota_cycles",
        "account_quota_cycle_model_usage",
        "ingest_errors",
        "account_health_config",
        "account_health_checks",
        "history_imports",
        "model_price_overrides",
    }
    assert "cached_input_tokens" in {
        column["name"] for column in inspect(engine).get_columns("usage_records")
    }
    assert {"content", "api_key_id", "occurred_at"} <= {
        column["name"]
        for column in inspect(engine).get_columns("conversation_input_records")
    }
    assert "cached_input_tokens" in {
        column["name"]
        for column in inspect(engine).get_columns("daily_usage_archives")
    }
    assert {
        "quota_cycle_last_record_id",
        "quota_cycles_ready",
        "quota_cycles_history_reconciled",
        "hourly_summary_last_record_id",
        "hourly_summary_ready",
        "five_minute_summary_last_record_id",
        "five_minute_summary_ready",
        "long_context_pricing_backfilled",
    } <= {
        column["name"]
        for column in inspect(engine).get_columns("usage_summary_cursor")
    }
    for table_name in (
        "daily_usage_archives",
        "hourly_usage_archives",
        "five_minute_usage_archives",
    ):
        assert {
            "long_context_input_tokens",
            "long_context_cached_input_tokens",
            "long_context_output_tokens",
        } <= {
            column["name"] for column in inspect(engine).get_columns(table_name)
        }
    assert {"account_key", "estimated_cost_usd"} <= {
        column["name"]
        for column in inspect(engine).get_columns("account_quota_cycles")
    }


def test_sqlite_pragmas_are_enabled(sqlite_settings):
    engine, _ = create_engine_and_session(sqlite_settings)
    init_db(engine)

    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
        assert connection.execute(text("PRAGMA busy_timeout")).scalar_one() == 5000
        assert connection.execute(text("PRAGMA journal_mode")).scalar_one().lower() == "wal"


def test_database_survives_engine_recreation(sqlite_settings):
    engine, _ = create_engine_and_session(sqlite_settings)
    init_db(engine)
    database_path = sqlite_settings.database_url.removeprefix("sqlite:///")
    engine.dispose()

    with sqlite3.connect(database_path) as connection:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

    assert {
        "api_keys",
        "usage_records",
        "ingest_errors",
        "account_health_config",
        "account_health_checks",
        "history_imports",
    } <= names

