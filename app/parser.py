from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any


@dataclass(frozen=True, slots=True)
class UsageEvent:
    api_key: str
    request_id: str | None
    model: str | None
    input_tokens: int
    output_tokens: int
    total_tokens: int
    occurred_at: datetime
    ingested_at: datetime
    raw_json: str
    cached_input_tokens: int = 0
    account_source: str | None = None
    auth_index: int | None = None
    primary_used_percent: float | None = None
    secondary_used_percent: float | None = None
    primary_over_secondary_limit_percent: float | None = None
    primary_reset_at: datetime | None = None
    secondary_reset_at: datetime | None = None
    credits_balance: float | None = None
    user_input: str | None = None


class UsageParseError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _first_present(data: dict[str, Any], names: tuple[str, ...]) -> Any:
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return None


def _non_negative_int(value: Any, field_name: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UsageParseError(
            "invalid_tokens", f"{field_name} must be a non-negative integer"
        )
    return value


def extract_cached_input_tokens(data: dict[str, Any]) -> int:
    """Read cached input tokens from supported upstream Usage payload shapes."""
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        usage = data.get("usage")
        tokens = usage if isinstance(usage, dict) else {}

    direct = _first_present(
        tokens,
        (
            "cached_input_tokens",
            "cached_tokens",
            "cache_read_input_tokens",
        ),
    )
    if direct is not None:
        return _non_negative_int(direct, "cached_input_tokens")

    for details_name in (
        "input_tokens_details",
        "prompt_tokens_details",
        "input_token_details",
    ):
        details = tokens.get(details_name)
        if not isinstance(details, dict):
            continue
        nested = _first_present(
            details,
            (
                "cached_tokens",
                "cached_input_tokens",
                "cache_read_input_tokens",
            ),
        )
        if nested is not None:
            return _non_negative_int(nested, "cached_input_tokens")
    return 0


def _parse_timestamp(value: Any, fallback: datetime) -> datetime:
    if value is None:
        return _as_utc(fallback)
    if isinstance(value, bool):
        return _as_utc(fallback)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return _as_utc(fallback)
    if isinstance(value, str):
        candidate = value.strip()
        if candidate.endswith("Z"):
            candidate = f"{candidate[:-1]}+00:00"
        try:
            return _as_utc(datetime.fromisoformat(candidate))
        except ValueError:
            return _as_utc(fallback)
    return _as_utc(fallback)


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_percent(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (list, tuple)):
        for item in reversed(value):
            parsed = _optional_percent(item)
            if parsed is not None:
                return parsed
        return None
    try:
        number = float(str(value).strip().removesuffix("%"))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _header_value(headers: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in headers:
            return headers[name]
    return None


def _optional_datetime(value: Any) -> datetime | None:
    if isinstance(value, (list, tuple)):
        for item in reversed(value):
            parsed = _optional_datetime(item)
            if parsed is not None:
                return parsed
        return None
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.replace(".", "", 1).isdigit():
            timestamp = float(text)
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _reset_time(headers: dict[str, Any], occurred_at: datetime, *prefixes: str) -> datetime | None:
    for prefix in prefixes:
        direct = _optional_datetime(headers.get(f"{prefix}-reset-at"))
        if direct is not None:
            return direct
        seconds = _optional_percent(headers.get(f"{prefix}-reset-after-seconds"))
        if seconds is not None and seconds >= 0:
            return occurred_at + timedelta(seconds=seconds)
    return None


def extract_account_metadata(
    data: dict[str, Any], occurred_at: datetime | None = None
) -> tuple[
    str | None,
    str | None,
    float | None,
    float | None,
    float | None,
    datetime | None,
    datetime | None,
    float | None,
]:
    """Extract upstream account identity and Codex quota headers from Usage JSON."""
    raw_headers = data.get("response_headers")
    headers = (
        {str(key).lower(): value for key, value in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    occurred = occurred_at or datetime.now(timezone.utc)
    return (
        _optional_text(data.get("source")),
        _optional_text(data.get("auth_index")),
        _optional_percent(_header_value(
            headers,
            "x-codex-primary-used-percent",
            "x-codex-bengalfox-primary-used-percent",
        )),
        _optional_percent(_header_value(
            headers,
            "x-codex-secondary-used-percent",
            "x-codex-bengalfox-secondary-used-percent",
        )),
        _optional_percent(
            _header_value(
                headers,
                "x-codex-primary-over-secondary-limit-percent",
                "x-codex-bengalfox-primary-over-secondary-limit-percent",
            )
        ),
        _reset_time(
            headers,
            occurred,
            "x-codex-primary",
            "x-codex-bengalfox-primary",
        ),
        _reset_time(
            headers,
            occurred,
            "x-codex-secondary",
            "x-codex-bengalfox-secondary",
        ),
        _optional_percent(headers.get("x-codex-credits-balance")),
    )


def parse_usage_message(payload: str, received_at: datetime) -> UsageEvent:
    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, TypeError) as exc:
        raise UsageParseError("invalid_json", "payload is not valid JSON") from exc

    if not isinstance(data, dict):
        raise UsageParseError("invalid_payload", "payload must be a JSON object")

    tokens = data.get("tokens", {})
    if tokens is None:
        tokens = {}
    if not isinstance(tokens, dict):
        raise UsageParseError("invalid_tokens", "tokens must be a JSON object")

    input_tokens = _non_negative_int(
        _first_present(tokens, ("input_tokens", "prompt_tokens")), "input_tokens"
    )
    cached_input_tokens = min(extract_cached_input_tokens(data), input_tokens)
    output_tokens = _non_negative_int(
        _first_present(tokens, ("output_tokens", "completion_tokens")),
        "output_tokens",
    )
    raw_total = _first_present(tokens, ("total_tokens",))
    total_tokens = (
        _non_negative_int(raw_total, "total_tokens")
        if raw_total is not None
        else input_tokens + output_tokens
    )

    api_key = _optional_text(data.get("api_key")) or "unknown"
    occurred_at = _parse_timestamp(
        _first_present(data, ("timestamp", "created_at", "time")), received_at
    )
    ingested_at = _as_utc(received_at)
    (
        account_source,
        auth_index,
        primary_used_percent,
        secondary_used_percent,
        primary_over_secondary_limit_percent,
        primary_reset_at,
        secondary_reset_at,
        credits_balance,
    ) = extract_account_metadata(data, occurred_at)
    user_input = _optional_text(data.get("user_input"))
    if user_input is not None:
        user_input = user_input[:16384]
    stored_data = dict(data)
    stored_data.pop("user_input", None)

    return UsageEvent(
        api_key=api_key,
        request_id=_optional_text(_first_present(data, ("request_id", "id"))),
        model=_optional_text(data.get("model")),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        occurred_at=occurred_at,
        ingested_at=ingested_at,
        raw_json=json.dumps(stored_data, ensure_ascii=False, separators=(",", ":")),
        cached_input_tokens=cached_input_tokens,
        account_source=account_source,
        auth_index=auth_index,
        primary_used_percent=primary_used_percent,
        secondary_used_percent=secondary_used_percent,
        primary_over_secondary_limit_percent=primary_over_secondary_limit_percent,
        primary_reset_at=primary_reset_at,
        secondary_reset_at=secondary_reset_at,
        credits_balance=credits_balance,
        user_input=user_input,
    )

