from __future__ import annotations

import json
from decimal import Decimal
from threading import RLock
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Generic, TypeVar
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, and_, case, cast, delete, func, literal, or_, select, union_all, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    AccountHealthCheck,
    AccountHealthConfig,
    AccountQuotaCycle,
    AccountQuotaCycleModelUsage,
    AccountQuotaSnapshot,
    ApiKey,
    ConversationInputRecord,
    DailyUsageArchive,
    FiveMinuteUsageArchive,
    HourlyUsageArchive,
    IngestError,
    ModelPriceOverride,
    UsageRecord,
    UsageSummaryCursor,
)
from app.parser import UsageEvent, extract_account_metadata, extract_cached_input_tokens
from app.pricing import (
    LONG_CONTEXT_EFFECTIVE_AT,
    LONG_CONTEXT_INPUT_THRESHOLD,
    ModelPrice,
    estimate_cost_usd,
    estimate_input_cost_usd,
    estimate_output_cost_usd,
    get_model_price,
    is_long_context_request,
    remove_price_override,
    set_price_override,
    sync_price_overrides,
)


T = TypeVar("T")
UTC = timezone.utc
ApiKeyScope = int | tuple[int, ...] | list[int] | None
SYNTHETIC_USER_CONTEXT_MARKERS = (
    "<environment_context",
    "<app-context",
    "<skills_instructions",
    "<permissions instructions",
    "<collaboration_mode",
    "<plugins_instructions",
    "<system-reminder",
    "\n# agents.md instructions for ",
    "<multi_agent_mode",
    "agents.md",
    "assistant:",
    "analysis:",
    "tool_call",
    "script completed",
    "wall time",
)


def _visible_user_input(content: str) -> str:
    value = content.strip()
    lowered = value.casefold()
    cut_positions = [
        position
        for marker in SYNTHETIC_USER_CONTEXT_MARKERS
        if (position := lowered.find(marker)) >= 0
    ]
    if cut_positions:
        value = value[: min(cut_positions)].rstrip()
    return value


@dataclass(frozen=True, slots=True)
class Page(Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


@dataclass(frozen=True, slots=True)
class KeySummary:
    id: int
    masked_key: str
    display_name: str | None
    monthly_quota: int | None
    current_month_tokens: int
    current_month_requests: int
    current_month_cost_usd: str | None
    quota_reached: bool
    last_seen_at: datetime
    total_requests: int
    total_tokens: int
    total_cost_usd: str | None

    @property
    def current_month_average_tokens(self) -> int:
        if not self.current_month_requests:
            return 0
        return self.current_month_tokens // self.current_month_requests

    @property
    def total_average_tokens(self) -> int:
        if not self.total_requests:
            return 0
        return self.total_tokens // self.total_requests


@dataclass(frozen=True, slots=True)
class KeyChoice:
    id: int
    masked_key: str
    display_name: str | None


@dataclass(frozen=True, slots=True)
class KeyDetail:
    id: int
    api_key: str
    masked_key: str
    display_name: str | None
    monthly_quota: int | None
    current_month_tokens: int
    current_month_requests: int
    quota_reached: bool
    total_requests: int
    total_tokens: int
    total_cost_usd: str | None
    first_seen_at: datetime
    last_seen_at: datetime

    @property
    def current_month_average_tokens(self) -> int:
        if not self.current_month_requests:
            return 0
        return self.current_month_tokens // self.current_month_requests

    @property
    def total_average_tokens(self) -> int:
        if not self.total_requests:
            return 0
        return self.total_tokens // self.total_requests


@dataclass(frozen=True, slots=True)
class RecordSummary:
    id: int
    instance_id: str
    api_key_id: int
    masked_key: str
    request_id: str | None
    model: str | None
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: str | None
    occurred_at: datetime
    account_source: str | None
    auth_index: str | None
    primary_used_percent: float | None
    secondary_used_percent: float | None
    primary_over_secondary_limit_percent: float | None
    primary_reset_at: datetime | None
    secondary_reset_at: datetime | None
    credits_balance: float | None


@dataclass(frozen=True, slots=True)
class RecordDetail(RecordSummary):
    api_key: str
    ingested_at: datetime
    raw_json: str


@dataclass(frozen=True, slots=True)
class ReportRow:
    period: str
    requests: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cached_input_tokens: int = 0
    estimated_cost_usd: str | None = None


@dataclass(frozen=True, slots=True)
class KeyReportTotal:
    api_key_id: int
    masked_key: str
    display_name: str | None
    requests: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: str | None = None


@dataclass(frozen=True, slots=True)
class ModelReportTotal:
    model: str
    total_tokens: int


@dataclass(frozen=True, slots=True)
class ModelUsageRow:
    model: str
    requests: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    total_tokens: int
    input_cost_usd: str | None
    output_cost_usd: str | None
    estimated_cost_usd: str | None
    price_model: str | None
    average_tokens: float
    percent: float


@dataclass(frozen=True, slots=True)
class KeyModelUsage:
    api_key_id: int
    masked_key: str
    display_name: str | None
    total_tokens: int
    estimated_cost_usd: str | None
    models: list[ModelUsageRow]


@dataclass(frozen=True, slots=True)
class AccountModelUsage:
    instance_id: str
    account_source: str | None
    auth_index: str
    total_tokens: int
    estimated_cost_usd: str | None
    primary_used_percent: float | None
    secondary_used_percent: float | None
    primary_over_secondary_limit_percent: float | None
    primary_reset_at: datetime | None
    secondary_reset_at: datetime | None
    credits_balance: float | None
    first_usage_at: datetime
    last_usage_at: datetime
    models: list[ModelUsageRow]

    @property
    def total_requests(self) -> int:
        return sum(model.requests for model in self.models)

    @property
    def average_tokens(self) -> int:
        return self.total_tokens // self.total_requests if self.total_requests else 0

    @property
    def cached_input_percent(self) -> float:
        input_tokens = sum(model.input_tokens for model in self.models)
        cached_tokens = sum(model.cached_input_tokens for model in self.models)
        return cached_tokens / input_tokens * 100 if input_tokens else 0.0


@dataclass(frozen=True, slots=True)
class AccountPeriodUsage:
    """Request and token totals for one upstream account."""

    today_requests: int
    today_tokens: int
    week_requests: int
    week_tokens: int
    month_requests: int
    month_tokens: int
    today_cost_usd: str | None
    week_cost_usd: str | None
    month_cost_usd: str | None


@dataclass(frozen=True, slots=True)
class AccountQuotaCycleRow:
    id: int
    instance_id: str
    account_source: str | None
    auth_index: str
    quota_window: str
    cycle_started_at: datetime
    cycle_ended_at: datetime | None
    first_observed_at: datetime | None
    last_observed_at: datetime | None
    last_activity_at: datetime
    first_used_percent: float | None
    last_used_percent: float | None
    peak_used_percent: float | None
    reported_reset_at: datetime | None
    requests: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: str | None
    start_reason: str
    reset_confidence: str
    is_open: bool
    models: list[AccountQuotaCycleModelRow]

    @property
    def observed_used_increase(self) -> float | None:
        if self.first_used_percent is None or self.last_used_percent is None:
            return None
        return max(self.last_used_percent - self.first_used_percent, 0.0)


@dataclass(frozen=True, slots=True)
class QuotaResetDecision:
    detected: bool
    reason: str | None = None
    confidence: str | None = None


@dataclass(frozen=True, slots=True)
class AccountQuotaCycleModelRow:
    model: str
    requests: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: str | None
    percent: float


@dataclass(frozen=True, slots=True)
class DailyTokenPoint:
    period: str
    total_tokens: int
    estimated_cost_usd: str | None
    requests: int = 0


@dataclass(frozen=True, slots=True)
class KeyDailySeries:
    api_key_id: int
    masked_key: str
    display_name: str | None
    label: str
    points: list[DailyTokenPoint]


@dataclass(frozen=True, slots=True)
class AccountHealthConfigState:
    auto_check_enabled: bool
    interval_seconds: int
    timeout_seconds: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AccountHealthResult:
    account_name: str
    account_index: str
    source: str | None
    status: str
    latency_ms: int | None
    error_message: str | None
    checked_at: datetime
    raw_json: str
    instance_id: str = "instance1"
    reset_at: datetime | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class UserInputRow:
    id: int
    api_key_id: int
    masked_key: str
    display_name: str | None
    request_id: str | None
    model: str | None
    content: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class UserInputUserSummary:
    api_key_id: int
    masked_key: str
    display_name: str | None
    input_count: int
    latest_at: datetime
    instance_id: str = "instance1"
    reset_at: datetime | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AccountHealthSummary:
    instance_id: str
    account_name: str
    account_index: str
    source: str | None
    status: str
    latency_ms: int | None
    last_check_time: datetime
    success_count: int
    failed_count: int
    error_message: str | None
    reset_at: datetime | None
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class AccountHealthCheckRow:
    id: int
    instance_id: str
    account_name: str
    account_index: str
    source: str | None
    status: str
    latency_ms: int | None
    success_count: int
    failed_count: int
    error_message: str | None
    reset_at: datetime | None
    expires_at: datetime | None
    checked_at: datetime
    raw_json: str


@dataclass(frozen=True, slots=True)
class ArchivedAccountSummary:
    instance_id: str
    account_index: str
    account_name: str
    account_source: str | None
    last_status: str | None
    last_seen_at: datetime
    cycle_count: int
    requests: int
    total_tokens: int
    estimated_cost_usd: str | None


@dataclass(frozen=True, slots=True)
class AnomalyRow:
    api_key_id: int
    masked_key: str
    display_name: str | None
    model: str
    period_start: datetime
    period_end: datetime
    requests: int
    total_tokens: int
    max_tokens: int
    previous_tokens: int
    ratio: float | None
    reason: str


@dataclass(frozen=True, slots=True)
class DashboardSummary:
    current_month_requests: int
    current_month_tokens: int
    current_week_tokens: int
    current_month_cost_usd: str | None
    historical_total_tokens: int
    historical_cost_usd: str | None
    active_keys: int
    quota_reached_keys: int


@dataclass(frozen=True, slots=True)
class KeyPeriodUsage:
    id: int
    masked_key: str
    display_name: str | None
    monthly_quota: int | None
    today_tokens: int
    current_week_tokens: int
    current_month_requests: int
    current_month_tokens: int
    current_month_cost_usd: str | None
    total_tokens: int

    @property
    def current_month_average_tokens(self) -> int:
        if not self.current_month_requests:
            return 0
        return self.current_month_tokens // self.current_month_requests

    @property
    def total_average_tokens(self) -> int:
        if not self.total_requests:
            return 0
        return self.total_tokens // self.total_requests


def mask_api_key(value: str) -> str:
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:5]}…{value[-4:]}"


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def detect_quota_reset(
    previous_percent: float | None,
    current_percent: float | None,
    previous_reset_at: datetime | None,
    current_reset_at: datetime | None,
    *,
    observed_at: datetime,
) -> QuotaResetDecision:
    """Detect a new quota cycle from corroborating percentage/time signals.

    The upstream used-percent value should be monotonic inside one cycle. Small
    decreases are treated as header jitter. Missing quota data is deliberately
    not converted to zero because WebSocket responses may omit quota headers.
    """
    observed = _utc(observed_at)
    previous_reset = _utc(previous_reset_at) if previous_reset_at else None
    current_reset = _utc(current_reset_at) if current_reset_at else None
    if (
        previous_reset
        and current_reset
        and current_reset - previous_reset >= timedelta(hours=6)
    ):
        return QuotaResetDecision(True, "reset_time_advanced", "high")

    if previous_percent is None or current_percent is None:
        return QuotaResetDecision(False)

    previous = float(previous_percent)
    current = float(current_percent)
    drop = previous - current
    if drop <= 0:
        return QuotaResetDecision(False)

    reset_time_changed = bool(
        previous_reset
        and current_reset
        and abs((current_reset - previous_reset).total_seconds()) >= 3600
    )
    previous_reset_passed = bool(
        previous_reset and observed >= previous_reset - timedelta(minutes=5)
    )

    if previous >= 90 and current <= 20:
        return QuotaResetDecision(True, "high_to_low", "high")
    if drop >= 70 and current <= 30:
        return QuotaResetDecision(True, "large_percent_drop", "high")
    if previous_reset_passed and drop >= 5 and current <= 10:
        return QuotaResetDecision(True, "scheduled_reset_with_drop", "high")
    if drop >= 50 and current <= 20:
        return QuotaResetDecision(True, "large_percent_drop", "medium")
    if drop >= 25 and current <= 10:
        return QuotaResetDecision(True, "low_after_drop", "medium")
    if reset_time_changed and drop >= 10 and current <= 5:
        return QuotaResetDecision(True, "reset_time_changed_with_drop", "medium")
    if reset_time_changed and drop >= 20:
        return QuotaResetDecision(True, "reset_time_changed_with_drop", "medium")
    if previous_reset_passed and drop >= 15 and current <= 30:
        return QuotaResetDecision(True, "scheduled_reset_with_drop", "medium")
    return QuotaResetDecision(False)


def _day_bounds(day: date, local_timezone: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=local_timezone)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=local_timezone)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _range_bounds(
    start: date | datetime,
    end: date | datetime,
    local_timezone: ZoneInfo,
) -> tuple[datetime, datetime]:
    """Return a half-open UTC range; a datetime end includes its whole second."""
    start_utc = (
        _utc(start)
        if isinstance(start, datetime)
        else _day_bounds(start, local_timezone)[0]
    )
    end_utc = (
        _utc(end) + timedelta(seconds=1)
        if isinstance(end, datetime)
        else _day_bounds(end, local_timezone)[1]
    )
    return start_utc, end_utc


def _month_bounds_for_date(
    day: date, local_timezone: ZoneInfo
) -> tuple[datetime, datetime]:
    start_local = datetime(day.year, day.month, 1, tzinfo=local_timezone)
    if day.month == 12:
        end_local = datetime(day.year + 1, 1, 1, tzinfo=local_timezone)
    else:
        end_local = datetime(day.year, day.month + 1, 1, tzinfo=local_timezone)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _current_month_bounds(
    now: datetime, local_timezone: ZoneInfo
) -> tuple[datetime, datetime]:
    return _month_bounds_for_date(_utc(now).astimezone(local_timezone).date(), local_timezone)


def _api_key_condition(scope: ApiKeyScope):
    if scope is None:
        return None
    if isinstance(scope, int):
        return UsageRecord.api_key_id == scope
    ids = tuple(int(item) for item in scope)
    return UsageRecord.api_key_id.in_(ids) if ids else UsageRecord.api_key_id == -1


def _quota_account_key(
    instance_id: str, account_source: str | None, auth_index: str
) -> str:
    """Return the stable quota identity used across rotating auth indexes."""
    source = str(account_source or "").strip()
    if source:
        return f"{instance_id}:source:{source.casefold()}"
    return f"{instance_id}:auth:{auth_index}"


def _long_context_tokens(row: object) -> tuple[int, int, int]:
    input_tokens = int(getattr(row, "input_tokens", 0) or 0)
    if not is_long_context_request(
        input_tokens, getattr(row, "occurred_at", None)
    ):
        return 0, 0, 0
    return (
        input_tokens,
        int(getattr(row, "cached_input_tokens", 0) or 0),
        int(getattr(row, "output_tokens", 0) or 0),
    )


def _long_context_columns(model):
    if model is UsageRecord:
        condition = and_(
            UsageRecord.occurred_at >= LONG_CONTEXT_EFFECTIVE_AT,
            UsageRecord.input_tokens > LONG_CONTEXT_INPUT_THRESHOLD,
        )
        return (
            case((condition, UsageRecord.input_tokens), else_=0),
            case((condition, UsageRecord.cached_input_tokens), else_=0),
            case((condition, UsageRecord.output_tokens), else_=0),
        )
    return (
        model.long_context_input_tokens,
        model.long_context_cached_input_tokens,
        model.long_context_output_tokens,
    )


