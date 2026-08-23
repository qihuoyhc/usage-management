from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Literal, Protocol

from redis.asyncio import Redis

from app.config import ProxyInstance, Settings
from app.parser import UsageParseError, parse_usage_message


class UsageRepositoryProtocol(Protocol):
    def record_event(self, event, *, instance_id: str = "instance1") -> int: ...

    def record_ingest_error(
        self,
        error_type: str,
        error_message: str,
        raw_payload: str,
        occurred_at: datetime,
        *,
        instance_id: str = "instance1",
    ) -> int: ...


@dataclass(frozen=True, slots=True)
class ConsumerSnapshot:
    status: Literal["starting", "connected", "degraded", "stopped"]
    consumed_messages: int
    last_success_at: datetime | None
    last_error_at: datetime | None
    last_error: str | None


@dataclass(frozen=True, slots=True)
class ConsumerGroupSnapshot:
    status: Literal["starting", "connected", "degraded", "stopped"]
    consumed_messages: int
    last_success_at: datetime | None
    last_error_at: datetime | None
    last_error: str | None
    instances: dict[str, ConsumerSnapshot]


class ConsumerGroup:
    def __init__(self, consumers: dict[str, UsageConsumer]) -> None:
        self.consumers = consumers

    def snapshot(self) -> ConsumerGroupSnapshot:
        snapshots = {
            instance_id: consumer.snapshot()
            for instance_id, consumer in self.consumers.items()
        }
        statuses = {snapshot.status for snapshot in snapshots.values()}
        if "degraded" in statuses:
            status = "degraded"
        elif statuses == {"connected"}:
            status = "connected"
        elif statuses == {"stopped"}:
            status = "stopped"
        else:
            status = "starting"
        success_times = [
            item.last_success_at for item in snapshots.values() if item.last_success_at
        ]
        error_times = [
            item.last_error_at for item in snapshots.values() if item.last_error_at
        ]
        errors = [
            f"{instance_id}: {item.last_error}"
            for instance_id, item in snapshots.items()
            if item.last_error
        ]
        return ConsumerGroupSnapshot(
            status=status,
            consumed_messages=sum(
                item.consumed_messages for item in snapshots.values()
            ),
            last_success_at=max(success_times) if success_times else None,
            last_error_at=max(error_times) if error_times else None,
            last_error="; ".join(errors) or None,
            instances=snapshots,
        )


async def _default_waiter(stop_event: asyncio.Event, delay: float) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
    except TimeoutError:
        return


class UsageConsumer:
    def __init__(
        self,
        settings: Settings,
        repository: UsageRepositoryProtocol,
        *,
        instance: ProxyInstance | None = None,
        redis_factory: Callable[[], Redis] | None = None,
        waiter: Callable[[asyncio.Event, float], Awaitable[None]] = _default_waiter,
    ) -> None:
        self.settings = settings
        self.instance = instance or settings.proxy_instances()[0]
        self.repository = repository
        self._redis_factory = redis_factory or self._create_redis
        self._waiter = waiter
        self._redis: Redis | None = None
        self._status: Literal["starting", "connected", "degraded", "stopped"] = (
            "starting"
        )
        self._consumed_messages = 0
        self._last_success_at: datetime | None = None
        self._last_error_at: datetime | None = None
        self._last_error: str | None = None

    def _create_redis(self) -> Redis:
        return Redis(
            host=self.instance.host,
            port=self.instance.port,
            password=self.instance.management_key,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
            health_check_interval=30,
        )

    def _client(self) -> Redis:
        if self._redis is None:
            self._redis = self._redis_factory()
        return self._redis

    def snapshot(self) -> ConsumerSnapshot:
        return ConsumerSnapshot(
            status=self._status,
            consumed_messages=self._consumed_messages,
            last_success_at=self._last_success_at,
            last_error_at=self._last_error_at,
            last_error=self._last_error,
        )

    def _safe_error(self, error: Exception) -> str:
        message = str(error) or error.__class__.__name__
        secret = self.instance.management_key
        if secret:
            message = message.replace(secret, "***")
        return message[:500]

    async def consume_available(self) -> int:
        client = self._client()
        consumed = 0
        while True:
            payload = await client.execute_command(
                "LPOP", self.instance.queue
            )
            if payload is None:
                break
            consumed += 1
            received_at = datetime.now(timezone.utc)
            try:
                event = parse_usage_message(payload, received_at)
            except UsageParseError as error:
                await asyncio.to_thread(
                    self.repository.record_ingest_error,
                    error.code,
                    str(error),
                    payload,
                    received_at,
                    instance_id=self.instance.usage_instance_id,
                )
            else:
                await asyncio.to_thread(
                    self.repository.record_event,
                    event,
                    instance_id=self.instance.usage_instance_id,
                )

        self._status = "connected"
        self._consumed_messages += consumed
        self._last_success_at = datetime.now(timezone.utc)
        return consumed

    async def _close_client(self) -> None:
        client, self._redis = self._redis, None
        if client is None:
            return
        close = getattr(client, "aclose", None)
        if close is not None:
            await close()
            return
        legacy_close = getattr(client, "close", None)
        if legacy_close is not None:
            result = legacy_close()
            if asyncio.iscoroutine(result):
                await result

    async def run(self, stop_event: asyncio.Event) -> None:
        backoff = 1.0
        try:
            while not stop_event.is_set():
                try:
                    consumed = await self.consume_available()
                    backoff = 1.0
                    if not stop_event.is_set() and consumed == 0:
                        await self._waiter(
                            stop_event, self.settings.consumer_idle_seconds
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self._status = "degraded"
                    self._last_error_at = datetime.now(timezone.utc)
                    self._last_error = self._safe_error(error)
                    await self._close_client()
                    if stop_event.is_set():
                        break
                    await self._waiter(stop_event, backoff)
                    backoff = min(backoff * 2, 30.0)
        finally:
            await self._close_client()
            self._status = "stopped"

