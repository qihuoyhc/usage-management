from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import fakeredis.aioredis
import pytest

from app.consumer import UsageConsumer
from app.config import ProxyInstance


VALID_ONE = '{"api_key":"sk-a","tokens":{"total_tokens":10}}'
VALID_TWO = '{"api_key":"sk-b","tokens":{"total_tokens":20}}'


class SpyRepository:
    def __init__(self, on_record=None) -> None:
        self.events = []
        self.errors = []
        self.instance_ids = []
        self.on_record = on_record

    def record_event(self, event, *, instance_id="instance1") -> int:
        self.events.append(event)
        self.instance_ids.append(instance_id)
        if self.on_record:
            self.on_record()
        return len(self.events)

    def record_ingest_error(
        self,
        error_type: str,
        error_message: str,
        raw_payload: str,
        occurred_at,
        *,
        instance_id="instance1",
    ) -> int:
        self.errors.append(
            (error_type, error_message, raw_payload, occurred_at, instance_id)
        )
        return len(self.errors)


@pytest.fixture
def consumer_settings(required_settings):
    return required_settings.model_copy(
        update={"consumer_idle_seconds": 0.01, "cliproxy_queue": "queue"}
    )


@pytest.fixture
async def fake_redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.mark.asyncio
async def test_consume_available_drains_queue_in_order(
    fake_redis, consumer_settings
):
    repository = SpyRepository()
    await fake_redis.rpush("queue", VALID_ONE, VALID_TWO)
    consumer = UsageConsumer(
        consumer_settings, repository, redis_factory=lambda: fake_redis
    )

    consumed = await consumer.consume_available()

    assert consumed == 2
    assert [item.api_key for item in repository.events] == ["sk-a", "sk-b"]
    assert await fake_redis.llen("queue") == 0
    assert consumer.snapshot().status == "connected"


@pytest.mark.asyncio
async def test_channel_identity_can_be_mapped_to_consolidated_usage_identity(
    fake_redis, consumer_settings
):
    repository = SpyRepository()
    await fake_redis.rpush("usage", VALID_ONE)
    instance = ProxyInstance(
        id="instance1",
        name="示例实例",
        host="proxy.internal.example",
        port=8318,
        management_key="test-management-secret",
        queue="usage",
        usage_instance_id="instance2",
        management_base_url="http://proxy.internal.example:8318",
    )
    consumer = UsageConsumer(
        consumer_settings,
        repository,
        instance=instance,
        redis_factory=lambda: fake_redis,
    )

    assert await consumer.consume_available() == 1
    assert repository.instance_ids == ["instance2"]


@pytest.mark.asyncio
async def test_bad_message_is_recorded_and_next_message_continues(
    fake_redis, consumer_settings
):
    repository = SpyRepository()
    await fake_redis.rpush("queue", "not-json", VALID_ONE)
    consumer = UsageConsumer(
        consumer_settings, repository, redis_factory=lambda: fake_redis
    )

    assert await consumer.consume_available() == 2
    assert len(repository.errors) == 1
    assert repository.errors[0][0] == "invalid_json"
    assert len(repository.events) == 1


@pytest.mark.asyncio
async def test_empty_queue_returns_zero(fake_redis, consumer_settings):
    consumer = UsageConsumer(
        consumer_settings, SpyRepository(), redis_factory=lambda: fake_redis
    )

    assert await consumer.consume_available() == 0
    assert consumer.snapshot().last_success_at is not None


@pytest.mark.asyncio
async def test_run_retries_and_redacts_management_key(
    fake_redis, consumer_settings
):
    stop_event = asyncio.Event()
    repository = SpyRepository(on_record=stop_event.set)
    await fake_redis.rpush("queue", VALID_ONE)
    attempts = 0
    delays: list[float] = []

    def factory():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError(
                f"cannot connect using {consumer_settings.cliproxy_management_key}"
            )
        return fake_redis

    async def waiter(event: asyncio.Event, delay: float) -> None:
        delays.append(delay)

    consumer = UsageConsumer(
        consumer_settings, repository, redis_factory=factory, waiter=waiter
    )

    await asyncio.wait_for(consumer.run(stop_event), timeout=1)

    snapshot = consumer.snapshot()
    assert attempts == 2
    assert delays == [1.0]
    assert consumer_settings.cliproxy_management_key not in (snapshot.last_error or "")
    assert "***" in (snapshot.last_error or "")
    assert snapshot.status == "stopped"


@pytest.mark.asyncio
async def test_run_uses_capped_exponential_backoff(consumer_settings):
    stop_event = asyncio.Event()
    delays: list[float] = []

    def factory():
        raise ConnectionError("offline")

    async def waiter(event: asyncio.Event, delay: float) -> None:
        delays.append(delay)
        if len(delays) == 7:
            event.set()

    consumer = UsageConsumer(
        consumer_settings, SpyRepository(), redis_factory=factory, waiter=waiter
    )

    await asyncio.wait_for(consumer.run(stop_event), timeout=1)

    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_initial_snapshot_is_safe_and_empty(consumer_settings):
    consumer = UsageConsumer(consumer_settings, SpyRepository())

    snapshot = consumer.snapshot()

    assert snapshot.status == "starting"
    assert snapshot.consumed_messages == 0
    assert snapshot.last_success_at is None
    assert snapshot.last_error_at is None
    assert snapshot.last_error is None

