from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    api_key: Mapped[str] = mapped_column(Text, unique=True, index=True)
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    monthly_quota: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    usage_records: Mapped[list[UsageRecord]] = relationship(
        back_populates="api_key", cascade="all, delete-orphan"
    )
    conversation_inputs: Mapped[list[ConversationInputRecord]] = relationship(
        back_populates="api_key", cascade="all, delete-orphan"
    )


class UsageRecord(Base):
    __tablename__ = "usage_records"
    __table_args__ = (
        Index("ix_usage_key_occurred", "api_key_id", "occurred_at"),
        Index("ix_usage_occurred_at", "occurred_at"),
        Index("ix_usage_model", "model"),
        Index("ix_usage_account_occurred", "auth_index", "occurred_at"),
        Index("ix_usage_instance_occurred", "instance_id", "occurred_at"),
        CheckConstraint("input_tokens >= 0", name="ck_usage_input_tokens"),
        CheckConstraint("cached_input_tokens >= 0", name="ck_usage_cached_input_tokens"),
        CheckConstraint("output_tokens >= 0", name="ck_usage_output_tokens"),
        CheckConstraint("total_tokens >= 0", name="ck_usage_total_tokens"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[str] = mapped_column(
        String(40), default="instance1", index=True
    )
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), index=True)
    request_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    account_source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    auth_index: Mapped[str | None] = mapped_column(String(255), nullable=True)
    primary_used_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    secondary_used_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    primary_over_secondary_limit_percent: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )
    primary_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    secondary_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    credits_balance: Mapped[float | None] = mapped_column(Float, nullable=True)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    total_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    raw_json: Mapped[str] = mapped_column(Text)

    api_key: Mapped[ApiKey] = relationship(back_populates="usage_records")


