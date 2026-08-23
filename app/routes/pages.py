from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import csv
import io
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from app.auth import (
    current_api_key_id,
    current_csrf_token,
    is_authenticated,
    is_admin,
    require_csrf,
    start_api_key_session,
    start_admin_session,
)
from app.pricing import overridden_model_names, price_table


router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).resolve().parent.parent / "templates")


def _format_token_number(value: int | float | None) -> Markup | str:
    if value is None:
        return "-"
    number = int(value)
    absolute = abs(number)
    if absolute >= 1_000_000_000:
        compact = f"{number / 100_000_000:.2f}"
        return Markup(
            f'{escape(compact)} <small class="number-unit unit-yi">亿</small>'
        )
    if absolute >= 100_000_000:
        compact = f"{number / 1_000_000:.2f}"
        return Markup(
            f'{escape(compact)} <small class="number-unit unit-million">百万</small>'
        )
    return f"{number:,}"


templates.env.filters["token_number"] = _format_token_number


def _format_token_number(value: int | float | None) -> Markup | str:
    if value is None:
        return "-"
    number = int(value)
    absolute = abs(number)
    if absolute >= 1_000_000_000:
        compact = f"{number / 100_000_000:.2f}"
        return Markup(
            f'{escape(compact)} <small class="number-unit unit-yi">&#20159;</small>'
        )
    if absolute >= 100_000_000:
        compact = f"{number / 1_000_000:.2f}"
        return Markup(
            f'{escape(compact)} <small class="number-unit unit-million">&#30334;&#19975;</small>'
        )
    return f"{number:,}"


templates.env.filters["token_number"] = _format_token_number


def _format_usd(value: str | float | None) -> str:
    if value is None or value == "":
        return "未配置"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "未配置"
    if number == 0:
        return "$0"
    if abs(number) < 0.01:
        return f"${number:.6f}"
    return f"${number:,.2f}"


templates.env.filters["usd"] = _format_usd


def _format_cache_percent(
    cached_input_tokens: int | float | None,
    input_tokens: int | float | None,
) -> str:
    try:
        cached = max(float(cached_input_tokens or 0), 0.0)
        total_input = max(float(input_tokens or 0), 0.0)
    except (TypeError, ValueError):
        return "0.0%"
    return f"{cached / total_input * 100:.1f}%" if total_input else "0.0%"


templates.env.filters["cache_percent"] = _format_cache_percent


def _format_file_size(value: int) -> str:
    size = float(max(value, 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


templates.env.filters["file_size"] = _format_file_size


def _authenticated(request: Request):
    if not is_authenticated(request):
        return RedirectResponse("/login", status_code=303)
    return None


def _admin_only(request: Request):
    if not is_admin(request):
        return RedirectResponse("/", status_code=303)
    return None


def _admin_hidden_only(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="页面不存在")


def _selected_instance_id(request: Request) -> str:
    """All user-facing reporting uses the consolidated active data stream."""
    return "instance2"


def _session_key_scope(request: Request) -> tuple[int, ...] | None:
    key_id = current_api_key_id(request)
    if key_id is None:
        return None
    return request.app.state.repository.related_key_ids(key_id) or (key_id,)


def _common_context(request: Request) -> dict:
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    return {
        "csrf_token": current_csrf_token(request),
        "timezone": local_timezone,
        "page_updated_at": datetime.now(timezone.utc).astimezone(local_timezone),
        "current_path": request.url.path,
        "admin_view": is_admin(request),
        "page_size_options": [25, 50, 100],
    }


def _today(request: Request) -> date:
    return datetime.now(timezone.utc).astimezone(_common_context(request)["timezone"]).date()


def _percentage_tenths(values: list[int]) -> list[int]:
    total = sum(values)
    if total <= 0:
        return [0] * len(values)

    points = [(value * 1000) // total for value in values]
    remainders = [(value * 1000) % total for value in values]
    missing = 1000 - sum(points)
    order = sorted(range(len(values)), key=lambda index: (-remainders[index], index))
    for index in order[:missing]:
        points[index] += 1
    return points


def _month_start_months_ago(day: date, months: int) -> date:
    month_index = day.year * 12 + day.month - 1 - months
    return date(month_index // 12, month_index % 12 + 1, 1)


def _optional_positive_int(value: str | None, field_name: str) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        parsed = int(value)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be a positive integer",
        ) from error
    if parsed < 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be a positive integer",
        )
    return parsed


def _optional_non_negative_int(value: str | None, field_name: str) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        parsed = int(value)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be a non-negative integer",
        ) from error
    if parsed < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be a non-negative integer",
        )
    return parsed


def _optional_date(value: str | None, field_name: str) -> date | None:
    if value is None or not value.strip():
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be a valid ISO date",
        ) from error


