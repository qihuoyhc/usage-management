from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import Base


def _ensure_sqlite_parent(database_url: str) -> None:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database:
        return
    if url.database == ":memory:":
        return
    Path(url.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def create_engine_and_session(
    settings: Settings,
) -> tuple[Engine, sessionmaker[Session]]:
    _ensure_sqlite_parent(settings.database_url)
    engine = create_engine(
        settings.database_url,
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite(dbapi_connection, _connection_record) -> None:
        if not isinstance(dbapi_connection, sqlite3.Connection):
            return
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)
    if engine.dialect.name != "sqlite":
        return

    required_columns = {
        "instance_id": "VARCHAR(40) NOT NULL DEFAULT 'instance1'",
        "account_source": "VARCHAR(255)",
        "auth_index": "VARCHAR(255)",
        "primary_used_percent": "FLOAT",
        "secondary_used_percent": "FLOAT",
        "primary_over_secondary_limit_percent": "FLOAT",
        "primary_reset_at": "DATETIME",
        "secondary_reset_at": "DATETIME",
        "credits_balance": "FLOAT",
        "cached_input_tokens": "BIGINT NOT NULL DEFAULT 0",
    }
    existing_columns = {
        column["name"] for column in inspect(engine).get_columns("usage_records")
    }
    with engine.begin() as connection:
        for name, column_type in required_columns.items():
            if name not in existing_columns:
                connection.execute(
                    text(f"ALTER TABLE usage_records ADD COLUMN {name} {column_type}")
                )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_usage_account_occurred "
                "ON usage_records (auth_index, occurred_at)"
            )
        )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_usage_instance_occurred "
                "ON usage_records (instance_id, occurred_at)"
            )
        )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_usage_archive_account_day "
                "ON daily_usage_archives (instance_id, auth_index, usage_date)"
            )
        )
        for table_name in ("ingest_errors", "account_health_checks"):
            columns = {
                column["name"] for column in inspect(engine).get_columns(table_name)
            }
            if "instance_id" not in columns:
                connection.execute(
                    text(
                        f"ALTER TABLE {table_name} ADD COLUMN instance_id "
                        "VARCHAR(40) NOT NULL DEFAULT 'instance1'"
                    )
                )
        health_columns = {
            column["name"] for column in inspect(engine).get_columns("account_health_checks")
        }
        for name in ("reset_at", "expires_at"):
            if name not in health_columns:
                connection.execute(
                    text(f"ALTER TABLE account_health_checks ADD COLUMN {name} DATETIME")
                )
        summary_columns = {
            column["name"]
            for column in inspect(engine).get_columns("usage_summary_cursor")
        }
        if "is_ready" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN is_ready BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "account_metadata_backfilled" not in summary_columns:
            # Older deployments already ran this migration during prior starts.
            # Mark them done so a restart never rescans the full detail table.
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN account_metadata_backfilled BOOLEAN NOT NULL DEFAULT 1"
                )
            )
        if "cached_tokens_backfilled" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN cached_tokens_backfilled BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "quota_cycle_last_record_id" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN quota_cycle_last_record_id BIGINT NOT NULL DEFAULT 0"
                )
            )
        if "quota_cycles_ready" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN quota_cycles_ready BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "quota_cycles_history_reconciled" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN quota_cycles_history_reconciled BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "hourly_summary_last_record_id" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN hourly_summary_last_record_id BIGINT NOT NULL DEFAULT 0"
                )
            )
        if "hourly_summary_ready" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN hourly_summary_ready BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "five_minute_summary_last_record_id" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN five_minute_summary_last_record_id "
                    "BIGINT NOT NULL DEFAULT 0"
                )
            )
        if "five_minute_summary_ready" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN five_minute_summary_ready BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "long_context_pricing_backfilled" not in summary_columns:
            connection.execute(
                text(
                    "ALTER TABLE usage_summary_cursor "
                    "ADD COLUMN long_context_pricing_backfilled "
                    "BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        connection.execute(
            text("DROP INDEX IF EXISTS ix_hourly_usage_archives_usage_hour")
        )
        archive_columns = {
            column["name"]
            for column in inspect(engine).get_columns("daily_usage_archives")
        }
        if "cached_input_tokens" not in archive_columns:
            connection.execute(
                text(
                    "ALTER TABLE daily_usage_archives "
                    "ADD COLUMN cached_input_tokens BIGINT NOT NULL DEFAULT 0"
                )
            )
        for table_name in (
            "daily_usage_archives",
            "hourly_usage_archives",
            "five_minute_usage_archives",
        ):
            table_columns = {
                column["name"] for column in inspect(engine).get_columns(table_name)
            }
            for column_name in (
                "long_context_input_tokens",
                "long_context_cached_input_tokens",
                "long_context_output_tokens",
            ):
                if column_name not in table_columns:
                    connection.execute(
                        text(
                            f"ALTER TABLE {table_name} ADD COLUMN {column_name} "
                            "BIGINT NOT NULL DEFAULT 0"
                        )
                    )
        cycle_columns = {
            column["name"]
            for column in inspect(engine).get_columns("account_quota_cycles")
        }
        rebuild_quota_cycles = False
        if "account_key" not in cycle_columns:
            connection.execute(
                text(
                    "ALTER TABLE account_quota_cycles "
                    "ADD COLUMN account_key VARCHAR(520) NOT NULL DEFAULT ''"
                )
            )
            connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_account_quota_cycles_account_key "
                    "ON account_quota_cycles (account_key)"
                )
            )
            # Existing SQLite databases still have these index names bound to
            # the retired auth_index layout. Recreate them once during upgrade.
            connection.execute(
                text("DROP INDEX IF EXISTS ix_account_quota_cycle_account")
            )
            connection.execute(
                text("DROP INDEX IF EXISTS ix_account_quota_cycle_open")
            )
            connection.execute(
                text(
                    "CREATE INDEX ix_account_quota_cycle_account ON "
                    "account_quota_cycles "
                    "(instance_id, account_key, quota_window, cycle_started_at)"
                )
            )
            connection.execute(
                text(
                    "CREATE INDEX ix_account_quota_cycle_open ON "
                    "account_quota_cycles (instance_id, account_key, is_open)"
                )
            )
            rebuild_quota_cycles = True
        if "estimated_cost_usd" not in cycle_columns:
            connection.execute(
                text(
                    "ALTER TABLE account_quota_cycles "
                    "ADD COLUMN estimated_cost_usd VARCHAR(40)"
                )
            )
            # Quota cycles are derived summaries. Rebuild the retained window
            # once so pre-upgrade cycles gain model-aware cost totals and old
            # secondary-window rows disappear from the primary-only feature.
            rebuild_quota_cycles = True
        if rebuild_quota_cycles:
            connection.execute(text("DELETE FROM account_quota_cycles"))
            connection.execute(
                text(
                    "UPDATE usage_summary_cursor SET "
                    "quota_cycle_last_record_id = 0, quota_cycles_ready = 0, "
                    "quota_cycles_history_reconciled = 0"
                )
            )
        cycle_count = int(
            connection.execute(text("SELECT COUNT(*) FROM account_quota_cycles")).scalar()
            or 0
        )
        cycle_model_count = int(
            connection.execute(
                text("SELECT COUNT(*) FROM account_quota_cycle_model_usage")
            ).scalar()
            or 0
        )
        if cycle_count and not cycle_model_count:
            # This derived table was introduced after quota cycles already
            # existed. Rebuild only cycle summaries from retained raw usage.
            connection.execute(text("DELETE FROM account_quota_cycles"))
            connection.execute(
                text(
                    "UPDATE usage_summary_cursor "
                    "SET quota_cycle_last_record_id = 0, quota_cycles_ready = 0, "
                    "quota_cycles_history_reconciled = 0"
                )
            )