class UsageRepository:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory
        # Short-lived and bounded: anomaly detection is the one report that
        # needs request-level data to retain 30-minute spike precision.
        self._anomaly_cache: dict[tuple, tuple[datetime, Page[AnomalyRow]]] = {}
        self._anomaly_cache_lock = RLock()

    @staticmethod
    def _add_usage_to_quota_cycle(cycle: AccountQuotaCycle, row: object) -> None:
        cycle.requests = int(cycle.requests or 0) + 1
        cycle.input_tokens = int(cycle.input_tokens or 0) + int(
            getattr(row, "input_tokens", 0) or 0
        )
        cycle.cached_input_tokens = int(cycle.cached_input_tokens or 0) + int(
            getattr(row, "cached_input_tokens", 0) or 0
        )
        cycle.output_tokens = int(cycle.output_tokens or 0) + int(
            getattr(row, "output_tokens", 0) or 0
        )
        cycle.total_tokens = int(cycle.total_tokens or 0) + int(
            getattr(row, "total_tokens", 0) or 0
        )
        row_cost = estimate_cost_usd(
            str(getattr(row, "model", None) or "") or None,
            int(getattr(row, "input_tokens", 0) or 0),
            int(getattr(row, "output_tokens", 0) or 0),
            int(getattr(row, "cached_input_tokens", 0) or 0),
            occurred_at=getattr(row, "occurred_at", None),
        )
        if row_cost is not None:
            cycle.estimated_cost_usd = str(
                Decimal(cycle.estimated_cost_usd or "0") + row_cost
            )
        model = str(getattr(row, "model", None) or "未知模型")
        model_usage = next(
            (item for item in cycle.model_usages if item.model == model), None
        )
        if model_usage is None:
            model_usage = AccountQuotaCycleModelUsage(
                model=model,
                requests=0,
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                total_tokens=0,
                estimated_cost_usd=None,
            )
            cycle.model_usages.append(model_usage)
        model_usage.requests = int(model_usage.requests or 0) + 1
        model_usage.input_tokens = int(model_usage.input_tokens or 0) + int(
            getattr(row, "input_tokens", 0) or 0
        )
        model_usage.cached_input_tokens = int(
            model_usage.cached_input_tokens or 0
        ) + int(getattr(row, "cached_input_tokens", 0) or 0)
        model_usage.output_tokens = int(model_usage.output_tokens or 0) + int(
            getattr(row, "output_tokens", 0) or 0
        )
        model_usage.total_tokens = int(model_usage.total_tokens or 0) + int(
            getattr(row, "total_tokens", 0) or 0
        )
        if row_cost is not None:
            model_usage.estimated_cost_usd = str(
                Decimal(model_usage.estimated_cost_usd or "0") + row_cost
            )
        cycle.last_record_id = max(cycle.last_record_id, int(getattr(row, "id")))
        occurred_at = _utc(getattr(row, "occurred_at"))
        if occurred_at > _utc(cycle.last_activity_at):
            cycle.last_activity_at = occurred_at
        account_source = str(getattr(row, "account_source", None) or "").strip()
        if account_source:
            cycle.account_source = account_source

    @staticmethod
    def _update_hourly_usage(
        session: Session, rows: list[object], timezone_: ZoneInfo
    ) -> None:
        """Increment the compact hourly user/model summary for one raw batch."""
        grouped: dict[tuple[datetime, str, int, str], list[int]] = {}
        for row in rows:
            local_hour = _utc(row.occurred_at).astimezone(timezone_).replace(
                minute=0, second=0, microsecond=0
            )
            key = (
                local_hour.astimezone(UTC),
                str(row.instance_id),
                int(row.api_key_id),
                str(row.model or ""),
            )
            values = grouped.setdefault(key, [0, 0, 0, 0, 0, 0, 0, 0])
            values[0] += 1
            values[1] += int(row.input_tokens or 0)
            values[2] += int(row.cached_input_tokens or 0)
            values[3] += int(row.output_tokens or 0)
            values[4] += int(row.total_tokens or 0)
            long_input, long_cached, long_output = _long_context_tokens(row)
            values[5] += long_input
            values[6] += long_cached
            values[7] += long_output

        for key, values in grouped.items():
            archive = session.execute(
                select(HourlyUsageArchive).where(
                    HourlyUsageArchive.usage_hour == key[0],
                    HourlyUsageArchive.instance_id == key[1],
                    HourlyUsageArchive.api_key_id == key[2],
                    HourlyUsageArchive.model == key[3],
                )
            ).scalar_one_or_none()
            if archive is None:
                archive = HourlyUsageArchive(
                    usage_hour=key[0],
                    instance_id=key[1],
                    api_key_id=key[2],
                    model=key[3],
                    requests=0,
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    total_tokens=0,
                    long_context_input_tokens=0,
                    long_context_cached_input_tokens=0,
                    long_context_output_tokens=0,
                )
                session.add(archive)
            archive.requests = int(archive.requests or 0) + values[0]
            archive.input_tokens = int(archive.input_tokens or 0) + values[1]
            archive.cached_input_tokens = (
                int(archive.cached_input_tokens or 0) + values[2]
            )
            archive.output_tokens = int(archive.output_tokens or 0) + values[3]
            archive.total_tokens = int(archive.total_tokens or 0) + values[4]
            archive.long_context_input_tokens = int(
                archive.long_context_input_tokens or 0
            ) + values[5]
            archive.long_context_cached_input_tokens = int(
                archive.long_context_cached_input_tokens or 0
            ) + values[6]
            archive.long_context_output_tokens = int(
                archive.long_context_output_tokens or 0
            ) + values[7]

    @staticmethod
    def _update_five_minute_usage(
        session: Session, rows: list[object], timezone_: ZoneInfo
    ) -> None:
        """Bulk-upsert compact five-minute user/model totals."""
        grouped: dict[tuple[datetime, str, int, str], list[int]] = {}
        for row in rows:
            local_time = _utc(row.occurred_at).astimezone(timezone_)
            bucket = local_time.replace(
                minute=(local_time.minute // 5) * 5,
                second=0,
                microsecond=0,
            ).astimezone(UTC)
            key = (
                bucket,
                str(row.instance_id),
                int(row.api_key_id),
                str(row.model or ""),
            )
            values = grouped.setdefault(key, [0, 0, 0, 0, 0, 0, 0, 0])
            values[0] += 1
            values[1] += int(row.input_tokens or 0)
            values[2] += int(row.cached_input_tokens or 0)
            values[3] += int(row.output_tokens or 0)
            values[4] += int(row.total_tokens or 0)
            long_input, long_cached, long_output = _long_context_tokens(row)
            values[5] += long_input
            values[6] += long_cached
            values[7] += long_output
        if not grouped:
            return
        statement = sqlite_insert(FiveMinuteUsageArchive).values(
            [
                {
                    "usage_bucket": key[0],
                    "instance_id": key[1],
                    "api_key_id": key[2],
                    "model": key[3],
                    "requests": values[0],
                    "input_tokens": values[1],
                    "cached_input_tokens": values[2],
                    "output_tokens": values[3],
                    "total_tokens": values[4],
                    "long_context_input_tokens": values[5],
                    "long_context_cached_input_tokens": values[6],
                    "long_context_output_tokens": values[7],
                }
                for key, values in grouped.items()
            ]
        )
        excluded = statement.excluded
        session.execute(
            statement.on_conflict_do_update(
                index_elements=(
                    FiveMinuteUsageArchive.usage_bucket,
                    FiveMinuteUsageArchive.instance_id,
                    FiveMinuteUsageArchive.api_key_id,
                    FiveMinuteUsageArchive.model,
                ),
                set_={
                    "requests": FiveMinuteUsageArchive.requests + excluded.requests,
                    "input_tokens": FiveMinuteUsageArchive.input_tokens
                    + excluded.input_tokens,
                    "cached_input_tokens": FiveMinuteUsageArchive.cached_input_tokens
                    + excluded.cached_input_tokens,
                    "output_tokens": FiveMinuteUsageArchive.output_tokens
                    + excluded.output_tokens,
                    "total_tokens": FiveMinuteUsageArchive.total_tokens
                    + excluded.total_tokens,
                    "long_context_input_tokens": FiveMinuteUsageArchive.long_context_input_tokens
                    + excluded.long_context_input_tokens,
                    "long_context_cached_input_tokens": FiveMinuteUsageArchive.long_context_cached_input_tokens
                    + excluded.long_context_cached_input_tokens,
                    "long_context_output_tokens": FiveMinuteUsageArchive.long_context_output_tokens
                    + excluded.long_context_output_tokens,
                },
            )
        )

    @staticmethod
    def _observe_quota_cycle(
        cycle: AccountQuotaCycle,
        *,
        used_percent: float | None,
        reset_at: datetime | None,
        observed_at: datetime,
    ) -> None:
        if used_percent is not None:
            value = float(used_percent)
            if cycle.first_used_percent is None:
                cycle.first_used_percent = value
                cycle.first_observed_at = observed_at
            cycle.last_used_percent = value
            cycle.last_observed_at = observed_at
            cycle.peak_used_percent = (
                value
                if cycle.peak_used_percent is None
                else max(float(cycle.peak_used_percent), value)
            )
        if reset_at is not None:
            candidate = _utc(reset_at)
            if (
                cycle.reported_reset_at is None
                or candidate > _utc(cycle.reported_reset_at)
            ):
                cycle.reported_reset_at = candidate

    def _update_quota_cycles(self, session: Session, rows: list[object]) -> None:
        """Update persisted reset cycles from one bounded raw-record batch."""
        account_keys = {
            _quota_account_key(
                str(row.instance_id),
                str(row.account_source or ""),
                str(row.auth_index),
            )
            for row in rows
            if row.auth_index is not None and str(row.auth_index).strip()
        }
        if not account_keys:
            return

        existing = session.execute(
            select(AccountQuotaCycle)
            .where(
                AccountQuotaCycle.is_open.is_(True),
                AccountQuotaCycle.quota_window == "primary",
                AccountQuotaCycle.account_key.in_(account_keys),
            )
            .order_by(AccountQuotaCycle.cycle_started_at.asc())
        ).scalars().all()
        open_cycles = {
            (cycle.account_key, cycle.quota_window): cycle
            for cycle in existing
            if cycle.account_key in account_keys
        }

        for row in sorted(
            rows, key=lambda item: (_utc(item.occurred_at), int(item.id))
        ):
            if row.auth_index is None or not str(row.auth_index).strip():
                continue
            instance_id = str(row.instance_id)
            auth_index = str(row.auth_index)
            account_source = str(row.account_source or "").strip()
            account_key = _quota_account_key(
                instance_id, account_source, auth_index
            )
            occurred_at = _utc(row.occurred_at)
            # Product view tracks the account's primary quota only. Secondary
            # windows vary between upstream providers and are intentionally
            # excluded from cycle persistence and presentation.
            windows = (("primary", row.primary_used_percent, row.primary_reset_at),)
            for quota_window, used_percent, reset_at in windows:
                key = (account_key, quota_window)
                cycle = open_cycles.get(key)

                decision = QuotaResetDecision(False)
                if cycle is not None and any(
                    value is not None for value in (used_percent, reset_at)
                ):
                    decision = detect_quota_reset(
                        cycle.last_used_percent,
                        float(used_percent) if used_percent is not None else None,
                        cycle.reported_reset_at,
                        reset_at,
                        observed_at=occurred_at,
                    )
                    # Concurrent responses can briefly bounce old quota headers
                    # back in after a real reset (for example 79→0→79→0). Do
                    # not create a second cycle within ten minutes of a reset
                    # that this tracker has already identified.
                    if (
                        decision.detected
                        and cycle.start_reason != "first_activity"
                        and cycle.first_observed_at is not None
                        and occurred_at - _utc(cycle.first_observed_at)
                        < timedelta(minutes=10)
                    ):
                        decision = QuotaResetDecision(False)

                if decision.detected and cycle is not None:
                    previous_reported_reset = (
                        _utc(cycle.reported_reset_at)
                        if cycle.reported_reset_at
                        else None
                    )
                    cycle.is_open = False
                    cycle.cycle_ended_at = occurred_at
                    cycle_start = occurred_at
                    if (
                        previous_reported_reset
                        and _utc(cycle.cycle_started_at) < previous_reported_reset
                        <= occurred_at
                        and occurred_at - previous_reported_reset
                        <= timedelta(days=14)
                    ):
                        cycle_start = previous_reported_reset
                    cycle = AccountQuotaCycle(
                        instance_id=instance_id,
                        account_key=account_key,
                        account_source=account_source,
                        auth_index=auth_index,
                        quota_window=quota_window,
                        cycle_started_at=cycle_start,
                        cycle_ended_at=None,
                        first_observed_at=None,
                        last_observed_at=None,
                        last_activity_at=occurred_at,
                        first_used_percent=None,
                        last_used_percent=None,
                        peak_used_percent=None,
                        reported_reset_at=None,
                        start_record_id=int(row.id),
                        last_record_id=int(row.id),
                        requests=0,
                        input_tokens=0,
                        cached_input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        estimated_cost_usd=None,
                        start_reason=str(decision.reason),
                        reset_confidence=str(decision.confidence),
                        is_open=True,
                    )
                    session.add(cycle)
                    open_cycles[key] = cycle
                elif cycle is None:
                    cycle = AccountQuotaCycle(
                        instance_id=instance_id,
                        account_key=account_key,
                        account_source=account_source,
                        auth_index=auth_index,
                        quota_window=quota_window,
                        cycle_started_at=occurred_at,
                        cycle_ended_at=None,
                        first_observed_at=None,
                        last_observed_at=None,
                        last_activity_at=occurred_at,
                        first_used_percent=None,
                        last_used_percent=None,
                        peak_used_percent=None,
                        reported_reset_at=None,
                        start_record_id=int(row.id),
                        last_record_id=int(row.id),
                        requests=0,
                        input_tokens=0,
                        cached_input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        estimated_cost_usd=None,
                        start_reason="first_activity",
                        reset_confidence="partial",
                        is_open=True,
                    )
                    session.add(cycle)
                    open_cycles[key] = cycle

                # Auth indexes can rotate while the upstream account and quota
                # window remain unchanged. Keep the latest index only as a UI
                # alias; it must never split the persisted cycle.
                cycle.auth_index = auth_index
                if account_source:
                    cycle.account_source = account_source
                self._add_usage_to_quota_cycle(cycle, row)
                self._observe_quota_cycle(
                    cycle,
                    used_percent=used_percent,
                    reset_at=reset_at,
                    observed_at=occurred_at,
                )

    def _sync_historical_unallocated(self, session: Session) -> None:
        """Persist archive totals that can no longer be assigned to an exact cycle.

        This runs once after the retained raw-record cycle rebuild finishes. It
        compares the complete daily archive with exact primary-cycle totals and
        stores only the positive remainder, so normal page loads stay bounded.
        """
        session.execute(
            delete(AccountQuotaCycle).where(
                AccountQuotaCycle.quota_window == "historical"
            )
        )

        archive_rows = session.execute(
            select(
                DailyUsageArchive.instance_id,
                DailyUsageArchive.account_source,
                DailyUsageArchive.auth_index,
                func.coalesce(DailyUsageArchive.model, "未知模型").label("model"),
                func.coalesce(func.sum(DailyUsageArchive.requests), 0).label(
                    "requests"
                ),
                func.coalesce(func.sum(DailyUsageArchive.input_tokens), 0).label(
                    "input_tokens"
                ),
                func.coalesce(
                    func.sum(DailyUsageArchive.cached_input_tokens), 0
                ).label("cached_input_tokens"),
                func.coalesce(func.sum(DailyUsageArchive.output_tokens), 0).label(
                    "output_tokens"
                ),
                func.coalesce(func.sum(DailyUsageArchive.total_tokens), 0).label(
                    "total_tokens"
                ),
                func.coalesce(
                    func.sum(DailyUsageArchive.long_context_input_tokens), 0
                ).label("long_context_input_tokens"),
                func.coalesce(
                    func.sum(DailyUsageArchive.long_context_cached_input_tokens), 0
                ).label("long_context_cached_input_tokens"),
                func.coalesce(
                    func.sum(DailyUsageArchive.long_context_output_tokens), 0
                ).label("long_context_output_tokens"),
                func.min(DailyUsageArchive.usage_date).label("first_usage_at"),
                func.max(DailyUsageArchive.usage_date).label("last_usage_at"),
            )
            .where(
                DailyUsageArchive.auth_index.is_not(None),
                DailyUsageArchive.auth_index != "",
            )
            .group_by(
                DailyUsageArchive.instance_id,
                DailyUsageArchive.account_source,
                DailyUsageArchive.auth_index,
                func.coalesce(DailyUsageArchive.model, "未知模型"),
            )
        ).all()

        known_sources: dict[tuple[str, str], str] = {}
        for row in archive_rows:
            source = str(row.account_source or "").strip()
            if source:
                known_sources[(str(row.instance_id), str(row.auth_index))] = source

        archive_totals: dict[str, dict[str, list[int]]] = {}
        metadata: dict[str, dict[str, object]] = {}
        for row in archive_rows:
            instance_id = str(row.instance_id)
            auth_index = str(row.auth_index)
            account_source = str(row.account_source or "").strip() or known_sources.get(
                (instance_id, auth_index), ""
            )
            account_key = _quota_account_key(
                instance_id, account_source, auth_index
            )
            values = archive_totals.setdefault(account_key, {}).setdefault(
                str(row.model or "未知模型"), [0, 0, 0, 0, 0, 0, 0, 0]
            )
            values[0] += int(row.requests or 0)
            values[1] += int(row.input_tokens or 0)
            values[2] += int(row.cached_input_tokens or 0)
            values[3] += int(row.output_tokens or 0)
            values[4] += int(row.total_tokens or 0)
            values[5] += int(row.long_context_input_tokens or 0)
            values[6] += int(row.long_context_cached_input_tokens or 0)
            values[7] += int(row.long_context_output_tokens or 0)

            first_at = _utc(row.first_usage_at)
            last_at = _utc(row.last_usage_at)
            account_meta = metadata.setdefault(
                account_key,
                {
                    "instance_id": instance_id,
                    "account_source": account_source,
                    "auth_index": auth_index,
                    "first_usage_at": first_at,
                    "last_usage_at": last_at,
                },
            )
            if first_at < account_meta["first_usage_at"]:
                account_meta["first_usage_at"] = first_at
            if last_at >= account_meta["last_usage_at"]:
                account_meta["last_usage_at"] = last_at
                account_meta["auth_index"] = auth_index
                if account_source:
                    account_meta["account_source"] = account_source

        primary_rows = session.execute(
            select(
                AccountQuotaCycle.account_key,
                AccountQuotaCycleModelUsage.model,
                AccountQuotaCycleModelUsage.requests,
                AccountQuotaCycleModelUsage.input_tokens,
                AccountQuotaCycleModelUsage.cached_input_tokens,
                AccountQuotaCycleModelUsage.output_tokens,
                AccountQuotaCycleModelUsage.total_tokens,
                AccountQuotaCycleModelUsage.estimated_cost_usd,
            )
            .join(
                AccountQuotaCycle,
                AccountQuotaCycle.id == AccountQuotaCycleModelUsage.cycle_id,
            )
            .where(AccountQuotaCycle.quota_window == "primary")
        ).all()
        primary_totals: dict[tuple[str, str], list[object]] = {}
        for row in primary_rows:
            values = primary_totals.setdefault(
                (str(row.account_key), str(row.model)),
                [0, 0, 0, 0, 0, Decimal("0")],
            )
            values[0] = int(values[0]) + int(row.requests or 0)
            values[1] = int(values[1]) + int(row.input_tokens or 0)
            values[2] = int(values[2]) + int(row.cached_input_tokens or 0)
            values[3] = int(values[3]) + int(row.output_tokens or 0)
            values[4] = int(values[4]) + int(row.total_tokens or 0)
            if row.estimated_cost_usd is not None:
                values[5] = Decimal(values[5]) + Decimal(row.estimated_cost_usd)
        first_primary = dict(
            session.execute(
                select(
                    AccountQuotaCycle.account_key,
                    func.min(AccountQuotaCycle.cycle_started_at),
                )
                .where(AccountQuotaCycle.quota_window == "primary")
                .group_by(AccountQuotaCycle.account_key)
            ).all()
        )

        for account_key, models in archive_totals.items():
            model_remainders: list[tuple[str, list[int], Decimal | None]] = []
            for model, archived_values in models.items():
                exact = primary_totals.get(
                    (account_key, model), [0, 0, 0, 0, 0, Decimal("0")]
                )
                remainder = [
                    max(archived - exact, 0)
                    for archived, exact in zip(archived_values[:5], exact[:5])
                ]
                if not any(remainder):
                    continue
                archive_cost = estimate_cost_usd(
                    model,
                    archived_values[1],
                    archived_values[3],
                    archived_values[2],
                    long_context_input_tokens=archived_values[5],
                    long_context_cached_input_tokens=archived_values[6],
                    long_context_output_tokens=archived_values[7],
                )
                cost = (
                    max(archive_cost - Decimal(exact[5]), Decimal("0"))
                    if archive_cost is not None
                    else None
                )
                model_remainders.append((model, remainder, cost))

            if not model_remainders:
                continue
            account_meta = metadata[account_key]
            cycle_started_at = _utc(account_meta["first_usage_at"])
            last_archive_at = _utc(account_meta["last_usage_at"])
            cycle_ended_at = (
                _utc(first_primary[account_key])
                if account_key in first_primary
                else last_archive_at + timedelta(days=1)
            )
            if cycle_ended_at < cycle_started_at:
                cycle_ended_at = last_archive_at + timedelta(days=1)
            known_costs = [cost for _, _, cost in model_remainders if cost is not None]
            cycle = AccountQuotaCycle(
                instance_id=str(account_meta["instance_id"]),
                account_key=account_key,
                account_source=str(account_meta["account_source"] or ""),
                auth_index=str(account_meta["auth_index"]),
                quota_window="historical",
                cycle_started_at=cycle_started_at,
                cycle_ended_at=cycle_ended_at,
                first_observed_at=None,
                last_observed_at=None,
                last_activity_at=cycle_ended_at,
                first_used_percent=None,
                last_used_percent=None,
                peak_used_percent=None,
                reported_reset_at=None,
                start_record_id=0,
                last_record_id=0,
                requests=sum(values[0] for _, values, _ in model_remainders),
                input_tokens=sum(values[1] for _, values, _ in model_remainders),
                cached_input_tokens=sum(
                    values[2] for _, values, _ in model_remainders
                ),
                output_tokens=sum(values[3] for _, values, _ in model_remainders),
                total_tokens=sum(values[4] for _, values, _ in model_remainders),
                estimated_cost_usd=(
                    str(sum(known_costs, Decimal("0"))) if known_costs else None
                ),
                start_reason="historical_unallocated",
                reset_confidence="imported",
                is_open=False,
            )
            for model, values, cost in model_remainders:
                cycle.model_usages.append(
                    AccountQuotaCycleModelUsage(
                        model=model,
                        requests=values[0],
                        input_tokens=values[1],
                        cached_input_tokens=values[2],
                        output_tokens=values[3],
                        total_tokens=values[4],
                        estimated_cost_usd=str(cost) if cost is not None else None,
                    )
                )
            session.add(cycle)

    def record_event(
        self, event: UsageEvent, *, instance_id: str = "instance1"
    ) -> int:
        with self.session_factory.begin() as session:
            api_key = session.scalar(select(ApiKey).where(ApiKey.api_key == event.api_key))
            if api_key is None:
                api_key = ApiKey(
                    api_key=event.api_key,
                    display_name=None,
                    monthly_quota=None,
                    first_seen_at=event.occurred_at,
                    last_seen_at=event.occurred_at,
                    created_at=event.ingested_at,
                    updated_at=event.ingested_at,
                )
                session.add(api_key)
                session.flush()
            else:
                if _utc(event.occurred_at) < _utc(api_key.first_seen_at):
                    api_key.first_seen_at = event.occurred_at
                if _utc(event.occurred_at) > _utc(api_key.last_seen_at):
                    api_key.last_seen_at = event.occurred_at
                api_key.updated_at = event.ingested_at

            record = UsageRecord(
                instance_id=instance_id,
                api_key_id=api_key.id,
                request_id=event.request_id,
                model=event.model,
                account_source=event.account_source,
                auth_index=event.auth_index,
                primary_used_percent=event.primary_used_percent,
                secondary_used_percent=event.secondary_used_percent,
                primary_over_secondary_limit_percent=event.primary_over_secondary_limit_percent,
                primary_reset_at=event.primary_reset_at,
                secondary_reset_at=event.secondary_reset_at,
                credits_balance=event.credits_balance,
                input_tokens=event.input_tokens,
                cached_input_tokens=event.cached_input_tokens,
                output_tokens=event.output_tokens,
                total_tokens=event.total_tokens,
                occurred_at=event.occurred_at,
                ingested_at=event.ingested_at,
                raw_json=event.raw_json,
            )
            session.add(record)
            if instance_id == "instance2" and event.user_input:
                existing_input_id = None
                if event.request_id:
                    existing_input_id = session.scalar(
                        select(ConversationInputRecord.id).where(
                            ConversationInputRecord.instance_id == "instance2",
                            ConversationInputRecord.request_id == event.request_id,
                        )
                    )
                if existing_input_id is None:
                    session.add(
                        ConversationInputRecord(
                            instance_id="instance2",
                            api_key_id=api_key.id,
                            request_id=event.request_id,
                            model=event.model,
                            content=event.user_input,
                            occurred_at=event.occurred_at,
                            ingested_at=event.ingested_at,
                        )
                    )
            session.flush()
            return record.id

    def aggregate_recent_usage(
        self,
        timezone_: ZoneInfo,
        *,
        now: datetime,
        batch_size: int = 5_000,
    ) -> int:
        """Copy one bounded batch of raw usage into day-level totals.

        The aggregation cursor makes this safe to run repeatedly: a raw record
        contributes exactly once, so report refreshes never need a full-table scan.
        """
        with self.session_factory.begin() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            if cursor is None:
                cursor = UsageSummaryCursor(
                    id=1,
                    last_record_id=0,
                    is_ready=False,
                    account_metadata_backfilled=False,
                    quota_cycle_last_record_id=0,
                    quota_cycles_ready=False,
                    quota_cycles_history_reconciled=False,
                    hourly_summary_last_record_id=0,
                    hourly_summary_ready=False,
                    five_minute_summary_last_record_id=0,
                    five_minute_summary_ready=False,
                    updated_at=_utc(now),
                )
                session.add(cursor)
                session.flush()
            rows = session.execute(
                select(
                    UsageRecord.id,
                    UsageRecord.instance_id,
                    UsageRecord.api_key_id,
                    UsageRecord.model,
                    UsageRecord.account_source,
                    UsageRecord.auth_index,
                    UsageRecord.input_tokens,
                    UsageRecord.cached_input_tokens,
                    UsageRecord.output_tokens,
                    UsageRecord.total_tokens,
                    UsageRecord.occurred_at,
                    UsageRecord.primary_used_percent,
                    UsageRecord.secondary_used_percent,
                    UsageRecord.primary_over_secondary_limit_percent,
                    UsageRecord.primary_reset_at,
                    UsageRecord.secondary_reset_at,
                    UsageRecord.credits_balance,
                )
                .where(UsageRecord.id > cursor.last_record_id)
                .order_by(UsageRecord.id.asc())
                .limit(batch_size)
            ).all()
            quota_cycle_cursor = int(cursor.quota_cycle_last_record_id or 0)
            if quota_cycle_cursor == int(cursor.last_record_id or 0):
                quota_cycle_rows = rows
            else:
                quota_cycle_rows = session.execute(
                    select(
                        UsageRecord.id,
                        UsageRecord.instance_id,
                        UsageRecord.api_key_id,
                        UsageRecord.model,
                        UsageRecord.account_source,
                        UsageRecord.auth_index,
                        UsageRecord.input_tokens,
                        UsageRecord.cached_input_tokens,
                        UsageRecord.output_tokens,
                        UsageRecord.total_tokens,
                        UsageRecord.occurred_at,
                        UsageRecord.primary_used_percent,
                        UsageRecord.secondary_used_percent,
                        UsageRecord.primary_over_secondary_limit_percent,
                        UsageRecord.primary_reset_at,
                        UsageRecord.secondary_reset_at,
                        UsageRecord.credits_balance,
                    )
                    .where(UsageRecord.id > quota_cycle_cursor)
                    .order_by(UsageRecord.id.asc())
                    .limit(batch_size)
                ).all()
            five_minute_cursor = int(
                cursor.five_minute_summary_last_record_id or 0
            )
            if five_minute_cursor == int(cursor.last_record_id or 0):
                five_minute_rows = rows
            else:
                five_minute_rows = session.execute(
                    select(
                        UsageRecord.id,
                        UsageRecord.instance_id,
                        UsageRecord.api_key_id,
                        UsageRecord.model,
                        UsageRecord.account_source,
                        UsageRecord.auth_index,
                        UsageRecord.input_tokens,
                        UsageRecord.cached_input_tokens,
                        UsageRecord.output_tokens,
                        UsageRecord.total_tokens,
                        UsageRecord.occurred_at,
                        UsageRecord.primary_used_percent,
                        UsageRecord.secondary_used_percent,
                        UsageRecord.primary_over_secondary_limit_percent,
                        UsageRecord.primary_reset_at,
                        UsageRecord.secondary_reset_at,
                        UsageRecord.credits_balance,
                    )
                    .where(UsageRecord.id > five_minute_cursor)
                    .order_by(UsageRecord.id.asc())
                    .limit(batch_size)
                ).all()
            hourly_cursor = int(cursor.hourly_summary_last_record_id or 0)
            if hourly_cursor == int(cursor.last_record_id or 0):
                hourly_rows = rows
            else:
                hourly_rows = session.execute(
                    select(
                        UsageRecord.id,
                        UsageRecord.instance_id,
                        UsageRecord.api_key_id,
                        UsageRecord.model,
                        UsageRecord.account_source,
                        UsageRecord.auth_index,
                        UsageRecord.input_tokens,
                        UsageRecord.cached_input_tokens,
                        UsageRecord.output_tokens,
                        UsageRecord.total_tokens,
                        UsageRecord.occurred_at,
                        UsageRecord.primary_used_percent,
                        UsageRecord.secondary_used_percent,
                        UsageRecord.primary_over_secondary_limit_percent,
                        UsageRecord.primary_reset_at,
                        UsageRecord.secondary_reset_at,
                        UsageRecord.credits_balance,
                    )
                    .where(UsageRecord.id > hourly_cursor)
                    .order_by(UsageRecord.id.asc())
                    .limit(batch_size)
                ).all()
            if not rows:
                cursor.is_ready = True
            if not quota_cycle_rows:
                cursor.quota_cycles_ready = True
            if not hourly_rows:
                cursor.hourly_summary_ready = True
            if not five_minute_rows:
                cursor.five_minute_summary_ready = True
            if not rows and not quota_cycle_rows and not hourly_rows and not five_minute_rows:
                if (
                    cursor.is_ready
                    and cursor.quota_cycles_ready
                    and not cursor.quota_cycles_history_reconciled
                ):
                    self._sync_historical_unallocated(session)
                    cursor.quota_cycles_history_reconciled = True
                cursor.updated_at = _utc(now)
                return 0

            grouped: dict[tuple, list[int]] = {}
            latest_quota_rows: dict[tuple[str, str, str], object] = {}
            for row in rows:
                day_start, _ = _day_bounds(
                    _utc(row.occurred_at).astimezone(timezone_).date(), timezone_
                )
                key = (
                    day_start,
                    row.instance_id,
                    int(row.api_key_id),
                    row.model or "",
                    row.account_source or "",
                    row.auth_index or "",
                )
                values = grouped.setdefault(key, [0, 0, 0, 0, 0, 0, 0, 0])
                values[0] += 1
                values[1] += int(row.input_tokens)
                values[2] += int(row.cached_input_tokens)
                values[3] += int(row.output_tokens)
                values[4] += int(row.total_tokens)
                long_input, long_cached, long_output = _long_context_tokens(row)
                values[5] += long_input
                values[6] += long_cached
                values[7] += long_output
                if row.auth_index is not None and any(
                    value is not None
                    for value in (
                        row.primary_used_percent,
                        row.secondary_used_percent,
                        row.primary_over_secondary_limit_percent,
                        row.primary_reset_at,
                        row.secondary_reset_at,
                        row.credits_balance,
                    )
                ):
                    snapshot_key = (
                        str(row.instance_id),
                        str(row.account_source or ""),
                        str(row.auth_index),
                    )
                    previous = latest_quota_rows.get(snapshot_key)
                    if previous is None or (
                        _utc(row.occurred_at), int(row.id)
                    ) >= (_utc(previous.occurred_at), int(previous.id)):
                        latest_quota_rows[snapshot_key] = row

            for key, values in grouped.items():
                archive = session.execute(
                    select(DailyUsageArchive).where(
                        DailyUsageArchive.usage_date == key[0],
                        DailyUsageArchive.instance_id == key[1],
                        DailyUsageArchive.api_key_id == key[2],
                        DailyUsageArchive.model == key[3],
                        DailyUsageArchive.account_source == key[4],
                        DailyUsageArchive.auth_index == key[5],
                    )
                ).scalar_one_or_none()
                if archive is None:
                    archive = DailyUsageArchive(
                        usage_date=key[0],
                        instance_id=key[1],
                        api_key_id=key[2],
                        model=key[3],
                        account_source=key[4],
                        auth_index=key[5],
                        requests=0,
                        input_tokens=0,
                        cached_input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        long_context_input_tokens=0,
                        long_context_cached_input_tokens=0,
                        long_context_output_tokens=0,
                    )
                    session.add(archive)
                archive.requests = int(archive.requests or 0) + values[0]
                archive.input_tokens = int(archive.input_tokens or 0) + values[1]
                archive.cached_input_tokens = (
                    int(archive.cached_input_tokens or 0) + values[2]
                )
                archive.output_tokens = int(archive.output_tokens or 0) + values[3]
                archive.total_tokens = int(archive.total_tokens or 0) + values[4]
                archive.long_context_input_tokens = int(
                    archive.long_context_input_tokens or 0
                ) + values[5]
                archive.long_context_cached_input_tokens = int(
                    archive.long_context_cached_input_tokens or 0
                ) + values[6]
                archive.long_context_output_tokens = int(
                    archive.long_context_output_tokens or 0
                ) + values[7]
            for (instance_id, account_source, auth_index), row in latest_quota_rows.items():
                snapshot = session.execute(
                    select(AccountQuotaSnapshot).where(
                        AccountQuotaSnapshot.instance_id == instance_id,
                        AccountQuotaSnapshot.account_source == account_source,
                        AccountQuotaSnapshot.auth_index == auth_index,
                    )
                ).scalar_one_or_none()
                if snapshot is None:
                    snapshot = AccountQuotaSnapshot(
                        instance_id=instance_id,
                        account_source=account_source,
                        auth_index=auth_index,
                        latest_record_id=int(row.id),
                        latest_occurred_at=_utc(row.occurred_at),
                    )
                    session.add(snapshot)
                if (_utc(snapshot.latest_occurred_at), int(snapshot.latest_record_id)) <= (
                    _utc(row.occurred_at),
                    int(row.id),
                ):
                    snapshot.latest_record_id = int(row.id)
                    snapshot.latest_occurred_at = _utc(row.occurred_at)
                    snapshot.primary_used_percent = row.primary_used_percent
                    snapshot.secondary_used_percent = row.secondary_used_percent
                    snapshot.primary_over_secondary_limit_percent = (
                        row.primary_over_secondary_limit_percent
                    )
                    snapshot.primary_reset_at = row.primary_reset_at
                    snapshot.secondary_reset_at = row.secondary_reset_at
                    snapshot.credits_balance = row.credits_balance
            if quota_cycle_rows:
                self._update_quota_cycles(session, quota_cycle_rows)
                cursor.quota_cycle_last_record_id = int(quota_cycle_rows[-1].id)
                quota_has_more = session.scalar(
                    select(UsageRecord.id)
                    .where(UsageRecord.id > cursor.quota_cycle_last_record_id)
                    .limit(1)
                )
                cursor.quota_cycles_ready = quota_has_more is None
            if hourly_rows:
                self._update_hourly_usage(session, hourly_rows, timezone_)
                cursor.hourly_summary_last_record_id = int(hourly_rows[-1].id)
                hourly_has_more = session.scalar(
                    select(UsageRecord.id)
                    .where(UsageRecord.id > cursor.hourly_summary_last_record_id)
                    .limit(1)
                )
                cursor.hourly_summary_ready = hourly_has_more is None
            if five_minute_rows:
                self._update_five_minute_usage(
                    session, five_minute_rows, timezone_
                )
                cursor.five_minute_summary_last_record_id = int(
                    five_minute_rows[-1].id
                )
                five_minute_has_more = session.scalar(
                    select(UsageRecord.id)
                    .where(
                        UsageRecord.id
                        > cursor.five_minute_summary_last_record_id
                    )
                    .limit(1)
                )
                cursor.five_minute_summary_ready = five_minute_has_more is None
            if rows:
                cursor.last_record_id = int(rows[-1].id)
                # IDs can contain gaps after retained raw details are purged, so a
                # full-sized batch does not necessarily mean another batch exists.
                has_more = session.scalar(
                    select(UsageRecord.id)
                    .where(UsageRecord.id > cursor.last_record_id)
                    .limit(1)
                )
                if has_more is None:
                    cursor.is_ready = True
            if (
                cursor.is_ready
                and cursor.quota_cycles_ready
                and not cursor.quota_cycles_history_reconciled
            ):
                self._sync_historical_unallocated(session)
                cursor.quota_cycles_history_reconciled = True
            cursor.updated_at = _utc(now)
            return max(
                len(rows),
                len(quota_cycle_rows),
                len(hourly_rows),
                len(five_minute_rows),
            )

    def usage_summary_lag(self) -> int:
        with self.session_factory() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            last_record_id = int(cursor.last_record_id) if cursor else 0
            latest_record_id = int(
                session.scalar(select(func.coalesce(func.max(UsageRecord.id), 0)))
                or 0
            )
        return max(latest_record_id - last_record_id, 0)

    def usage_summary_ready(self) -> bool:
        with self.session_factory() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            return bool(cursor and cursor.is_ready)

    def hourly_summary_ready(self) -> bool:
        with self.session_factory() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            return bool(cursor and cursor.hourly_summary_ready)

    def backfill_usage_account_metadata(self) -> int:
        """Populate new account columns from retained raw Usage JSON once after upgrade."""
        updated = 0
        with self.session_factory.begin() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            if cursor is not None and cursor.account_metadata_backfilled:
                return 0
            if cursor is None:
                cursor = UsageSummaryCursor(
                    id=1,
                    last_record_id=0,
                    is_ready=False,
                    account_metadata_backfilled=False,
                    updated_at=datetime.now(UTC),
                )
                session.add(cursor)
            records = session.execute(
                select(UsageRecord).where(
                    or_(
                        UsageRecord.auth_index.is_(None),
                        UsageRecord.primary_used_percent.is_(None),
                        UsageRecord.secondary_used_percent.is_(None),
                        UsageRecord.primary_over_secondary_limit_percent.is_(None),
                        UsageRecord.primary_reset_at.is_(None),
                        UsageRecord.secondary_reset_at.is_(None),
                        UsageRecord.credits_balance.is_(None),
                    )
                )
            ).scalars()
            for record in records:
                try:
                    payload = json.loads(record.raw_json)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                (
                    account_source,
                    auth_index,
                    primary_used_percent,
                    secondary_used_percent,
                    primary_over_secondary_limit_percent,
                    primary_reset_at,
                    secondary_reset_at,
                    credits_balance,
                ) = extract_account_metadata(payload, _utc(record.occurred_at))
                changed = False
                if record.auth_index is None and auth_index is not None:
                    record.account_source = account_source
                    record.auth_index = auth_index
                    changed = True
                if (
                    record.primary_used_percent is None
                    and primary_used_percent is not None
                ):
                    record.primary_used_percent = primary_used_percent
                    changed = True
                if (
                    record.secondary_used_percent is None
                    and secondary_used_percent is not None
                ):
                    record.secondary_used_percent = secondary_used_percent
                    changed = True
                if (
                    record.primary_over_secondary_limit_percent is None
                    and primary_over_secondary_limit_percent is not None
                ):
                    record.primary_over_secondary_limit_percent = (
                        primary_over_secondary_limit_percent
                    )
                    changed = True
                if record.primary_reset_at is None and primary_reset_at is not None:
                    record.primary_reset_at = primary_reset_at
                    changed = True
                if record.secondary_reset_at is None and secondary_reset_at is not None:
                    record.secondary_reset_at = secondary_reset_at
                    changed = True
                if record.credits_balance is None and credits_balance is not None:
                    record.credits_balance = credits_balance
                    changed = True
                updated += int(changed)
            cursor.account_metadata_backfilled = True
        return updated

    def backfill_cached_input_tokens(self, timezone_: ZoneInfo) -> int:
        """Recover cache hits from retained raw JSON and repair matching archives once."""
        updated = 0
        with self.session_factory.begin() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            if cursor is not None and cursor.cached_tokens_backfilled:
                return 0
            if cursor is None:
                cursor = UsageSummaryCursor(
                    id=1,
                    last_record_id=0,
                    is_ready=False,
                    account_metadata_backfilled=False,
                    cached_tokens_backfilled=False,
                    updated_at=datetime.now(UTC),
                )
                session.add(cursor)
                session.flush()

            archived_through = int(cursor.last_record_id or 0)
            archived_totals: dict[tuple, int] = {}
            records = session.execute(select(UsageRecord).order_by(UsageRecord.id)).scalars()
            for record in records:
                try:
                    payload = json.loads(record.raw_json)
                    cached_tokens = (
                        extract_cached_input_tokens(payload)
                        if isinstance(payload, dict)
                        else 0
                    )
                except (TypeError, json.JSONDecodeError, ValueError):
                    cached_tokens = 0
                cached_tokens = min(cached_tokens, int(record.input_tokens))
                if int(record.cached_input_tokens or 0) != cached_tokens:
                    record.cached_input_tokens = cached_tokens
                    updated += 1
                if record.id > archived_through or cached_tokens <= 0:
                    continue
                usage_date, _ = _day_bounds(
                    _utc(record.occurred_at).astimezone(timezone_).date(), timezone_
                )
                key = (
                    usage_date,
                    record.instance_id,
                    record.api_key_id,
                    record.model or "",
                    record.account_source or "",
                    record.auth_index or "",
                )
                archived_totals[key] = archived_totals.get(key, 0) + cached_tokens

            for key, cached_tokens in archived_totals.items():
                archive = session.execute(
                    select(DailyUsageArchive).where(
                        DailyUsageArchive.usage_date == key[0],
                        DailyUsageArchive.instance_id == key[1],
                        DailyUsageArchive.api_key_id == key[2],
                        DailyUsageArchive.model == key[3],
                        DailyUsageArchive.account_source == key[4],
                        DailyUsageArchive.auth_index == key[5],
                    )
                ).scalar_one_or_none()
                if archive is not None:
                    archive.cached_input_tokens = max(
                        int(archive.cached_input_tokens or 0), cached_tokens
                    )
            cursor.cached_tokens_backfilled = True
            cursor.updated_at = datetime.now(UTC)
        return updated

    def backfill_long_context_pricing(self, timezone_: ZoneInfo) -> int:
        """Populate long-context token subsets from retained request detail once."""
        with self.session_factory.begin() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            if cursor is None or cursor.long_context_pricing_backfilled:
                return 0

            for archive_model in (
                DailyUsageArchive,
                HourlyUsageArchive,
                FiveMinuteUsageArchive,
            ):
                session.execute(
                    update(archive_model).values(
                        long_context_input_tokens=0,
                        long_context_cached_input_tokens=0,
                        long_context_output_tokens=0,
                    )
                )

            daily_groups: dict[tuple, list[int]] = {}
            hourly_groups: dict[tuple, list[int]] = {}
            five_minute_groups: dict[tuple, list[int]] = {}
            records = session.scalars(
                select(UsageRecord).where(
                    UsageRecord.occurred_at >= LONG_CONTEXT_EFFECTIVE_AT,
                    UsageRecord.input_tokens > LONG_CONTEXT_INPUT_THRESHOLD,
                )
            )
            updated_records = 0
            for record in records:
                values = [
                    int(record.input_tokens or 0),
                    int(record.cached_input_tokens or 0),
                    int(record.output_tokens or 0),
                ]
                if record.id <= int(cursor.last_record_id or 0):
                    usage_date, _ = _day_bounds(
                        _utc(record.occurred_at).astimezone(timezone_).date(),
                        timezone_,
                    )
                    key = (
                        usage_date,
                        record.instance_id,
                        record.api_key_id,
                        record.model or "",
                        record.account_source or "",
                        record.auth_index or "",
                    )
                    totals = daily_groups.setdefault(key, [0, 0, 0])
                    for index, value in enumerate(values):
                        totals[index] += value
                if record.id <= int(cursor.hourly_summary_last_record_id or 0):
                    usage_hour = _utc(record.occurred_at).astimezone(timezone_).replace(
                        minute=0, second=0, microsecond=0
                    ).astimezone(UTC)
                    key = (
                        usage_hour,
                        record.instance_id,
                        record.api_key_id,
                        record.model or "",
                    )
                    totals = hourly_groups.setdefault(key, [0, 0, 0])
                    for index, value in enumerate(values):
                        totals[index] += value
                if record.id <= int(cursor.five_minute_summary_last_record_id or 0):
                    local_time = _utc(record.occurred_at).astimezone(timezone_)
                    usage_bucket = local_time.replace(
                        minute=(local_time.minute // 5) * 5,
                        second=0,
                        microsecond=0,
                    ).astimezone(UTC)
                    key = (
                        usage_bucket,
                        record.instance_id,
                        record.api_key_id,
                        record.model or "",
                    )
                    totals = five_minute_groups.setdefault(key, [0, 0, 0])
                    for index, value in enumerate(values):
                        totals[index] += value
                updated_records += 1

            for key, values in daily_groups.items():
                archive = session.scalar(
                    select(DailyUsageArchive).where(
                        DailyUsageArchive.usage_date == key[0],
                        DailyUsageArchive.instance_id == key[1],
                        DailyUsageArchive.api_key_id == key[2],
                        DailyUsageArchive.model == key[3],
                        DailyUsageArchive.account_source == key[4],
                        DailyUsageArchive.auth_index == key[5],
                    )
                )
                if archive is not None:
                    archive.long_context_input_tokens = values[0]
                    archive.long_context_cached_input_tokens = values[1]
                    archive.long_context_output_tokens = values[2]
            for archive_model, time_column, groups in (
                (HourlyUsageArchive, HourlyUsageArchive.usage_hour, hourly_groups),
                (
                    FiveMinuteUsageArchive,
                    FiveMinuteUsageArchive.usage_bucket,
                    five_minute_groups,
                ),
            ):
                for key, values in groups.items():
                    archive = session.scalar(
                        select(archive_model).where(
                            time_column == key[0],
                            archive_model.instance_id == key[1],
                            archive_model.api_key_id == key[2],
                            archive_model.model == key[3],
                        )
                    )
                    if archive is not None:
                        archive.long_context_input_tokens = values[0]
                        archive.long_context_cached_input_tokens = values[1]
                        archive.long_context_output_tokens = values[2]

            session.execute(delete(AccountQuotaCycle))
            cursor.quota_cycle_last_record_id = 0
            cursor.quota_cycles_ready = False
            cursor.quota_cycles_history_reconciled = False
            cursor.long_context_pricing_backfilled = True
            cursor.updated_at = datetime.now(UTC)
            return updated_records

    def find_key_id(self, api_key: str) -> int | None:
        candidate = api_key.strip()
        if not candidate:
            return None
        with self.session_factory() as session:
            exact_key_id = session.scalar(
                select(ApiKey.id).where(ApiKey.api_key == candidate)
            )
            if exact_key_id is not None:
                return int(exact_key_id)

            # API Key 以用户姓名拼音首字母结尾时，允许使用两或三个字母
            # 登录；多条 Key 命中同一缩写时必须使用完整 Key，不能猜测账户。
            if not (
                len(candidate) in (2, 3)
                and candidate.isascii()
                and candidate.isalpha()
            ):
                return None
            matches = session.scalars(
                select(ApiKey.id).where(
                    func.lower(ApiKey.api_key).like(f"%{candidate.lower()}")
                )
            ).all()
            return int(matches[0]) if len(matches) == 1 else None

    def related_key_ids(self, key_id: int) -> tuple[int, ...]:
        with self.session_factory() as session:
            key = session.get(ApiKey, key_id)
            if key is None:
                return ()
            display_name = (key.display_name or "").strip()
            if not display_name:
                return (key.id,)
            ids = session.scalars(
                select(ApiKey.id)
                .where(ApiKey.display_name == display_name)
                .order_by(ApiKey.id)
            ).all()
            return tuple(int(item) for item in ids)

    def record_ingest_error(
        self,
        error_type: str,
        error_message: str,
        raw_payload: str,
        occurred_at: datetime | None = None,
        *,
        instance_id: str = "instance1",
    ) -> int:
        with self.session_factory.begin() as session:
            item = IngestError(
                instance_id=instance_id,
                occurred_at=_utc(occurred_at or datetime.now(timezone.utc)),
                error_type=error_type[:80],
                error_message=error_message[:1000],
                raw_payload=raw_payload[:10000],
            )
            session.add(item)
            session.flush()
            return item.id

    def get_account_health_config(self) -> AccountHealthConfigState:
        with self.session_factory.begin() as session:
            config = session.get(AccountHealthConfig, 1)
            if config is None:
                now = datetime.now(UTC)
                config = AccountHealthConfig(
                    id=1,
                    auto_check_enabled=False,
                    interval_seconds=300,
                    timeout_seconds=30,
                    updated_at=now,
                )
                session.add(config)
                session.flush()
            return AccountHealthConfigState(
                auto_check_enabled=bool(config.auto_check_enabled),
                interval_seconds=int(config.interval_seconds),
                timeout_seconds=int(config.timeout_seconds),
                updated_at=_utc(config.updated_at),
            )

    def update_account_health_config(
        self,
        *,
        auto_check_enabled: bool,
        interval_seconds: int,
        timeout_seconds: int,
        now: datetime,
    ) -> AccountHealthConfigState:
        if interval_seconds < 60:
            raise ValueError("interval_seconds must be at least 60")
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be positive")
        with self.session_factory.begin() as session:
            config = session.get(AccountHealthConfig, 1)
            if config is None:
                config = AccountHealthConfig(id=1, updated_at=_utc(now))
                session.add(config)
            config.auto_check_enabled = auto_check_enabled
            config.interval_seconds = interval_seconds
            config.timeout_seconds = timeout_seconds
            config.updated_at = _utc(now)
        return self.get_account_health_config()

    def record_account_health_checks(
        self, results: list[AccountHealthResult]
    ) -> list[int]:
        ids: list[int] = []
        with self.session_factory.begin() as session:
            previous_totals: dict[tuple[str, str], tuple[int, int]] = {}
            previous_rows = session.execute(
                select(AccountHealthCheck).order_by(
                    AccountHealthCheck.account_index.asc(),
                    AccountHealthCheck.checked_at.desc(),
                    AccountHealthCheck.id.desc(),
                )
            ).scalars()
            for row in previous_rows:
                previous_totals.setdefault(
                    (row.instance_id, str(row.account_index)),
                    (int(row.success_count), int(row.failed_count)),
                )
            for result in results:
                account_index = str(result.account_index)
                account_key = (result.instance_id, account_index)
                success_count, failed_count = previous_totals.get(
                    account_key, (0, 0)
                )
                if result.status == "healthy":
                    success_count += 1
                else:
                    failed_count += 1
                item = AccountHealthCheck(
                    instance_id=result.instance_id,
                    account_name=result.account_name,
                    account_index=account_index,
                    source=result.source,
                    status=result.status,
                    latency_ms=result.latency_ms,
                    success_count=success_count,
                    failed_count=failed_count,
                    error_message=result.error_message,
                    reset_at=_utc(result.reset_at) if result.reset_at else None,
                    expires_at=_utc(result.expires_at) if result.expires_at else None,
                    checked_at=_utc(result.checked_at),
                    raw_json=result.raw_json,
                )
                session.add(item)
                session.flush()
                ids.append(item.id)
                previous_totals[account_key] = (success_count, failed_count)
        return ids

    def account_health_summaries(
        self, *, instance_id: str | None = None
    ) -> list[AccountHealthSummary]:
        filters = []
        if instance_id is not None:
            filters.append(AccountHealthCheck.instance_id == instance_id)
        with self.session_factory() as session:
            statement = select(AccountHealthCheck)
            if filters:
                statement = statement.where(*filters)
            rows = session.execute(
                statement
                .order_by(
                    AccountHealthCheck.checked_at.desc(),
                    AccountHealthCheck.id.desc(),
                )
            ).scalars().all()
        batch_rows: dict[tuple[str, datetime], list[AccountHealthCheck]] = {}
        batch_order: dict[str, list[datetime]] = {}
        for row in rows:
            checked_at = _utc(row.checked_at)
            batch_rows.setdefault((row.instance_id, checked_at), []).append(row)
            if checked_at not in batch_order.setdefault(row.instance_id, []):
                batch_order[row.instance_id].append(checked_at)

        latest_batch_by_instance: dict[str, datetime] = {}
        for row_instance, checked_times in batch_order.items():
            chosen = checked_times[0]
            for checked_at in checked_times:
                candidates = batch_rows[(row_instance, checked_at)]
                management_failure_only = all(
                    str(item.account_index) == "0"
                    and item.account_name == "CLIProxyAPI 管理接口"
                    and item.status != "healthy"
                    for item in candidates
                )
                if not management_failure_only:
                    chosen = checked_at
                    break
            latest_batch_by_instance[row_instance] = chosen

        latest: dict[tuple[str, str | None, str], AccountHealthCheck] = {}
        for row in rows:
            if _utc(row.checked_at) != latest_batch_by_instance[row.instance_id]:
                continue
            latest.setdefault((row.instance_id, row.source, row.account_index), row)
        return [
            AccountHealthSummary(
                instance_id=row.instance_id,
                account_name=row.account_name,
                account_index=str(row.account_index),
                source=row.source,
                status=row.status,
                latency_ms=row.latency_ms,
                last_check_time=_utc(row.checked_at),
                success_count=int(row.success_count),
                failed_count=int(row.failed_count),
                error_message=row.error_message,
                reset_at=_utc(row.reset_at) if row.reset_at else None,
                expires_at=_utc(row.expires_at) if row.expires_at else None,
            )
            for row in latest.values()
        ]

    def archived_account_summaries(
        self,
        *,
        instance_id: str,
        active_account_indexes: set[str],
        active_account_sources: set[str] | None = None,
    ) -> list[ArchivedAccountSummary]:
        """Return historical accounts absent from the latest health-check batch.

        This is a derived archive view: deleting an upstream account never
        deletes its health checks or quota cycles, and re-adding the same
        account automatically moves it back to the active pool.
        """
        active_indexes = {str(value) for value in active_account_indexes}
        active_sources = {
            str(value).strip().casefold()
            for value in (active_account_sources or set())
            if str(value).strip()
        }
        with self.session_factory() as session:
            health_rows = session.execute(
                select(
                    AccountHealthCheck.account_index,
                    AccountHealthCheck.account_name,
                    AccountHealthCheck.source,
                    AccountHealthCheck.status,
                    AccountHealthCheck.checked_at,
                )
                .where(AccountHealthCheck.instance_id == instance_id)
                .order_by(
                    AccountHealthCheck.checked_at.desc(),
                    AccountHealthCheck.id.desc(),
                )
            ).all()
            cycle_rows = session.execute(
                select(
                    AccountQuotaCycle.account_key,
                    AccountQuotaCycle.auth_index,
                    AccountQuotaCycle.account_source,
                    AccountQuotaCycle.quota_window,
                    AccountQuotaCycle.last_activity_at,
                    AccountQuotaCycle.requests,
                    AccountQuotaCycle.total_tokens,
                    AccountQuotaCycle.estimated_cost_usd,
                ).where(
                    AccountQuotaCycle.instance_id == instance_id,
                    AccountQuotaCycle.quota_window.in_(("primary", "historical")),
                )
            ).all()

        latest_health: dict[str, object] = {}
        for row in health_rows:
            latest_health.setdefault(str(row.account_index), row)

        aggregates: dict[str, dict[str, object]] = {}
        for row in cycle_rows:
            auth_index = str(row.auth_index)
            account_key = str(row.account_key) or _quota_account_key(
                instance_id, row.account_source, auth_index
            )
            values = aggregates.setdefault(
                account_key,
                {
                    "source": None,
                    "auth_index": auth_index,
                    "last_seen_at": None,
                    "cycle_count": 0,
                    "requests": 0,
                    "total_tokens": 0,
                    "estimated_cost": None,
                },
            )
            source = str(row.account_source or "").strip()
            if source:
                values["source"] = source
            last_activity = _utc(row.last_activity_at)
            if (
                values["last_seen_at"] is None
                or last_activity > values["last_seen_at"]
            ):
                values["last_seen_at"] = last_activity
                values["auth_index"] = auth_index
            if str(row.quota_window) == "primary":
                values["cycle_count"] = int(values["cycle_count"]) + 1
            values["requests"] = int(values["requests"]) + int(row.requests or 0)
            values["total_tokens"] = int(values["total_tokens"]) + int(
                row.total_tokens or 0
            )
            if row.estimated_cost_usd is not None:
                cost = Decimal(str(row.estimated_cost_usd))
                values["estimated_cost"] = (
                    cost
                    if values["estimated_cost"] is None
                    else values["estimated_cost"] + cost
                )

        candidate_keys = set(aggregates)
        for auth_index, health in latest_health.items():
            health_source = str(health.account_name or "").strip()
            candidate_keys.add(
                _quota_account_key(instance_id, health_source, auth_index)
            )
        result: list[ArchivedAccountSummary] = []
        for account_key in candidate_keys:
            aggregate = aggregates.get(account_key, {})
            auth_index = str(aggregate.get("auth_index") or "")
            if not auth_index and account_key.startswith(f"{instance_id}:auth:"):
                auth_index = account_key.split(":auth:", 1)[1]
            if not auth_index:
                matching_health = next(
                    (
                        (index, row)
                        for index, row in latest_health.items()
                        if _quota_account_key(
                            instance_id, row.account_name, index
                        )
                        == account_key
                    ),
                    None,
                )
                if matching_health is not None:
                    auth_index = matching_health[0]
            if auth_index in active_indexes or auth_index in {"0", ""}:
                continue
            health = latest_health.get(auth_index)
            cycle_source = str(aggregate.get("source") or "").strip()
            identity_source = cycle_source or (
                str(health.account_name or "").strip() if health is not None else ""
            )
            if identity_source and identity_source.casefold() in active_sources:
                continue
            health_seen = _utc(health.checked_at) if health is not None else None
            cycle_seen = aggregate.get("last_seen_at")
            last_seen_at = max(
                (value for value in (health_seen, cycle_seen) if value is not None),
                default=datetime.min.replace(tzinfo=UTC),
            )
            account_name = (
                cycle_source
                or (str(health.account_name) if health is not None else "")
                or auth_index
            )
            estimated_cost = aggregate.get("estimated_cost")
            result.append(
                ArchivedAccountSummary(
                    instance_id=instance_id,
                    account_index=auth_index,
                    account_name=account_name,
                    account_source=(
                        cycle_source
                        or (str(health.source) if health is not None and health.source else None)
                    ),
                    last_status=(str(health.status) if health is not None else None),
                    last_seen_at=last_seen_at,
                    cycle_count=int(aggregate.get("cycle_count") or 0),
                    requests=int(aggregate.get("requests") or 0),
                    total_tokens=int(aggregate.get("total_tokens") or 0),
                    estimated_cost_usd=(
                        str(estimated_cost) if estimated_cost is not None else None
                    ),
                )
            )
        return sorted(result, key=lambda item: item.last_seen_at, reverse=True)

    def account_health_history(
        self,
        *,
        account_index: str | None = None,
        instance_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Page[AccountHealthCheckRow]:
        filters = []
        if account_index is not None:
            filters.append(AccountHealthCheck.account_index == account_index)
        if instance_id is not None:
            filters.append(AccountHealthCheck.instance_id == instance_id)
        statement = select(AccountHealthCheck)
        count_statement = select(func.count(AccountHealthCheck.id))
        if filters:
            statement = statement.where(*filters)
            count_statement = count_statement.where(*filters)
        with self.session_factory() as session:
            total = int(session.scalar(count_statement) or 0)
            rows = session.execute(
                statement.order_by(
                    AccountHealthCheck.checked_at.desc(),
                    AccountHealthCheck.id.desc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).scalars().all()
        return Page(
            items=[
                AccountHealthCheckRow(
                    id=row.id,
                    instance_id=row.instance_id,
                    account_name=row.account_name,
                    account_index=str(row.account_index),
                    source=row.source,
                    status=row.status,
                    latency_ms=row.latency_ms,
                    success_count=int(row.success_count),
                    failed_count=int(row.failed_count),
                    error_message=row.error_message,
                    reset_at=_utc(row.reset_at) if row.reset_at else None,
                    expires_at=_utc(row.expires_at) if row.expires_at else None,
                    checked_at=_utc(row.checked_at),
                    raw_json=row.raw_json,
                )
                for row in rows
            ],
            total=total,
            page=page,
            page_size=page_size,
        )

    def _month_usage_subquery(
        self, timezone_: ZoneInfo, now: datetime, instance_id: str | None = None
    ):
        start, end = _current_month_bounds(now, timezone_)
        if self.usage_summary_ready():
            statement = (
                select(
                    DailyUsageArchive.api_key_id.label("api_key_id"),
                    func.coalesce(func.sum(DailyUsageArchive.requests), 0).label(
                        "requests"
                    ),
                    func.coalesce(func.sum(DailyUsageArchive.total_tokens), 0).label(
                        "tokens"
                    ),
                )
                .where(
                    DailyUsageArchive.usage_date >= start,
                    DailyUsageArchive.usage_date < end,
                )
            )
            if instance_id is not None:
                statement = statement.where(
                    DailyUsageArchive.instance_id == instance_id
                )
            return statement.group_by(DailyUsageArchive.api_key_id).subquery()
        statement = (
            select(
                UsageRecord.api_key_id.label("api_key_id"),
                func.count(UsageRecord.id).label("requests"),
                func.coalesce(func.sum(UsageRecord.total_tokens), 0).label("tokens"),
            )
            .where(and_(UsageRecord.occurred_at >= start, UsageRecord.occurred_at < end))
        )
        if instance_id is not None:
            statement = statement.where(UsageRecord.instance_id == instance_id)
        return statement.group_by(UsageRecord.api_key_id).subquery()

    def _lifetime_usage_subquery(self, instance_id: str | None = None):
        if not self.usage_summary_ready():
            statement = select(
                UsageRecord.api_key_id.label("api_key_id"),
                func.count(UsageRecord.id).label("requests"),
                func.coalesce(func.sum(UsageRecord.total_tokens), 0).label("tokens"),
            )
            if instance_id is not None:
                statement = statement.where(UsageRecord.instance_id == instance_id)
            return statement.group_by(UsageRecord.api_key_id).subquery()

        cursor_id = (
            select(UsageSummaryCursor.last_record_id)
            .where(UsageSummaryCursor.id == 1)
            .scalar_subquery()
        )
        archive = select(
            DailyUsageArchive.api_key_id.label("api_key_id"),
            func.coalesce(func.sum(DailyUsageArchive.requests), 0).label("requests"),
            func.coalesce(func.sum(DailyUsageArchive.total_tokens), 0).label("tokens"),
        )
        pending = select(
            UsageRecord.api_key_id.label("api_key_id"),
            func.count(UsageRecord.id).label("requests"),
            func.coalesce(func.sum(UsageRecord.total_tokens), 0).label("tokens"),
        ).where(UsageRecord.id > cursor_id)
        if instance_id is not None:
            archive = archive.where(DailyUsageArchive.instance_id == instance_id)
            pending = pending.where(UsageRecord.instance_id == instance_id)
        combined = union_all(
            archive.group_by(DailyUsageArchive.api_key_id),
            pending.group_by(UsageRecord.api_key_id),
        ).subquery()
        return (
            select(
                combined.c.api_key_id,
                func.coalesce(func.sum(combined.c.requests), 0).label("requests"),
                func.coalesce(func.sum(combined.c.tokens), 0).label("tokens"),
            )
            .group_by(combined.c.api_key_id)
            .subquery()
        )

    def _estimated_lifetime_costs_by_key(
        self, *, instance_id: str | None = None
    ) -> dict[int, str]:
        sources = []
        with self.session_factory() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            if cursor is not None:
                archive_filters = []
                if instance_id is not None:
                    archive_filters.append(
                        DailyUsageArchive.instance_id == instance_id
                    )
                archive_model = func.coalesce(DailyUsageArchive.model, "")
                sources.extend(
                    session.execute(
                        select(
                            DailyUsageArchive.api_key_id,
                            archive_model.label("model"),
                            func.coalesce(func.sum(DailyUsageArchive.input_tokens), 0),
                            func.coalesce(func.sum(DailyUsageArchive.cached_input_tokens), 0),
                            func.coalesce(func.sum(DailyUsageArchive.output_tokens), 0),
                            func.coalesce(func.sum(DailyUsageArchive.long_context_input_tokens), 0),
                            func.coalesce(func.sum(DailyUsageArchive.long_context_cached_input_tokens), 0),
                            func.coalesce(func.sum(DailyUsageArchive.long_context_output_tokens), 0),
                        )
                        .where(*archive_filters)
                        .group_by(DailyUsageArchive.api_key_id, archive_model)
                    ).all()
                )
            raw_filters = []
            if cursor is not None:
                raw_filters.append(UsageRecord.id > int(cursor.last_record_id))
            if instance_id is not None:
                raw_filters.append(UsageRecord.instance_id == instance_id)
            raw_model = func.coalesce(UsageRecord.model, "")
            raw_long_input, raw_long_cached, raw_long_output = _long_context_columns(
                UsageRecord
            )
            sources.extend(
                session.execute(
                    select(
                        UsageRecord.api_key_id,
                        raw_model.label("model"),
                        func.coalesce(func.sum(UsageRecord.input_tokens), 0),
                        func.coalesce(func.sum(UsageRecord.cached_input_tokens), 0),
                        func.coalesce(func.sum(UsageRecord.output_tokens), 0),
                        func.coalesce(func.sum(raw_long_input), 0),
                        func.coalesce(func.sum(raw_long_cached), 0),
                        func.coalesce(func.sum(raw_long_output), 0),
                    )
                    .where(*raw_filters)
                    .group_by(UsageRecord.api_key_id, raw_model)
                ).all()
            )
        totals: dict[int, Decimal] = {}
        for key_id, model, input_tokens, cached_input_tokens, output_tokens, long_input_tokens, long_cached_input_tokens, long_output_tokens in sources:
            cost = estimate_cost_usd(
                str(model),
                int(input_tokens),
                int(output_tokens),
                int(cached_input_tokens),
                long_context_input_tokens=int(long_input_tokens),
                long_context_cached_input_tokens=int(long_cached_input_tokens),
                long_context_output_tokens=int(long_output_tokens),
            )
            if cost is not None:
                totals[int(key_id)] = totals.get(int(key_id), Decimal(0)) + cost
        return {key_id: str(cost) for key_id, cost in totals.items()}

    def list_keys(
        self,
        timezone: ZoneInfo,
        *,
        now: datetime,
        search: str | None = None,
        quota_status: str | None = None,
        instance_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Page[KeySummary]:
        month_start, month_end = _current_month_bounds(now, timezone)
        month_usage = self._month_usage_subquery(timezone, now, instance_id)
        lifetime_usage = self._lifetime_usage_subquery(instance_id)
        monthly_costs = self._estimated_costs_by_key_for_range(
            month_start, month_end, instance_id=instance_id
        )
        lifetime_costs = self._estimated_lifetime_costs_by_key(
            instance_id=instance_id
        )
        tokens = func.coalesce(month_usage.c.tokens, 0)
        requests = func.coalesce(month_usage.c.requests, 0)
        total_tokens = func.coalesce(lifetime_usage.c.tokens, 0)
        total_requests = func.coalesce(lifetime_usage.c.requests, 0)
        reached = and_(ApiKey.monthly_quota.is_not(None), tokens >= ApiKey.monthly_quota)
        filters = []
        if instance_id is not None:
            usage_table = (
                DailyUsageArchive
                if self.usage_summary_ready()
                else UsageRecord
            )
            filters.append(
                ApiKey.id.in_(
                    select(usage_table.api_key_id)
                    .where(usage_table.instance_id == instance_id)
                    .distinct()
                )
            )
        if search and search.strip():
            needle = f"%{search.strip()}%"
            filters.append(or_(ApiKey.api_key.ilike(needle), ApiKey.display_name.ilike(needle)))
        if quota_status == "reached":
            filters.append(reached)
        elif quota_status == "unlimited":
            filters.append(ApiKey.monthly_quota.is_(None))
        elif quota_status == "ok":
            filters.append(or_(ApiKey.monthly_quota.is_(None), tokens < ApiKey.monthly_quota))

        base = (
            select(
                ApiKey,
                tokens.label("tokens"),
                requests.label("requests"),
                total_tokens.label("total_tokens"),
                total_requests.label("total_requests"),
            )
            .outerjoin(month_usage, month_usage.c.api_key_id == ApiKey.id)
            .outerjoin(lifetime_usage, lifetime_usage.c.api_key_id == ApiKey.id)
        )
        count_statement = (
            select(func.count(ApiKey.id))
            .outerjoin(month_usage, month_usage.c.api_key_id == ApiKey.id)
            .outerjoin(lifetime_usage, lifetime_usage.c.api_key_id == ApiKey.id)
        )
        if filters:
            base = base.where(*filters)
            count_statement = count_statement.where(*filters)

        with self.session_factory() as session:
            total = int(session.scalar(count_statement) or 0)
            rows = session.execute(
                base.order_by(total_tokens.desc(), ApiKey.last_seen_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()

        items = [
            KeySummary(
                id=key.id,
                masked_key=mask_api_key(key.api_key),
                display_name=key.display_name,
                monthly_quota=key.monthly_quota,
                current_month_tokens=int(month_tokens),
                current_month_requests=int(month_requests),
                current_month_cost_usd=monthly_costs.get(key.id),
                quota_reached=key.monthly_quota is not None
                and int(month_tokens) >= key.monthly_quota,
                last_seen_at=_utc(key.last_seen_at),
                total_requests=int(key_total_requests),
                total_tokens=int(key_total_tokens),
                total_cost_usd=lifetime_costs.get(key.id),
            )
            for key, month_tokens, month_requests, key_total_tokens, key_total_requests in rows
        ]
        return Page(items=items, total=total, page=page, page_size=page_size)

    def key_choices(
        self, *, instance_id: str | None = None
    ) -> list[KeyChoice]:
        """Return lightweight key labels for page filter dropdowns."""
        statement = select(ApiKey)
        if instance_id is not None:
            statement = statement.where(
                ApiKey.id.in_(
                    select(UsageRecord.api_key_id)
                    .where(UsageRecord.instance_id == instance_id)
                    .distinct()
                )
            )
        with self.session_factory() as session:
            keys = session.execute(
                statement.order_by(ApiKey.last_seen_at.desc())
            ).scalars().all()
        return [
            KeyChoice(
                id=key.id,
                masked_key=mask_api_key(key.api_key),
                display_name=key.display_name,
            )
            for key in keys
        ]

    def lifetime_active_key_count(self, *, instance_id: str | None = None) -> int:
        usage_table = DailyUsageArchive if self.usage_summary_ready() else UsageRecord
        statement = select(func.count(func.distinct(usage_table.api_key_id)))
        if instance_id is not None:
            statement = statement.where(usage_table.instance_id == instance_id)
        with self.session_factory() as session:
            return int(session.scalar(statement) or 0)

    def conversation_input_user_choices(self) -> list[KeyChoice]:
        """Return users that have long-term instance2 input archives."""
        with self.session_factory() as session:
            keys = session.execute(
                select(ApiKey)
                .join(ConversationInputRecord)
                .where(ConversationInputRecord.instance_id == "instance2")
                .group_by(ApiKey.id)
                .order_by(func.max(ConversationInputRecord.occurred_at).desc())
            ).scalars().all()
        return [
            KeyChoice(
                id=key.id,
                masked_key=mask_api_key(key.api_key),
                display_name=key.display_name,
            )
            for key in keys
        ]

    def get_key_detail(
        self,
        key_id: int,
        timezone: ZoneInfo,
        *,
        now: datetime,
        instance_id: str | None = None,
        api_key_ids: tuple[int, ...] | None = None,
    ) -> KeyDetail | None:
        month_start, month_end = _current_month_bounds(now, timezone)
        with self.session_factory() as session:
            key = session.get(ApiKey, key_id)
            if key is None:
                return None
            key_scope = api_key_ids or (key_id,)
            total_requests, total_tokens = self._key_usage_totals(
                session, key_scope, instance_id=instance_id
            )
            _, total_cost_usd = self.lifetime_usage_and_cost(
                api_key_id=key_scope,
                instance_id=instance_id,
            )
            month_requests, month_tokens = self._key_usage_totals(
                session,
                key_scope,
                start=month_start,
                end=month_end,
                instance_id=instance_id,
            )
            return KeyDetail(
                id=key.id,
                api_key=key.api_key,
                masked_key=mask_api_key(key.api_key),
                display_name=key.display_name,
                monthly_quota=key.monthly_quota,
                current_month_tokens=int(month_tokens),
                current_month_requests=int(month_requests),
                quota_reached=key.monthly_quota is not None
                and int(month_tokens) >= key.monthly_quota,
                total_requests=int(total_requests),
                total_tokens=int(total_tokens),
                total_cost_usd=total_cost_usd,
                first_seen_at=_utc(key.first_seen_at),
                last_seen_at=_utc(key.last_seen_at),
            )

    @staticmethod
    def _key_usage_totals(
        session: Session,
        key_scope: tuple[int, ...],
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        instance_id: str | None = None,
    ) -> tuple[int, int]:
        """Return archived history plus raw records not yet copied into it.

        UsageRecord is deliberately retained for only a short diagnostics window.
        The summary cursor is the boundary between rows already represented by
        DailyUsageArchive and newly ingested rows, so combining both sides keeps
        key totals current without counting retained records twice.
        """
        cursor = session.get(UsageSummaryCursor, 1)
        raw_filters = [UsageRecord.api_key_id.in_(key_scope)]
        if start is not None:
            raw_filters.append(UsageRecord.occurred_at >= start)
        if end is not None:
            raw_filters.append(UsageRecord.occurred_at < end)
        if instance_id is not None:
            raw_filters.append(UsageRecord.instance_id == instance_id)

        if cursor is None:
            row = session.execute(
                select(
                    func.count(UsageRecord.id),
                    func.coalesce(func.sum(UsageRecord.total_tokens), 0),
                ).where(*raw_filters)
            ).one()
            return tuple(int(value) for value in row)

        archive_filters = [DailyUsageArchive.api_key_id.in_(key_scope)]
        if start is not None:
            archive_filters.append(DailyUsageArchive.usage_date >= start)
        if end is not None:
            archive_filters.append(DailyUsageArchive.usage_date < end)
        if instance_id is not None:
            archive_filters.append(DailyUsageArchive.instance_id == instance_id)
        archived = session.execute(
            select(
                func.coalesce(func.sum(DailyUsageArchive.requests), 0),
                func.coalesce(func.sum(DailyUsageArchive.total_tokens), 0),
            ).where(*archive_filters)
        ).one()

        raw_filters.append(UsageRecord.id > int(cursor.last_record_id))
        pending = session.execute(
            select(
                func.count(UsageRecord.id),
                func.coalesce(func.sum(UsageRecord.total_tokens), 0),
            ).where(*raw_filters)
        ).one()
        return tuple(int(old) + int(new) for old, new in zip(archived, pending))

    def update_key(
        self,
        key_id: int,
        *,
        display_name: str | None,
        monthly_quota: int | None,
        timezone: ZoneInfo,
        now: datetime,
    ) -> KeyDetail | None:
        if monthly_quota is not None and monthly_quota < 0:
            raise ValueError("monthly_quota must be non-negative")
        cleaned_name = display_name.strip() if display_name else None
        with self.session_factory.begin() as session:
            key = session.get(ApiKey, key_id)
            if key is None:
                return None
            key.display_name = cleaned_name or None
            key.monthly_quota = monthly_quota
            key.updated_at = _utc(now)
        return self.get_key_detail(key_id, timezone, now=now)

    def list_records(
        self,
        timezone: ZoneInfo,
        *,
        api_key_id: ApiKeyScope = None,
        model: str | None = None,
        account: str | None = None,
        start: date | datetime | None = None,
        end: date | datetime | None = None,
        page: int = 1,
        page_size: int = 50,
        instance_id: str | None = None,
    ) -> Page[RecordSummary]:
        filters = []
        if instance_id is not None:
            filters.append(UsageRecord.instance_id == instance_id)
        if (condition := _api_key_condition(api_key_id)) is not None:
            filters.append(condition)
        if model and model.strip():
            filters.append(UsageRecord.model == model.strip())
        if account and account.strip():
            needle = f"%{account.strip()}%"
            filters.append(
                or_(
                    UsageRecord.account_source.ilike(needle),
                    UsageRecord.auth_index.ilike(needle),
                )
            )
        if start is not None:
            start_utc = _utc(start) if isinstance(start, datetime) else _day_bounds(start, timezone)[0]
            filters.append(UsageRecord.occurred_at >= start_utc)
        if end is not None:
            end_utc = _utc(end) + timedelta(seconds=1) if isinstance(end, datetime) else _day_bounds(end, timezone)[1]
            filters.append(UsageRecord.occurred_at < end_utc)

        statement = select(UsageRecord, ApiKey.api_key).join(ApiKey)
        count_statement = select(func.count(UsageRecord.id))
        if filters:
            statement = statement.where(*filters)
            count_statement = count_statement.where(*filters)
        with self.session_factory() as session:
            total = int(session.scalar(count_statement) or 0)
            rows = session.execute(
                statement.order_by(UsageRecord.occurred_at.desc(), UsageRecord.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
        return Page(
            items=[self._record_summary(record, api_key) for record, api_key in rows],
            total=total,
            page=page,
            page_size=page_size,
        )

    def get_record(
        self, record_id: int, *, instance_id: str | None = None
    ) -> RecordDetail | None:
        with self.session_factory() as session:
            statement = (
                select(UsageRecord, ApiKey.api_key)
                .join(ApiKey)
                .where(UsageRecord.id == record_id)
            )
            if instance_id is not None:
                statement = statement.where(UsageRecord.instance_id == instance_id)
            row = session.execute(statement).one_or_none()
            if row is None:
                return None
            record, api_key = row
            summary = self._record_summary(record, api_key)
            return RecordDetail(
                id=summary.id,
                instance_id=summary.instance_id,
                api_key_id=summary.api_key_id,
                masked_key=summary.masked_key,
                request_id=summary.request_id,
                model=summary.model,
                input_tokens=summary.input_tokens,
                cached_input_tokens=summary.cached_input_tokens,
                output_tokens=summary.output_tokens,
                total_tokens=summary.total_tokens,
                estimated_cost_usd=summary.estimated_cost_usd,
                occurred_at=summary.occurred_at,
                account_source=summary.account_source,
                auth_index=summary.auth_index,
                primary_used_percent=summary.primary_used_percent,
                secondary_used_percent=summary.secondary_used_percent,
                primary_over_secondary_limit_percent=(
                    summary.primary_over_secondary_limit_percent
                ),
                primary_reset_at=summary.primary_reset_at,
                secondary_reset_at=summary.secondary_reset_at,
                credits_balance=summary.credits_balance,
                api_key=api_key,
                ingested_at=_utc(record.ingested_at),
                raw_json=record.raw_json,
            )

    def delete_record(
        self, record_id: int, timezone_: ZoneInfo | None = None
    ) -> bool:
        with self.session_factory.begin() as session:
            record = session.get(UsageRecord, record_id)
            if record is None:
                return False
            cursor = session.get(UsageSummaryCursor, 1)
            if cursor is not None and record.id <= cursor.last_record_id:
                timezone_ = timezone_ or ZoneInfo("UTC")
                usage_date, _ = _day_bounds(
                    _utc(record.occurred_at).astimezone(timezone_).date(), timezone_
                )
                archive = session.execute(
                    select(DailyUsageArchive).where(
                        DailyUsageArchive.usage_date == usage_date,
                        DailyUsageArchive.instance_id == record.instance_id,
                        DailyUsageArchive.api_key_id == record.api_key_id,
                        DailyUsageArchive.model == (record.model or ""),
                        DailyUsageArchive.account_source == (record.account_source or ""),
                        DailyUsageArchive.auth_index == (record.auth_index or ""),
                    )
                ).scalar_one_or_none()
                if archive is not None:
                    archive.requests = max(int(archive.requests) - 1, 0)
                    archive.input_tokens = max(
                        int(archive.input_tokens) - int(record.input_tokens), 0
                    )
                    archive.cached_input_tokens = max(
                        int(archive.cached_input_tokens)
                        - int(record.cached_input_tokens),
                        0,
                    )
                    archive.output_tokens = max(
                        int(archive.output_tokens) - int(record.output_tokens), 0
                    )
                    archive.total_tokens = max(
                        int(archive.total_tokens) - int(record.total_tokens), 0
                    )
                    if is_long_context_request(
                        int(record.input_tokens), record.occurred_at
                    ):
                        archive.long_context_input_tokens = max(
                            int(archive.long_context_input_tokens or 0)
                            - int(record.input_tokens),
                            0,
                        )
                        archive.long_context_cached_input_tokens = max(
                            int(archive.long_context_cached_input_tokens or 0)
                            - int(record.cached_input_tokens),
                            0,
                        )
                        archive.long_context_output_tokens = max(
                            int(archive.long_context_output_tokens or 0)
                            - int(record.output_tokens),
                            0,
                        )
                    if archive.requests == 0:
                        session.delete(archive)
            session.delete(record)
            return True

    def archive_expired_usage_records(
        self, timezone_: ZoneInfo, *, now: datetime, retention_days: int = 7
    ) -> tuple[int, int]:
        """Remove details only after the incremental summary has persisted them."""
        cutoff_day = _utc(now).astimezone(timezone_).date() - timedelta(days=retention_days)
        cutoff, _ = _day_bounds(cutoff_day, timezone_)
        with self.session_factory.begin() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            last_record_id = (
                min(
                    int(cursor.last_record_id or 0),
                    int(cursor.hourly_summary_last_record_id or 0),
                    int(cursor.five_minute_summary_last_record_id or 0),
                )
                if cursor
                else 0
            )
            rows = session.execute(
                select(UsageRecord.id).where(
                    UsageRecord.occurred_at < cutoff,
                    UsageRecord.id <= last_record_id,
                )
            ).scalars().all()
            if rows:
                session.execute(delete(UsageRecord).where(UsageRecord.id.in_(rows)))
            return len(rows), 0

    def delete_key(self, key_id: int) -> bool:
        with self.session_factory.begin() as session:
            key = session.get(ApiKey, key_id)
            if key is None:
                return False
            session.execute(
                delete(DailyUsageArchive).where(DailyUsageArchive.api_key_id == key_id)
            )
            session.execute(
                delete(HourlyUsageArchive).where(HourlyUsageArchive.api_key_id == key_id)
            )
            session.execute(
                delete(FiveMinuteUsageArchive).where(
                    FiveMinuteUsageArchive.api_key_id == key_id
                )
            )
            session.delete(key)
            return True

    def load_model_price_overrides(self) -> None:
        """Mirror persisted overrides into the in-memory pricing table."""
        with self.session_factory.begin() as session:
            rows = session.scalars(select(ModelPriceOverride)).all()
        sync_price_overrides(self._override_to_price(row) for row in rows)

    @staticmethod
    def _override_to_price(row: ModelPriceOverride) -> ModelPrice:
        return ModelPrice(
            model=row.model,
            input_per_million=Decimal(row.input_per_million),
            output_per_million=Decimal(row.output_per_million),
            cached_input_per_million=(
                Decimal(row.cached_input_per_million)
                if row.cached_input_per_million is not None
                else None
            ),
            source=row.source or "自定义",
        )

    def upsert_model_price_override(
        self,
        *,
        model: str,
        input_per_million: Decimal,
        output_per_million: Decimal,
        cached_input_per_million: Decimal | None = None,
        source: str | None = None,
        now: datetime,
    ) -> ModelPrice:
        normalized = model.strip().lower()
        with self.session_factory.begin() as session:
            row = session.scalar(
                select(ModelPriceOverride).where(
                    ModelPriceOverride.model == normalized
                )
            )
            if row is None:
                row = ModelPriceOverride(model=normalized, updated_at=_utc(now))
                session.add(row)
            row.input_per_million = str(input_per_million)
            row.output_per_million = str(output_per_million)
            row.cached_input_per_million = (
                str(cached_input_per_million)
                if cached_input_per_million is not None
                else None
            )
            row.source = (source or "").strip()[:120] or "自定义"
            row.updated_at = _utc(now)
            session.flush()
            price = self._override_to_price(row)
        set_price_override(price)
        return price

    def delete_model_price_override(self, model: str) -> bool:
        normalized = model.strip().lower()
        with self.session_factory.begin() as session:
            row = session.scalar(
                select(ModelPriceOverride).where(
                    ModelPriceOverride.model == normalized
                )
            )
            if row is None:
                return False
            session.delete(row)
        remove_price_override(normalized)
        return True

    @staticmethod
    def _record_summary(record: UsageRecord, api_key: str) -> RecordSummary:
        estimated_cost = estimate_cost_usd(
            record.model,
            int(record.input_tokens),
            int(record.output_tokens),
            int(record.cached_input_tokens),
            occurred_at=record.occurred_at,
        )
        return RecordSummary(
            id=record.id,
            instance_id=record.instance_id,
            api_key_id=record.api_key_id,
            masked_key=mask_api_key(api_key),
            request_id=record.request_id,
            model=record.model,
            input_tokens=int(record.input_tokens),
            cached_input_tokens=int(record.cached_input_tokens),
            output_tokens=int(record.output_tokens),
            total_tokens=int(record.total_tokens),
            estimated_cost_usd=str(estimated_cost) if estimated_cost is not None else None,
            occurred_at=_utc(record.occurred_at),
            account_source=record.account_source,
            auth_index=record.auth_index,
            primary_used_percent=record.primary_used_percent,
            secondary_used_percent=record.secondary_used_percent,
            primary_over_secondary_limit_percent=(
                record.primary_over_secondary_limit_percent
            ),
            primary_reset_at=(
                _utc(record.primary_reset_at) if record.primary_reset_at else None
            ),
            secondary_reset_at=(
                _utc(record.secondary_reset_at) if record.secondary_reset_at else None
            ),
            credits_balance=record.credits_balance,
        )

    def list_user_inputs(
        self,
        timezone: ZoneInfo,
        *,
        api_key_id: ApiKeyScope = None,
        search: str | None = None,
        start: date | datetime | None = None,
        end: date | datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[Page[UserInputRow], list[UserInputUserSummary], int]:
        filters = [ConversationInputRecord.instance_id == "instance2"]
        if api_key_id is not None:
            ids = (
                (api_key_id,)
                if isinstance(api_key_id, int)
                else tuple(int(item) for item in api_key_id)
            )
            filters.append(
                ConversationInputRecord.api_key_id.in_(ids)
                if ids
                else ConversationInputRecord.api_key_id == -1
            )
        if start is not None:
            start_utc = _utc(start) if isinstance(start, datetime) else _day_bounds(start, timezone)[0]
            filters.append(ConversationInputRecord.occurred_at >= start_utc)
        if end is not None:
            end_utc = _utc(end) + timedelta(seconds=1) if isinstance(end, datetime) else _day_bounds(end, timezone)[1]
            filters.append(ConversationInputRecord.occurred_at < end_utc)

        statement = select(
            ConversationInputRecord, ApiKey.api_key, ApiKey.display_name
        ).join(ApiKey).where(*filters)
        today = datetime.now(UTC).astimezone(timezone).date()
        today_start, today_end = _day_bounds(today, timezone)
        today_statement = select(
            ConversationInputRecord, ApiKey.api_key, ApiKey.display_name
        ).join(ApiKey).where(
            ConversationInputRecord.instance_id == "instance2",
            ConversationInputRecord.occurred_at >= today_start,
            ConversationInputRecord.occurred_at < today_end,
        )

        with self.session_factory() as session:
            rows = session.execute(
                statement.order_by(
                    ConversationInputRecord.occurred_at.desc(),
                    ConversationInputRecord.id.desc(),
                )
            ).all()
            today_rows = session.execute(
                today_statement.order_by(
                    ConversationInputRecord.occurred_at.desc(),
                    ConversationInputRecord.id.desc(),
                )
            ).all()

        def visible_rows(source_rows, search_text: str | None = None):
            prepared = []
            seen: set[tuple[int, str]] = set()
            normalized_search = (search_text or "").strip().casefold()
            for record, api_key, display_name in source_rows:
                content = _visible_user_input(record.content)
                if not content:
                    continue
                identity = (record.api_key_id, content)
                if identity in seen:
                    continue
                seen.add(identity)
                if normalized_search and not any(
                    normalized_search in candidate.casefold()
                    for candidate in (
                        content,
                        display_name or "",
                        record.model or "",
                    )
                ):
                    continue
                prepared.append((record, api_key, display_name, content))
            return prepared

        filtered_rows = visible_rows(rows, search)
        today_total = len(visible_rows(today_rows))
        total = len(filtered_rows)
        paged_rows = filtered_rows[(page - 1) * page_size : page * page_size]

        grouped_summaries: dict[tuple[str, str], dict[str, object]] = {}
        for record, api_key, display_name, _content in filtered_rows:
            cleaned_name = (display_name or "").strip()
            identity = (
                ("name", cleaned_name.casefold())
                if cleaned_name
                else ("key", str(record.api_key_id))
            )
            grouped = grouped_summaries.setdefault(
                identity,
                {
                    "api_key_id": int(record.api_key_id),
                    "display_name": cleaned_name or None,
                    "masked_keys": set(),
                    "input_count": 0,
                    "latest_at": _utc(record.occurred_at),
                },
            )
            grouped["masked_keys"].add(mask_api_key(api_key))
            grouped["input_count"] = int(grouped["input_count"]) + 1
            if _utc(record.occurred_at) > grouped["latest_at"]:
                grouped["latest_at"] = _utc(record.occurred_at)

        user_summaries = [
            UserInputUserSummary(
                api_key_id=int(item["api_key_id"]),
                masked_key=(
                    next(iter(item["masked_keys"]))
                    if len(item["masked_keys"]) == 1
                    else f"{len(item['masked_keys'])} 个 Key"
                ),
                display_name=item["display_name"],
                input_count=int(item["input_count"]),
                latest_at=item["latest_at"],
            )
            for item in grouped_summaries.values()
        ]
        user_summaries.sort(key=lambda item: (-item.input_count, item.api_key_id))

        return (
            Page(
                items=[
                    UserInputRow(
                        id=record.id,
                        api_key_id=record.api_key_id,
                        masked_key=mask_api_key(api_key),
                        display_name=display_name,
                        request_id=record.request_id,
                        model=record.model,
                        content=content,
                        occurred_at=_utc(record.occurred_at),
                    )
                    for record, api_key, display_name, content in paged_rows
                ],
                total=total,
                page=page,
                page_size=page_size,
            ),
            user_summaries,
            today_total,
        )

    def delete_user_input(self, record_id: int) -> bool:
        with self.session_factory.begin() as session:
            record = session.get(ConversationInputRecord, record_id)
            if record is None or record.instance_id != "instance2":
                return False
            visible_content = _visible_user_input(record.content)
            records = session.scalars(
                select(ConversationInputRecord).where(
                    ConversationInputRecord.instance_id == "instance2",
                    ConversationInputRecord.api_key_id == record.api_key_id,
                )
            ).all()
            matching_records = [
                item
                for item in records
                if visible_content
                and _visible_user_input(item.content) == visible_content
            ]
            for item in matching_records or [record]:
                session.delete(item)
            return True

    def _estimated_cost_for_range(
        self,
        start: datetime,
        end: datetime,
        api_key_id: ApiKeyScope,
        instance_id: str | None = None,
        raw_only: bool = False,
    ) -> str | None:
        if self.usage_summary_ready() and not raw_only:
            filters = [
                DailyUsageArchive.usage_date >= start,
                DailyUsageArchive.usage_date < end,
            ]
            if api_key_id is not None:
                ids = (
                    (api_key_id,)
                    if isinstance(api_key_id, int)
                    else tuple(api_key_id)
                )
                filters.append(DailyUsageArchive.api_key_id.in_(ids))
            if instance_id is not None:
                filters.append(DailyUsageArchive.instance_id == instance_id)
            model_name = func.coalesce(DailyUsageArchive.model, "")
            input_tokens = DailyUsageArchive.input_tokens
            cached_input_tokens = DailyUsageArchive.cached_input_tokens
            output_tokens = DailyUsageArchive.output_tokens
            long_input_tokens, long_cached_input_tokens, long_output_tokens = (
                _long_context_columns(DailyUsageArchive)
            )
        else:
            filters = [
                UsageRecord.occurred_at >= start,
                UsageRecord.occurred_at < end,
            ]
            if (condition := _api_key_condition(api_key_id)) is not None:
                filters.append(condition)
            if instance_id is not None:
                filters.append(UsageRecord.instance_id == instance_id)
            model_name = func.coalesce(UsageRecord.model, "")
            input_tokens = UsageRecord.input_tokens
            cached_input_tokens = UsageRecord.cached_input_tokens
            output_tokens = UsageRecord.output_tokens
            long_input_tokens, long_cached_input_tokens, long_output_tokens = (
                _long_context_columns(UsageRecord)
            )
        with self.session_factory() as session:
            rows = session.execute(
                select(
                    model_name.label("model"),
                    func.coalesce(func.sum(input_tokens), 0),
                    func.coalesce(func.sum(cached_input_tokens), 0),
                    func.coalesce(func.sum(output_tokens), 0),
                    func.coalesce(func.sum(long_input_tokens), 0),
                    func.coalesce(func.sum(long_cached_input_tokens), 0),
                    func.coalesce(func.sum(long_output_tokens), 0),
                )
                .where(*filters)
                .group_by(model_name)
            ).all()
        total_cost = None
        for row in rows:
            cost = estimate_cost_usd(
                str(row.model),
                int(row[1]),
                int(row[3]),
                int(row[2]),
                long_context_input_tokens=int(row[4]),
                long_context_cached_input_tokens=int(row[5]),
                long_context_output_tokens=int(row[6]),
            )
            if cost is not None:
                total_cost = cost if total_cost is None else total_cost + cost
        return str(total_cost) if total_cost is not None else None

    def lifetime_report_totals(
        self,
        *,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
    ) -> ReportRow:
        """Return complete lifetime totals without double-counting raw details."""
        with self.session_factory() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            use_summaries = cursor is not None
            rows = []
            if use_summaries:
                archive_filters = []
                if api_key_id is not None:
                    ids = (
                        (api_key_id,)
                        if isinstance(api_key_id, int)
                        else tuple(api_key_id)
                    )
                    archive_filters.append(DailyUsageArchive.api_key_id.in_(ids))
                if instance_id is not None:
                    archive_filters.append(
                        DailyUsageArchive.instance_id == instance_id
                    )
                archive_model = func.coalesce(DailyUsageArchive.model, "")
                rows.extend(
                    session.execute(
                        select(
                            archive_model.label("model"),
                            func.coalesce(
                                func.sum(DailyUsageArchive.requests), 0
                            ).label("requests"),
                            func.coalesce(
                                func.sum(DailyUsageArchive.input_tokens), 0
                            ).label("input_tokens"),
                            func.coalesce(
                                func.sum(DailyUsageArchive.cached_input_tokens), 0
                            ).label("cached_input_tokens"),
                            func.coalesce(
                                func.sum(DailyUsageArchive.output_tokens), 0
                            ).label("output_tokens"),
                            func.coalesce(
                                func.sum(DailyUsageArchive.total_tokens), 0
                            ).label("total_tokens"),
                            func.coalesce(
                                func.sum(DailyUsageArchive.long_context_input_tokens), 0
                            ).label("long_context_input_tokens"),
                            func.coalesce(
                                func.sum(DailyUsageArchive.long_context_cached_input_tokens), 0
                            ).label("long_context_cached_input_tokens"),
                            func.coalesce(
                                func.sum(DailyUsageArchive.long_context_output_tokens), 0
                            ).label("long_context_output_tokens"),
                        )
                        .where(*archive_filters)
                        .group_by(archive_model)
                    ).all()
                )

            raw_filters = []
            if (condition := _api_key_condition(api_key_id)) is not None:
                raw_filters.append(condition)
            if instance_id is not None:
                raw_filters.append(UsageRecord.instance_id == instance_id)
            if use_summaries:
                raw_filters.append(UsageRecord.id > int(cursor.last_record_id))
            raw_model = func.coalesce(UsageRecord.model, "")
            raw_long_input, raw_long_cached, raw_long_output = _long_context_columns(
                UsageRecord
            )
            rows.extend(
                session.execute(
                    select(
                        raw_model.label("model"),
                        func.count(UsageRecord.id).label("requests"),
                        func.coalesce(func.sum(UsageRecord.input_tokens), 0).label(
                            "input_tokens"
                        ),
                        func.coalesce(
                            func.sum(UsageRecord.cached_input_tokens), 0
                        ).label("cached_input_tokens"),
                        func.coalesce(func.sum(UsageRecord.output_tokens), 0).label(
                            "output_tokens"
                        ),
                        func.coalesce(func.sum(UsageRecord.total_tokens), 0).label(
                            "total_tokens"
                        ),
                        func.coalesce(func.sum(raw_long_input), 0).label(
                            "long_context_input_tokens"
                        ),
                        func.coalesce(func.sum(raw_long_cached), 0).label(
                            "long_context_cached_input_tokens"
                        ),
                        func.coalesce(func.sum(raw_long_output), 0).label(
                            "long_context_output_tokens"
                        ),
                    )
                    .where(*raw_filters)
                    .group_by(raw_model)
                ).all()
            )

        totals_by_model: dict[str, list[int]] = {}
        total_requests = 0
        total_input_tokens = 0
        total_cached_input_tokens = 0
        total_output_tokens = 0
        total_tokens = 0
        for row in rows:
            model = str(row.model)
            values = totals_by_model.setdefault(model, [0, 0, 0, 0, 0, 0])
            values[0] += int(row.input_tokens)
            values[1] += int(row.cached_input_tokens)
            values[2] += int(row.output_tokens)
            values[3] += int(row.long_context_input_tokens)
            values[4] += int(row.long_context_cached_input_tokens)
            values[5] += int(row.long_context_output_tokens)
            total_requests += int(row.requests)
            total_input_tokens += int(row.input_tokens)
            total_cached_input_tokens += int(row.cached_input_tokens)
            total_output_tokens += int(row.output_tokens)
            total_tokens += int(row.total_tokens)

        total_cost = None
        for model, (
            input_tokens,
            cached_input_tokens,
            output_tokens,
            long_input_tokens,
            long_cached_input_tokens,
            long_output_tokens,
        ) in (
            totals_by_model.items()
        ):
            cost = estimate_cost_usd(
                model,
                input_tokens,
                output_tokens,
                cached_input_tokens,
                long_context_input_tokens=long_input_tokens,
                long_context_cached_input_tokens=long_cached_input_tokens,
                long_context_output_tokens=long_output_tokens,
            )
            if cost is not None:
                total_cost = cost if total_cost is None else total_cost + cost
        return ReportRow(
            period="lifetime",
            requests=total_requests,
            input_tokens=total_input_tokens,
            cached_input_tokens=total_cached_input_tokens,
            output_tokens=total_output_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=(
                str(total_cost) if total_cost is not None else None
            ),
        )

    def lifetime_usage_and_cost(
        self,
        *,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
    ) -> tuple[int, str | None]:
        totals = self.lifetime_report_totals(
            api_key_id=api_key_id,
            instance_id=instance_id,
        )
        return totals.total_tokens, totals.estimated_cost_usd

    def _estimated_costs_by_key_for_range(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
        *,
        instance_id: str | None = None,
    ) -> dict[int, str]:
        if self.usage_summary_ready():
            filters = []
            if start is not None:
                filters.append(DailyUsageArchive.usage_date >= start)
            if end is not None:
                filters.append(DailyUsageArchive.usage_date < end)
            if instance_id is not None:
                filters.append(DailyUsageArchive.instance_id == instance_id)
            key_id = DailyUsageArchive.api_key_id
            model_name = func.coalesce(DailyUsageArchive.model, "")
            input_tokens = DailyUsageArchive.input_tokens
            cached_input_tokens = DailyUsageArchive.cached_input_tokens
            output_tokens = DailyUsageArchive.output_tokens
            long_input_tokens, long_cached_input_tokens, long_output_tokens = (
                _long_context_columns(DailyUsageArchive)
            )
        else:
            filters = []
            if start is not None:
                filters.append(UsageRecord.occurred_at >= start)
            if end is not None:
                filters.append(UsageRecord.occurred_at < end)
            if instance_id is not None:
                filters.append(UsageRecord.instance_id == instance_id)
            key_id = UsageRecord.api_key_id
            model_name = func.coalesce(UsageRecord.model, "")
            input_tokens = UsageRecord.input_tokens
            cached_input_tokens = UsageRecord.cached_input_tokens
            output_tokens = UsageRecord.output_tokens
            long_input_tokens, long_cached_input_tokens, long_output_tokens = (
                _long_context_columns(UsageRecord)
            )
        with self.session_factory() as session:
            rows = session.execute(
                select(
                    key_id,
                    model_name.label("model"),
                    func.coalesce(func.sum(input_tokens), 0),
                    func.coalesce(func.sum(cached_input_tokens), 0),
                    func.coalesce(func.sum(output_tokens), 0),
                    func.coalesce(func.sum(long_input_tokens), 0),
                    func.coalesce(func.sum(long_cached_input_tokens), 0),
                    func.coalesce(func.sum(long_output_tokens), 0),
                )
                .where(*filters)
                .group_by(key_id, model_name)
            ).all()
        totals = {}
        for (
            key_id,
            model,
            input_tokens,
            cached_input_tokens,
            output_tokens,
            long_input_tokens,
            long_cached_input_tokens,
            long_output_tokens,
        ) in rows:
            cost = estimate_cost_usd(
                str(model),
                int(input_tokens),
                int(output_tokens),
                int(cached_input_tokens),
                long_context_input_tokens=int(long_input_tokens),
                long_context_cached_input_tokens=int(long_cached_input_tokens),
                long_context_output_tokens=int(long_output_tokens),
            )
            if cost is None:
                continue
            current = totals.get(int(key_id))
            totals[int(key_id)] = cost if current is None else current + cost
        return {key_id: str(cost) for key_id, cost in totals.items()}

    def _aggregate_range(
        self,
        start: datetime,
        end: datetime,
        api_key_id: ApiKeyScope,
        instance_id: str | None = None,
        raw_only: bool = False,
    ) -> tuple[int, int, int, int, int]:
        if self.usage_summary_ready() and not raw_only:
            filters = [
                DailyUsageArchive.usage_date >= start,
                DailyUsageArchive.usage_date < end,
            ]
            if api_key_id is not None:
                ids = (
                    (api_key_id,)
                    if isinstance(api_key_id, int)
                    else tuple(api_key_id)
                )
                filters.append(DailyUsageArchive.api_key_id.in_(ids))
            if instance_id is not None:
                filters.append(DailyUsageArchive.instance_id == instance_id)
            with self.session_factory() as session:
                row = session.execute(
                    select(
                        func.coalesce(func.sum(DailyUsageArchive.requests), 0),
                        func.coalesce(
                            func.sum(DailyUsageArchive.input_tokens), 0
                        ),
                        func.coalesce(
                            func.sum(DailyUsageArchive.cached_input_tokens), 0
                        ),
                        func.coalesce(
                            func.sum(DailyUsageArchive.output_tokens), 0
                        ),
                        func.coalesce(
                            func.sum(DailyUsageArchive.total_tokens), 0
                        ),
                    ).where(*filters)
                ).one()
            return tuple(int(value) for value in row)

        filters = [UsageRecord.occurred_at >= start, UsageRecord.occurred_at < end]
        if (condition := _api_key_condition(api_key_id)) is not None:
            filters.append(condition)
        if instance_id is not None:
            filters.append(UsageRecord.instance_id == instance_id)
        with self.session_factory() as session:
            row = session.execute(
                select(
                    func.count(UsageRecord.id),
                    func.coalesce(func.sum(UsageRecord.input_tokens), 0),
                    func.coalesce(func.sum(UsageRecord.cached_input_tokens), 0),
                    func.coalesce(func.sum(UsageRecord.output_tokens), 0),
                    func.coalesce(func.sum(UsageRecord.total_tokens), 0),
                ).where(*filters)
            ).one()
            if raw_only:
                return tuple(int(value) for value in row)
            archive_filters = [
                DailyUsageArchive.usage_date >= start,
                DailyUsageArchive.usage_date < end,
            ]
            if api_key_id is not None:
                ids = (api_key_id,) if isinstance(api_key_id, int) else tuple(api_key_id)
                archive_filters.append(DailyUsageArchive.api_key_id.in_(ids))
            if instance_id is not None:
                archive_filters.append(DailyUsageArchive.instance_id == instance_id)
            archived = session.execute(
                select(
                    func.coalesce(func.sum(DailyUsageArchive.requests), 0),
                    func.coalesce(func.sum(DailyUsageArchive.input_tokens), 0),
                    func.coalesce(
                        func.sum(DailyUsageArchive.cached_input_tokens), 0
                    ),
                    func.coalesce(func.sum(DailyUsageArchive.output_tokens), 0),
                    func.coalesce(func.sum(DailyUsageArchive.total_tokens), 0),
                ).where(*archive_filters)
            ).one()
        return tuple(int(current) + int(old) for current, old in zip(row, archived))

    def daily_report(
        self,
        timezone: ZoneInfo,
        *,
        start: date | datetime,
        end: date | datetime,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
    ) -> list[ReportRow]:
        rows: list[ReportRow] = []
        exact_start, exact_end = _range_bounds(start, end, timezone)
        current = exact_start.astimezone(timezone).date()
        final = (exact_end - timedelta(microseconds=1)).astimezone(timezone).date()
        while current <= final:
            day_start, day_end = _day_bounds(current, timezone)
            start_utc = max(day_start, exact_start)
            end_utc = min(day_end, exact_end)
            partial_day = start_utc != day_start or end_utc != day_end
            values = self._aggregate_range(
                start_utc,
                end_utc,
                api_key_id,
                instance_id,
                raw_only=partial_day,
            )
            if values[0] > 0:
                rows.append(
                    ReportRow(
                        period=current.isoformat(),
                        requests=values[0],
                        input_tokens=values[1],
                        cached_input_tokens=values[2],
                        output_tokens=values[3],
                        total_tokens=values[4],
                        estimated_cost_usd=self._estimated_cost_for_range(
                            start_utc,
                            end_utc,
                            api_key_id,
                            instance_id,
                            raw_only=partial_day,
                        ),
                    )
                )
            current += timedelta(days=1)
        return rows

    def monthly_report(
        self,
        timezone: ZoneInfo,
        *,
        start: date | datetime,
        end: date | datetime,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
    ) -> list[ReportRow]:
        grouped: dict[str, list] = {}
        for row in self.daily_report(
            timezone,
            start=start,
            end=end,
            api_key_id=api_key_id,
            instance_id=instance_id,
        ):
            month = row.period[:7]
            values = grouped.setdefault(month, [0, 0, 0, 0, 0, None])
            values[0] += row.requests
            values[1] += row.input_tokens
            values[2] += row.cached_input_tokens
            values[3] += row.output_tokens
            values[4] += row.total_tokens
            if row.estimated_cost_usd is not None:
                cost = Decimal(row.estimated_cost_usd)
                values[5] = cost if values[5] is None else values[5] + cost
        return [
            ReportRow(
                period=month,
                requests=values[0],
                input_tokens=values[1],
                cached_input_tokens=values[2],
                output_tokens=values[3],
                total_tokens=values[4],
                estimated_cost_usd=(
                    str(values[5]) if values[5] is not None else None
                ),
            )
            for month, values in sorted(grouped.items())
        ]

    def weekly_report(
        self,
        timezone: ZoneInfo,
        *,
        start: date | datetime,
        end: date | datetime,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
    ) -> list[ReportRow]:
        """Return natural Monday-to-Sunday usage buckets."""
        grouped: dict[date, list] = {}
        for row in self.daily_report(
            timezone,
            start=start,
            end=end,
            api_key_id=api_key_id,
            instance_id=instance_id,
        ):
            row_date = date.fromisoformat(row.period)
            week_start = row_date - timedelta(days=row_date.weekday())
            values = grouped.setdefault(week_start, [0, 0, 0, 0, 0, None])
            values[0] += row.requests
            values[1] += row.input_tokens
            values[2] += row.cached_input_tokens
            values[3] += row.output_tokens
            values[4] += row.total_tokens
            if row.estimated_cost_usd is not None:
                cost = Decimal(row.estimated_cost_usd)
                values[5] = cost if values[5] is None else values[5] + cost
        return [
            ReportRow(
                period=f"{week_start.isoformat()} ~ {(week_start + timedelta(days=6)).isoformat()}",
                requests=values[0],
                input_tokens=values[1],
                cached_input_tokens=values[2],
                output_tokens=values[3],
                total_tokens=values[4],
                estimated_cost_usd=(
                    str(values[5]) if values[5] is not None else None
                ),
            )
            for week_start, values in sorted(grouped.items())
        ]

    def key_report_totals(
        self,
        timezone: ZoneInfo,
        *,
        start: date | datetime,
        end: date | datetime,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
    ) -> list[KeyReportTotal]:
        """Aggregate an exact range by API key with bounded grouped queries."""
        exact_start, exact_end = _range_bounds(start, end, timezone)
        if exact_start >= exact_end:
            return []

        segments: list[tuple[object, datetime, datetime, bool]] = []
        if not self.usage_summary_ready():
            segments.append((UsageRecord, exact_start, exact_end, False))
        else:
            start_date = exact_start.astimezone(timezone).date()
            start_day, start_day_end = _day_bounds(start_date, timezone)
            end_date = (exact_end - timedelta(microseconds=1)).astimezone(timezone).date()
            end_day, end_day_end = _day_bounds(end_date, timezone)
            archive_start = start_day if exact_start == start_day else start_day_end
            archive_end = end_day_end if exact_end == end_day_end else end_day
            archive_start = min(max(archive_start, exact_start), exact_end)
            archive_end = min(max(archive_end, exact_start), exact_end)
            if archive_start < archive_end:
                if exact_start < archive_start:
                    segments.append((UsageRecord, exact_start, archive_start, False))
                segments.append((DailyUsageArchive, archive_start, archive_end, True))
                if archive_end < exact_end:
                    segments.append((UsageRecord, archive_end, exact_end, False))
            else:
                segments.append((UsageRecord, exact_start, exact_end, False))

        grouped: dict[int, dict[str, object]] = {}
        with self.session_factory() as session:
            for table, segment_start, segment_end, archived in segments:
                occurred_at = table.usage_date if archived else table.occurred_at
                requests = table.requests if archived else func.count(table.id)
                filters = [occurred_at >= segment_start, occurred_at < segment_end]
                if api_key_id is not None:
                    ids = (
                        (api_key_id,)
                        if isinstance(api_key_id, int)
                        else tuple(int(item) for item in api_key_id)
                    )
                    filters.append(
                        table.api_key_id.in_(ids)
                        if ids
                        else table.api_key_id == -1
                    )
                if instance_id is not None:
                    filters.append(table.instance_id == instance_id)
                model_name = func.coalesce(table.model, "")
                long_input, long_cached, long_output = _long_context_columns(table)
                rows = session.execute(
                    select(
                        ApiKey.id,
                        ApiKey.api_key,
                        ApiKey.display_name,
                        model_name.label("model"),
                        func.coalesce(func.sum(requests), 0) if archived else requests,
                        func.coalesce(func.sum(table.input_tokens), 0),
                        func.coalesce(func.sum(table.cached_input_tokens), 0),
                        func.coalesce(func.sum(table.output_tokens), 0),
                        func.coalesce(func.sum(table.total_tokens), 0),
                        func.coalesce(func.sum(long_input), 0),
                        func.coalesce(func.sum(long_cached), 0),
                        func.coalesce(func.sum(long_output), 0),
                    )
                    .join(table, table.api_key_id == ApiKey.id)
                    .where(*filters)
                    .group_by(ApiKey.id, model_name)
                ).all()
                for key_id, raw_key, display_name, model, request_count, input_tokens, cached_input_tokens, output_tokens, total_tokens, long_input_tokens, long_cached_input_tokens, long_output_tokens in rows:
                    item = grouped.setdefault(
                        int(key_id),
                        {
                            "api_key": str(raw_key),
                            "display_name": display_name,
                            "requests": 0,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "total_tokens": 0,
                            "cost": None,
                        },
                    )
                    item["requests"] += int(request_count)
                    item["input_tokens"] += int(input_tokens)
                    item["output_tokens"] += int(output_tokens)
                    item["total_tokens"] += int(total_tokens)
                    cost = estimate_cost_usd(
                        str(model),
                        int(input_tokens),
                        int(output_tokens),
                        int(cached_input_tokens),
                        long_context_input_tokens=int(long_input_tokens),
                        long_context_cached_input_tokens=int(long_cached_input_tokens),
                        long_context_output_tokens=int(long_output_tokens),
                    )
                    if cost is not None:
                        item["cost"] = cost if item["cost"] is None else item["cost"] + cost

        return [
            KeyReportTotal(
                api_key_id=key_id,
                masked_key=mask_api_key(str(item["api_key"])),
                display_name=item["display_name"],
                requests=int(item["requests"]),
                input_tokens=int(item["input_tokens"]),
                output_tokens=int(item["output_tokens"]),
                total_tokens=int(item["total_tokens"]),
                estimated_cost_usd=(str(item["cost"]) if item["cost"] is not None else None),
            )
            for key_id, item in sorted(
                grouped.items(), key=lambda pair: int(pair[1]["total_tokens"]), reverse=True
            )
        ]

    def model_report_totals(
        self,
        timezone: ZoneInfo,
        *,
        start: date | datetime,
        end: date | datetime,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
    ) -> list[ModelReportTotal]:
        """Aggregate exact-range Token totals by model for report composition."""
        exact_start, exact_end = _range_bounds(start, end, timezone)
        if exact_start >= exact_end:
            return []

        segments: list[tuple[object, datetime, datetime, bool]] = []
        if not self.usage_summary_ready():
            segments.append((UsageRecord, exact_start, exact_end, False))
        else:
            start_date = exact_start.astimezone(timezone).date()
            start_day, start_day_end = _day_bounds(start_date, timezone)
            end_date = (exact_end - timedelta(microseconds=1)).astimezone(timezone).date()
            end_day, end_day_end = _day_bounds(end_date, timezone)
            archive_start = start_day if exact_start == start_day else start_day_end
            archive_end = end_day_end if exact_end == end_day_end else end_day
            archive_start = min(max(archive_start, exact_start), exact_end)
            archive_end = min(max(archive_end, exact_start), exact_end)
            if archive_start < archive_end:
                if exact_start < archive_start:
                    segments.append((UsageRecord, exact_start, archive_start, False))
                segments.append((DailyUsageArchive, archive_start, archive_end, True))
                if archive_end < exact_end:
                    segments.append((UsageRecord, archive_end, exact_end, False))
            else:
                segments.append((UsageRecord, exact_start, exact_end, False))

        totals: dict[str, int] = {}
        with self.session_factory() as session:
            for table, segment_start, segment_end, archived in segments:
                occurred_at = table.usage_date if archived else table.occurred_at
                filters = [occurred_at >= segment_start, occurred_at < segment_end]
                if api_key_id is not None:
                    ids = (
                        (api_key_id,)
                        if isinstance(api_key_id, int)
                        else tuple(int(item) for item in api_key_id)
                    )
                    filters.append(
                        table.api_key_id.in_(ids)
                        if ids
                        else table.api_key_id == -1
                    )
                if instance_id is not None:
                    filters.append(table.instance_id == instance_id)
                model_name = func.coalesce(table.model, "未知模型")
                rows = session.execute(
                    select(
                        model_name.label("model"),
                        func.coalesce(func.sum(table.total_tokens), 0),
                    )
                    .where(*filters)
                    .group_by(model_name)
                ).all()
                for model, total_tokens in rows:
                    name = str(model or "未知模型")
                    totals[name] = totals.get(name, 0) + int(total_tokens)

        return [
            ModelReportTotal(model=model, total_tokens=total_tokens)
            for model, total_tokens in sorted(
                totals.items(), key=lambda item: item[1], reverse=True
            )
            if total_tokens > 0
        ]

    def model_usage(
        self,
        timezone: ZoneInfo,
        *,
        start: date,
        end: date,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Page[ModelUsageRow]:
        start_utc, _ = _day_bounds(start, timezone)
        _, end_utc = _day_bounds(end, timezone)
        if self.usage_summary_ready():
            filters = [
                DailyUsageArchive.usage_date >= start_utc,
                DailyUsageArchive.usage_date < end_utc,
            ]
            if api_key_id is not None:
                ids = (
                    (api_key_id,)
                    if isinstance(api_key_id, int)
                    else tuple(api_key_id)
                )
                filters.append(DailyUsageArchive.api_key_id.in_(ids))
            if instance_id is not None:
                filters.append(DailyUsageArchive.instance_id == instance_id)
            model_name = func.coalesce(DailyUsageArchive.model, "未知模型")
            base = (
                select(
                    model_name.label("model"),
                    func.coalesce(func.sum(DailyUsageArchive.requests), 0).label(
                        "requests"
                    ),
                    func.coalesce(
                        func.sum(DailyUsageArchive.input_tokens), 0
                    ).label("input_tokens"),
                    func.coalesce(
                        func.sum(DailyUsageArchive.cached_input_tokens), 0
                    ).label("cached_input_tokens"),
                    func.coalesce(
                        func.sum(DailyUsageArchive.output_tokens), 0
                    ).label("output_tokens"),
                    func.coalesce(
                        func.sum(DailyUsageArchive.total_tokens), 0
                    ).label("total_tokens"),
                    func.coalesce(
                        func.sum(DailyUsageArchive.long_context_input_tokens), 0
                    ).label("long_context_input_tokens"),
                    func.coalesce(
                        func.sum(DailyUsageArchive.long_context_cached_input_tokens), 0
                    ).label("long_context_cached_input_tokens"),
                    func.coalesce(
                        func.sum(DailyUsageArchive.long_context_output_tokens), 0
                    ).label("long_context_output_tokens"),
                )
                .where(*filters)
                .group_by(model_name)
                .subquery()
            )
        else:
            filters = [
                UsageRecord.occurred_at >= start_utc,
                UsageRecord.occurred_at < end_utc,
            ]
            if (condition := _api_key_condition(api_key_id)) is not None:
                filters.append(condition)
            if instance_id is not None:
                filters.append(UsageRecord.instance_id == instance_id)
            model_name = func.coalesce(UsageRecord.model, "未知模型")
            raw_long_input, raw_long_cached, raw_long_output = _long_context_columns(
                UsageRecord
            )
            base = (
                select(
                    model_name.label("model"),
                    func.count(UsageRecord.id).label("requests"),
                    func.coalesce(func.sum(UsageRecord.input_tokens), 0).label(
                        "input_tokens"
                    ),
                    func.coalesce(
                        func.sum(UsageRecord.cached_input_tokens), 0
                    ).label("cached_input_tokens"),
                    func.coalesce(func.sum(UsageRecord.output_tokens), 0).label(
                        "output_tokens"
                    ),
                    func.coalesce(func.sum(UsageRecord.total_tokens), 0).label(
                        "total_tokens"
                    ),
                    func.coalesce(func.sum(raw_long_input), 0).label(
                        "long_context_input_tokens"
                    ),
                    func.coalesce(func.sum(raw_long_cached), 0).label(
                        "long_context_cached_input_tokens"
                    ),
                    func.coalesce(func.sum(raw_long_output), 0).label(
                        "long_context_output_tokens"
                    ),
                )
                .where(*filters)
                .group_by(model_name)
                .subquery()
            )
        with self.session_factory() as session:
            rows = session.execute(
                select(
                    base,
                    func.count().over().label("model_count"),
                    func.coalesce(
                        func.sum(base.c.total_tokens).over(), 0
                    ).label("grand_total"),
                )
                .where(base.c.total_tokens > 0)
                .order_by(base.c.total_tokens.desc(), base.c.requests.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
        total_rows = int(rows[0].model_count) if rows else 0
        grand_total = int(rows[0].grand_total) if rows else 0
        items = [
            ModelUsageRow(
                model=str(row.model),
                requests=int(row.requests),
                input_tokens=int(row.input_tokens),
                cached_input_tokens=int(row.cached_input_tokens),
                output_tokens=int(row.output_tokens),
                total_tokens=int(row.total_tokens),
                input_cost_usd=(
                    str(cost)
                    if (
                        cost := estimate_input_cost_usd(
                            str(row.model),
                            int(row.input_tokens),
                            int(row.cached_input_tokens),
                            long_context_input_tokens=int(row.long_context_input_tokens),
                            long_context_cached_input_tokens=int(row.long_context_cached_input_tokens),
                        )
                    ) is not None
                    else None
                ),
                output_cost_usd=(
                    str(cost)
                    if (cost := estimate_output_cost_usd(
                        str(row.model),
                        int(row.output_tokens),
                        long_context_output_tokens=int(row.long_context_output_tokens),
                    )) is not None
                    else None
                ),
                estimated_cost_usd=(
                    str(cost)
                    if (
                        cost := estimate_cost_usd(
                            str(row.model),
                            int(row.input_tokens),
                            int(row.output_tokens),
                            int(row.cached_input_tokens),
                            long_context_input_tokens=int(row.long_context_input_tokens),
                            long_context_cached_input_tokens=int(row.long_context_cached_input_tokens),
                            long_context_output_tokens=int(row.long_context_output_tokens),
                        )
                    )
                    is not None
                    else None
                ),
                price_model=(
                    price.model if (price := get_model_price(str(row.model))) is not None else None
                ),
                average_tokens=(
                    int(row.total_tokens) / int(row.requests)
                    if int(row.requests)
                    else 0.0
                ),
                percent=(
                    int(row.total_tokens) / grand_total * 100
                    if grand_total
                    else 0.0
                ),
            )
            for row in rows
        ]
        return Page(items=items, total=total_rows, page=page, page_size=page_size)

    def key_model_usage(
        self,
        timezone: ZoneInfo,
        *,
        start: date,
        end: date,
        limit_per_key: int = 4,
        instance_id: str | None = None,
    ) -> list[KeyModelUsage]:
        start_utc, _ = _day_bounds(start, timezone)
        _, end_utc = _day_bounds(end, timezone)
        use_archive = self.usage_summary_ready()
        usage_table = DailyUsageArchive if use_archive else UsageRecord
        long_input, long_cached, long_output = _long_context_columns(usage_table)
        model_name = func.coalesce(usage_table.model, "未知模型")
        filters = [
            (
                DailyUsageArchive.usage_date >= start_utc
                if use_archive
                else UsageRecord.occurred_at >= start_utc
            ),
            (
                DailyUsageArchive.usage_date < end_utc
                if use_archive
                else UsageRecord.occurred_at < end_utc
            ),
        ]
        if instance_id is not None:
            filters.append(usage_table.instance_id == instance_id)
        with self.session_factory() as session:
            key_statement = select(ApiKey)
            if instance_id is not None:
                key_statement = key_statement.where(
                    ApiKey.id.in_(
                        select(usage_table.api_key_id)
                        .where(usage_table.instance_id == instance_id)
                        .distinct()
                    )
                )
            keys = session.execute(
                key_statement.order_by(ApiKey.last_seen_at.desc())
            ).scalars().all()
            rows = session.execute(
                select(
                    usage_table.api_key_id.label("api_key_id"),
                    model_name.label("model"),
                    (
                        func.coalesce(func.sum(DailyUsageArchive.requests), 0)
                        if use_archive
                        else func.count(UsageRecord.id)
                    ),
                    func.coalesce(func.sum(usage_table.input_tokens), 0),
                    func.coalesce(func.sum(usage_table.cached_input_tokens), 0),
                    func.coalesce(func.sum(usage_table.output_tokens), 0),
                    func.coalesce(func.sum(usage_table.total_tokens), 0),
                    func.coalesce(func.sum(long_input), 0),
                    func.coalesce(func.sum(long_cached), 0),
                    func.coalesce(func.sum(long_output), 0),
                )
                .where(*filters)
                .group_by(usage_table.api_key_id, model_name)
            ).all()

        grouped: dict[int, list] = {}
        totals: dict[int, int] = {}
        for row in rows:
            key_id = int(row.api_key_id)
            total_tokens = int(row[6])
            grouped.setdefault(key_id, []).append(row)
            totals[key_id] = totals.get(key_id, 0) + total_tokens

        result: list[KeyModelUsage] = []
        for key in keys:
            key_total = totals.get(key.id, 0)
            key_cost = None
            model_rows: list[ModelUsageRow] = []
            sorted_rows = sorted(
                grouped.get(key.id, []), key=lambda item: int(item[6]), reverse=True
            )
            for row in sorted_rows:
                requests = int(row[2])
                total_tokens = int(row[6])
                estimated_cost = estimate_cost_usd(
                    str(row.model),
                    int(row[3]),
                    int(row[5]),
                    int(row[4]),
                    long_context_input_tokens=int(row[7]),
                    long_context_cached_input_tokens=int(row[8]),
                    long_context_output_tokens=int(row[9]),
                )
                if estimated_cost is not None:
                    key_cost = estimated_cost if key_cost is None else key_cost + estimated_cost
                if len(model_rows) >= limit_per_key:
                    continue
                model_rows.append(
                    ModelUsageRow(
                        model=str(row.model),
                        requests=requests,
                        input_tokens=int(row[3]),
                        cached_input_tokens=int(row[4]),
                        output_tokens=int(row[5]),
                        total_tokens=total_tokens,
                        input_cost_usd=(
                            str(cost)
                            if (
                                cost := estimate_input_cost_usd(
                                    str(row.model),
                                    int(row[3]),
                                    int(row[4]),
                                    long_context_input_tokens=int(row[7]),
                                    long_context_cached_input_tokens=int(row[8]),
                                )
                            ) is not None
                            else None
                        ),
                        output_cost_usd=(
                            str(cost)
                            if (cost := estimate_output_cost_usd(
                                str(row.model),
                                int(row[5]),
                                long_context_output_tokens=int(row[9]),
                            )) is not None
                            else None
                        ),
                        estimated_cost_usd=str(estimated_cost) if estimated_cost is not None else None,
                        price_model=(
                            price.model if (price := get_model_price(str(row.model))) is not None else None
                        ),
                        average_tokens=total_tokens / requests if requests else 0.0,
                        percent=total_tokens / key_total * 100 if key_total else 0.0,
                    )
                )
            result.append(
                KeyModelUsage(
                    api_key_id=key.id,
                    masked_key=mask_api_key(key.api_key),
                    display_name=key.display_name,
                    total_tokens=key_total,
                    estimated_cost_usd=str(key_cost) if key_cost is not None else None,
                    models=model_rows,
                )
            )
        return result

    def account_model_usage(
        self,
        timezone: ZoneInfo,
        *,
        start: date | datetime | None = None,
        end: date | datetime | None = None,
        auth_index: str | None = None,
        instance_id: str | None = None,
    ) -> list[AccountModelUsage]:
        """Aggregate model usage by the actual upstream CLIProxyAPI account."""
        use_archive = self.usage_summary_ready()
        usage_table = DailyUsageArchive if use_archive else UsageRecord
        filters = [
            (
                DailyUsageArchive.auth_index != ""
                if use_archive
                else UsageRecord.auth_index.is_not(None)
            )
        ]
        if instance_id is not None:
            filters.append(usage_table.instance_id == instance_id)
        if start is not None:
            start_utc = (
                _day_bounds(start.astimezone(timezone).date(), timezone)[0]
                if use_archive and isinstance(start, datetime)
                else _utc(start)
                if isinstance(start, datetime)
                else _day_bounds(start, timezone)[0]
            )
            filters.append(
                DailyUsageArchive.usage_date >= start_utc
                if use_archive
                else UsageRecord.occurred_at >= start_utc
            )
        if end is not None:
            end_utc = (
                _day_bounds(end.astimezone(timezone).date(), timezone)[1]
                if use_archive and isinstance(end, datetime)
                else _utc(end) + timedelta(seconds=1)
                if isinstance(end, datetime)
                else _day_bounds(end, timezone)[1]
            )
            filters.append(
                DailyUsageArchive.usage_date < end_utc
                if use_archive
                else UsageRecord.occurred_at < end_utc
            )

        model_name = func.coalesce(usage_table.model, "未知模型")
        usage_time = (
            DailyUsageArchive.usage_date if use_archive else UsageRecord.occurred_at
        )
        long_input, long_cached, long_output = _long_context_columns(usage_table)
        quota_present = or_(
            UsageRecord.primary_used_percent.is_not(None),
            UsageRecord.secondary_used_percent.is_not(None),
            UsageRecord.primary_over_secondary_limit_percent.is_not(None),
            UsageRecord.primary_reset_at.is_not(None),
            UsageRecord.secondary_reset_at.is_not(None),
            UsageRecord.credits_balance.is_not(None),
        )
        latest_quota = (
            select(
                UsageRecord.instance_id.label("instance_id"),
                UsageRecord.account_source.label("account_source"),
                UsageRecord.auth_index.label("auth_index"),
                UsageRecord.occurred_at.label("latest_occurred_at"),
                UsageRecord.id.label("latest_record_id"),
                UsageRecord.primary_used_percent.label("primary_used_percent"),
                UsageRecord.secondary_used_percent.label("secondary_used_percent"),
                UsageRecord.primary_over_secondary_limit_percent.label(
                    "primary_over_secondary_limit_percent"
                ),
                UsageRecord.primary_reset_at.label("primary_reset_at"),
                UsageRecord.secondary_reset_at.label("secondary_reset_at"),
                UsageRecord.credits_balance.label("credits_balance"),
                func.row_number()
                .over(
                    partition_by=(
                        UsageRecord.instance_id,
                        UsageRecord.account_source,
                        UsageRecord.auth_index,
                    ),
                    order_by=(
                        UsageRecord.occurred_at.desc(),
                        UsageRecord.id.desc(),
                    ),
                )
                .label("position"),
            )
            .where(*filters, quota_present)
            .subquery()
        )
        with self.session_factory() as session:
            rows = session.execute(
                select(
                    usage_table.instance_id,
                    usage_table.account_source,
                    usage_table.auth_index,
                    model_name.label("model"),
                    (
                        func.coalesce(func.sum(DailyUsageArchive.requests), 0)
                        if use_archive
                        else func.count(UsageRecord.id)
                    ).label("requests"),
                    func.coalesce(func.sum(usage_table.input_tokens), 0).label(
                        "input_tokens"
                    ),
                    func.coalesce(
                        func.sum(usage_table.cached_input_tokens), 0
                    ).label("cached_input_tokens"),
                    func.coalesce(func.sum(usage_table.output_tokens), 0).label(
                        "output_tokens"
                    ),
                    func.coalesce(func.sum(usage_table.total_tokens), 0).label(
                        "total_tokens"
                    ),
                    func.coalesce(func.sum(long_input), 0).label(
                        "long_context_input_tokens"
                    ),
                    func.coalesce(func.sum(long_cached), 0).label(
                        "long_context_cached_input_tokens"
                    ),
                    func.coalesce(func.sum(long_output), 0).label(
                        "long_context_output_tokens"
                    ),
                    func.min(usage_time).label("first_usage_at"),
                    func.max(usage_time).label("last_usage_at"),
                )
                .where(*filters)
                .group_by(
                    usage_table.instance_id,
                    usage_table.account_source,
                    usage_table.auth_index,
                    model_name,
                )
            ).all()
            if use_archive:
                snapshot_filters = []
                if instance_id is not None:
                    snapshot_filters.append(
                        AccountQuotaSnapshot.instance_id == instance_id
                    )
                percent_rows = session.execute(
                    select(AccountQuotaSnapshot).where(*snapshot_filters)
                ).scalars().all()
            else:
                percent_rows = session.execute(
                    select(latest_quota).where(latest_quota.c.position == 1)
                ).all()

        def account_identity(
            source: str | None, account_auth_index: str
        ) -> tuple[str, str]:
            normalized_source = str(source or "").strip()
            if normalized_source:
                return ("source", normalized_source.casefold())
            return ("auth", account_auth_index)

        latest_percentages: dict[tuple[str, str], list] = {}
        latest_quota_priority: dict[
            tuple[str, str], tuple[int, datetime, int]
        ] = {}
        latest_quota_instance: dict[tuple[str, str], str] = {}
        preferred_auth: dict[tuple[str, str], tuple[int, datetime, int, str]] = {}
        identity_sources: dict[tuple[str, str], str | None] = {}
        identities_by_auth: dict[str, set[tuple[str, str]]] = {}
        for row in percent_rows:
            source = (row.account_source or None) if use_archive else row.account_source
            row_auth_index = str(row.auth_index)
            key = account_identity(source, row_auth_index)
            instance = str(getattr(row, "instance_id", None) or "instance1")
            if use_archive:
                row_time = (_utc(row.latest_occurred_at), int(row.latest_record_id))
            else:
                row_time = (_utc(row.latest_occurred_at), int(row.latest_record_id))
            priority = (1 if instance == "instance2" else 0, *row_time)
            identities_by_auth.setdefault(row_auth_index, set()).add(key)
            if source:
                identity_sources[key] = str(source)
            current_auth = preferred_auth.get(key)
            auth_priority = (*priority, row_auth_index)
            if current_auth is None or auth_priority > current_auth:
                preferred_auth[key] = auth_priority
            if key in latest_quota_priority and latest_quota_priority[key] >= priority:
                continue
            latest_quota_priority[key] = priority
            latest_quota_instance[key] = instance
            latest_percentages[key] = [
                float(row.primary_used_percent) if row.primary_used_percent is not None else None,
                float(row.secondary_used_percent) if row.secondary_used_percent is not None else None,
                float(row.primary_over_secondary_limit_percent)
                if row.primary_over_secondary_limit_percent is not None else None,
                _utc(row.primary_reset_at) if row.primary_reset_at else None,
                _utc(row.secondary_reset_at) if row.secondary_reset_at else None,
                float(row.credits_balance) if row.credits_balance is not None else None,
            ]

        grouped: dict[tuple[str, str], dict[str, list[int]]] = {}
        totals: dict[tuple[str, str], int] = {}
        usage_bounds: dict[tuple[str, str], tuple[datetime, datetime]] = {}
        for row in rows:
            source = row.account_source or None
            row_auth_index = str(row.auth_index)
            key = account_identity(source, row_auth_index)
            instance = str(row.instance_id or "instance1")
            identities_by_auth.setdefault(row_auth_index, set()).add(key)
            if source and (key not in identity_sources or instance == "instance2"):
                identity_sources[key] = str(source)
            usage_priority = (
                1 if instance == "instance2" else 0,
                datetime.min.replace(tzinfo=UTC),
                0,
                row_auth_index,
            )
            if key not in preferred_auth or usage_priority > preferred_auth[key]:
                preferred_auth[key] = usage_priority
            model = str(row.model)
            values = grouped.setdefault(key, {}).setdefault(model, [0, 0, 0, 0, 0, 0, 0, 0])
            values[0] += int(row.requests)
            values[1] += int(row.input_tokens)
            values[2] += int(row.cached_input_tokens)
            values[3] += int(row.output_tokens)
            values[4] += int(row.total_tokens)
            values[5] += int(row.long_context_input_tokens)
            values[6] += int(row.long_context_cached_input_tokens)
            values[7] += int(row.long_context_output_tokens)
            totals[key] = totals.get(key, 0) + int(row.total_tokens)
            row_first = _utc(row.first_usage_at)
            row_last = _utc(row.last_usage_at)
            if key not in usage_bounds:
                usage_bounds[key] = (row_first, row_last)
            else:
                first_seen, last_seen = usage_bounds[key]
                usage_bounds[key] = (
                    min(first_seen, row_first),
                    max(last_seen, row_last),
                )

        if auth_index is not None:
            selected_identities = identities_by_auth.get(str(auth_index), set())
            grouped = {
                key: model_rows
                for key, model_rows in grouped.items()
                if key in selected_identities
            }

        result: list[AccountModelUsage] = []
        for key in sorted(grouped, key=lambda item: totals[item], reverse=True):
            account_source = identity_sources.get(key)
            preferred = preferred_auth.get(key)
            result_auth_index = preferred[3] if preferred is not None else key[1]
            account_total = totals[key]
            # Empty/failed calls may leave an account dimension behind without
            # any billable usage. Keep those records available for diagnostics,
            # but do not present them as an account-usage aggregate.
            if account_total <= 0:
                continue
            account_cost = None
            models: list[ModelUsageRow] = []
            for model, values in sorted(
                grouped[key].items(),
                key=lambda item: (item[1][4], item[1][0]),
                reverse=True,
            ):
                requests, input_tokens, cached_input_tokens, output_tokens, total_tokens, long_input_tokens, long_cached_input_tokens, long_output_tokens = values
                estimated_cost = estimate_cost_usd(
                    model,
                    input_tokens,
                    output_tokens,
                    cached_input_tokens,
                    long_context_input_tokens=long_input_tokens,
                    long_context_cached_input_tokens=long_cached_input_tokens,
                    long_context_output_tokens=long_output_tokens,
                )
                if estimated_cost is not None:
                    account_cost = (
                        estimated_cost
                        if account_cost is None
                        else account_cost + estimated_cost
                    )
                models.append(
                    ModelUsageRow(
                        model=model,
                        requests=requests,
                        input_tokens=input_tokens,
                        cached_input_tokens=cached_input_tokens,
                        output_tokens=output_tokens,
                        total_tokens=total_tokens,
                        input_cost_usd=(
                            str(cost)
                            if (
                                cost := estimate_input_cost_usd(
                                    model,
                                    input_tokens,
                                    cached_input_tokens,
                                    long_context_input_tokens=long_input_tokens,
                                    long_context_cached_input_tokens=long_cached_input_tokens,
                                )
                            )
                            is not None
                            else None
                        ),
                        output_cost_usd=(
                            str(cost)
                            if (
                                cost := estimate_output_cost_usd(
                                    model,
                                    output_tokens,
                                    long_context_output_tokens=long_output_tokens,
                                )
                            )
                            is not None
                            else None
                        ),
                        estimated_cost_usd=(
                            str(estimated_cost)
                            if estimated_cost is not None
                            else None
                        ),
                        price_model=(
                            price.model
                            if (price := get_model_price(model)) is not None
                            else None
                        ),
                        average_tokens=(
                            total_tokens / requests if requests else 0.0
                        ),
                        percent=(
                            total_tokens / account_total * 100
                            if account_total
                            else 0.0
                        ),
                    )
                )
            primary, secondary, over_secondary, primary_reset, secondary_reset, balance = latest_percentages.get(
                key, [None] * 6
            )
            first_usage_at, last_usage_at = usage_bounds[key]
            if instance_id is None and latest_quota_instance.get(key) != "instance2":
                primary, secondary, over_secondary, primary_reset, secondary_reset, balance = [None] * 6
            result.append(
                AccountModelUsage(
                    instance_id=("instance2" if preferred and preferred[0] else "combined"),
                    account_source=account_source,
                    auth_index=result_auth_index,
                    total_tokens=account_total,
                    estimated_cost_usd=(
                        str(account_cost) if account_cost is not None else None
                    ),
                    primary_used_percent=primary,
                    secondary_used_percent=secondary,
                    primary_over_secondary_limit_percent=over_secondary,
                    primary_reset_at=primary_reset,
                    secondary_reset_at=secondary_reset,
                    credits_balance=balance,
                    first_usage_at=first_usage_at,
                    last_usage_at=last_usage_at,
                    models=models,
                )
            )
        return result

    def account_source_labels(
        self, *, instance_id: str | None = None
    ) -> dict[str, str]:
        """Return the latest known display source for every upstream account.

        This lookup intentionally includes zero-token records. Health rows still
        need a stable human-readable label even when an account has never
        produced billable usage and is therefore absent from account totals.
        """

        def latest_source_query(table, occurred_column):
            filters = [
                table.auth_index.is_not(None),
                table.auth_index != "",
                table.account_source.is_not(None),
                table.account_source != "",
            ]
            if instance_id is not None:
                filters.append(table.instance_id == instance_id)
            return (
                select(
                    table.auth_index.label("auth_index"),
                    table.account_source.label("account_source"),
                    occurred_column.label("latest_at"),
                    func.row_number()
                    .over(
                        partition_by=table.auth_index,
                        order_by=(occurred_column.desc(), table.id.desc()),
                    )
                    .label("position"),
                )
                .where(*filters)
                .subquery()
            )

        archive = latest_source_query(
            DailyUsageArchive, DailyUsageArchive.usage_date
        )
        raw = latest_source_query(UsageRecord, UsageRecord.occurred_at)
        candidates: dict[str, tuple[datetime, str]] = {}
        with self.session_factory() as session:
            for query in (archive, raw):
                rows = session.execute(
                    select(query).where(query.c.position == 1)
                ).all()
                for row in rows:
                    auth_index = str(row.auth_index)
                    candidate = (_utc(row.latest_at), str(row.account_source))
                    if (
                        auth_index not in candidates
                        or candidate[0] > candidates[auth_index][0]
                    ):
                        candidates[auth_index] = candidate
        return {auth_index: value[1] for auth_index, value in candidates.items()}

    @staticmethod
    def _account_quota_cycle_row(cycle: AccountQuotaCycle) -> AccountQuotaCycleRow:
        cycle_total = int(cycle.total_tokens or 0)
        model_rows = [
            AccountQuotaCycleModelRow(
                model=str(item.model or "未知模型"),
                requests=int(item.requests or 0),
                input_tokens=int(item.input_tokens or 0),
                cached_input_tokens=int(item.cached_input_tokens or 0),
                output_tokens=int(item.output_tokens or 0),
                total_tokens=int(item.total_tokens or 0),
                estimated_cost_usd=(
                    str(item.estimated_cost_usd)
                    if item.estimated_cost_usd is not None
                    else None
                ),
                percent=(
                    int(item.total_tokens or 0) / cycle_total * 100
                    if cycle_total
                    else 0.0
                ),
            )
            for item in sorted(
                cycle.model_usages,
                key=lambda value: (int(value.total_tokens or 0), value.model),
                reverse=True,
            )
        ]
        return AccountQuotaCycleRow(
            id=int(cycle.id),
            instance_id=str(cycle.instance_id),
            account_source=str(cycle.account_source or "") or None,
            auth_index=str(cycle.auth_index),
            quota_window=str(cycle.quota_window),
            cycle_started_at=_utc(cycle.cycle_started_at),
            cycle_ended_at=(
                _utc(cycle.cycle_ended_at) if cycle.cycle_ended_at else None
            ),
            first_observed_at=(
                _utc(cycle.first_observed_at) if cycle.first_observed_at else None
            ),
            last_observed_at=(
                _utc(cycle.last_observed_at) if cycle.last_observed_at else None
            ),
            last_activity_at=_utc(cycle.last_activity_at),
            first_used_percent=(
                float(cycle.first_used_percent)
                if cycle.first_used_percent is not None
                else None
            ),
            last_used_percent=(
                float(cycle.last_used_percent)
                if cycle.last_used_percent is not None
                else None
            ),
            peak_used_percent=(
                float(cycle.peak_used_percent)
                if cycle.peak_used_percent is not None
                else None
            ),
            reported_reset_at=(
                _utc(cycle.reported_reset_at) if cycle.reported_reset_at else None
            ),
            requests=int(cycle.requests or 0),
            input_tokens=int(cycle.input_tokens or 0),
            cached_input_tokens=int(cycle.cached_input_tokens or 0),
            output_tokens=int(cycle.output_tokens or 0),
            total_tokens=int(cycle.total_tokens or 0),
            estimated_cost_usd=(
                str(cycle.estimated_cost_usd)
                if cycle.estimated_cost_usd is not None
                else None
            ),
            start_reason=str(cycle.start_reason or "first_activity"),
            reset_confidence=str(cycle.reset_confidence or "partial"),
            is_open=bool(cycle.is_open),
            models=model_rows,
        )

    def current_account_quota_cycles(
        self, *, instance_id: str
    ) -> dict[tuple[str, str], AccountQuotaCycleRow]:
        """Return only persisted open cycles; this never scans raw usage."""
        with self.session_factory() as session:
            rows = session.execute(
                select(AccountQuotaCycle)
                .where(
                    AccountQuotaCycle.instance_id == instance_id,
                    AccountQuotaCycle.quota_window == "primary",
                    AccountQuotaCycle.is_open.is_(True),
                )
                .order_by(AccountQuotaCycle.cycle_started_at.desc())
            ).scalars().all()
            archive_aliases = session.execute(
                select(
                    DailyUsageArchive.account_source,
                    DailyUsageArchive.auth_index,
                )
                .where(
                    DailyUsageArchive.instance_id == instance_id,
                    DailyUsageArchive.auth_index != "",
                )
                .distinct()
            ).all()
            snapshot_aliases = session.execute(
                select(
                    AccountQuotaSnapshot.account_source,
                    AccountQuotaSnapshot.auth_index,
                ).where(AccountQuotaSnapshot.instance_id == instance_id)
            ).all()
        result: dict[tuple[str, str], AccountQuotaCycleRow] = {}
        aliases_by_key: dict[str, set[str]] = {}
        for source, auth_index in (*archive_aliases, *snapshot_aliases):
            index = str(auth_index or "").strip()
            if not index:
                continue
            key = _quota_account_key(instance_id, source, index)
            aliases_by_key.setdefault(key, set()).add(index)
        for row in rows:
            cycle_row = self._account_quota_cycle_row(row)
            aliases = aliases_by_key.get(str(row.account_key), set()) | {
                str(row.auth_index)
            }
            for alias in aliases:
                result.setdefault((alias, str(row.quota_window)), cycle_row)
        return result

    def account_quota_cycle_history(
        self,
        *,
        instance_id: str,
        auth_index: str | None = None,
        page: int = 1,
        page_size: int = 25,
    ) -> Page[AccountQuotaCycleRow]:
        """Page through persisted cycles without touching retained raw records."""
        with self.session_factory() as session:
            filters = [
                AccountQuotaCycle.instance_id == instance_id,
                AccountQuotaCycle.quota_window.in_(("primary", "historical")),
            ]
            if auth_index:
                source = session.scalar(
                    select(DailyUsageArchive.account_source)
                    .where(
                        DailyUsageArchive.instance_id == instance_id,
                        DailyUsageArchive.auth_index == auth_index,
                        DailyUsageArchive.account_source != "",
                    )
                    .order_by(DailyUsageArchive.usage_date.desc())
                    .limit(1)
                )
                if not source:
                    source = session.scalar(
                        select(AccountQuotaSnapshot.account_source)
                        .where(
                            AccountQuotaSnapshot.instance_id == instance_id,
                            AccountQuotaSnapshot.auth_index == auth_index,
                            AccountQuotaSnapshot.account_source != "",
                        )
                        .order_by(AccountQuotaSnapshot.latest_occurred_at.desc())
                        .limit(1)
                    )
                account_key = _quota_account_key(instance_id, source, auth_index)
                filters.append(AccountQuotaCycle.account_key == account_key)
            total = int(
                session.scalar(
                    select(func.count(AccountQuotaCycle.id)).where(*filters)
                )
                or 0
            )
            rows = session.execute(
                select(AccountQuotaCycle)
                .where(*filters)
                .order_by(
                    AccountQuotaCycle.cycle_started_at.desc(),
                    AccountQuotaCycle.id.desc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).scalars().all()
        return Page(
            items=[self._account_quota_cycle_row(row) for row in rows],
            total=total,
            page=page,
            page_size=page_size,
        )

    def account_period_usage(
        self,
        timezone: ZoneInfo,
        *,
        now: datetime,
        instance_id: str | None = None,
    ) -> dict[tuple[str, str], AccountPeriodUsage]:
        """Return today/week/month usage for each upstream account.

        Archived daily rows provide complete history while raw records newer
        than the summary cursor fill the small aggregation lag window.
        Accounts sharing the same non-empty ``account_source`` are consolidated
        before their totals are mapped back to every known ``auth_index``. This
        preserves one health-row lookup while combining historical aliases.
        """
        today = _utc(now).astimezone(timezone).date()
        today_start, today_end = _day_bounds(today, timezone)
        week_start, _ = _day_bounds(today - timedelta(days=today.weekday()), timezone)
        month_start, _ = _current_month_bounds(now, timezone)

        def empty_totals() -> list[int]:
            return [0] * 6

        AccountIdentity = tuple[str, str, str]
        totals: dict[AccountIdentity, list[int]] = {}
        costs: dict[AccountIdentity, list[Decimal | None]] = {}
        aliases: dict[AccountIdentity, set[tuple[str, str]]] = {}

        def add_cost(key: AccountIdentity, period: int, value: Decimal | None) -> None:
            if value is None:
                return
            current = costs.setdefault(key, [None, None, None])[period]
            costs[key][period] = value if current is None else current + value

        def add_row(row: object, *, archived: bool) -> None:
            row_instance = str(getattr(row, "instance_id") or "instance1")
            auth_index = str(getattr(row, "auth_index") or "")
            if not auth_index:
                return
            account_source = str(getattr(row, "account_source", None) or "").strip()
            key = (
                (row_instance, "source", account_source.casefold())
                if account_source
                else (row_instance, "auth", auth_index)
            )
            aliases.setdefault(key, set()).add((row_instance, auth_index))
            values = totals.setdefault(key, empty_totals())
            model = getattr(row, "model", None)
            input_tokens = int(getattr(row, "input_tokens", 0) or 0)
            cached_input_tokens = int(getattr(row, "cached_input_tokens", 0) or 0)
            output_tokens = int(getattr(row, "output_tokens", 0) or 0)
            row_cost = estimate_cost_usd(
                str(model) if model else None,
                input_tokens,
                output_tokens,
                cached_input_tokens,
                occurred_at=(None if archived else getattr(row, "occurred_at", None)),
                long_context_input_tokens=(
                    int(getattr(row, "long_context_input_tokens", 0) or 0)
                    if archived
                    else None
                ),
                long_context_cached_input_tokens=(
                    int(getattr(row, "long_context_cached_input_tokens", 0) or 0)
                    if archived
                    else None
                ),
                long_context_output_tokens=(
                    int(getattr(row, "long_context_output_tokens", 0) or 0)
                    if archived
                    else None
                ),
            )
            occurred = (
                getattr(row, "usage_date")
                if archived
                else getattr(row, "occurred_at")
            )
            occurred = _utc(occurred)
            requests = int(getattr(row, "requests")) if archived else 1
            tokens = int(getattr(row, "total_tokens") or 0)
            if occurred >= today_start and occurred < today_end:
                values[0] += requests
                values[1] += tokens
                add_cost(
                    key,
                    0,
                    row_cost,
                )
            if occurred >= week_start and occurred < today_end:
                values[2] += requests
                values[3] += tokens
                add_cost(
                    key,
                    1,
                    row_cost,
                )
            if occurred >= month_start and occurred < today_end:
                values[4] += requests
                values[5] += tokens
                add_cost(
                    key,
                    2,
                    row_cost,
                )

        with self.session_factory() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            use_archive = self.usage_summary_ready()
            if not use_archive:
                raw_filters = [
                    UsageRecord.auth_index.is_not(None),
                    UsageRecord.occurred_at < today_end,
                ]
            else:
                raw_filters = [
                    UsageRecord.auth_index.is_not(None),
                    UsageRecord.id > int(cursor.last_record_id),
                    UsageRecord.occurred_at < today_end,
                ]
            if instance_id is not None:
                raw_filters.append(UsageRecord.instance_id == instance_id)

            if use_archive:
                archive_filters = [
                    DailyUsageArchive.auth_index != "",
                    DailyUsageArchive.usage_date >= month_start,
                    DailyUsageArchive.usage_date < today_end,
                ]
                if instance_id is not None:
                    archive_filters.append(DailyUsageArchive.instance_id == instance_id)
                archive_rows = session.execute(
                    select(
                        DailyUsageArchive.instance_id,
                        DailyUsageArchive.account_source,
                        DailyUsageArchive.auth_index,
                        DailyUsageArchive.usage_date,
                        DailyUsageArchive.model,
                        DailyUsageArchive.requests,
                        DailyUsageArchive.input_tokens,
                        DailyUsageArchive.cached_input_tokens,
                        DailyUsageArchive.output_tokens,
                        DailyUsageArchive.total_tokens,
                        DailyUsageArchive.long_context_input_tokens,
                        DailyUsageArchive.long_context_cached_input_tokens,
                        DailyUsageArchive.long_context_output_tokens,
                    ).where(*archive_filters)
                ).all()
                for row in archive_rows:
                    add_row(row, archived=True)

            raw_rows = session.execute(
                select(
                    UsageRecord.instance_id,
                    UsageRecord.account_source,
                    UsageRecord.auth_index,
                    UsageRecord.occurred_at,
                    UsageRecord.model,
                    UsageRecord.input_tokens,
                    UsageRecord.cached_input_tokens,
                    UsageRecord.output_tokens,
                    UsageRecord.total_tokens,
                ).where(*raw_filters)
            ).all()
            for row in raw_rows:
                add_row(row, archived=False)

        result: dict[tuple[str, str], AccountPeriodUsage] = {}
        for key, values in totals.items():
            usage = AccountPeriodUsage(
                today_requests=values[0],
                today_tokens=values[1],
                week_requests=values[2],
                week_tokens=values[3],
                month_requests=values[4],
                month_tokens=values[5],
                today_cost_usd=(
                    str(costs[key][0])
                    if key in costs and costs[key][0] is not None
                    else None
                ),
                week_cost_usd=(
                    str(costs[key][1])
                    if key in costs and costs[key][1] is not None
                    else None
                ),
                month_cost_usd=(
                    str(costs[key][2])
                    if key in costs and costs[key][2] is not None
                    else None
                ),
            )
            for alias in aliases.get(key, set()):
                result[alias] = usage
        return result

    def daily_usage_by_key(
        self,
        timezone: ZoneInfo,
        *,
        start: date,
        end: date,
        instance_id: str | None = None,
    ) -> list[KeyDailySeries]:
        start_utc, _ = _day_bounds(start, timezone)
        _, end_utc = _day_bounds(end, timezone)
        use_archive = self.usage_summary_ready()
        usage_table = DailyUsageArchive if use_archive else UsageRecord
        filters = [
            (
                DailyUsageArchive.usage_date >= start_utc
                if use_archive
                else UsageRecord.occurred_at >= start_utc
            ),
            (
                DailyUsageArchive.usage_date < end_utc
                if use_archive
                else UsageRecord.occurred_at < end_utc
            ),
        ]
        if instance_id is not None:
            filters.append(usage_table.instance_id == instance_id)
        with self.session_factory() as session:
            if use_archive:
                rows = session.execute(
                    select(
                        ApiKey,
                        DailyUsageArchive.usage_date,
                        DailyUsageArchive.model,
                        func.coalesce(func.sum(DailyUsageArchive.input_tokens), 0),
                        func.coalesce(
                            func.sum(DailyUsageArchive.cached_input_tokens), 0
                        ),
                        func.coalesce(func.sum(DailyUsageArchive.output_tokens), 0),
                        func.coalesce(func.sum(DailyUsageArchive.total_tokens), 0),
                        func.coalesce(func.sum(DailyUsageArchive.requests), 0),
                        func.coalesce(func.sum(DailyUsageArchive.long_context_input_tokens), 0),
                        func.coalesce(func.sum(DailyUsageArchive.long_context_cached_input_tokens), 0),
                        func.coalesce(func.sum(DailyUsageArchive.long_context_output_tokens), 0),
                    )
                    .join(DailyUsageArchive)
                    .where(*filters)
                    .group_by(
                        ApiKey.id,
                        DailyUsageArchive.usage_date,
                        DailyUsageArchive.model,
                    )
                    .order_by(
                        ApiKey.id.asc(),
                        DailyUsageArchive.usage_date.asc(),
                    )
                ).all()
            else:
                raw_long_input, raw_long_cached, raw_long_output = _long_context_columns(
                    UsageRecord
                )
                rows = session.execute(
                    select(
                        ApiKey,
                        UsageRecord.occurred_at,
                        UsageRecord.model,
                        UsageRecord.input_tokens,
                        UsageRecord.cached_input_tokens,
                        UsageRecord.output_tokens,
                        UsageRecord.total_tokens,
                        literal(1),
                        raw_long_input,
                        raw_long_cached,
                        raw_long_output,
                    )
                    .join(UsageRecord)
                    .where(*filters)
                    .order_by(ApiKey.id.asc(), UsageRecord.occurred_at.asc())
                ).all()
        grouped: dict[int, dict[str, object]] = {}
        for (
            key,
            occurred_at,
            model,
            input_tokens,
            cached_input_tokens,
            output_tokens,
            total_tokens,
            requests,
            long_input_tokens,
            long_cached_input_tokens,
            long_output_tokens,
        ) in rows:
            item = grouped.setdefault(key.id, {"key": key, "points": {}})
            points = item["points"]
            period = _utc(occurred_at).astimezone(timezone).date().isoformat()
            point = points.setdefault(
                period, {"total_tokens": 0, "estimated_cost": None, "requests": 0}
            )
            point["requests"] = int(point["requests"]) + int(requests or 0)
            point["total_tokens"] = int(point["total_tokens"]) + int(total_tokens)
            estimated_cost = estimate_cost_usd(
                str(model),
                int(input_tokens),
                int(output_tokens),
                int(cached_input_tokens),
                long_context_input_tokens=int(long_input_tokens),
                long_context_cached_input_tokens=int(long_cached_input_tokens),
                long_context_output_tokens=int(long_output_tokens),
            )
            if estimated_cost is not None:
                existing_cost = point["estimated_cost"]
                point["estimated_cost"] = (
                    estimated_cost
                    if existing_cost is None
                    else Decimal(existing_cost) + estimated_cost
                )

        series: list[KeyDailySeries] = []
        for item in grouped.values():
            key = item["key"]
            points = item["points"]
            series.append(
                KeyDailySeries(
                    api_key_id=key.id,
                    masked_key=mask_api_key(key.api_key),
                    display_name=key.display_name,
                    label=key.display_name or mask_api_key(key.api_key),
                    points=[
                        DailyTokenPoint(
                            period=period,
                            total_tokens=int(total["total_tokens"]),
                            estimated_cost_usd=(
                                str(total["estimated_cost"])
                                if total["estimated_cost"] is not None
                                else None
                            ),
                            requests=int(total.get("requests", 0)),
                        )
                        for period, total in sorted(points.items())
                    ],
                )
            )
        return series

    def hourly_usage_by_key(
        self,
        timezone: ZoneInfo,
        *,
        start: datetime,
        end: datetime,
        instance_id: str | None = None,
    ) -> list[KeyDailySeries]:
        """Return compact per-hour user series without scanning page-time detail JSON."""
        start_utc = _utc(start)
        end_utc = _utc(end)
        with self.session_factory() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            hourly_cursor = int(cursor.hourly_summary_last_record_id or 0) if cursor else 0
            archive_filters = [
                HourlyUsageArchive.usage_hour >= start_utc,
                HourlyUsageArchive.usage_hour < end_utc,
            ]
            raw_filters = [
                UsageRecord.id > hourly_cursor,
                UsageRecord.occurred_at >= start_utc,
                UsageRecord.occurred_at < end_utc,
            ]
            if instance_id is not None:
                archive_filters.append(HourlyUsageArchive.instance_id == instance_id)
                raw_filters.append(UsageRecord.instance_id == instance_id)
            archive_rows = session.execute(
                select(
                    ApiKey,
                    HourlyUsageArchive.usage_hour,
                    HourlyUsageArchive.model,
                    func.coalesce(func.sum(HourlyUsageArchive.input_tokens), 0),
                    func.coalesce(
                        func.sum(HourlyUsageArchive.cached_input_tokens), 0
                    ),
                    func.coalesce(func.sum(HourlyUsageArchive.output_tokens), 0),
                    func.coalesce(func.sum(HourlyUsageArchive.total_tokens), 0),
                    func.coalesce(func.sum(HourlyUsageArchive.requests), 0),
                    func.coalesce(func.sum(HourlyUsageArchive.long_context_input_tokens), 0),
                    func.coalesce(func.sum(HourlyUsageArchive.long_context_cached_input_tokens), 0),
                    func.coalesce(func.sum(HourlyUsageArchive.long_context_output_tokens), 0),
                )
                .join(HourlyUsageArchive)
                .where(*archive_filters)
                .group_by(
                    ApiKey.id,
                    HourlyUsageArchive.usage_hour,
                    HourlyUsageArchive.model,
                )
                .order_by(ApiKey.id.asc(), HourlyUsageArchive.usage_hour.asc())
            ).all()
            raw_long_input, raw_long_cached, raw_long_output = _long_context_columns(
                UsageRecord
            )
            pending_rows = session.execute(
                select(
                    ApiKey,
                    UsageRecord.occurred_at,
                    UsageRecord.model,
                    UsageRecord.input_tokens,
                    UsageRecord.cached_input_tokens,
                    UsageRecord.output_tokens,
                    UsageRecord.total_tokens,
                    literal(1),
                    raw_long_input,
                    raw_long_cached,
                    raw_long_output,
                )
                .join(UsageRecord)
                .where(*raw_filters)
                .order_by(ApiKey.id.asc(), UsageRecord.occurred_at.asc())
            ).all()
            rows = [*archive_rows, *pending_rows]

        grouped: dict[int, dict[str, object]] = {}
        for (
            key,
            occurred_at,
            model,
            input_tokens,
            cached_input_tokens,
            output_tokens,
            total_tokens,
            requests,
            long_input_tokens,
            long_cached_input_tokens,
            long_output_tokens,
        ) in rows:
            item = grouped.setdefault(
                key.id, {"key": key, "points": {}, "total_tokens": 0}
            )
            local_hour = _utc(occurred_at).astimezone(timezone).replace(
                minute=0, second=0, microsecond=0
            )
            period = local_hour.strftime("%Y-%m-%dT%H:00")
            point = item["points"].setdefault(
                period, {"total_tokens": 0, "estimated_cost": None, "requests": 0}
            )
            point["requests"] = int(point["requests"]) + int(requests or 0)
            token_count = int(total_tokens or 0)
            point["total_tokens"] = int(point["total_tokens"]) + token_count
            item["total_tokens"] = int(item["total_tokens"]) + token_count
            estimated_cost = estimate_cost_usd(
                str(model or ""),
                int(input_tokens or 0),
                int(output_tokens or 0),
                int(cached_input_tokens or 0),
                long_context_input_tokens=int(long_input_tokens or 0),
                long_context_cached_input_tokens=int(long_cached_input_tokens or 0),
                long_context_output_tokens=int(long_output_tokens or 0),
            )
            if estimated_cost is not None:
                existing_cost = point["estimated_cost"]
                point["estimated_cost"] = (
                    estimated_cost
                    if existing_cost is None
                    else Decimal(existing_cost) + estimated_cost
                )

        series: list[KeyDailySeries] = []
        for item in sorted(
            grouped.values(),
            key=lambda value: int(value["total_tokens"]),
            reverse=True,
        ):
            key = item["key"]
            series.append(
                KeyDailySeries(
                    api_key_id=key.id,
                    masked_key=mask_api_key(key.api_key),
                    display_name=key.display_name,
                    label=key.display_name or mask_api_key(key.api_key),
                    points=[
                        DailyTokenPoint(
                            period=period,
                            total_tokens=int(total["total_tokens"]),
                            estimated_cost_usd=(
                                str(total["estimated_cost"])
                                if total["estimated_cost"] is not None
                                else None
                            ),
                            requests=int(total.get("requests", 0)),
                        )
                        for period, total in sorted(item["points"].items())
                    ],
                )
            )
        return series

    def usage_trend_by_key(
        self,
        timezone: ZoneInfo,
        *,
        start: datetime,
        end: datetime,
        granularity: str,
        instance_id: str | None = None,
    ) -> list[KeyDailySeries]:
        """Return per-user trend points from summaries plus unaggregated rows."""
        if granularity not in {"5m", "hour", "day", "week", "month"}:
            raise ValueError(f"unsupported granularity: {granularity}")
        start_utc = _utc(start)
        end_utc = _utc(end)
        with self.session_factory() as session:
            cursor = session.get(UsageSummaryCursor, 1)
            if granularity == "5m":
                archive_model = FiveMinuteUsageArchive
                archive_time = FiveMinuteUsageArchive.usage_bucket
                raw_cursor = int(
                    cursor.five_minute_summary_last_record_id or 0
                ) if cursor else 0
            elif granularity == "hour":
                archive_model = HourlyUsageArchive
                archive_time = HourlyUsageArchive.usage_hour
                raw_cursor = int(cursor.hourly_summary_last_record_id or 0) if cursor else 0
            else:
                archive_model = DailyUsageArchive
                archive_time = DailyUsageArchive.usage_date
                raw_cursor = int(cursor.last_record_id or 0) if cursor else 0

            archive_filters = [archive_time >= start_utc, archive_time < end_utc]
            raw_filters = [
                UsageRecord.id > raw_cursor,
                UsageRecord.occurred_at >= start_utc,
                UsageRecord.occurred_at < end_utc,
            ]
            if instance_id is not None:
                archive_filters.append(archive_model.instance_id == instance_id)
                raw_filters.append(UsageRecord.instance_id == instance_id)
            archive_rows = session.execute(
                select(
                    ApiKey,
                    archive_time,
                    archive_model.model,
                    func.coalesce(func.sum(archive_model.input_tokens), 0),
                    func.coalesce(func.sum(archive_model.cached_input_tokens), 0),
                    func.coalesce(func.sum(archive_model.output_tokens), 0),
                    func.coalesce(func.sum(archive_model.total_tokens), 0),
                    func.coalesce(func.sum(archive_model.requests), 0),
                    func.coalesce(func.sum(archive_model.long_context_input_tokens), 0),
                    func.coalesce(func.sum(archive_model.long_context_cached_input_tokens), 0),
                    func.coalesce(func.sum(archive_model.long_context_output_tokens), 0),
                )
                .join(archive_model)
                .where(*archive_filters)
                .group_by(ApiKey.id, archive_time, archive_model.model)
                .order_by(ApiKey.id.asc(), archive_time.asc())
            ).all()
            raw_long_input, raw_long_cached, raw_long_output = _long_context_columns(
                UsageRecord
            )
            pending_rows = session.execute(
                select(
                    ApiKey,
                    UsageRecord.occurred_at,
                    UsageRecord.model,
                    UsageRecord.input_tokens,
                    UsageRecord.cached_input_tokens,
                    UsageRecord.output_tokens,
                    UsageRecord.total_tokens,
                    literal(1),
                    raw_long_input,
                    raw_long_cached,
                    raw_long_output,
                )
                .join(UsageRecord)
                .where(*raw_filters)
                .order_by(ApiKey.id.asc(), UsageRecord.occurred_at.asc())
            ).all()

        def period_for(value: datetime) -> str:
            local = _utc(value).astimezone(timezone)
            if granularity == "5m":
                local = local.replace(
                    minute=(local.minute // 5) * 5, second=0, microsecond=0
                )
                return local.strftime("%Y-%m-%dT%H:%M")
            if granularity == "hour":
                return local.replace(minute=0, second=0, microsecond=0).strftime(
                    "%Y-%m-%dT%H:00"
                )
            if granularity == "day":
                return local.date().isoformat()
            if granularity == "week":
                monday = local.date() - timedelta(days=local.weekday())
                return monday.isoformat()
            return local.date().replace(day=1).strftime("%Y-%m")

        grouped: dict[int, dict[str, object]] = {}
        for (
            key,
            occurred_at,
            model,
            input_tokens,
            cached_input_tokens,
            output_tokens,
            total_tokens,
            requests,
            long_input_tokens,
            long_cached_input_tokens,
            long_output_tokens,
        ) in [*archive_rows, *pending_rows]:
            item = grouped.setdefault(
                key.id, {"key": key, "points": {}, "total_tokens": 0}
            )
            period = period_for(occurred_at)
            point = item["points"].setdefault(
                period, {"total_tokens": 0, "estimated_cost": None, "requests": 0}
            )
            point["requests"] = int(point["requests"]) + int(requests or 0)
            token_count = int(total_tokens or 0)
            point["total_tokens"] = int(point["total_tokens"]) + token_count
            item["total_tokens"] = int(item["total_tokens"]) + token_count
            estimated_cost = estimate_cost_usd(
                str(model or ""),
                int(input_tokens or 0),
                int(output_tokens or 0),
                int(cached_input_tokens or 0),
                long_context_input_tokens=int(long_input_tokens or 0),
                long_context_cached_input_tokens=int(long_cached_input_tokens or 0),
                long_context_output_tokens=int(long_output_tokens or 0),
            )
            if estimated_cost is not None:
                existing_cost = point["estimated_cost"]
                point["estimated_cost"] = (
                    estimated_cost
                    if existing_cost is None
                    else Decimal(existing_cost) + estimated_cost
                )

        result: list[KeyDailySeries] = []
        for item in sorted(
            grouped.values(),
            key=lambda value: int(value["total_tokens"]),
            reverse=True,
        ):
            key = item["key"]
            result.append(
                KeyDailySeries(
                    api_key_id=key.id,
                    masked_key=mask_api_key(key.api_key),
                    display_name=key.display_name,
                    label=key.display_name or mask_api_key(key.api_key),
                    points=[
                        DailyTokenPoint(
                            period=period,
                            total_tokens=int(values["total_tokens"]),
                            estimated_cost_usd=(
                                str(values["estimated_cost"])
                                if values["estimated_cost"] is not None
                                else None
                            ),
                            requests=int(values.get("requests", 0)),
                        )
                        for period, values in sorted(item["points"].items())
                    ],
                )
            )
        return result

    def anomalies(
        self,
        timezone: ZoneInfo,
        *,
        start: date | datetime,
        end: date | datetime,
        api_key_id: ApiKeyScope = None,
        instance_id: str | None = None,
        window_minutes: int = 30,
        min_tokens: int = 10_000_000,
        ratio_threshold: float = 3.0,
        single_request_threshold: int = 300_000,
        page: int = 1,
        page_size: int = 50,
    ) -> Page[AnomalyRow]:
        cache_key = (
            timezone.key,
            start,
            end,
            api_key_id if isinstance(api_key_id, int) else tuple(api_key_id or ()),
            instance_id,
            window_minutes,
            min_tokens,
            ratio_threshold,
            single_request_threshold,
            page,
            page_size,
        )
        cache_now = datetime.now(UTC)
        with self._anomaly_cache_lock:
            cached = self._anomaly_cache.get(cache_key)
            if cached and cache_now - cached[0] < timedelta(minutes=5):
                return cached[1]
        start_utc, end_utc = _range_bounds(start, end, timezone)
        comparison_start_utc = start_utc - timedelta(minutes=window_minutes)
        filters = [
            UsageRecord.occurred_at >= comparison_start_utc,
            UsageRecord.occurred_at < end_utc,
        ]
        if (condition := _api_key_condition(api_key_id)) is not None:
            filters.append(condition)
        if instance_id is not None:
            filters.append(UsageRecord.instance_id == instance_id)
        window_seconds = window_minutes * 60
        model_name = func.coalesce(UsageRecord.model, "未知模型")
        bucket_start = (
            (cast(func.strftime("%s", UsageRecord.occurred_at), Integer) // window_seconds)
            * window_seconds
        ).label("bucket_start")
        with self.session_factory() as session:
            rows = session.execute(
                select(
                    UsageRecord.api_key_id,
                    ApiKey.api_key,
                    ApiKey.display_name,
                    model_name.label("model"),
                    bucket_start,
                    func.count(UsageRecord.id).label("requests"),
                    func.coalesce(func.sum(UsageRecord.total_tokens), 0).label(
                        "total_tokens"
                    ),
                    func.coalesce(func.max(UsageRecord.total_tokens), 0).label(
                        "max_tokens"
                    ),
                )
                .join(ApiKey)
                .where(*filters)
                .group_by(
                    UsageRecord.api_key_id,
                    ApiKey.api_key,
                    ApiKey.display_name,
                    model_name,
                    bucket_start,
                )
            ).all()

        buckets: dict[tuple[int, str, int], dict[str, object]] = {}
        for key_id, api_key, display_name, model, bucket_start_ts, requests, total_tokens, max_tokens in rows:
            buckets[(int(key_id), str(model), int(bucket_start_ts))] = {
                "api_key": api_key,
                "display_name": display_name,
                "requests": int(requests),
                "total_tokens": int(total_tokens),
                "max_tokens": int(max_tokens),
            }

        anomalies: list[AnomalyRow] = []
        for (key_id, model, bucket_start_ts), bucket in buckets.items():
            period_start = datetime.fromtimestamp(bucket_start_ts, UTC)
            if period_start < start_utc or period_start >= end_utc:
                continue
            total_tokens = int(bucket["total_tokens"])
            max_tokens = int(bucket["max_tokens"])
            previous = buckets.get((key_id, model, bucket_start_ts - window_seconds))
            previous_tokens = int(previous["total_tokens"]) if previous else 0
            ratio = None if previous_tokens == 0 else total_tokens / previous_tokens
            reasons = []
            if total_tokens >= min_tokens and (
                previous_tokens == 0 or (ratio is not None and ratio >= ratio_threshold)
            ):
                reasons.append("短时突增")
            if max_tokens >= single_request_threshold:
                reasons.append("单次大请求")
            if not reasons:
                continue
            anomalies.append(
                AnomalyRow(
                    api_key_id=key_id,
                    masked_key=mask_api_key(str(bucket["api_key"])),
                    display_name=bucket["display_name"],
                    model=model,
                    period_start=period_start,
                    period_end=period_start + timedelta(seconds=window_seconds),
                    requests=int(bucket["requests"]),
                    total_tokens=total_tokens,
                    max_tokens=max_tokens,
                    previous_tokens=previous_tokens,
                    ratio=ratio,
                    reason="、".join(reasons),
                )
            )

        anomalies.sort(key=lambda item: (item.period_start, item.total_tokens), reverse=True)
        total = len(anomalies)
        offset = (page - 1) * page_size
        result = Page(
            items=anomalies[offset : offset + page_size],
            total=total,
            page=page,
            page_size=page_size,
        )
        with self._anomaly_cache_lock:
            if len(self._anomaly_cache) >= 64:
                self._anomaly_cache.clear()
            self._anomaly_cache[cache_key] = (cache_now, result)
        return result

    def dashboard(
        self,
        timezone: ZoneInfo,
        *,
        now: datetime,
        instance_id: str | None = None,
    ) -> DashboardSummary:
        start, end = _current_month_bounds(now, timezone)
        today = _utc(now).astimezone(timezone).date()
        week_start, _ = _day_bounds(today - timedelta(days=today.weekday()), timezone)
        _, today_end = _day_bounds(today, timezone)
        summary_ready = self.usage_summary_ready()
        historical_total_tokens, historical_cost_usd = (
            self.lifetime_usage_and_cost(
                instance_id=instance_id,
            )
        )
        if summary_ready:
            month_usage = self._month_usage_subquery(timezone, now, instance_id)
            month_tokens = func.coalesce(month_usage.c.tokens, 0)
            archive_filters = []
            if instance_id is not None:
                archive_filters.append(
                    DailyUsageArchive.instance_id == instance_id
                )
            with self.session_factory() as session:
                requests, tokens, active_keys = session.execute(
                    select(
                        func.coalesce(func.sum(DailyUsageArchive.requests), 0),
                        func.coalesce(func.sum(DailyUsageArchive.total_tokens), 0),
                        func.count(func.distinct(DailyUsageArchive.api_key_id)),
                    ).where(
                        *archive_filters,
                        DailyUsageArchive.usage_date >= start,
                        DailyUsageArchive.usage_date < end,
                    )
                ).one()
                week_tokens = int(
                    session.scalar(
                        select(
                            func.coalesce(
                                func.sum(DailyUsageArchive.total_tokens), 0
                            )
                        ).where(
                            *archive_filters,
                            DailyUsageArchive.usage_date >= week_start,
                            DailyUsageArchive.usage_date < today_end,
                        )
                    )
                    or 0
                )
                quota_reached_keys = int(
                    session.scalar(
                        select(func.count(ApiKey.id))
                        .outerjoin(
                            month_usage,
                            month_usage.c.api_key_id == ApiKey.id,
                        )
                        .where(
                            ApiKey.monthly_quota.is_not(None),
                            month_tokens >= ApiKey.monthly_quota,
                        )
                    )
                    or 0
                )
            return DashboardSummary(
                current_month_requests=int(requests),
                current_month_tokens=int(tokens),
                current_week_tokens=week_tokens,
                current_month_cost_usd=self._estimated_cost_for_range(
                    start, end, None, instance_id
                ),
                historical_total_tokens=historical_total_tokens,
                historical_cost_usd=historical_cost_usd,
                active_keys=int(active_keys),
                quota_reached_keys=quota_reached_keys,
            )

        total_filters = []
        if instance_id is not None:
            total_filters.append(UsageRecord.instance_id == instance_id)
        month_usage = self._month_usage_subquery(timezone, now, instance_id)
        month_tokens = func.coalesce(month_usage.c.tokens, 0)
        in_current_month = and_(
            UsageRecord.occurred_at >= start,
            UsageRecord.occurred_at < end,
        )
        in_current_week = and_(
            UsageRecord.occurred_at >= week_start,
            UsageRecord.occurred_at < today_end,
        )
        with self.session_factory() as session:
            requests, tokens, week_tokens, active_keys = session.execute(
                select(
                    func.count(case((in_current_month, UsageRecord.id))),
                    func.coalesce(
                        func.sum(
                            case(
                                (in_current_month, UsageRecord.total_tokens),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (in_current_week, UsageRecord.total_tokens),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.count(
                        func.distinct(
                            case(
                                (in_current_month, UsageRecord.api_key_id),
                            )
                        )
                    ),
                ).where(*total_filters)
            ).one()
            quota_reached_keys = int(
                session.scalar(
                    select(func.count(ApiKey.id))
                    .outerjoin(
                        month_usage,
                        month_usage.c.api_key_id == ApiKey.id,
                    )
                    .where(
                        ApiKey.monthly_quota.is_not(None),
                        month_tokens >= ApiKey.monthly_quota,
                    )
                )
                or 0
            )
        return DashboardSummary(
            current_month_requests=int(requests),
            current_month_tokens=int(tokens),
            current_week_tokens=int(week_tokens),
            current_month_cost_usd=self._estimated_cost_for_range(
                start, end, None, instance_id
            ),
            historical_total_tokens=historical_total_tokens,
            historical_cost_usd=historical_cost_usd,
            active_keys=int(active_keys),
            quota_reached_keys=quota_reached_keys,
        )

    def key_period_usage(
        self,
        timezone: ZoneInfo,
        *,
        now: datetime,
        instance_id: str | None = None,
    ) -> list[KeyPeriodUsage]:
        today = _utc(now).astimezone(timezone).date()
        today_start, today_end = _day_bounds(today, timezone)
        week_start, _ = _day_bounds(today - timedelta(days=today.weekday()), timezone)
        month_start, month_end = _current_month_bounds(now, timezone)
        monthly_costs = self._estimated_costs_by_key_for_range(
            month_start, month_end, instance_id=instance_id
        )
        if self.usage_summary_ready():
            today_tokens = func.coalesce(
                func.sum(
                    case(
                        (
                            DailyUsageArchive.usage_date >= today_start,
                            DailyUsageArchive.total_tokens,
                        ),
                        else_=0,
                    )
                ),
                0,
            )
            week_tokens = func.coalesce(
                func.sum(
                    case(
                        (
                            DailyUsageArchive.usage_date >= week_start,
                            DailyUsageArchive.total_tokens,
                        ),
                        else_=0,
                    )
                ),
                0,
            )
            month_tokens = func.coalesce(
                func.sum(
                    case(
                        (
                            DailyUsageArchive.usage_date >= month_start,
                            DailyUsageArchive.total_tokens,
                        ),
                        else_=0,
                    )
                ),
                0,
            )
            month_requests = func.coalesce(
                func.sum(
                    case(
                        (
                            DailyUsageArchive.usage_date >= month_start,
                            DailyUsageArchive.requests,
                        ),
                        else_=0,
                    )
                ),
                0,
            )
            total_tokens = func.coalesce(
                func.sum(DailyUsageArchive.total_tokens), 0
            )
            join_filters = [
                DailyUsageArchive.api_key_id == ApiKey.id,
                DailyUsageArchive.usage_date < today_end,
            ]
            if instance_id is not None:
                join_filters.append(
                    DailyUsageArchive.instance_id == instance_id
                )
            statement = (
                select(
                    ApiKey,
                    today_tokens.label("today_tokens"),
                    week_tokens.label("week_tokens"),
                    month_requests.label("month_requests"),
                    month_tokens.label("month_tokens"),
                    total_tokens.label("total_tokens"),
                )
                .outerjoin(DailyUsageArchive, and_(*join_filters))
                .group_by(ApiKey.id)
                .order_by(month_tokens.desc(), week_tokens.desc(), today_tokens.desc())
            )
            if instance_id is not None:
                statement = statement.where(
                    ApiKey.id.in_(
                        select(DailyUsageArchive.api_key_id)
                        .where(DailyUsageArchive.instance_id == instance_id)
                        .distinct()
                    )
                )
            with self.session_factory() as session:
                rows = session.execute(statement).all()
            return [
                KeyPeriodUsage(
                    id=key.id,
                    masked_key=mask_api_key(key.api_key),
                    display_name=key.display_name,
                    monthly_quota=key.monthly_quota,
                    today_tokens=int(day_total),
                    current_week_tokens=int(week_total),
                    current_month_requests=int(month_request_total),
                    current_month_tokens=int(month_total),
                    current_month_cost_usd=monthly_costs.get(key.id),
                    total_tokens=int(all_total),
                )
                for (
                    key,
                    day_total,
                    week_total,
                    month_request_total,
                    month_total,
                    all_total,
                ) in rows
            ]

        today_tokens = func.coalesce(
            func.sum(
                case(
                    (UsageRecord.occurred_at >= today_start, UsageRecord.total_tokens),
                    else_=0,
                )
            ),
            0,
        )
        week_tokens = func.coalesce(
            func.sum(
                case(
                    (UsageRecord.occurred_at >= week_start, UsageRecord.total_tokens),
                    else_=0,
                )
            ),
            0,
        )
        month_tokens = func.coalesce(
            func.sum(
                case(
                    (UsageRecord.occurred_at >= month_start, UsageRecord.total_tokens),
                    else_=0,
                )
            ),
            0,
        )
        month_requests = func.count(
            case(
                (UsageRecord.occurred_at >= month_start, UsageRecord.id),
            )
        )
        total_tokens = func.coalesce(func.sum(UsageRecord.total_tokens), 0)
        join_filters = [
            UsageRecord.api_key_id == ApiKey.id,
            UsageRecord.occurred_at < today_end,
        ]
        if instance_id is not None:
            join_filters.append(UsageRecord.instance_id == instance_id)
        statement = (
            select(
                ApiKey,
                today_tokens.label("today_tokens"),
                week_tokens.label("week_tokens"),
                month_requests.label("month_requests"),
                month_tokens.label("month_tokens"),
                total_tokens.label("total_tokens"),
            )
            .outerjoin(
                UsageRecord,
                and_(*join_filters),
            )
            .group_by(ApiKey.id)
            .order_by(month_tokens.desc(), week_tokens.desc(), today_tokens.desc())
        )
        if instance_id is not None:
            statement = statement.where(
                ApiKey.id.in_(
                    select(UsageRecord.api_key_id)
                    .where(UsageRecord.instance_id == instance_id)
                    .distinct()
                )
            )
        with self.session_factory() as session:
            rows = session.execute(statement).all()

        return [
            KeyPeriodUsage(
                id=key.id,
                masked_key=mask_api_key(key.api_key),
                display_name=key.display_name,
                monthly_quota=key.monthly_quota,
                today_tokens=int(day_total),
                current_week_tokens=int(week_total),
                current_month_requests=int(month_request_total),
                current_month_tokens=int(month_total),
                current_month_cost_usd=monthly_costs.get(key.id),
                total_tokens=int(all_total),
            )
            for (
                key,
                day_total,
                week_total,
                month_request_total,
                month_total,
                all_total,
            ) in rows
        ]