def _optional_local_datetime(
    value: str | None,
    field_name: str,
    timezone_: ZoneInfo,
    *,
    end_of_day: bool = False,
) -> datetime | None:
    """Parse a browser datetime-local value and return an exact UTC second."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    try:
        if len(text) == 10:
            parsed_date = date.fromisoformat(text)
            parsed = datetime.combine(
                parsed_date,
                time(23, 59, 59) if end_of_day else time.min,
                tzinfo=timezone_,
            )
        else:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone_)
        return parsed.astimezone(timezone.utc).replace(microsecond=0)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be a valid ISO date and time",
        ) from error


def _datetime_input(value: datetime | None, timezone_: ZoneInfo) -> str:
    if value is None:
        return ""
    return value.astimezone(timezone_).strftime("%Y-%m-%dT%H:%M:%S")


def _total_pages(total: int, page_size: int) -> int:
    return max((total + page_size - 1) // page_size, 1)


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if is_authenticated(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": None},
    )


@router.post("/login", response_class=HTMLResponse)
def login(
    request: Request,
    api_key: str = Form(default=""),
):
    login_key = api_key.strip()
    if secrets.compare_digest(
        login_key,
        request.app.state.settings.admin_password,
    ):
        start_admin_session(request)
        return RedirectResponse("/", status_code=303)
    key_id = request.app.state.repository.find_key_id(login_key)
    if key_id is not None:
        start_api_key_session(request, key_id)
        return RedirectResponse("/", status_code=303)
    error = "API Key 或姓名首字母无效；如有重名请使用完整 API Key"

    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error},
        status_code=401,
    )


@router.post("/logout")
def logout(request: Request, csrf_token: str | None = Form(default=None)):
    require_csrf(request, csrf_token)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/", response_class=HTMLResponse)
def dashboard_page(request: Request):
    redirect = _authenticated(request)
    if redirect:
        return redirect
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    now = datetime.now(timezone.utc)
    today = now.astimezone(local_timezone).date()
    repository = request.app.state.repository
    key_id = current_api_key_id(request)
    if key_id is not None:
        key_scope = _session_key_scope(request) or (key_id,)
        detail = repository.get_key_detail(
            key_id,
            local_timezone,
            now=now,
            instance_id=_selected_instance_id(request),
            api_key_ids=key_scope,
        )
        if detail is None:
            request.session.clear()
            return RedirectResponse("/login", status_code=303)
        personal_period_rows = [
            row
            for row in repository.key_period_usage(
                local_timezone,
                now=now,
                instance_id=_selected_instance_id(request),
            )
            if row.id in key_scope
        ]
        personal_costs = [
            Decimal(row.current_month_cost_usd)
            for row in personal_period_rows
            if row.current_month_cost_usd is not None
        ]
        today_report_rows = repository.daily_report(
            local_timezone,
            start=today,
            end=today,
            api_key_id=key_scope,
            instance_id=_selected_instance_id(request),
        )
        today_report = today_report_rows[0] if today_report_rows else None
        today_anomalies = repository.anomalies(
            local_timezone,
            start=today,
            end=today,
            api_key_id=key_scope,
            instance_id=_selected_instance_id(request),
            page=1,
            page_size=1,
        )
        context = _common_context(request)
        context.update(
            {
                "key": detail,
                "today_requests": today_report.requests if today_report else 0,
                "today_tokens": sum(row.today_tokens for row in personal_period_rows),
                "today_cost_usd": (
                    today_report.estimated_cost_usd if today_report else None
                ),
                "today_anomaly_count": today_anomalies.total,
                "today_anomaly": today_anomalies.items[0] if today_anomalies.items else None,
                "week_tokens": sum(
                    row.current_week_tokens for row in personal_period_rows
                ),
                "month_cost_usd": (
                    str(sum(personal_costs, Decimal("0")))
                    if personal_costs
                    else None
                ),
                "chart_start": today - timedelta(days=6),
                "chart_end": today,
                "records": repository.list_records(
                    local_timezone,
                    api_key_id=key_scope,
                    page=1,
                    page_size=10,
                    instance_id=_selected_instance_id(request),
                ).items,
                "monthly_rows": repository.monthly_report(
                    local_timezone,
                    start=_month_start_months_ago(today, 11),
                    end=today,
                    api_key_id=key_scope,
                    instance_id=_selected_instance_id(request),
                ),
                "model_rows": repository.model_usage(
                    local_timezone,
                    start=today - timedelta(days=29),
                    end=today,
                    api_key_id=key_scope,
                    instance_id=_selected_instance_id(request),
                    page=1,
                    page_size=8,
                ).items,
                "anomaly_page": repository.anomalies(
                    local_timezone,
                    start=today - timedelta(days=30),
                    end=today,
                    api_key_id=key_scope,
                    instance_id=_selected_instance_id(request),
                    page=1,
                    page_size=8,
                ),
            }
        )
        return templates.TemplateResponse(
            request=request, name="user_dashboard.html", context=context
        )
    key_usage = repository.key_period_usage(
        local_timezone, now=now, instance_id=_selected_instance_id(request)
    )
    today_percentages = _percentage_tenths([row.today_tokens for row in key_usage])
    week_percentages = _percentage_tenths(
        [row.current_week_tokens for row in key_usage]
    )
    month_percentages = _percentage_tenths(
        [row.current_month_tokens for row in key_usage]
    )
    key_usage_rows = [
        {
            "key": row,
            "today_percent_tenths": today_percentages[index],
            "week_percent_tenths": week_percentages[index],
            "month_percent_tenths": month_percentages[index],
        }
        for index, row in enumerate(key_usage)
    ]
    today_report_rows = repository.daily_report(
        local_timezone,
        start=today,
        end=today,
        instance_id=_selected_instance_id(request),
    )
    today_report = today_report_rows[0] if today_report_rows else None
    week_report_rows = repository.daily_report(
        local_timezone,
        start=today - timedelta(days=today.weekday()),
        end=today,
        instance_id=_selected_instance_id(request),
    )
    week_costs = [
        Decimal(row.estimated_cost_usd)
        for row in week_report_rows
        if row.estimated_cost_usd is not None
    ]
    current_week_start = today - timedelta(days=today.weekday())
    previous_week_start = current_week_start - timedelta(days=7)
    previous_week_end = current_week_start - timedelta(days=1)
    current_month_start = today.replace(day=1)
    previous_month_end = current_month_start - timedelta(days=1)
    previous_month_start = previous_month_end.replace(day=1)
    comparison_start = min(
        today - timedelta(days=1), previous_week_start, previous_month_start
    )
    comparison_rows = repository.daily_report(
        local_timezone,
        start=comparison_start,
        end=today - timedelta(days=1),
        instance_id=_selected_instance_id(request),
    )
    comparison_by_date = {row.period: row for row in comparison_rows}
    yesterday_report = comparison_by_date.get(
        (today - timedelta(days=1)).isoformat()
    )

    def rows_between(start_date: date, end_date: date):
        return [
            row
            for row in comparison_rows
            if start_date.isoformat() <= row.period <= end_date.isoformat()
        ]

    previous_week_rows = rows_between(previous_week_start, previous_week_end)
    previous_month_rows = rows_between(previous_month_start, previous_month_end)

    def period_change(current_value, previous_value):
        current_decimal = Decimal(str(current_value or 0))
        previous_decimal = Decimal(str(previous_value or 0))
        if previous_decimal == 0:
            return {
                "percent": None,
                "state": "new" if current_decimal > 0 else "flat",
            }
        percent = (
            (current_decimal - previous_decimal)
            * Decimal("100")
            / previous_decimal
        )
        return {
            "percent": float(percent),
            "state": "up" if percent > 0 else ("down" if percent < 0 else "flat"),
        }

    today_anomalies = repository.anomalies(
        local_timezone,
        start=today,
        end=today,
        instance_id=_selected_instance_id(request),
        page=1,
        page_size=1,
    )
    summary = repository.dashboard(
        local_timezone,
        now=now,
        instance_id=_selected_instance_id(request),
    )
    previous_week_tokens = sum(row.total_tokens for row in previous_week_rows)
    previous_month_requests = sum(row.requests for row in previous_month_rows)
    previous_month_tokens = sum(row.total_tokens for row in previous_month_rows)
    current_month_average = (
        summary.current_month_tokens // summary.current_month_requests
        if summary.current_month_requests
        else 0
    )
    previous_month_average = (
        previous_month_tokens // previous_month_requests
        if previous_month_requests
        else 0
    )
    dashboard_changes = {
        "today_requests": period_change(
            today_report.requests if today_report else 0,
            yesterday_report.requests if yesterday_report else 0,
        ),
        "today_tokens": period_change(
            today_report.total_tokens if today_report else 0,
            yesterday_report.total_tokens if yesterday_report else 0,
        ),
        "week_tokens": period_change(
            summary.current_week_tokens, previous_week_tokens
        ),
        "month_requests": period_change(
            summary.current_month_requests, previous_month_requests
        ),
        "month_tokens": period_change(
            summary.current_month_tokens, previous_month_tokens
        ),
        "month_average": period_change(
            current_month_average, previous_month_average
        ),
    }
    key_model_usage = repository.key_model_usage(
        local_timezone,
        start=today - timedelta(days=29),
        end=today,
        limit_per_key=4,
        instance_id=_selected_instance_id(request),
    )
    context = _common_context(request)
    context.update(
        {
            "summary": summary,
            "month_average_tokens": current_month_average,
            "dashboard_changes": dashboard_changes,
            "key_usage_rows": key_usage_rows,
            "ranking_rows": [
                row
                for row in key_usage_rows
                if row["key"].current_month_tokens > 0
            ],
            "today_requests": today_report.requests if today_report else 0,
            "today_tokens": today_report.total_tokens if today_report else 0,
            "today_cost_usd": (
                today_report.estimated_cost_usd if today_report else None
            ),
            "week_cost_usd": (
                str(sum(week_costs, Decimal("0"))) if week_costs else None
            ),
            "active_today": sum(1 for row in key_usage if row.today_tokens > 0),
            "today_anomaly_count": today_anomalies.total,
            "today_anomaly": today_anomalies.items[0] if today_anomalies.items else None,
            "today_error_count": request.app.state.error_log_reader.count_for_date(
                today, local_timezone
            ),
            "chart_start": today - timedelta(days=29),
            "chart_end": today,
            "consumer": request.app.state.consumer.snapshot(),
            "model_rows": repository.model_usage(
                local_timezone,
                start=today - timedelta(days=29),
                end=today,
                instance_id=_selected_instance_id(request),
                page=1,
                page_size=8,
            ).items,
            "anomaly_page": repository.anomalies(
                local_timezone,
                start=today - timedelta(days=30),
                end=today,
                instance_id=_selected_instance_id(request),
                page=1,
                page_size=8,
            ),
            "key_model_usage": [
                row for row in key_model_usage if row.total_tokens > 0
            ],
        }
    )
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context=context,
    )


@router.get("/keys", response_class=HTMLResponse)
def keys_page(
    request: Request,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
):
    redirect = _admin_only(request)
    if redirect:
        return redirect
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    repository = request.app.state.repository
    context = _common_context(request)
    key_page = repository.list_keys(
        local_timezone,
        now=datetime.now(timezone.utc),
        search=search,
        quota_status=None,
        instance_id=_selected_instance_id(request),
        page=page,
        page_size=page_size,
    )
    context.update(
        {
            "key_page": key_page,
            "total_pages": _total_pages(key_page.total, key_page.page_size),
            "search": search or "",
            "quota_status": "",
            "page_size": page_size,
            "lifetime_active_keys": repository.lifetime_active_key_count(
                instance_id=_selected_instance_id(request)
            ),
            "key_dashboard": repository.dashboard(
                local_timezone,
                now=datetime.now(timezone.utc),
                instance_id=_selected_instance_id(request),
            ),
        }
    )
    return templates.TemplateResponse(request=request, name="keys.html", context=context)


@router.get("/keys/{key_id}", response_class=HTMLResponse)
def key_detail_page(request: Request, key_id: int):
    redirect = _admin_only(request)
    if redirect:
        return redirect
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    now = datetime.now(timezone.utc)
    detail = request.app.state.repository.get_key_detail(
        key_id,
        local_timezone,
        now=now,
        instance_id=_selected_instance_id(request),
    )
    if detail is None:
        return templates.TemplateResponse(
            request=request,
            name="not_found.html",
            context={**_common_context(request), "message": "API Key 不存在"},
            status_code=404,
        )
    today = now.astimezone(local_timezone).date()
    context = _common_context(request)
    context.update(
        {
            "key": detail,
            "records": request.app.state.repository.list_records(
                local_timezone,
                api_key_id=key_id,
                page=1,
                page_size=10,
                instance_id=_selected_instance_id(request),
            ).items,
            "daily_rows": request.app.state.repository.daily_report(
                local_timezone,
                start=today - timedelta(days=6),
                end=today,
                api_key_id=key_id,
                instance_id=_selected_instance_id(request),
            ),
            "model_rows": request.app.state.repository.model_usage(
                local_timezone,
                start=today - timedelta(days=29),
                end=today,
                api_key_id=key_id,
                instance_id=_selected_instance_id(request),
                page=1,
                page_size=8,
            ).items,
            "anomaly_page": request.app.state.repository.anomalies(
                local_timezone,
                start=today - timedelta(days=30),
                end=today,
                api_key_id=key_id,
                instance_id=_selected_instance_id(request),
                page=1,
                page_size=8,
            ),
        }
    )
    return templates.TemplateResponse(
        request=request, name="key_detail.html", context=context
    )


@router.get("/records", response_class=HTMLResponse)
def records_page(
    request: Request,
    api_key_id: str | None = None,
    model: str | None = None,
    account: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    export: str | None = Query(default=None, pattern="^csv$"),
):
    redirect = _authenticated(request)
    if redirect:
        return redirect
    requested_api_key_id = _optional_positive_int(api_key_id, "api_key_id")
    session_key_id = current_api_key_id(request)
    resolved_api_key_id = session_key_id or requested_api_key_id
    resolved_api_key_scope = _session_key_scope(request) or resolved_api_key_id
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    resolved_start = _optional_local_datetime(start, "start", local_timezone)
    resolved_end = _optional_local_datetime(
        end, "end", local_timezone, end_of_day=True
    )
    context = _common_context(request)
    record_page = request.app.state.repository.list_records(
        local_timezone,
        api_key_id=resolved_api_key_scope,
        model=model,
        account=account,
        start=resolved_start,
        end=resolved_end,
        page=page,
        page_size=page_size,
        instance_id=_selected_instance_id(request),
    )
    context.update(
        {
            "record_page": record_page,
            "total_pages": _total_pages(record_page.total, record_page.page_size),
            "keys": request.app.state.repository.key_choices(
                instance_id=_selected_instance_id(request)
            ) if is_admin(request) else [],
            "api_key_id": resolved_api_key_id,
            "model": model or "",
            "account": account or "",
            "start": resolved_start,
            "end": resolved_end,
            "start_input": _datetime_input(resolved_start, local_timezone),
            "end_input": _datetime_input(resolved_end, local_timezone),
            "page_size": page_size,
        }
    )
    return templates.TemplateResponse(
        request=request, name="records.html", context=context
    )


@router.get("/analysis", response_class=HTMLResponse)
def analysis_page(
    request: Request,
    api_key_id: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
):
    redirect = _authenticated(request)
    if redirect:
        return redirect
    requested_api_key_id = _optional_positive_int(api_key_id, "api_key_id")
    session_key_id = current_api_key_id(request)
    resolved_api_key_id = session_key_id or requested_api_key_id
    resolved_api_key_scope = _session_key_scope(request) or resolved_api_key_id
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    now = datetime.now(timezone.utc)
    local_now = now.astimezone(local_timezone).replace(microsecond=0)
    today = local_now.date()
    requested_start = _optional_local_datetime(start, "start", local_timezone)
    requested_end = _optional_local_datetime(
        end, "end", local_timezone, end_of_day=True
    )
    resolved_end = requested_end or local_now.astimezone(timezone.utc)
    resolved_start = requested_start or datetime.combine(
        today - timedelta(days=29), time.min, tzinfo=local_timezone
    ).astimezone(timezone.utc)
    if resolved_start > resolved_end:
        resolved_start, resolved_end = resolved_end, resolved_start
    repository = request.app.state.repository
    context = _common_context(request)
    model_page = repository.model_usage(
        local_timezone,
        start=resolved_start.astimezone(local_timezone).date(),
        end=resolved_end.astimezone(local_timezone).date(),
        api_key_id=resolved_api_key_scope,
        instance_id=_selected_instance_id(request),
        page=page,
        page_size=page_size,
    )
    anomaly_page = repository.anomalies(
        local_timezone,
        start=resolved_start,
        end=resolved_end,
        api_key_id=resolved_api_key_scope,
        instance_id=_selected_instance_id(request),
        page=page,
        page_size=page_size,
    )
    context.update(
        {
            "api_key_id": resolved_api_key_id,
            "start": resolved_start,
            "end": resolved_end,
            "start_input": _datetime_input(resolved_start, local_timezone),
            "end_input": _datetime_input(resolved_end, local_timezone),
            "model_page": model_page,
            "today_rows": repository.model_usage(
                local_timezone,
                start=today,
                end=today,
                api_key_id=resolved_api_key_scope,
                instance_id=_selected_instance_id(request),
                page=1,
                page_size=100,
            ).items,
            "week_rows": repository.model_usage(
                local_timezone,
                start=today - timedelta(days=today.weekday()),
                end=today,
                api_key_id=resolved_api_key_scope,
                instance_id=_selected_instance_id(request),
                page=1,
                page_size=100,
            ).items,
            "anomaly_page": anomaly_page,
            "total_pages": _total_pages(
                max(model_page.total, anomaly_page.total), page_size
            ),
            "page_size": page_size,
            "keys": repository.key_choices(
                instance_id=_selected_instance_id(request)
            ) if is_admin(request) else [],
        }
    )
    return templates.TemplateResponse(
        request=request, name="analysis.html", context=context
    )


@router.get("/pricing", response_class=HTMLResponse)
def pricing_page(request: Request):
    redirect = _authenticated(request)
    if redirect:
        return redirect
    prices = sorted(
        price_table().values(),
        key=lambda item: (item.model.replace("mini", "zz-mini").replace("nano", "zzz-nano")),
    )
    context = _common_context(request)
    context.update(
        {
            "prices": prices,
            "custom_models": overridden_model_names(),
            "source_url": "https://developers.openai.com/api/docs/pricing",
            "kimi_source_url": "https://platform.moonshot.ai/docs/pricing/chat",
            "models_url": "https://platform.openai.com/docs/models",
        }
    )
    return templates.TemplateResponse(
        request=request, name="pricing.html", context=context
    )


@router.get("/error-logs", response_class=HTMLResponse)
def error_logs_page(
    request: Request,
    search: str = Query(default="", max_length=200),
    status: str = Query(default="", max_length=3),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=20, le=100),
):
    redirect = _admin_only(request)
    if redirect:
        return redirect
    reader = request.app.state.error_log_reader
    files = reader.list_files()
    resolved_search = search.strip()
    resolved_status = status.strip()
    normalized_search = resolved_search.casefold()
    filtered_files = [
        item
        for item in files
        if (
            not normalized_search
            or normalized_search in item.name.casefold()
            or normalized_search in (item.api_key or "").casefold()
            or normalized_search in (item.error_type or "").casefold()
            or normalized_search in (item.message or "").casefold()
            or normalized_search in (item.url or "").casefold()
        )
        and (not resolved_status or str(item.status or "") == resolved_status)
    ]
    filtered_total = len(filtered_files)
    total_pages = _total_pages(filtered_total, page_size)
    resolved_page = min(page, total_pages)
    page_start = (resolved_page - 1) * page_size
    page_files = filtered_files[page_start : page_start + page_size]
    context = _common_context(request)
    context.update(
        {
            "log_available": reader.available,
            "log_files": page_files,
            "log_total": len(files),
            "log_total_bytes": sum(item.size_bytes for item in files),
            "error_log_count": sum(
                1 for item in files if item.category == "请求错误"
            ),
            "filtered_total": filtered_total,
            "search": resolved_search,
            "status": resolved_status,
            "status_options": sorted(
                {item.status for item in files if item.status is not None}, reverse=True
            ),
            "page": resolved_page,
            "page_size": page_size,
            "page_size_options": (20, 50, 100),
            "total_pages": total_pages,
        }
    )
    return templates.TemplateResponse(
        request=request, name="error_logs.html", context=context
    )


@router.get("/accounts/model-usage", response_class=HTMLResponse)
def account_model_usage_fragment(
    request: Request,
    auth_index: str | None = None,
    start: str | None = None,
    end: str | None = None,
):
    redirect = _admin_only(request)
    if redirect:
        return redirect
    repository = request.app.state.repository
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    resolved_auth_index = auth_index.strip() if auth_index and auth_index.strip() else None
    resolved_start = _optional_local_datetime(start, "start", local_timezone)
    resolved_end = _optional_local_datetime(
        end, "end", local_timezone, end_of_day=True
    )
    account_usage = repository.account_model_usage(
        local_timezone,
        auth_index=resolved_auth_index,
        start=resolved_start,
        end=resolved_end,
        instance_id="instance2",
    )
    third_party_owner_by_index: dict[str, str] = {}
    for account in repository.account_health_summaries(instance_id="instance2"):
        source = str(account.source or "").strip()
        if not source.startswith("第三方"):
            continue
        account_name = str(account.account_name or "").strip()
        owner = (
            account_name.rsplit("·", 1)[-1].strip()
            if "·" in account_name
            else account_name.removeprefix("第三方").strip()
        )
        third_party_owner_by_index[account.account_index] = (
            owner or source.removeprefix("第三方").strip() or "第三方账号"
        )
    return templates.TemplateResponse(
        request=request,
        name="_account_usage_list.html",
        context={
            "account_usage": account_usage,
            "auth_index": resolved_auth_index,
            "third_party_owner_by_index": third_party_owner_by_index,
            "timezone": local_timezone,
        },
    )


@router.get("/accounts", response_class=HTMLResponse)
def account_health_page(
    request: Request,
    account_index: str | None = None,
    auth_index: str | None = None,
    quota_auth_index: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    quota_page: int = Query(default=1, ge=1),
    quota_page_size: int = Query(default=25, ge=10, le=100),
):
    redirect = _admin_only(request)
    if redirect:
        return redirect
    repository = request.app.state.repository
    resolved_auth_index = auth_index.strip() if auth_index and auth_index.strip() else None
    resolved_quota_auth_index = (
        quota_auth_index.strip()
        if quota_auth_index and quota_auth_index.strip()
        else None
    )
    health_instance_id = "instance2"
    available_instances = tuple(
        instance
        for instance in request.app.state.settings.proxy_instances()
        if instance.id == health_instance_id
    )
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    resolved_start = _optional_local_datetime(start, "start", local_timezone)
    resolved_end = _optional_local_datetime(
        end, "end", local_timezone, end_of_day=True
    )
    usage_now = datetime.now(timezone.utc)
    account_period_usage = repository.account_period_usage(
        local_timezone, now=usage_now, instance_id=health_instance_id
    )
    current_quota_cycles = repository.current_account_quota_cycles(
        instance_id=health_instance_id
    )
    quota_cycle_page = repository.account_quota_cycle_history(
        instance_id=health_instance_id,
        auth_index=resolved_quota_auth_index,
        page=quota_page,
        page_size=quota_page_size,
    )
    usage_accounts = repository.account_model_usage(
        local_timezone, instance_id=health_instance_id
    )
    account_display_by_index = repository.account_source_labels(
        instance_id=health_instance_id
    )
    for account in usage_accounts:
        account_display_by_index.setdefault(
            account.auth_index, account.account_source or account.auth_index
        )
    all_account_usage = usage_accounts
    usage_account_choices = (
        repository.account_model_usage(
            local_timezone,
            start=resolved_start,
            end=resolved_end,
            instance_id=health_instance_id,
        )
        if resolved_start is not None or resolved_end is not None
        else all_account_usage
    )
    account_usage = (
        repository.account_model_usage(
            local_timezone,
            auth_index=resolved_auth_index,
            start=resolved_start,
            end=resolved_end,
            instance_id=health_instance_id,
        )
        if resolved_auth_index is not None
        else usage_account_choices
    )
    health_groups = []
    third_party_owner_by_index: dict[str, str] = {}
    status_rank = {
        "auth_failed": 0,
        "expired": 0,
        "error": 0,
        "timeout": 1,
        "rate_limited": 1,
        "quota_exhausted": 1,
        "healthy": 2,
        "disabled": 3,
    }
    for proxy_instance in available_instances:
        instance_usage = repository.account_model_usage(
            local_timezone, instance_id=proxy_instance.id
        )
        usage_by_index = {row.auth_index: row for row in instance_usage}
        accounts = repository.account_health_summaries(
            instance_id=proxy_instance.id
        )
        for account in accounts:
            source = str(account.source or "").strip()
            if not source.startswith("第三方"):
                continue
            account_name = str(account.account_name or "").strip()
            if "·" in account_name:
                owner = account_name.rsplit("·", 1)[-1].strip()
            else:
                owner = account_name.removeprefix("第三方").strip()
            third_party_owner_by_index[account.account_index] = (
                owner or source.removeprefix("第三方").strip() or "第三方账号"
            )

        def account_sort_key(account):
            usage = usage_by_index.get(account.account_index)
            primary_used_percent = (
                usage.primary_used_percent if usage is not None else None
            )
            quota_exhausted = (
                account.status == "quota_exhausted"
                or primary_used_percent is not None
                and primary_used_percent >= 100
            )
            remaining_percent = (
                max(100 - primary_used_percent, 0)
                if primary_used_percent is not None
                else float("inf")
            )
            return (
                1 if quota_exhausted else 0,
                status_rank.get(account.status, 0),
                remaining_percent,
                account.account_name.casefold(),
            )

        accounts.sort(
            key=account_sort_key
        )
        health_groups.append(
            {
                "id": proxy_instance.id,
                "name": proxy_instance.name,
                "accounts": accounts,
                "usage_by_index": usage_by_index,
            }
        )
    health_counts = {"healthy": 0, "warning": 0, "error": 0, "disabled": 0}
    for group in health_groups:
        for account in group["accounts"]:
            if account.status == "healthy":
                health_counts["healthy"] += 1
            elif account.status == "disabled":
                health_counts["disabled"] += 1
            elif account.status in {"timeout", "rate_limited", "quota_exhausted"}:
                health_counts["warning"] += 1
            else:
                health_counts["error"] += 1
    active_account_indexes = {
        account.account_index
        for group in health_groups
        for account in group["accounts"]
    }
    active_account_sources = {
        account_display_by_index.get(index, "")
        for index in active_account_indexes
        if account_display_by_index.get(index, "")
    }
    archived_accounts = repository.archived_account_summaries(
        instance_id=health_instance_id,
        active_account_indexes=active_account_indexes,
        active_account_sources=active_account_sources,
    )
    for account in archived_accounts:
        account_display_by_index.setdefault(
            account.account_index,
            account.account_source or account.account_name or account.account_index,
        )
    quota_account_choices: list[tuple[str, str]] = []
    seen_quota_accounts: set[str] = set()
    for account in (*usage_accounts, *archived_accounts):
        index = str(
            getattr(account, "auth_index", None)
            or getattr(account, "account_index", "")
        )
        label = str(
            getattr(account, "account_source", None)
            or getattr(account, "account_name", None)
            or account_display_by_index.get(index, index)
        )
        identity = label.strip().casefold() or index
        if not index or identity in seen_quota_accounts:
            continue
        seen_quota_accounts.add(identity)
        quota_account_choices.append((index, label))
    archived_account_indexes = {
        account.account_index for account in archived_accounts
    }
    context = _common_context(request)
    context.update(
        {
            "config": repository.get_account_health_config(),
            "health_groups": health_groups,
            "health_counts": health_counts,
            "archived_accounts": archived_accounts,
            "archived_account_indexes": archived_account_indexes,
            "account_display_by_index": account_display_by_index,
            "quota_account_choices": quota_account_choices,
            "third_party_owner_by_index": third_party_owner_by_index,
            "account_period_usage": account_period_usage,
            "current_quota_cycles": current_quota_cycles,
            "quota_cycle_page": quota_cycle_page,
            "quota_auth_index": resolved_quota_auth_index,
            "quota_page_size": quota_page_size,
            "quota_total_pages": _total_pages(
                quota_cycle_page.total, quota_cycle_page.page_size
            ),
            "quota_reason_labels": {
                "first_activity": "首次开始记录",
                "high_to_low": "高用量降至低位",
                "large_percent_drop": "用量百分比大幅下降",
                "scheduled_reset_with_drop": "到达重置时间且用量下降",
                "low_after_drop": "用量突降至低位",
                "reset_time_changed_with_drop": "重置时间变化且用量下降",
                "reset_time_advanced": "下次重置时间整体向后推进",
                "historical_unallocated": "早期请求明细已清理，按日汇总补齐",
            },
            "quota_confidence_labels": {
                "high": "高可信",
                "medium": "中可信",
                "partial": "部分周期",
                "imported": "历史汇总",
            },
            "account_usage": account_usage,
            "usage_account_choices": usage_account_choices,
            "auth_index": resolved_auth_index,
            "start": resolved_start,
            "end": resolved_end,
            "start_input": _datetime_input(resolved_start, local_timezone),
            "end_input": _datetime_input(resolved_end, local_timezone),
            "health_status_labels": {
                "healthy": "正常", "disabled": "已停用", "expired": "已失效",
                "quota_exhausted": "额度用尽", "timeout": "检查超时",
                "rate_limited": "请求受限", "auth_failed": "认证失败", "error": "出错",
            },
        }
    )
    return templates.TemplateResponse(
        request=request, name="account_health.html", context=context
    )


@router.get("/reports", response_class=HTMLResponse)
def reports_page(
    request: Request,
    mode: str = Query(
        default="daily", pattern="^(summary|daily|weekly|monthly)$"
    ),
    api_key_id: str | None = None,
    period: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    export: str | None = Query(default=None, pattern="^csv$"),
):
    redirect = _authenticated(request)
    if redirect:
        return redirect
    requested_api_key_id = _optional_positive_int(api_key_id, "api_key_id")
    session_key_id = current_api_key_id(request)
    resolved_api_key_id = session_key_id or requested_api_key_id
    resolved_api_key_scope = _session_key_scope(request) or resolved_api_key_id
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    local_now = datetime.now(timezone.utc).astimezone(local_timezone).replace(microsecond=0)
    today = local_now.date()
    admin_report_view = is_admin(request)
    if not admin_report_view and (mode == "summary" or export is not None):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="页面不存在")

    period_value = ""
    selected_period_label = ""
    report_mode_title = ""
    report_mode_subtitle = ""
    period_picker_label = ""
    period_input_type = "date"
    previous_period_value = ""
    next_period_value = ""
    selected_period_start_local: datetime | None = None
    selected_period_end_local: datetime | None = None
    full_period_end_local: datetime | None = None
    previous_period_start_local: datetime | None = None
    previous_period_full_end_local: datetime | None = None
    comparison_label = ""

    if admin_report_view:
        try:
            if mode == "summary":
                selected_start_date = _optional_date(start, "start") or (
                    today - timedelta(days=29)
                )
                selected_end_date = _optional_date(end, "end") or today
                if selected_start_date > selected_end_date:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail="start must not be after end",
                    )
                selected_period_start_local = datetime.combine(
                    selected_start_date, time.min, tzinfo=local_timezone
                )
                next_period_start_local = datetime.combine(
                    selected_end_date + timedelta(days=1),
                    time.min,
                    tzinfo=local_timezone,
                )
                range_days = (selected_end_date - selected_start_date).days + 1
                previous_period_start_local = (
                    selected_period_start_local - timedelta(days=range_days)
                )
                previous_period_full_end_local = (
                    selected_period_start_local - timedelta(seconds=1)
                )
                period_value = ""
                selected_period_label = (
                    f"{selected_start_date.strftime('%Y-%m-%d')}—"
                    f"{selected_end_date.strftime('%Y-%m-%d')}"
                )
                report_mode_title = "使用汇总"
                report_mode_subtitle = (
                    "按自定义日期汇总 Token、请求、费用、用户和模型，默认展示最近 30 天。"
                )
                period_picker_label = "日期范围"
                period_input_type = "date"
                comparison_label = "较前一等长周期"
            elif mode == "daily":
                selected_date = date.fromisoformat(period) if period else today
                selected_period_start_local = datetime.combine(
                    selected_date, time.min, tzinfo=local_timezone
                )
                next_period_start_local = selected_period_start_local + timedelta(days=1)
                previous_period_start_local = selected_period_start_local - timedelta(days=1)
                previous_period_full_end_local = selected_period_start_local - timedelta(seconds=1)
                period_value = selected_date.isoformat()
                previous_period_value = (selected_date - timedelta(days=1)).isoformat()
                next_period_value = (selected_date + timedelta(days=1)).isoformat()
                selected_period_label = selected_date.strftime("%Y年%m月%d日")
                report_mode_title = "使用日报"
                report_mode_subtitle = "查看单日使用规模、24 小时峰值以及用户和模型构成。"
                period_picker_label = "选择日期"
                period_input_type = "date"
                comparison_label = "较昨日同期"
            elif mode == "weekly":
                iso_year, iso_week, _ = today.isocalendar()
                period_value = period or f"{iso_year}-W{iso_week:02d}"
                selected_date = datetime.strptime(
                    f"{period_value}-1", "%G-W%V-%u"
                ).date()
                selected_period_start_local = datetime.combine(
                    selected_date, time.min, tzinfo=local_timezone
                )
                next_period_start_local = selected_period_start_local + timedelta(days=7)
                previous_period_start_local = selected_period_start_local - timedelta(days=7)
                previous_period_full_end_local = selected_period_start_local - timedelta(seconds=1)
                previous_iso = (selected_date - timedelta(days=7)).isocalendar()
                next_iso = (selected_date + timedelta(days=7)).isocalendar()
                previous_period_value = f"{previous_iso.year}-W{previous_iso.week:02d}"
                next_period_value = f"{next_iso.year}-W{next_iso.week:02d}"
                week_end = selected_date + timedelta(days=6)
                selected_period_label = (
                    f"{selected_date.isocalendar().year}年第{selected_date.isocalendar().week}周"
                    f" · {selected_date.strftime('%m-%d')}—{week_end.strftime('%m-%d')}"
                )
                report_mode_title = "使用周报"
                report_mode_subtitle = "用固定的周一至周日视角查看每日变化和一周使用结构。"
                period_picker_label = "选择自然周"
                period_input_type = "week"
                comparison_label = "较上周同期"
            else:
                period_value = period or today.strftime("%Y-%m")
                selected_date = datetime.strptime(period_value, "%Y-%m").date()
                selected_period_start_local = datetime(
                    selected_date.year, selected_date.month, 1, tzinfo=local_timezone
                )
                next_period_start_local = (
                    datetime(selected_date.year + 1, 1, 1, tzinfo=local_timezone)
                    if selected_date.month == 12
                    else datetime(
                        selected_date.year,
                        selected_date.month + 1,
                        1,
                        tzinfo=local_timezone,
                    )
                )
                previous_period_start_local = (
                    datetime(selected_date.year - 1, 12, 1, tzinfo=local_timezone)
                    if selected_date.month == 1
                    else datetime(
                        selected_date.year,
                        selected_date.month - 1,
                        1,
                        tzinfo=local_timezone,
                    )
                )
                previous_period_full_end_local = selected_period_start_local - timedelta(seconds=1)
                previous_period_value = previous_period_start_local.strftime("%Y-%m")
                next_period_value = next_period_start_local.strftime("%Y-%m")
                selected_period_label = selected_period_start_local.strftime("%Y年%m月")
                report_mode_title = "使用月报"
                report_mode_subtitle = "通过月度日历和每日明细查看整月使用节奏与结构变化。"
                period_picker_label = "选择月份"
                period_input_type = "month"
                comparison_label = "较上月同期"
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="invalid report period") from exc

        full_period_end_local = next_period_start_local - timedelta(seconds=1)
        selected_period_end_local = (
            local_now
            if selected_period_start_local <= local_now <= full_period_end_local
            else full_period_end_local
        )
        resolved_start = selected_period_start_local.astimezone(timezone.utc)
        resolved_end = selected_period_end_local.astimezone(timezone.utc)
    else:
        requested_start = _optional_local_datetime(start, "start", local_timezone)
        requested_end = _optional_local_datetime(
            end, "end", local_timezone, end_of_day=True
        )
        resolved_end = requested_end or local_now.astimezone(timezone.utc)
        default_start_date = (
            today - timedelta(days=29)
            if mode == "daily"
            else (
                today - timedelta(days=today.weekday(), weeks=11)
                if mode == "weekly"
                else date(today.year, 1, 1)
            )
        )
        resolved_start = requested_start or datetime.combine(
            default_start_date, time.min, tzinfo=local_timezone
        ).astimezone(timezone.utc)
        if resolved_start > resolved_end:
            resolved_start, resolved_end = resolved_end, resolved_start
    repository = request.app.state.repository
    instance_id = _selected_instance_id(request)
    selected_report_method = {
        "summary": repository.daily_report,
        "daily": repository.daily_report,
        "weekly": repository.weekly_report,
        "monthly": repository.monthly_report,
    }[mode]
    report_method = repository.daily_report if admin_report_view else selected_report_method
    rows = report_method(
        local_timezone,
        start=resolved_start,
        end=resolved_end,
        api_key_id=resolved_api_key_scope,
        instance_id=instance_id,
    )

    def report_totals(report_rows):
        costs = [
            Decimal(row.estimated_cost_usd)
            for row in report_rows
            if row.estimated_cost_usd is not None
        ]
        return {
            "requests": sum(row.requests for row in report_rows),
            "input_tokens": sum(row.input_tokens for row in report_rows),
            "cached_input_tokens": sum(
                row.cached_input_tokens for row in report_rows
            ),
            "output_tokens": sum(row.output_tokens for row in report_rows),
            "total_tokens": sum(row.total_tokens for row in report_rows),
            "estimated_cost_usd": str(sum(costs)) if costs else None,
        }

    def change(current, previous):
        current_value = Decimal(str(current or 0))
        previous_value = Decimal(str(previous or 0))
        if previous_value == 0:
            return {"percent": None, "state": "new" if current_value > 0 else "flat"}
        percent = (current_value - previous_value) * Decimal("100") / previous_value
        return {
            "percent": float(percent),
            "state": "up" if percent > 0 else ("down" if percent < 0 else "flat"),
        }

    if admin_report_view:
        active_period_label = selected_period_label
        active_period_rows = rows
        elapsed = selected_period_end_local - selected_period_start_local
        previous_period_end_local = min(
            previous_period_start_local + elapsed,
            previous_period_full_end_local,
        )
        previous_period_rows = repository.daily_report(
            local_timezone,
            start=previous_period_start_local.astimezone(timezone.utc),
            end=previous_period_end_local.astimezone(timezone.utc),
            api_key_id=resolved_api_key_scope,
            instance_id=instance_id,
        )
    elif mode == "daily":
        active_period_label = "今日"
        active_start_local = datetime.combine(
            today, time.min, tzinfo=local_timezone
        )
        previous_period_start_local = active_start_local - timedelta(days=1)
    elif mode == "weekly":
        active_period_label = "本周"
        active_start_local = datetime.combine(
            today - timedelta(days=today.weekday()),
            time.min,
            tzinfo=local_timezone,
        )
        previous_period_start_local = active_start_local - timedelta(days=7)
    else:
        active_period_label = "本月"
        active_start_local = datetime(
            today.year, today.month, 1, tzinfo=local_timezone
        )
        previous_period_start_local = datetime(
            today.year - (1 if today.month == 1 else 0),
            12 if today.month == 1 else today.month - 1,
            1,
            tzinfo=local_timezone,
        )
    if not admin_report_view:
        active_period_start = active_start_local.astimezone(timezone.utc)
        active_period_end = local_now.astimezone(timezone.utc)
        previous_period_start = previous_period_start_local.astimezone(timezone.utc)
        previous_period_end = active_period_start - timedelta(seconds=1)
        active_period_rows = report_method(
            local_timezone,
            start=active_period_start,
            end=active_period_end,
            api_key_id=resolved_api_key_scope,
            instance_id=instance_id,
        )
        previous_period_rows = report_method(
            local_timezone,
            start=previous_period_start,
            end=previous_period_end,
            api_key_id=resolved_api_key_scope,
            instance_id=instance_id,
        )
    current_totals = report_totals(rows)
    if admin_report_view and export == "csv":
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(
            [
                "日期",
                "请求数",
                "输入 Token",
                "缓存输入 Token",
                "缓存命中比例",
                "输出 Token",
                "总 Token",
                "估算费用 USD",
            ]
        )
        for row in rows:
            cache_ratio = (
                row.cached_input_tokens * 100 / row.input_tokens
                if row.input_tokens
                else 0
            )
            writer.writerow(
                [
                    row.period,
                    row.requests,
                    row.input_tokens,
                    row.cached_input_tokens,
                    f"{cache_ratio:.1f}%",
                    row.output_tokens,
                    row.total_tokens,
                    row.estimated_cost_usd or "",
                ]
            )
        filename = (
            f"usage-{mode}-{selected_period_start_local.date().isoformat()}-"
            f"{selected_period_end_local.date().isoformat()}.csv"
        )
        return Response(
            content="\ufeff" + output.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    active_period_totals = report_totals(active_period_rows)
    previous_period_totals = report_totals(previous_period_rows)
    period_changes = {
        metric: change(active_period_totals[metric], previous_period_totals[metric])
        for metric in ("requests", "total_tokens", "estimated_cost_usd")
    }

    comparison_start = (
        resolved_start - timedelta(days=1)
        if admin_report_view or mode == "daily"
        else (
            resolved_start - timedelta(days=7)
            if mode == "weekly"
            else datetime(
                resolved_start.astimezone(local_timezone).year
                - (1 if resolved_start.astimezone(local_timezone).month == 1 else 0),
                12 if resolved_start.astimezone(local_timezone).month == 1 else resolved_start.astimezone(local_timezone).month - 1,
                1,
                tzinfo=local_timezone,
            ).astimezone(timezone.utc)
        )
    )
    comparison_rows = report_method(
        local_timezone,
        start=comparison_start,
        end=resolved_end,
        api_key_id=resolved_api_key_scope,
        instance_id=instance_id,
    )
    previous_data_by_period = {}
    if admin_report_view:
        comparison_by_period = {row.period: row for row in comparison_rows}
        for row in rows:
            row_date = date.fromisoformat(row.period)
            previous_data_by_period[row.period] = comparison_by_period.get(
                (row_date - timedelta(days=1)).isoformat()
            )
    else:
        previous_data_row = None
        for comparison_row in comparison_rows:
            previous_data_by_period[comparison_row.period] = previous_data_row
            previous_data_row = comparison_row

    row_views = []
    for row in rows:
        previous_row = previous_data_by_period.get(row.period)
        previous_tokens = previous_row.total_tokens if previous_row else 0
        row_views.append(
            {
                "row": row,
                "token_difference": row.total_tokens - previous_tokens,
                "difference_state": (
                    "up"
                    if row.total_tokens > previous_tokens
                    else ("down" if row.total_tokens < previous_tokens else "flat")
                ),
                "change": change(row.total_tokens, previous_tokens),
            }
        )

    user_pie_items = []
    user_pie_gradient = "#e8edf4 0 100%"
    user_pie_rotation = 0.0
    model_pie_items = []
    model_pie_gradient = "#e8edf4 0 100%"
    model_pie_rotation = 0.0

    def build_composition(items):
        positive_items = [item for item in items if item["total_tokens"] > 0]
        total_tokens = sum(item["total_tokens"] for item in positive_items)
        result = []
        for index, item in enumerate(positive_items):
            hue = (216 + index * 137.508) % 360
            result.append(
                {
                    **item,
                    "share": item["total_tokens"] * 100 / total_tokens,
                    "color": f"hsl({hue:.1f} 66% 45%)",
                }
            )
        cursor = 0.0
        gradient_parts = []
        rotation = 0.0
        if result:
            rotation = 90.0 - result[0]["share"] * 1.8
        for item in result:
            end_cursor = cursor + item["share"]
            midpoint = cursor + item["share"] / 2
            angle = (midpoint * 3.6 + rotation) % 360
            item["angle"] = angle
            gradient_parts.append(
                f'{item["color"]} {cursor:.4f}% {end_cursor:.4f}%'
            )
            cursor = end_cursor
        return result, ", ".join(gradient_parts) if gradient_parts else "#e8edf4 0 100%", rotation

    if admin_report_view:
        user_totals = repository.key_report_totals(
            local_timezone,
            start=resolved_start,
            end=resolved_end,
            api_key_id=resolved_api_key_scope,
            instance_id=instance_id,
        )
        user_pie_items, user_pie_gradient, user_pie_rotation = build_composition(
            [
                {
                    "label": row.display_name or row.masked_key,
                    "total_tokens": row.total_tokens,
                }
                for row in sorted(
                    user_totals, key=lambda item: item.total_tokens, reverse=True
                )
            ]
        )
        model_totals = repository.model_report_totals(
            local_timezone,
            start=resolved_start,
            end=resolved_end,
            api_key_id=resolved_api_key_scope,
            instance_id=instance_id,
        )
        model_pie_items, model_pie_gradient, model_pie_rotation = build_composition(
            [
                {"label": row.model, "total_tokens": row.total_tokens}
                for row in sorted(
                    model_totals, key=lambda item: item.total_tokens, reverse=True
                )
            ]
        )

    period_days = []
    peak_day = None
    if admin_report_view:
        row_by_period = {item["row"].period: item for item in row_views}
        highest_tokens = max((row.total_tokens for row in rows), default=0)
        highest_requests = max((row.requests for row in rows), default=0)
        current_day = selected_period_start_local.date()
        final_day = full_period_end_local.date()
        weekday_labels = "一二三四五六日"
        while current_day <= final_day:
            item = row_by_period.get(current_day.isoformat())
            token_value = item["row"].total_tokens if item else 0
            day_view = {
                "date": current_day,
                "date_value": current_day.isoformat(),
                "day": current_day.day,
                "weekday": f"周{weekday_labels[current_day.weekday()]}",
                "tokens": token_value,
                "requests": item["row"].requests if item else 0,
                "percent": token_value * 100 / highest_tokens if highest_tokens else 0,
                "request_percent": (
                    (item["row"].requests if item else 0) * 100 / highest_requests
                    if highest_requests
                    else 0
                ),
                "is_future": current_day > today,
                "has_usage": token_value > 0,
            }
            period_days.append(day_view)
            if peak_day is None or token_value > peak_day["tokens"]:
                peak_day = day_view
            current_day += timedelta(days=1)

    average_tokens_per_request = (
        current_totals["total_tokens"] // current_totals["requests"]
        if current_totals["requests"]
        else 0
    )
    cache_hit_ratio = (
        current_totals["cached_input_tokens"] * 100 / current_totals["input_tokens"]
        if current_totals["input_tokens"]
        else 0
    )
    active_day_count = (
        max(
            (selected_period_end_local.date() - selected_period_start_local.date()).days
            + 1,
            1,
        )
        if admin_report_view
        else max(len(rows), 1)
    )
    average_tokens_per_day = current_totals["total_tokens"] // active_day_count
    total_rows = len(rows)
    page_rows = row_views[(page - 1) * page_size : page * page_size]
    lifetime_totals = repository.lifetime_report_totals(
        api_key_id=resolved_api_key_scope,
        instance_id=instance_id,
    )
    context = _common_context(request)
    context.update(
        {
            "mode": mode,
            "period": period_value,
            "selected_period_label": selected_period_label,
            "report_mode_title": report_mode_title,
            "report_mode_subtitle": report_mode_subtitle,
            "period_picker_label": period_picker_label,
            "period_input_type": period_input_type,
            "previous_period_value": previous_period_value,
            "next_period_value": next_period_value,
            "comparison_label": comparison_label,
            "period_is_current": bool(
                admin_report_view
                and selected_period_start_local.date() <= today <= full_period_end_local.date()
            ),
            "period_days": period_days,
            "calendar_leading_days": (
                selected_period_start_local.date().weekday()
                if admin_report_view and mode == "monthly"
                else 0
            ),
            "peak_day": peak_day,
            "active_user_count": len(user_pie_items),
            "average_tokens_per_request": average_tokens_per_request,
            "average_tokens_per_day": average_tokens_per_day,
            "cache_hit_ratio": cache_hit_ratio,
            "rows": page_rows,
            "current_totals": current_totals,
            "lifetime_totals": lifetime_totals,
            "active_period_label": active_period_label,
            "active_period_totals": active_period_totals,
            "previous_period_totals": previous_period_totals,
            "period_changes": period_changes,
            "user_pie_items": user_pie_items,
            "user_pie_gradient": user_pie_gradient,
            "user_pie_rotation": user_pie_rotation,
            "model_pie_items": model_pie_items,
            "model_pie_gradient": model_pie_gradient,
            "model_pie_rotation": model_pie_rotation,
            "report_total": total_rows,
            "total_pages": _total_pages(total_rows, page_size),
            "page": page,
            "page_size": page_size,
            "api_key_id": resolved_api_key_id,
            "start": resolved_start,
            "end": resolved_end,
            "start_input": _datetime_input(resolved_start, local_timezone),
            "end_input": _datetime_input(resolved_end, local_timezone),
            "summary_start_input": (
                selected_period_start_local.date().isoformat()
                if admin_report_view and mode == "summary"
                else ""
            ),
            "summary_end_input": (
                full_period_end_local.date().isoformat()
                if admin_report_view and mode == "summary"
                else ""
            ),
            "hourly_chart_start_input": (
                selected_period_start_local.strftime("%Y-%m-%dT%H:%M:%S")
                if admin_report_view
                else (local_now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
            ),
            "hourly_chart_end_input": (
                selected_period_end_local.strftime("%Y-%m-%dT%H:%M:%S")
                if admin_report_view
                else local_now.strftime("%Y-%m-%dT%H:%M:%S")
            ),
            "keys": repository.list_keys(
                local_timezone,
                now=datetime.now(timezone.utc),
                instance_id=instance_id,
                page=1,
                page_size=100,
            ).items if admin_report_view else [],
        }
    )
    return templates.TemplateResponse(
        request=request,
        name="admin_reports.html" if admin_report_view else "reports.html",
        context=context,
    )


@router.get("/conversation-inputs", response_class=HTMLResponse)
def conversation_inputs_page(
    request: Request,
    api_key_id: str | None = None,
    search: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
):
    _admin_hidden_only(request)
    resolved_api_key_id = _optional_positive_int(api_key_id, "api_key_id")
    local_timezone = ZoneInfo(request.app.state.settings.app_timezone)
    resolved_start = _optional_local_datetime(start, "start", local_timezone)
    resolved_end = _optional_local_datetime(
        end, "end", local_timezone, end_of_day=True
    )
    if resolved_start and resolved_end and resolved_start > resolved_end:
        resolved_start, resolved_end = resolved_end, resolved_start
    repository = request.app.state.repository
    user_keys = repository.conversation_input_user_choices()
    user_choices: list[dict[str, object]] = []
    grouped_choices: dict[tuple[str, str], dict[str, object]] = {}
    for key in user_keys:
        display_name = (key.display_name or "").strip()
        identity = (
            ("name", display_name.casefold())
            if display_name
            else ("key", str(key.id))
        )
        choice = grouped_choices.get(identity)
        if choice is None:
            choice = {
                "id": key.id,
                "display_name": display_name or None,
                "masked_key": key.masked_key,
                "key_ids": [key.id],
            }
            grouped_choices[identity] = choice
            user_choices.append(choice)
        else:
            choice["key_ids"].append(key.id)

    selected_user_id = resolved_api_key_id
    selected_key_scope = None
    if resolved_api_key_id is not None:
        selected_key_scope = repository.related_key_ids(resolved_api_key_id) or (
            resolved_api_key_id,
        )
        for choice in user_choices:
            if resolved_api_key_id in choice["key_ids"]:
                selected_user_id = int(choice["id"])
                selected_key_scope = tuple(int(item) for item in choice["key_ids"])
                break

    input_page, user_summaries, today_total = repository.list_user_inputs(
        local_timezone,
        api_key_id=selected_key_scope,
        search=search,
        start=resolved_start,
        end=resolved_end,
        page=page,
        page_size=page_size,
    )
    context = _common_context(request)
    context.update(
        {
            "input_page": input_page,
            "user_summaries": user_summaries,
            "today_total": today_total,
            "total_pages": _total_pages(input_page.total, input_page.page_size),
            "api_key_id": selected_user_id,
            "search": search or "",
            "start": resolved_start,
            "end": resolved_end,
            "start_input": _datetime_input(resolved_start, local_timezone),
            "end_input": _datetime_input(resolved_end, local_timezone),
            "page_size": page_size,
            "keys": user_choices,
        }
    )
    return templates.TemplateResponse(
        request=request, name="conversation_inputs.html", context=context
    )
