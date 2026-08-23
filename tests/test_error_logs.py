from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.error_logs import (
    ErrorLogReader,
    extract_error_log_summary,
    extract_error_message,
    mask_api_key,
)


def test_extract_error_message_from_response_json():
    content = 'Response Body\n{"error":{"message":"upstream failed\\ntry later","type":"server_error"}}'

    assert extract_error_message(content) == "upstream failed try later"


def test_extract_error_message_from_string_error():
    assert extract_error_message('{"error":"account unavailable"}') == "account unavailable"


def test_extract_error_log_summary_includes_masked_key_status_and_error_type():
    content = """=== REQUEST INFO ===
URL: /v1/responses
Method: POST
=== HEADERS ===
Authorization: Bearer demo-ImportantSecretValueCdlx
=== API RESPONSE ===
{"error":{"message":"context canceled","type":"invalid_request_error"}}
=== RESPONSE ===
Status: 499
{"error":{"message":"context canceled","type":"invalid_request_error"}}
"""

    summary = extract_error_log_summary(content)

    assert summary.method == "POST"
    assert summary.url == "/v1/responses"
    assert summary.api_key == "dem...Cdlx"
    assert summary.status == 499
    assert summary.error_type == "invalid_request_error"
    assert summary.message == "context canceled"


def test_mask_api_key_preserves_already_masked_values_and_hides_full_key():
    assert mask_api_key("dem...Cdlx") == "dem...Cdlx"
    assert mask_api_key("demo-ImportantSecretValueCdlx") == "dem...Cdlx"


def test_error_log_reader_lists_and_reads_entire_file(tmp_path):
    content = ('{"error":{"message":"brief failure"}}\n' + "line with no secret\n" * 150_000)
    (tmp_path / "error-v1-test.log").write_text(content, encoding="utf-8")
    (tmp_path / "main.log").write_text("main", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("ignored", encoding="utf-8")
    reader = ErrorLogReader(tmp_path)

    files = reader.list_files()

    assert {item.name for item in files} == {"error-v1-test.log"}
    assert next(item for item in files if item.name == "error-v1-test.log").category == "请求错误"
    assert next(item for item in files if item.name == "error-v1-test.log").message == "brief failure"
    assert reader.read_file("error-v1-test.log") == content


def test_error_log_reader_rejects_path_traversal(tmp_path):
    reader = ErrorLogReader(tmp_path)

    assert reader.read_file("../outside.log") is None
    assert reader.read_file("missing.log") is None


def test_error_log_reader_counts_files_for_local_date(tmp_path):
    path = tmp_path / "error-v1-today.log"
    path.write_text('{"error":"failure"}', encoding="utf-8")
    reader = ErrorLogReader(tmp_path)
    local_timezone = ZoneInfo("Asia/Shanghai")
    today = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).astimezone(local_timezone).date()

    assert reader.count_for_date(today, local_timezone) == 1
    assert reader.resolve_file(path.name) == path.resolve()