class ConversationInputRecord(Base):
    __tablename__ = "conversation_input_records"
    __table_args__ = (
        Index("ix_conversation_input_occurred", "occurred_at"),
        Index("ix_conversation_input_key_occurred", "api_key_id", "occurred_at"),
        Index("ix_conversation_input_request", "request_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(40), default="instance2")
    api_key_id: Mapped[int] = mapped_column(
        ForeignKey("api_keys.id", ondelete="CASCADE"), index=True
    )
    request_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    api_key: Mapped[ApiKey] = relationship(back_populates="conversation_inputs")


class DailyUsageArchive(Base):
    __tablename__ = "daily_usage_archives"
    __table_args__ = (
        Index("ix_usage_archive_day", "usage_date"),
        Index("ix_usage_archive_key_day", "api_key_id", "usage_date"),
        Index("ix_usage_archive_instance_day", "instance_id", "usage_date"),
        Index("ix_usage_archive_account_day", "instance_id", "auth_index", "usage_date"),
        Index("uq_usage_archive_dimension", "usage_date", "instance_id", "api_key_id", "model", "account_source", "auth_index", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    usage_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    instance_id: Mapped[str] = mapped_column(String(40), default="instance1")
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), index=True)
    model: Mapped[str] = mapped_column(String(255), default="")
    account_source: Mapped[str] = mapped_column(String(255), default="")
    auth_index: Mapped[str] = mapped_column(String(255), default="")
    requests: Mapped[int] = mapped_column(BigInteger, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    total_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)


class HourlyUsageArchive(Base):
    """Per-user/model hourly totals used by the interactive dashboard chart."""

    __tablename__ = "hourly_usage_archives"
    __table_args__ = (
        Index("ix_usage_hourly_hour", "usage_hour"),
        Index("ix_usage_hourly_key_hour", "api_key_id", "usage_hour"),
        Index("ix_usage_hourly_instance_hour", "instance_id", "usage_hour"),
        Index(
            "uq_usage_hourly_dimension",
            "usage_hour",
            "instance_id",
            "api_key_id",
            "model",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    usage_hour: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    instance_id: Mapped[str] = mapped_column(String(40), default="instance1")
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), index=True)
    model: Mapped[str] = mapped_column(String(255), default="")
    requests: Mapped[int] = mapped_column(BigInteger, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    total_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)


class FiveMinuteUsageArchive(Base):
    """Per-user/model five-minute totals for high-resolution trend queries."""

    __tablename__ = "five_minute_usage_archives"
    __table_args__ = (
        Index("ix_usage_5m_bucket", "usage_bucket"),
        Index("ix_usage_5m_key_bucket", "api_key_id", "usage_bucket"),
        Index("ix_usage_5m_instance_bucket", "instance_id", "usage_bucket"),
        Index(
            "uq_usage_5m_dimension",
            "usage_bucket",
            "instance_id",
            "api_key_id",
            "model",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    usage_bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    instance_id: Mapped[str] = mapped_column(String(40), default="instance1")
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), index=True)
    model: Mapped[str] = mapped_column(String(255), default="")
    requests: Mapped[int] = mapped_column(BigInteger, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    total_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    long_context_output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)


class UsageSummaryCursor(Base):
    """Tracks the last raw record copied into the low-cost daily summary."""

    __tablename__ = "usage_summary_cursor"

    id: Mapped[int] = mapped_column(primary_key=True)
    last_record_id: Mapped[int] = mapped_column(BigInteger, default=0)
    is_ready: Mapped[bool] = mapped_column(default=False)
    account_metadata_backfilled: Mapped[bool] = mapped_column(default=False)
    cached_tokens_backfilled: Mapped[bool] = mapped_column(default=False)
    quota_cycle_last_record_id: Mapped[int] = mapped_column(BigInteger, default=0)
    quota_cycles_ready: Mapped[bool] = mapped_column(default=False)
    quota_cycles_history_reconciled: Mapped[bool] = mapped_column(default=False)
    hourly_summary_last_record_id: Mapped[int] = mapped_column(BigInteger, default=0)
    hourly_summary_ready: Mapped[bool] = mapped_column(default=False)
    five_minute_summary_last_record_id: Mapped[int] = mapped_column(
        BigInteger, default=0
    )
    five_minute_summary_ready: Mapped[bool] = mapped_column(default=False)
    long_context_pricing_backfilled: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AccountQuotaSnapshot(Base):
    """Latest quota response for one upstream account."""

    __tablename__ = "account_quota_snapshots"
    __table_args__ = (
        Index(
            "uq_account_quota_snapshot_dimension",
            "instance_id",
            "account_source",
            "auth_index",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(40), default="instance1")
    account_source: Mapped[str] = mapped_column(String(255), default="")
    auth_index: Mapped[str] = mapped_column(String(255))
    latest_record_id: Mapped[int] = mapped_column(BigInteger)
    latest_occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    primary_used_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    secondary_used_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    primary_over_secondary_limit_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    primary_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    secondary_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    credits_balance: Mapped[float | None] = mapped_column(Float, nullable=True)


class AccountQuotaCycle(Base):
    """Persisted usage totals for one observed upstream quota-reset cycle."""

    __tablename__ = "account_quota_cycles"
    __table_args__ = (
        Index(
            "ix_account_quota_cycle_account",
            "instance_id",
            "account_key",
            "quota_window",
            "cycle_started_at",
        ),
        Index(
            "ix_account_quota_cycle_open",
            "instance_id",
            "account_key",
            "is_open",
        ),
        Index(
            "ix_account_quota_cycle_started",
            "instance_id",
            "cycle_started_at",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(40), default="instance1")
    account_key: Mapped[str] = mapped_column(String(520), default="", index=True)
    account_source: Mapped[str] = mapped_column(String(255), default="")
    auth_index: Mapped[str] = mapped_column(String(255))
    quota_window: Mapped[str] = mapped_column(String(20))
    cycle_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cycle_ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_observed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_observed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_used_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_used_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    peak_used_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    reported_reset_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    start_record_id: Mapped[int] = mapped_column(BigInteger)
    last_record_id: Mapped[int] = mapped_column(BigInteger)
    requests: Mapped[int] = mapped_column(BigInteger, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    total_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    estimated_cost_usd: Mapped[str | None] = mapped_column(
        String(40), nullable=True
    )
    start_reason: Mapped[str] = mapped_column(String(80), default="first_activity")
    reset_confidence: Mapped[str] = mapped_column(String(20), default="partial")
    is_open: Mapped[bool] = mapped_column(default=True)
    model_usages: Mapped[list[AccountQuotaCycleModelUsage]] = relationship(
        back_populates="cycle", cascade="all, delete-orphan", lazy="selectin"
    )


class AccountQuotaCycleModelUsage(Base):
    """Model-level token and cost totals retained inside one quota cycle."""

    __tablename__ = "account_quota_cycle_model_usage"
    __table_args__ = (
        Index(
            "uq_account_quota_cycle_model",
            "cycle_id",
            "model",
            unique=True,
        ),
        Index("ix_account_quota_cycle_model_cycle", "cycle_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    cycle_id: Mapped[int] = mapped_column(
        ForeignKey("account_quota_cycles.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str] = mapped_column(String(255), default="未知模型")
    requests: Mapped[int] = mapped_column(BigInteger, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    total_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    estimated_cost_usd: Mapped[str | None] = mapped_column(String(40), nullable=True)

    cycle: Mapped[AccountQuotaCycle] = relationship(back_populates="model_usages")


class IngestError(Base):
    __tablename__ = "ingest_errors"

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[str] = mapped_column(
        String(40), default="instance1", index=True
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    error_type: Mapped[str] = mapped_column(String(80))
    error_message: Mapped[str] = mapped_column(String(1000))
    raw_payload: Mapped[str] = mapped_column(Text)


class AccountHealthConfig(Base):
    __tablename__ = "account_health_config"

    id: Mapped[int] = mapped_column(primary_key=True)
    auto_check_enabled: Mapped[bool] = mapped_column(default=False)
    interval_seconds: Mapped[int] = mapped_column(default=300)
    timeout_seconds: Mapped[int] = mapped_column(default=30)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AccountHealthCheck(Base):
    __tablename__ = "account_health_checks"
    __table_args__ = (
        Index("ix_account_health_index_checked", "account_index", "checked_at"),
        Index("ix_account_health_checked", "checked_at"),
        Index("ix_account_health_instance_checked", "instance_id", "checked_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[str] = mapped_column(
        String(40), default="instance1", index=True
    )
    account_name: Mapped[str] = mapped_column(String(255))
    account_index: Mapped[str] = mapped_column(String(255), index=True)
    source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(40), index=True)
    latency_ms: Mapped[int | None] = mapped_column(nullable=True)
    success_count: Mapped[int] = mapped_column(default=0)
    failed_count: Mapped[int] = mapped_column(default=0)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")


class HistoryImport(Base):
    __tablename__ = "history_imports"

    instance_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    source_path: Mapped[str] = mapped_column(String(500))
    source_records: Mapped[int] = mapped_column(default=0)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ModelPriceOverride(Base):
    """Administrator-managed model price, stored as strings to keep Decimal
    precision and applied on top of the built-in price table."""

    __tablename__ = "model_price_overrides"

    id: Mapped[int] = mapped_column(primary_key=True)
    model: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    input_per_million: Mapped[str] = mapped_column(String(40))
    cached_input_per_million: Mapped[str | None] = mapped_column(
        String(40), nullable=True
    )
    output_per_million: Mapped[str] = mapped_column(String(40))
    source: Mapped[str] = mapped_column(String(120), default="自定义")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

