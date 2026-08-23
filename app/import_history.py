from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.config import get_settings
from app.db import create_engine_and_session, init_db
from app.models import AccountHealthCheck, ApiKey, HistoryImport, IngestError, UsageRecord


def _datetime(value) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _value(row: sqlite3.Row, name: str, default=None):
    return row[name] if name in row.keys() else default


def import_history(source_path: str, instance_id: str) -> int:
    source = Path(source_path).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)

    settings = get_settings()
    engine, session_factory = create_engine_and_session(settings)
    init_db(engine)

    source_connection = sqlite3.connect(
        f"file:{source.as_posix()}?mode=ro&immutable=1", uri=True
    )
    source_connection.row_factory = sqlite3.Row
    try:
        with session_factory.begin() as session:
            if session.get(HistoryImport, instance_id) is not None:
                return 0

            key_map: dict[int, int] = {}
            for row in source_connection.execute("SELECT * FROM api_keys"):
                key = session.scalar(
                    select(ApiKey).where(ApiKey.api_key == row["api_key"])
                )
                if key is None:
                    key = ApiKey(
                        api_key=row["api_key"],
                        display_name=_value(row, "display_name"),
                        monthly_quota=_value(row, "monthly_quota"),
                        first_seen_at=_datetime(row["first_seen_at"]),
                        last_seen_at=_datetime(row["last_seen_at"]),
                        created_at=_datetime(row["created_at"]),
                        updated_at=_datetime(row["updated_at"]),
                    )
                    session.add(key)
                    session.flush()
                else:
                    if not key.display_name and _value(row, "display_name"):
                        key.display_name = row["display_name"]
                    if key.monthly_quota is None and _value(row, "monthly_quota") is not None:
                        key.monthly_quota = row["monthly_quota"]
                    key.first_seen_at = min(
                        _datetime(key.first_seen_at), _datetime(row["first_seen_at"])
                    )
                    key.last_seen_at = max(
                        _datetime(key.last_seen_at), _datetime(row["last_seen_at"])
                    )
                key_map[int(row["id"])] = int(key.id)

            imported_records = 0
            for row in source_connection.execute("SELECT * FROM usage_records"):
                session.add(
                    UsageRecord(
                        instance_id=instance_id,
                        api_key_id=key_map[int(row["api_key_id"])],
                        request_id=_value(row, "request_id"),
                        model=_value(row, "model"),
                        account_source=_value(row, "account_source"),
                        auth_index=_value(row, "auth_index"),
                        primary_used_percent=_value(row, "primary_used_percent"),
                        secondary_used_percent=_value(row, "secondary_used_percent"),
                        primary_over_secondary_limit_percent=_value(
                            row, "primary_over_secondary_limit_percent"
                        ),
                        input_tokens=int(_value(row, "input_tokens", 0) or 0),
                        output_tokens=int(_value(row, "output_tokens", 0) or 0),
                        total_tokens=int(_value(row, "total_tokens", 0) or 0),
                        occurred_at=_datetime(row["occurred_at"]),
                        ingested_at=_datetime(row["ingested_at"]),
                        raw_json=row["raw_json"],
                    )
                )
                imported_records += 1

            for row in source_connection.execute("SELECT * FROM ingest_errors"):
                session.add(
                    IngestError(
                        instance_id=instance_id,
                        occurred_at=_datetime(row["occurred_at"]),
                        error_type=row["error_type"],
                        error_message=row["error_message"],
                        raw_payload=row["raw_payload"],
                    )
                )

            for row in source_connection.execute("SELECT * FROM account_health_checks"):
                session.add(
                    AccountHealthCheck(
                        instance_id=instance_id,
                        account_name=row["account_name"],
                        account_index=str(row["account_index"]),
                        source=_value(row, "source"),
                        status=row["status"],
                        latency_ms=_value(row, "latency_ms"),
                        success_count=int(_value(row, "success_count", 0) or 0),
                        failed_count=int(_value(row, "failed_count", 0) or 0),
                        error_message=_value(row, "error_message"),
                        checked_at=_datetime(row["checked_at"]),
                        raw_json=_value(row, "raw_json", "{}") or "{}",
                    )
                )

            session.add(
                HistoryImport(
                    instance_id=instance_id,
                    source_path=str(source),
                    source_records=imported_records,
                    imported_at=datetime.now(timezone.utc),
                )
            )
        return imported_records
    finally:
        source_connection.close()
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source_path")
    parser.add_argument("instance_id")
    args = parser.parse_args()
    count = import_history(args.source_path, args.instance_id)
    print(f"IMPORTED_USAGE_RECORDS={count}")


if __name__ == "__main__":
    main()
