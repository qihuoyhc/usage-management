from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles

from app.config import Settings, get_settings
from app.consumer import ConsumerGroup, UsageConsumer
from app.db import create_engine_and_session, init_db
from app.error_logs import ErrorLogReader
from app.health import (
    AccountHealthChecker,
    AccountHealthCheckerGroup,
)
from app.repository import UsageRepository
from app.routes.api import router as api_router
from app.routes.pages import router as pages_router


USAGE_DETAIL_RETENTION_DAYS = 7
USAGE_SUMMARY_INTERVAL_SECONDS = 300
USAGE_SUMMARY_BACKLOG_INTERVAL_SECONDS = 5
USAGE_SUMMARY_BATCH_SIZE = 5_000
ERROR_LOG_REFRESH_SECONDS = 5
logger = logging.getLogger(__name__)


async def run_daily_archive(
    repository: UsageRepository, timezone_name: str, stop_event: asyncio.Event
) -> None:
    timezone_ = ZoneInfo(timezone_name)
    while not stop_event.is_set():
        now = datetime.now(timezone.utc)
        local_now = now.astimezone(timezone_)
        next_run = (local_now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=(next_run - local_now).total_seconds()
            )
        except TimeoutError:
            await asyncio.to_thread(
                repository.archive_expired_usage_records,
                timezone_, now=datetime.now(timezone.utc),
                retention_days=USAGE_DETAIL_RETENTION_DAYS,
            )


async def run_usage_summary(
    repository: UsageRepository, timezone_name: str, stop_event: asyncio.Event
) -> None:
    """Incrementally aggregate raw records without periodic full-table scans."""
    timezone_ = ZoneInfo(timezone_name)
    while not stop_event.is_set():
        try:
            processed = await asyncio.to_thread(
                repository.aggregate_recent_usage,
                timezone_,
                now=datetime.now(timezone.utc),
                batch_size=USAGE_SUMMARY_BATCH_SIZE,
            )
        except Exception:
            # The next scheduled batch can safely retry from the persisted cursor.
            logger.exception("Incremental usage summary batch failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=30)
            except TimeoutError:
                continue
            break
        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=(
                    USAGE_SUMMARY_BACKLOG_INTERVAL_SECONDS
                    if processed >= USAGE_SUMMARY_BATCH_SIZE
                    else USAGE_SUMMARY_INTERVAL_SECONDS
                ),
            )
        except TimeoutError:
            continue


async def run_error_log_index(reader: ErrorLogReader, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(reader.refresh)
        except Exception:
            logger.exception("Error log index refresh failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=ERROR_LOG_REFRESH_SECONDS)
        except TimeoutError:
            continue


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        engine, session_factory = create_engine_and_session(resolved_settings)
        init_db(engine)
        repository = UsageRepository(session_factory)
        repository.load_model_price_overrides()
        repository.backfill_usage_account_metadata()
        repository.backfill_cached_input_tokens(
            ZoneInfo(resolved_settings.app_timezone)
        )
        repository.backfill_long_context_pricing(
            ZoneInfo(resolved_settings.app_timezone)
        )
        instances = resolved_settings.proxy_instances()
        consumers = {
            instance.id: UsageConsumer(
                resolved_settings, repository, instance=instance
            )
            for instance in instances
        }
        consumer = ConsumerGroup(consumers)
        health_instances = [
            instance for instance in instances if instance.id == "instance2"
        ]
        health_checker = AccountHealthCheckerGroup(
            repository,
            [
                AccountHealthChecker(
                    resolved_settings, repository, instance=instance
                )
                for instance in health_instances
            ],
        )
        error_log_reader = ErrorLogReader(resolved_settings.api_error_log_directory)
        await asyncio.to_thread(error_log_reader.refresh)
        stop_event = asyncio.Event()
        consumer_tasks = []
        archive_task = asyncio.create_task(
            run_daily_archive(repository, resolved_settings.app_timezone, stop_event),
            name="daily-usage-archive",
        )
        summary_task = asyncio.create_task(
            run_usage_summary(
                repository, resolved_settings.app_timezone, stop_event
            ),
            name="usage-summary-aggregation",
        )
        error_log_task = asyncio.create_task(
            run_error_log_index(error_log_reader, stop_event),
            name="error-log-index",
        )
        if resolved_settings.consumer_enabled:
            consumer_tasks = [
                asyncio.create_task(
                    instance_consumer.run(stop_event),
                    name=f"usage-consumer-{instance_id}",
                )
                for instance_id, instance_consumer in consumers.items()
            ]

        application.state.settings = resolved_settings
        application.state.engine = engine
        application.state.session_factory = session_factory
        application.state.repository = repository
        application.state.error_log_reader = error_log_reader
        application.state.consumer = consumer
        application.state.account_health_checker = health_checker
        application.state.consumer_stop_event = stop_event
        try:
            yield
        finally:
            stop_event.set()
            if consumer_tasks:
                await asyncio.gather(*consumer_tasks)
            await archive_task
            await summary_task
            await error_log_task
            engine.dispose()

    application = FastAPI(
        title="CLIProxyAPI 用量管理",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    application.add_middleware(
        SessionMiddleware,
        secret_key=resolved_settings.session_secret,
        session_cookie="cliproxy_usage_session",
        max_age=28800,
        same_site="lax",
        https_only=resolved_settings.cookie_secure,
    )
    application.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    static_path = Path(__file__).resolve().parent / "static"
    application.mount("/static", StaticFiles(directory=static_path), name="static")
    application.include_router(api_router)
    application.include_router(pages_router)

    @application.get("/healthz")
    def healthz(request: Request):
        try:
            with request.app.state.session_factory() as session:
                session.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse(
                {"status": "error", "database": "error"}, status_code=503
            )
        return {
            "status": "ok",
            "database": "ok",
            "consumer": asdict(request.app.state.consumer.snapshot()),
        }

    return application


app = create_app()
