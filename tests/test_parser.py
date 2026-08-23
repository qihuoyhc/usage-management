from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from app.parser import UsageParseError, parse_usage_message


RECEIVED_AT = datetime(2026, 7, 31, 4, 0, tzinfo=timezone.utc)


def test_parse_confirmed_payload():
    event = parse_usage_message(
        '{"api_key":"sk-a","model":"gpt-x","tokens":{"total_tokens":12}}',
        RECEIVED_AT,
    )

    assert event.api_key == "sk-a"
    assert event.model == "gpt-x"
    assert event.input_tokens == 0
    assert event.output_tokens == 0
    assert event.total_tokens == 12
    assert event.occurred_at == RECEIVED_AT
    assert event.ingested_at == RECEIVED_AT


def test_parse_token_aliases_and_calculate_total():
    payload = json.dumps(
        {
            "api_key": "sk-a",
            "tokens": {"prompt_tokens": 7, "completion_tokens": 5},
        }
    )

    event = parse_usage_message(payload, RECEIVED_AT)

    assert (event.input_tokens, event.output_tokens, event.total_tokens) == (7, 5, 12)


def test_parse_cached_input_tokens_from_direct_and_nested_shapes():
    direct = parse_usage_message(
        json.dumps(
            {
                "api_key": "sk-a",
                "tokens": {"input_tokens": 100, "cached_tokens": 80},
            }
        ),
        RECEIVED_AT,
    )
    nested = parse_usage_message(
        json.dumps(
            {
                "api_key": "sk-a",
                "tokens": {
                    "prompt_tokens": 100,
                    "prompt_tokens_details": {"cached_tokens": 75},
                },
            }
        ),
        RECEIVED_AT,
    )

    assert direct.cached_input_tokens == 80
    assert nested.cached_input_tokens == 75


def test_primary_token_fields_and_total_take_precedence():
    payload = json.dumps(
        {
            "api_key": "sk-a",
            "tokens": {"input_tokens": 4, "output_tokens": 3, "total_tokens": 20},
        }
    )

    event = parse_usage_message(payload, RECEIVED_AT)

    assert (event.input_tokens, event.output_tokens, event.total_tokens) == (4, 3, 20)


def test_missing_api_key_is_grouped_as_unknown():
    event = parse_usage_message('{"tokens":{"total_tokens":1}}', RECEIVED_AT)

    assert event.api_key == "unknown"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            '{"timestamp":"2026-07-31T12:34:56+08:00"}',
            datetime(2026, 7, 31, 4, 34, 56, tzinfo=timezone.utc),
        ),
        (
            '{"created_at":1785472496}',
            datetime.fromtimestamp(1785472496, tz=timezone.utc),
        ),
    ],
)
def test_parse_supported_timestamps(payload: str, expected: datetime):
    event = parse_usage_message(payload, RECEIVED_AT)

    assert event.occurred_at == expected


def test_request_id_is_preserved_and_raw_json_is_valid():
    event = parse_usage_message(
        '{"request_id":"req-1","api_key":"sk-a","tokens":{}}', RECEIVED_AT
    )

    assert event.request_id == "req-1"
    assert json.loads(event.raw_json)["request_id"] == "req-1"


def test_user_input_is_extracted_without_duplicating_it_in_raw_json():
    event = parse_usage_message(
        '{"request_id":"req-input","api_key":"sk-a","user_input":"hello","tokens":{}}',
        RECEIVED_AT,
    )

    assert event.user_input == "hello"
    assert "user_input" not in json.loads(event.raw_json)


def test_user_input_preserves_utf8_text():
    event = parse_usage_message(
        '{"request_id":"req-utf8","api_key":"sk-a","user_input":"请保留中文、标点和表情🙂","tokens":{}}',
        RECEIVED_AT,
    )

    assert event.user_input == "请保留中文、标点和表情🙂"


def test_parse_upstream_account_and_codex_usage_headers():
    event = parse_usage_message(
        json.dumps(
            {
                "api_key": "sk-a",
                "source": "codex",
                "auth_index": "2",
                "response_headers": {
                    "X-Codex-Primary-Used-Percent": ["35.5"],
                    "X-Codex-Secondary-Used-Percent": ["12%"],
                    "X-Codex-Primary-Over-Secondary-Limit-Percent": ["48.2"],
                    "X-Codex-Primary-Reset-At": ["1785476096"],
                    "X-Codex-Secondary-Reset-After-Seconds": ["3600"],
                    "X-Codex-Credits-Balance": ["12.5"],
                },
                "tokens": {"input_tokens": 7, "output_tokens": 5},
            }
        ),
        RECEIVED_AT,
    )

    assert event.account_source == "codex"
    assert event.auth_index == "2"
    assert event.primary_used_percent == 35.5
    assert event.secondary_used_percent == 12.0
    assert event.primary_over_secondary_limit_percent == 48.2
    assert event.primary_reset_at == datetime.fromtimestamp(1785476096, tz=timezone.utc)
    assert event.secondary_reset_at == RECEIVED_AT.replace(hour=5)
    assert event.credits_balance == 12.5


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ("not-json", "invalid_json"),
        ("[]", "invalid_payload"),
        ('{"tokens":[]}', "invalid_tokens"),
    ],
)
def test_reject_invalid_payload_shapes(payload: str, code: str):
    with pytest.raises(UsageParseError) as error:
        parse_usage_message(payload, RECEIVED_AT)

    assert error.value.code == code


@pytest.mark.parametrize("value", [-1, 1.5, "abc", True])
def test_reject_invalid_total_token(value):
    payload = json.dumps({"api_key": "sk-a", "tokens": {"total_tokens": value}})

    with pytest.raises(UsageParseError) as error:
        parse_usage_message(payload, RECEIVED_AT)

    assert error.value.code == "invalid_tokens"

