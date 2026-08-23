from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.auth import current_api_key_id, is_admin, require_admin, require_csrf
from app.pricing import (
    LONG_CONTEXT_EFFECTIVE_AT,
    LONG_CONTEXT_INPUT_MULTIPLIER,
    LONG_CONTEXT_INPUT_THRESHOLD,
    LONG_CONTEXT_OUTPUT_MULTIPLIER,
    overridden_model_names,
    price_table,
)


router = APIRouter(prefix="/api")


class KeyUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)


class PriceOverrideUpdate(BaseModel):
    model: str = Field(min_length=1, max_length=255)
    input_per_million: Decimal = Field(ge=Decimal("0"))
    output_per_million: Decimal = Field(ge=Decimal("0"))
    cached_input_per_million: Decimal | None = Field(default=None, ge=Decimal("0"))
    source: str | None = Field(default=None, max_length=120)


def _timezone(request: Request) -> ZoneInfo:
    return ZoneInfo(request.app.state.settings.app_timezone)


def _instance_id(request: Request) -> str:
    """Public statistics use the consolidated active data stream."""
    return "instance2"


def _health_instance_id() -> str:
    """Account health is intentionally scoped to the active second instance."""
    return "instance2"


def _session_key_scope(request: Request) -> tuple[int, ...] | None:
    key_id = current_api_key_id(request)
    if key_id is None:
        return None
    return request.app.state.repository.related_key_ids(key_id) or (key_id,)


def _serialized(value: Any) -> Any:
    payload = asdict(value)
    # Instance IDs are ingestion metadata only and are not exposed publicly.
    payload.pop("instance_id", None)
    return jsonable_encoder(payload)


def _page_payload(page) -> dict[str, Any]:
    return {
        "items": [_serialized(item) for item in page.items],
        "total": page.total,
        "page": page.page,
        "page_size": page.page_size,
    }


def _validate_dates(start: date | None, end: date | None) -> None:
    if start is not None and end is not None and start > end:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="start must not be after end",
        )


def _local_datetime(value: str, field_name: str, timezone_: ZoneInfo) -> datetime:
    try:
        if len(value) == 10:
            parsed = datetime.combine(
                date.fromisoformat(value),
                datetime.max.time().replace(microsecond=0)
                if field_name == "end"
                else datetime.min.time(),
            )
        else:
            parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone_)
        return parsed.astimezone(timezone_).replace(microsecond=0)
    except ValueError as error:
        raise HTTPException(
            status_code=422, detail=f"{field_name} must be an ISO datetime"
        ) from error


@router.get("/dashboard")
def dashboard(request: Request):
    require_admin(request)
    summary = request.app.state.repository.dashboard(
        _timezone(request),
        now=datetime.now(timezone.utc),
        instance_id=_instance_id(request),
    )
    payload = _serialized(summary)
    payload["consumer"] = _serialized(request.app.state.consumer.snapshot())
    return payload


