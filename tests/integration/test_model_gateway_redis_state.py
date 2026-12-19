"""Shared limit counters and cooldowns against the local Redis.

Two limiters over one Redis stand in for two data plane processes. Every test
works under its own key prefix and removes it afterwards.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from api.db.db_models import GatewayDailyUsage, GatewayRequestLog
from api.model_gateway.app import create_app
from api.model_gateway.errors import GatewayError
from api.model_gateway.limits import NO_LIMITS, TOKENS, USD, Limits, Quota, QuotaSpent, QuotaUse, Subject
from api.model_gateway.redis_state import RedisCooldowns, RedisLimiter, shared_redis
from api.model_gateway.store import SqlGatewayStore
from common.app_config import ModelGatewayConfig, get_app_config
from tests.support.model_gateway import MANAGEMENT_PREFIX, QUIET, management, register_model
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import tenant


class Clock:
    def __init__(self) -> None:
        # Five seconds into a minute, in the middle of a month.
        self.now = datetime(2026, 11, 15, 10, 0, 5, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: int) -> None:
        self.now += timedelta(**delta)


class Usage:
    def __init__(self, used: int = 0, cost: int = 0) -> None:
        # Tokens, and what the calls cost in billionths of a dollar.
        self.used, self.cost = used, cost
        self.calls: list[tuple[str, datetime]] = []
        self.units: list[str] = []

    async def __call__(self, key_id: str, unit: str, since: datetime) -> int:
        self.calls.append((key_id, since))
        self.units.append(unit)
        return self.used if unit == TOKENS else self.cost


class Processes:
    """Limiters that share one Redis and one clock, as gateway processes share wall time."""

    def __init__(self, redis: Redis, prefix: str) -> None:
        self.redis, self.prefix, self.clock = redis, prefix, Clock()

    def limiter(self, usage: Usage | None = None, *, slot_ttl_seconds: float = 3660.0) -> RedisLimiter:
        return RedisLimiter(self.redis, usage, slot_ttl_seconds=slot_ttl_seconds, clock=self.clock, prefix=self.prefix)


@pytest.fixture
async def processes() -> AsyncIterator[Processes]:
    redis = shared_redis(get_app_config().redis)
    prefix = "model_gateway_test_" + uuid.uuid4().hex[:12]
    try:
        await redis.ping()
    except Exception as error:
        await redis.aclose()
        pytest.skip(f"Redis is not reachable: {error}")
    try:
        yield Processes(redis, prefix)
    finally:
        keys = [key async for key in redis.scan_iter(match=f"{prefix}:*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()


def key(limits: Limits = NO_LIMITS, quota: Quota | None = None, key_id: str = "key-1") -> Subject:
    return Subject("key", key_id, "this API key", limits, (quota,) if quota is not None else ())


def model(limits: Limits, model_id: str = "model-1") -> Subject:
    return Subject("model", model_id, "the model 'chat-default'", limits)


async def refused(limiter: RedisLimiter, request_id: str, subjects: list[Subject]) -> GatewayError:
    with pytest.raises(GatewayError) as raised:
        await limiter.admit(request_id, subjects)
    assert raised.value.status_code == 429
    return raised.value


async def test_two_processes_admit_image_batches_atomically(processes: Processes) -> None:
    first, second = processes.limiter(), processes.limiter()
    target = replace(key(Limits(ipm=5)), requested_images=3, quotas=(Quota(100, "day"), Quota(200, "week")))
    results = await asyncio.gather(first.admit("r1", [target]), second.admit("r2", [target]), return_exceptions=True)
    errors = [result for result in results if isinstance(result, GatewayError)]
    assert len(errors) == 1 and errors[0].error_type == "images"
    assert errors[0].headers["x-ratelimit-remaining-images"] == "2"
    # Replay the winning command. The server-generated request ID already holds its reservation.
    winner = "r2" if isinstance(results[0], GatewayError) else "r1"
    await second.admit(winner, [target])
    await first.admit("r3", [replace(target, requested_images=2)])
    assert (await refused(second, "r4", [replace(target, requested_images=1)])).error_type == "images"
    await first.admit("text", [replace(target, requested_images=0)])
    await second.admit("other", [replace(target, id="key-2")])
    processes.clock.advance(seconds=55)
    await first.admit("r5", [replace(target, requested_images=5)])


async def test_two_processes_share_one_request_window(processes: Processes) -> None:
    first, second = processes.limiter(), processes.limiter()
    subjects = [key(Limits(rpm=2))]
    await first.admit("r1", subjects)
    await second.admit("r2", subjects)

    error = await refused(first, "r3", subjects)

    assert (error.code, error.error_type) == ("rate_limit_exceeded", "requests")
    assert error.headers == {"retry-after": "55", "x-ratelimit-limit-requests": "2", "x-ratelimit-remaining-requests": "0"}
    await refused(second, "r4", subjects)
    processes.clock.advance(seconds=55)
    await second.admit("r5", subjects)


async def test_a_restarted_process_finds_the_window_as_it_left_it(processes: Processes) -> None:
    subjects = [key(Limits(rpm=1))]
    await processes.limiter().admit("r1", subjects)

    # A new limiter is what a restart amounts to.
    await refused(processes.limiter(), "r2", subjects)


async def test_tokens_are_settled_into_the_shared_window_after_the_call(processes: Processes) -> None:
    first, second = processes.limiter(), processes.limiter()
    subjects = [key(Limits(tpm=100))]
    await first.admit("r1", subjects)
    await first.settle("r1", subjects, 60)
    # 60 < 100: still admitted; this call takes the total past the limit and completes.
    await second.admit("r2", subjects)
    await second.settle("r2", subjects, 60)

    error = await refused(first, "r3", subjects)

    assert (error.code, error.error_type) == ("rate_limit_exceeded", "tokens")
    assert error.headers["x-ratelimit-limit-tokens"] == "100" and error.headers["retry-after"] == "55"
    processes.clock.advance(minutes=1)
    await first.admit("r4", subjects)


@pytest.mark.parametrize("tokens", [None, 0])
async def test_calls_with_unknown_usage_do_not_count(processes: Processes, tokens: int | None) -> None:
    limiter = processes.limiter()
    subjects = [key(Limits(tpm=1), Quota(1, "day"))]
    for request_id in ("r1", "r2", "r3"):
        await limiter.admit(request_id, subjects)
        await limiter.settle(request_id, subjects, tokens)


async def test_a_concurrency_slot_taken_in_one_process_is_given_back_in_another(processes: Processes) -> None:
    first, second = processes.limiter(), processes.limiter()
    subjects = [key(Limits(max_parallel=1))]
    await first.admit("r1", subjects)

    error = await refused(second, "r2", subjects)

    assert (error.code, error.headers) == ("concurrency_limit_exceeded", {"retry-after": "1"})
    await second.settle("r1", subjects, 10)
    await second.admit("r2", subjects)
    # Settling twice, or settling a request that was never admitted, frees nothing extra.
    await first.settle("r1", subjects, None)
    await first.settle("never-admitted", subjects, None)
    await refused(first, "r3", subjects)


async def test_an_admission_sent_twice_does_not_find_its_own_slot_taken(processes: Processes) -> None:
    # What a client does when the answer to its first command did not arrive in time: the request holds one slot.
    limiter = processes.limiter()
    subjects = [key(Limits(max_parallel=1))]
    await limiter.admit("r1", subjects)

    await limiter.admit("r1", subjects)

    await refused(limiter, "r2", subjects)
    await limiter.settle("r1", subjects, None)
    await limiter.admit("r2", subjects)


async def test_a_slot_whose_process_died_is_free_again_after_its_time(processes: Processes) -> None:
    limiter = processes.limiter(slot_ttl_seconds=120.0)
    subjects = [key(Limits(max_parallel=1))]
    await limiter.admit("abandoned", subjects)
    processes.clock.advance(seconds=119)
    await refused(limiter, "r2", subjects)

    processes.clock.advance(seconds=2)

    await limiter.admit("r3", subjects)


async def test_a_quota_is_seeded_once_and_counted_by_every_process(processes: Processes) -> None:
    usage = Usage(used=90)
    first, second = processes.limiter(usage), processes.limiter(usage)
    subjects = [key(quota=Quota(100, "day"))]
    # Each process is told where the quota stood before its call.
    assert [(use.used, use.resets_at) for use in await first.admit("r1", subjects)] == [(90, datetime(2026, 11, 16, tzinfo=UTC))]
    await first.settle("r1", subjects, 20)

    error = await refused(second, "r2", subjects)

    assert (error.code, error.error_type, error.headers) == ("insufficient_quota", "usage_limit_reached", {"x-should-retry": "false"})
    assert error.body()["error"]["resets_at"] == int(datetime(2026, 11, 16, tzinfo=UTC).timestamp())
    # The second process found the count in Redis and did not read the logs again.
    assert usage.calls == [("key-1", datetime(2026, 11, 15, tzinfo=UTC))]


async def test_a_budget_is_counted_in_money_by_every_process_apart_from_the_tokens_of_its_window(processes: Processes) -> None:
    # $2.50 of a budget of $3 is spent, and 90 of 1000 tokens.
    usage = Usage(used=90, cost=2_500_000_000)
    first, second = processes.limiter(usage), processes.limiter(usage)
    tokens, budget = Quota(1000, "day"), Quota(3_000_000_000, "day", USD)
    subjects = [Subject("key", "key-1", "this API key", NO_LIMITS, (tokens, budget))]
    assert [(use.quota.unit, use.used) for use in await first.admit("r1", subjects)] == [(TOKENS, 90), (USD, 2_500_000_000)]
    # A call nobody priced adds its tokens and no money; the next one costs $0.75.
    await first.settle("r1", subjects, 20, None)
    await second.admit("r2", subjects)
    await second.settle("r2", subjects, 20, 750_000_000)

    with pytest.raises(QuotaSpent) as spent:
        await first.admit("r3", subjects)

    assert "its quota of $3.00 for the current day" in spent.value.message
    assert [(use.quota.unit, use.used) for use in spent.value.uses] == [(TOKENS, 130), (USD, 3_250_000_000)]
    # Each count was read from the logs once, in its own unit.
    assert usage.units == [TOKENS, USD]


async def test_only_usd_counters_ignore_legacy_seeds(processes: Processes) -> None:
    start = int(processes.clock().replace(hour=0, minute=0, second=0).timestamp())
    prefix = f"{processes.prefix}:limit:key:key-1:quota"
    await processes.redis.set(f"{prefix}:usd:day:{start}", 999_999)
    await processes.redis.set(f"{prefix}:tokens:day:{start}", 100)
    usage = Usage(cost=1_000_000)
    subject = Subject("key", "key-1", "key", quotas=(Quota(200, "day"), Quota(1_000_000, "day", USD)))
    with pytest.raises(QuotaSpent) as spent:
        await processes.limiter(usage).admit("r1", [subject])
    assert [use.used for use in spent.value.uses] == [100, 1_000_000]
    assert usage.units == [USD]


@pytest.mark.parametrize("window", ["day", "5h"])
@pytest.mark.parametrize(
    "price,tokens,cost",
    [("0.0000004995", 1001, Decimal("0.0004999995")), ("0.0000005", 1000, Decimal("0.0005000000"))],
    ids=["half-nano", "exact"],
)
async def test_redis_and_postgres_charge_the_same_rounded_calls(
    processes: Processes, owned_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, window: str, price: str, tokens: int, cost: Decimal
) -> None:
    """A cold counter must refuse the same request as a warm one, including a half-nano tie."""
    owner = uuid.uuid4().hex
    settings = get_app_config().model_gateway
    monkeypatch.setattr(settings, "health_check_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "price_map_refresh_hours", 0.0)
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        model_id = register_model(db, owner, "Xinference", "embed-test", "embedding", "http://upstream.test/v1", "test-only")
        db.commit()
    with management(owned_engine, owner) as admin:
        priced = admin.patch(f"{MANAGEMENT_PREFIX}/catalog/models/{model_id}", json={"input_cost_per_token": price})
        assert priced.status_code == 200, priced.text
        budget = {"window": window, "unit": "usd", "limit": 0.001}
        issued = admin.post(f"{MANAGEMENT_PREFIX}/keys", json={"name": "budget", "allowed_model_ids": [model_id], "quotas": [budget]}).json()["data"]

    forwarded = 0

    def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal forwarded
        forwarded += 1
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}], "usage": {"prompt_tokens": tokens, "total_tokens": tokens}})

    engine = create_async_engine(owned_engine.url)
    store = SqlGatewayStore(async_sessionmaker(engine, expire_on_commit=False))

    async def call(prefix: str, attempts: int) -> list[int]:
        limiter = RedisLimiter(processes.redis, store.quota_used_since, slot_ttl_seconds=120.0, window_start=store.open_quota_window, prefix=f"{processes.prefix}:{prefix}")
        app = create_app(store=store, transport=httpx.MockTransport(upstream), config=ModelGatewayConfig(enabled=True, **QUIET), limiter=limiter)
        statuses = []
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
            for _ in range(attempts):
                response = await client.post("/v1/embeddings", headers={"Authorization": f"Bearer {issued['key']}"}, json={"model": "embed-test", "input": "sample"})
                if response.status_code == 429:
                    assert response.json()["error"]["code"] == "insufficient_quota"
                statuses.append(response.status_code)
        return statuses

    try:
        # Both prices debit 500000 nano-USD per call. Rounding the sum of two ties would admit one more request.
        assert await call("live", 3) == [200, 200, 429]
        assert await call("live", 1) == [429]
        with Session(owned_engine) as reader:
            assert reader.scalars(sa.select(GatewayRequestLog.cost).where(GatewayRequestLog.status_code == 200)).all() == [cost] * 2
            assert reader.scalar(sa.select(GatewayDailyUsage.spend)) == cost * 2
        assert await call("rebuilt", 1) == [429]
        assert forwarded == 2
        for prefix in ("live", "rebuilt"):
            keys = [key async for key in processes.redis.scan_iter(match=f"{processes.prefix}:{prefix}:*:quota:*")]
            assert len(keys) == 1 and int(await processes.redis.get(keys[0])) == 1_000_000
    finally:
        await engine.dispose()


async def test_a_large_spend_is_counted_to_the_last_billionth(processes: Processes) -> None:
    limiter = processes.limiter()
    # $900,000, of which one call costs $123,456.789012345: numbers Lua would round if it formatted them itself.
    budget = Quota(900_000_000_000_000, "month", USD)
    subjects = [key(quota=budget)]
    await limiter.admit("r1", subjects)
    await limiter.settle("r1", subjects, 5, 123_456_789_012_345)
    await limiter.admit("r2", subjects)
    await limiter.settle("r2", subjects, 5, 1)

    assert [use.used for use in await limiter.admit("r3", subjects)] == [123_456_789_012_346]


async def test_processes_share_a_five_hour_window_and_the_other_quotas_of_a_key(processes: Processes) -> None:
    opened: dict[str, datetime] = {}

    async def window_start(key_id: str, window: str, span: timedelta, now: datetime) -> datetime:
        # What the store does: the first process to ask opens the window, the others are told when.
        start = opened.get(window)
        if start is None or not start <= now < start + span:
            start = opened[window] = now
        return start

    first, second = (RedisLimiter(processes.redis, None, slot_ttl_seconds=3660.0, window_start=window_start, clock=processes.clock, prefix=processes.prefix) for _ in range(2))
    five_hours, week = Quota(100, "5h"), Quota(150, "week")
    subjects = [Subject("key", "key-1", "this API key", Limits(rpm=10), (five_hours, week))]
    await first.admit("r1", subjects)
    await first.settle("r1", subjects, 100)
    processes.clock.advance(hours=1)

    with pytest.raises(QuotaSpent) as spent:
        await second.admit("r2", subjects)

    # The window opened with the first process's call at 10:00:05; 2026-11-15 is a Sunday.
    assert "every 5 hours" in spent.value.message
    assert spent.value.uses == (QuotaUse(five_hours, 100, datetime(2026, 11, 15, 15, 0, 5, tzinfo=UTC)), QuotaUse(week, 100, datetime(2026, 11, 16, tzinfo=UTC)))
    # The refused call took none of the key's requests per minute: nine more are admitted in this minute.
    # Five hours on a new window opens with the next call, and the week's count goes on.
    processes.clock.advance(hours=4, minutes=1)
    assert [(use.quota.window, use.used) for use in await second.admit("r3", subjects)] == [("5h", 0), ("week", 100)]
    await second.settle("r3", subjects, 60)
    error = await refused(first, "r4", subjects)
    assert "for the current week" in error.message


async def test_a_quota_starts_again_in_the_next_period(processes: Processes) -> None:
    usage = Usage(used=100)
    limiter = processes.limiter(usage)
    subjects = [key(quota=Quota(100, "day"))]
    await refused(limiter, "r1", subjects)

    processes.clock.advance(days=1)
    usage.used = 0

    await limiter.admit("r2", subjects)
    assert usage.calls[-1] == ("key-1", datetime(2026, 11, 16, tzinfo=UTC))


async def test_a_refusal_consumes_nothing_from_the_other_subjects(processes: Processes) -> None:
    limiter = processes.limiter()
    limited_key, busy_model = key(Limits(rpm=2, max_parallel=5)), model(Limits(max_parallel=1))
    await limiter.admit("holder", [busy_model])
    for attempt in range(5):
        error = await refused(limiter, f"blocked-{attempt}", [limited_key, busy_model])
        assert "the model 'chat-default'" in error.message

    await limiter.settle("holder", [busy_model], None)

    # The key's two requests per minute are all still available.
    await limiter.admit("r1", [limited_key, busy_model])
    await limiter.settle("r1", [limited_key, busy_model], None)
    await limiter.admit("r2", [limited_key, busy_model])
    await limiter.settle("r2", [limited_key, busy_model], None)
    assert (await refused(limiter, "r3", [limited_key, busy_model])).error_type == "requests"


async def test_a_model_limit_is_shared_by_keys_while_key_limits_are_separate(processes: Processes) -> None:
    limiter = processes.limiter()
    shared = model(Limits(rpm=2))
    await limiter.admit("r1", [key(Limits(rpm=1), key_id="key-a"), shared])
    await limiter.admit("r2", [key(Limits(rpm=1), key_id="key-b"), shared])

    assert "this API key" in (await refused(limiter, "r3", [key(Limits(rpm=1), key_id="key-a"), shared])).message
    assert "the model" in (await refused(limiter, "r4", [key(Limits(rpm=1), key_id="key-c"), shared])).message


async def test_a_cooldown_marked_by_one_process_is_seen_by_the_others(processes: Processes) -> None:
    first = RedisCooldowns(processes.redis, prefix=processes.prefix)
    second = RedisCooldowns(processes.redis, prefix=processes.prefix)

    await first.mark("model-a", 5.0)
    await first.mark("model-off", 0.0)

    assert await second.resting(["model-a", "model-b", "model-off"]) == {"model-a"}
    assert await second.resting([]) == set()
    assert 0 < await processes.redis.ttl(f"{processes.prefix}:cooldown:model-a") <= 5