@router.get("/keys")
def list_keys(
    request: Request,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_admin(request)
    result = request.app.state.repository.list_keys(
        _timezone(request),
        now=datetime.now(timezone.utc),
        search=search,
        instance_id=_instance_id(request),
        page=page,
        page_size=page_size,
    )
    return _page_payload(result)


@router.get("/keys/{key_id}")
def key_detail(request: Request, key_id: int):
    require_admin(request)
    detail = request.app.state.repository.get_key_detail(
        key_id,
        _timezone(request),
        now=datetime.now(timezone.utc),
        instance_id=_instance_id(request),
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    return _serialized(detail)


@router.put("/keys/{key_id}")
def update_key(
    request: Request,
    key_id: int,
    update: KeyUpdate,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
):
    require_admin(request)
    require_csrf(request, x_csrf_token)
    detail = request.app.state.repository.update_key(
        key_id,
        display_name=update.display_name,
        monthly_quota=None,
        timezone=_timezone(request),
        now=datetime.now(timezone.utc),
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    return _serialized(detail)


@router.delete("/keys/{key_id}")
def delete_key(
    request: Request,
    key_id: int,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
):
    require_admin(request)
    require_csrf(request, x_csrf_token)
    deleted = request.app.state.repository.delete_key(key_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="API Key not found")
    return {"deleted": True}


@router.get("/records")
def list_records(
    request: Request,
    api_key_id: int | None = Query(default=None, ge=1),
    model: str | None = None,
    account: str | None = None,
    start: date | None = None,
    end: date | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
):
    session_key_id = current_api_key_id(request)
    if not is_admin(request) and session_key_id is None:
        require_admin(request)
    if session_key_id is not None:
        api_key_id = _session_key_scope(request)
    _validate_dates(start, end)
    result = request.app.state.repository.list_records(
        _timezone(request),
        api_key_id=api_key_id,
        model=model,
        account=account,
        start=start,
        end=end,
        page=page,
        page_size=page_size,
        instance_id=_instance_id(request),
    )
    return _page_payload(result)


@router.get("/records/{record_id}")
def record_detail(request: Request, record_id: int):
    if not is_admin(request) and current_api_key_id(request) is None:
        require_admin(request)
    detail = request.app.state.repository.get_record(
        record_id, instance_id=_instance_id(request)
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="请求记录不存在")
    session_key_id = current_api_key_id(request)
    if not is_admin(request) and detail.api_key_id not in (
        _session_key_scope(request) or ()
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权查看此记录")
    return _serialized(detail)


@router.delete("/records/{record_id}")
def delete_record(
    request: Request,
    record_id: int,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
):
    require_admin(request)
    require_csrf(request, x_csrf_token)
    deleted = request.app.state.repository.delete_record(
        record_id, ZoneInfo(request.app.state.settings.app_timezone)
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="Record not found")
    return {"deleted": True}


@router.delete("/conversation-inputs/{record_id}")
def delete_conversation_input(
    request: Request,
    record_id: int,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
):
    if not is_admin(request):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    require_csrf(request, x_csrf_token)
    deleted = request.app.state.repository.delete_user_input(record_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return {"deleted": True}


@router.get("/reports/daily")
def daily_report(
    request: Request,
    start: date,
    end: date,
    api_key_id: int | None = Query(default=None, ge=1),
):
    session_key_id = current_api_key_id(request)
    if not is_admin(request) and session_key_id is None:
        require_admin(request)
    if session_key_id is not None:
        api_key_id = _session_key_scope(request)
    _validate_dates(start, end)
    rows = request.app.state.repository.daily_report(
        _timezone(request), start=start, end=end, api_key_id=api_key_id,
        instance_id=_instance_id(request)
    )
    return {"items": [_serialized(row) for row in rows]}


@router.get("/reports/monthly")
def monthly_report(
    request: Request,
    start: date,
    end: date,
    api_key_id: int | None = Query(default=None, ge=1),
):
    session_key_id = current_api_key_id(request)
    if not is_admin(request) and session_key_id is None:
        require_admin(request)
    if session_key_id is not None:
        api_key_id = _session_key_scope(request)
    _validate_dates(start, end)
    rows = request.app.state.repository.monthly_report(
        _timezone(request), start=start, end=end, api_key_id=api_key_id,
        instance_id=_instance_id(request)
    )
    return {"items": [_serialized(row) for row in rows]}


@router.get("/reports/weekly")
def weekly_report(
    request: Request,
    start: date,
    end: date,
    api_key_id: int | None = Query(default=None, ge=1),
):
    session_key_id = current_api_key_id(request)
    if not is_admin(request) and session_key_id is None:
        require_admin(request)
    if session_key_id is not None:
        api_key_id = _session_key_scope(request)
    _validate_dates(start, end)
    rows = request.app.state.repository.weekly_report(
        _timezone(request), start=start, end=end, api_key_id=api_key_id,
        instance_id=_instance_id(request)
    )
    return {"items": [_serialized(row) for row in rows]}


@router.get("/analysis/models")
def model_analysis(
    request: Request,
    start: date,
    end: date,
    api_key_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
):
    session_key_id = current_api_key_id(request)
    if not is_admin(request) and session_key_id is None:
        require_admin(request)
    if session_key_id is not None:
        api_key_id = _session_key_scope(request)
    _validate_dates(start, end)
    result = request.app.state.repository.model_usage(
        _timezone(request),
        start=start,
        end=end,
        api_key_id=api_key_id,
        instance_id=_instance_id(request),
        page=page,
        page_size=page_size,
    )
    return _page_payload(result)


@router.get("/analysis/anomalies")
def anomaly_analysis(
    request: Request,
    start: date,
    end: date,
    api_key_id: int | None = Query(default=None, ge=1),
    window_minutes: int = Query(default=30, ge=10, le=1440),
    min_tokens: int = Query(default=10_000_000, ge=0),
    ratio_threshold: float = Query(default=3.0, ge=1.0),
    single_request_threshold: int = Query(default=300_000, ge=0),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
):
    session_key_id = current_api_key_id(request)
    if not is_admin(request) and session_key_id is None:
        require_admin(request)
    if session_key_id is not None:
        api_key_id = _session_key_scope(request)
    _validate_dates(start, end)
    result = request.app.state.repository.anomalies(
        _timezone(request),
        start=start,
        end=end,
        api_key_id=api_key_id,
        instance_id=_instance_id(request),
        window_minutes=window_minutes,
        min_tokens=min_tokens,
        ratio_threshold=ratio_threshold,
        single_request_threshold=single_request_threshold,
        page=page,
        page_size=page_size,
    )
    return _page_payload(result)


@router.get("/analysis/daily-by-key")
def daily_usage_by_key(
    request: Request,
    start: date,
    end: date,
):
    require_admin(request)
    _validate_dates(start, end)
    rows = request.app.state.repository.daily_usage_by_key(
        _timezone(request),
        start=start,
        end=end,
        instance_id=_instance_id(request),
    )
    return {"items": [_serialized(row) for row in rows]}


@router.get("/analysis/hourly-by-key")
def hourly_usage_by_key(
    request: Request,
    range_: str = Query(default="7", alias="range", pattern="^(7|15|30)$"),
    start: str | None = None,
    end: str | None = None,
):
    require_admin(request)
    local_timezone = _timezone(request)
    current_hour = datetime.now(timezone.utc).astimezone(local_timezone).replace(
        minute=0, second=0, microsecond=0
    )
    selected_end = current_hour
    end_exclusive = selected_end + timedelta(hours=1)
    response_range = range_
    if start and end:
        try:
            parsed_start = datetime.fromisoformat(start.strip())
            parsed_end = datetime.fromisoformat(end.strip())
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="start and end must be ISO datetime"
            ) from error
        selected_start = (
            parsed_start.replace(tzinfo=local_timezone)
            if parsed_start.tzinfo is None
            else parsed_start.astimezone(local_timezone)
        ).replace(minute=0, second=0, microsecond=0)
        selected_end = (
            parsed_end.replace(tzinfo=local_timezone)
            if parsed_end.tzinfo is None
            else parsed_end.astimezone(local_timezone)
        ).replace(minute=0, second=0, microsecond=0)
        if selected_start > selected_end:
            raise HTTPException(status_code=422, detail="start must not be after end")
        end_exclusive = selected_end + timedelta(hours=1)
        response_range = "custom"
    else:
        selected_start = end_exclusive - timedelta(days=int(range_))
    rows = request.app.state.repository.hourly_usage_by_key(
        local_timezone,
        start=selected_start,
        end=end_exclusive,
        instance_id=_instance_id(request),
    )
    hours = int((end_exclusive - selected_start).total_seconds() // 3600)
    periods = [(selected_start + timedelta(hours=index)).strftime("%Y-%m-%dT%H:00") for index in range(hours)]
    return {
        "hours": hours,
        "range": response_range,
        "start": selected_start.isoformat(),
        "end": selected_end.isoformat(),
        "periods": periods,
        "items": [_serialized(row) for row in rows],
    }


@router.get("/analysis/usage-trend-by-key")
def usage_trend_by_key(
    request: Request,
    granularity: str = Query(
        default="hour", pattern="^(5m|hour|day|week|month)$"
    ),
    range_: str = Query(default="7", alias="range", pattern="^(7|15|30)$"),
    start: str | None = None,
    end: str | None = None,
):
    require_admin(request)
    local_timezone = _timezone(request)
    local_now = datetime.now(timezone.utc).astimezone(local_timezone).replace(microsecond=0)
    if (start is None) != (end is None):
        raise HTTPException(status_code=422, detail="start and end must be provided together")
    if start is not None and end is not None:
        start_local = _local_datetime(start, "start", local_timezone)
        end_local = _local_datetime(end, "end", local_timezone)
        if start_local > end_local:
            raise HTTPException(status_code=422, detail="start must not be after end")
        response_range = "custom"
    else:
        end_local = local_now
        start_local = end_local - timedelta(days=int(range_))
        response_range = range_
    if granularity == "5m" and end_local - start_local > timedelta(days=31):
        raise HTTPException(
            status_code=422,
            detail="5m granularity supports at most 31 days",
        )

    end_exclusive = end_local + timedelta(seconds=1)
    rows = request.app.state.repository.usage_trend_by_key(
        local_timezone,
        start=start_local,
        end=end_exclusive,
        granularity=granularity,
        instance_id=_instance_id(request),
    )

    periods: list[str] = []
    if granularity in {"5m", "hour"}:
        step = timedelta(minutes=5 if granularity == "5m" else 60)
        current = (
            start_local.replace(minute=(start_local.minute // 5) * 5, second=0)
            if granularity == "5m"
            else start_local.replace(minute=0, second=0)
        )
        while current < end_exclusive:
            periods.append(
                current.strftime(
                    "%Y-%m-%dT%H:%M" if granularity == "5m" else "%Y-%m-%dT%H:00"
                )
            )
            current += step
    elif granularity == "day":
        current_date = start_local.date()
        while current_date <= end_local.date():
            periods.append(current_date.isoformat())
            current_date += timedelta(days=1)
    elif granularity == "week":
        current_date = start_local.date() - timedelta(days=start_local.weekday())
        final_week = end_local.date() - timedelta(days=end_local.weekday())
        while current_date <= final_week:
            periods.append(current_date.isoformat())
            current_date += timedelta(days=7)
    else:
        current_date = start_local.date().replace(day=1)
        final_month = end_local.date().replace(day=1)
        while current_date <= final_month:
            periods.append(current_date.strftime("%Y-%m"))
            current_date = (
                current_date.replace(year=current_date.year + 1, month=1)
                if current_date.month == 12
                else current_date.replace(month=current_date.month + 1)
            )
    return {
        "granularity": granularity,
        "range": response_range,
        "start": start_local.strftime("%Y-%m-%dT%H:%M:%S"),
        "end": end_local.strftime("%Y-%m-%dT%H:%M:%S"),
        "periods": periods,
        "items": [_serialized(row) for row in rows],
    }


@router.get("/pricing")
def pricing(request: Request):
    if not is_admin(request) and current_api_key_id(request) is None:
        require_admin(request)
    custom_models = overridden_model_names()
    return {
        "source_url": "https://developers.openai.com/api/docs/pricing",
        "unit": "USD per 1M tokens",
        "long_context_policy": {
            "effective_at": LONG_CONTEXT_EFFECTIVE_AT.date().isoformat(),
            "input_threshold": LONG_CONTEXT_INPUT_THRESHOLD,
            "trigger": "input_tokens > input_threshold",
            "input_multiplier": str(LONG_CONTEXT_INPUT_MULTIPLIER),
            "output_multiplier": str(LONG_CONTEXT_OUTPUT_MULTIPLIER),
            "whole_request": True,
            "cache_write_multiplier": "1.25",
            "cache_write_tracked": False,
        },
        "items": [
            {
                "model": price.model,
                "input_per_million": str(price.input_per_million),
                "cached_input_per_million": (
                    str(price.cached_input_per_million)
                    if price.cached_input_per_million is not None
                    else None
                ),
                "output_per_million": str(price.output_per_million),
                "source": price.source,
                "custom": price.model.strip().lower() in custom_models,
            }
            for price in sorted(price_table().values(), key=lambda item: item.model)
        ],
    }


@router.get("/error-logs/{name}")
def error_log_detail(request: Request, name: str):
    require_admin(request)
    path = request.app.state.error_log_reader.resolve_file(name)
    if path is None:
        raise HTTPException(status_code=404, detail="错误日志不存在")
    return FileResponse(
        path,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.put("/pricing/overrides")
def upsert_price_override(
    request: Request,
    update: PriceOverrideUpdate,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
):
    require_admin(request)
    require_csrf(request, x_csrf_token)
    try:
        price = request.app.state.repository.upsert_model_price_override(
            model=update.model,
            input_per_million=update.input_per_million,
            output_per_million=update.output_per_million,
            cached_input_per_million=update.cached_input_per_million,
            source=update.source,
            now=datetime.now(timezone.utc),
        )
    except (InvalidOperation, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="价格格式不正确",
        ) from None
    return {
        "model": price.model,
        "input_per_million": str(price.input_per_million),
        "cached_input_per_million": (
            str(price.cached_input_per_million)
            if price.cached_input_per_million is not None
            else None
        ),
        "output_per_million": str(price.output_per_million),
        "source": price.source,
        "custom": True,
    }


@router.delete("/pricing/overrides/{model}")
def delete_price_override(
    request: Request,
    model: str,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
):
    require_admin(request)
    require_csrf(request, x_csrf_token)
    deleted = request.app.state.repository.delete_model_price_override(model)
    if not deleted:
        raise HTTPException(status_code=404, detail="自定义价格不存在")
    return {"deleted": True}


@router.get("/accounts/health")
def account_health(request: Request):
    require_admin(request)
    return {
        "config": _serialized(
            request.app.state.repository.get_account_health_config()
        ),
        "items": [
            _serialized(row)
            for row in request.app.state.repository.account_health_summaries(
                instance_id=_health_instance_id()
            )
        ],
    }


@router.get("/accounts/health/history")
def account_health_history(
    request: Request,
    account_index: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
):
    require_admin(request)
    result = request.app.state.repository.account_health_history(
        account_index=account_index.strip() if account_index and account_index.strip() else None,
        instance_id=_health_instance_id(),
        page=page,
        page_size=page_size,
    )
    return _page_payload(result)


@router.post("/accounts/health/check-now")
def account_health_check_now(
    request: Request,
    x_csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
):
    require_admin(request)
    require_csrf(request, x_csrf_token)
    results = request.app.state.account_health_checker.check_now()
    return {"items": [_serialized(row) for row in results]}
