"""Limit counters and cooldowns shared by every data plane process, in Redis.

``RedisLimiter`` enforces the same limits as ``MemoryLimiter`` with the
same fixed one-minute windows, so two gateway processes count together and a
restart does not empty the windows. One Lua script checks every subject and
only then counts, as LiteLLM's v3 rate limiter does
(``litellm/proxy/hooks/parallel_request_limiter_v3.py``): a refusal changes
nothing, however many processes race.

The script works on rows of five counters. A subject is one row, and each
quota it holds beyond the first is a row of its own with nothing but that quota.

If Redis is unreachable, ordinary calls fall back to local counters. Only
requests needing a shared image reservation must wait for Redis.
"""

import logging
import math
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from api.model_gateway import errors
from api.model_gateway.limits import TOKENS, USD, MemoryLimiter, Quota, QuotaSpent, QuotaUse, Subject, UsageSince, Windows, WindowStart
from common.app_config import RedisConfig

logger = logging.getLogger(__name__)

KEY_PREFIX = "model_gateway"
_WINDOW_SECONDS = 60
# A window's counter outlives the window, so a late settlement still lands on it.
_WINDOW_TTL_SECONDS = 2 * _WINDOW_SECONDS
# A quota window is at most a month; the counter is dropped a day after any window ends.
_QUOTA_TTL_SECONDS = 32 * 86400
_UNSET = -1
# Admission waits for Redis on every limited request; a slow Redis must not become a slow gateway.
_CONNECT_TIMEOUT_SECONDS = 1.0
_OPERATION_TIMEOUT_SECONDS = 1.0


def shared_redis(config: RedisConfig, *, max_connections: int | None = None) -> Redis:
    """A client for the instance of the ``redis`` section; it connects on first use.

    By default it opens a connection for every command under way. With
    ``max_connections`` it keeps to that many and a command waits for a free
    one, for as long as a command may take; after that Redis counts as unavailable.
    """
    host, separator, port = config.host.rpartition(":")
    options: dict[str, Any] = {
        "host": (host if separator else config.host).removeprefix("[").removesuffix("]"),
        "port": int(port) if separator and port.isdigit() else 6379,
        "db": config.db,
        "username": config.username or None,
        "password": config.password or None,
        "decode_responses": True,
        "socket_connect_timeout": _CONNECT_TIMEOUT_SECONDS,
        "socket_timeout": _OPERATION_TIMEOUT_SECONDS,
    }
    if max_connections is None:
        return Redis(**options)
    return Redis.from_pool(BlockingConnectionPool(max_connections=max_connections, timeout=_OPERATION_TIMEOUT_SECONDS, **options))


# KEYS: five per row — requests, tokens, running, quota, images.
# ARGV: request id, now, slot expiry, window ttl, slot ttl; then rpm, tpm, parallel, quota, ipm (-1: none), image count per row.
# Returns the row that refused and why (-1 and '' when admitted), then every row's quota count as it stood.
_ADMIT = """
local rows = #KEYS / 5
local now = tonumber(ARGV[2])
local used = {}
for i = 0, rows - 1 do
    used[i + 1] = 0
    if tonumber(ARGV[9 + i * 6]) >= 0 then
        used[i + 1] = tonumber(redis.call('GET', KEYS[i * 5 + 4]) or '0')
    end
end
local function answer(row, reason)
    local result = {row, reason}
    for i = 1, rows do
        result[i + 2] = used[i]
    end
    return result
end
for i = 0, rows - 1 do
    local rpm, tpm = tonumber(ARGV[6 + i * 6]), tonumber(ARGV[7 + i * 6])
    local parallel, quota = tonumber(ARGV[8 + i * 6]), tonumber(ARGV[9 + i * 6])
    if quota >= 0 and used[i + 1] >= quota then
        return answer(i, 'quota')
    end
    if tpm >= 0 and tonumber(redis.call('GET', KEYS[i * 5 + 2]) or '0') >= tpm then
        return answer(i, 'tokens')
    end
    if rpm >= 0 and tonumber(redis.call('GET', KEYS[i * 5 + 1]) or '0') >= rpm then
        return answer(i, 'requests')
    end
    local ipm, images = tonumber(ARGV[10 + i * 6]), tonumber(ARGV[11 + i * 6])
    if ipm >= 0 and images > 0 then
        local key = KEYS[i * 5 + 5]
        -- A retry of the same Redis command already owns its reservation.
        if redis.call('HEXISTS', key, ARGV[1]) == 0 then
            local remaining = ipm - tonumber(redis.call('HGET', key, 'total') or '0')
            if images > remaining then
                return answer(i, 'images:' .. math.max(remaining, 0))
            end
        end
    end
    if parallel >= 0 then
        -- Slots of requests whose process died are given back once they expire.
        redis.call('ZREMRANGEBYSCORE', KEYS[i * 5 + 3], '-inf', now)
        local held = redis.call('ZCARD', KEYS[i * 5 + 3])
        -- The client sends a command again when its answer did not arrive in time: the slot this very request
        -- took the first time is its own, not somebody else's.
        if redis.call('ZSCORE', KEYS[i * 5 + 3], ARGV[1]) then
            held = held - 1
        end
        if held >= parallel then
            return answer(i, 'parallel')
        end
    end
end
for i = 0, rows - 1 do
    if tonumber(ARGV[6 + i * 6]) >= 0 then
        redis.call('INCR', KEYS[i * 5 + 1])
        redis.call('EXPIRE', KEYS[i * 5 + 1], tonumber(ARGV[4]))
    end
    if tonumber(ARGV[10 + i * 6]) >= 0 and tonumber(ARGV[11 + i * 6]) > 0 then
        local key = KEYS[i * 5 + 5]
        if redis.call('HSETNX', key, ARGV[1], '1') == 1 then
            redis.call('HINCRBY', key, 'total', ARGV[11 + i * 6])
            redis.call('EXPIRE', key, tonumber(ARGV[4]))
        end
    end
    if tonumber(ARGV[8 + i * 6]) >= 0 then
        redis.call('ZADD', KEYS[i * 5 + 3], tonumber(ARGV[3]), ARGV[1])
        redis.call('EXPIRE', KEYS[i * 5 + 3], tonumber(ARGV[5]))
    end
end
return answer(-1, '')
"""

# KEYS: three per row — tokens, running, quota.
# ARGV: request id, tokens, window ttl; then two per row — counts tokens per minute (1/0), and what the call adds to
# the row's quota in that quota's unit (0: nothing). The amount is handed on as the text it came as: a budget is
# counted in billionths of a dollar, and a number that size would not survive Lua's own formatting.
_SETTLE = """
local tokens = tonumber(ARGV[2])
for i = 0, #KEYS / 3 - 1 do
    redis.call('ZREM', KEYS[i * 3 + 2], ARGV[1])
    if tokens > 0 and ARGV[4 + i * 2] == '1' then
        redis.call('INCRBY', KEYS[i * 3 + 1], ARGV[2])
        redis.call('EXPIRE', KEYS[i * 3 + 1], tonumber(ARGV[3]))
    end
    -- A window nobody seeded picks this call up from the logs later.
    if tonumber(ARGV[5 + i * 2]) > 0 and redis.call('EXISTS', KEYS[i * 3 + 3]) == 1 then
        redis.call('INCRBY', KEYS[i * 3 + 3], ARGV[5 + i * 2])
    end
end
return 1
"""


@runtime_checkable
class RedisClient(Protocol):
    """The part of ``redis.asyncio.Redis`` the gateway uses."""

    def register_script(self, script: str) -> Any: ...

    def get(self, name: str) -> Awaitable[Any]: ...

    def set(self, name: str, value: Any, *, ex: int | None = None, nx: bool = False) -> Awaitable[Any]: ...

    def mget(self, keys: Sequence[str]) -> Awaitable[list[Any]]: ...


# Anything a broken connection raises; a script error is a RedisError too.
_UNAVAILABLE = (RedisError, OSError, TimeoutError)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _limit(value: int | None) -> int:
    return value if value is not None else _UNSET


# One row of the scripts: a subject with the quota counted on it, and that quota's window when this process knows it.
_Row = tuple[Subject, Quota | None, datetime | None, datetime | None]


class RedisLimiter:
    """``Limiter`` whose counters live in Redis, with in-process counters as a fallback."""

    def __init__(
        self,
        client: RedisClient,
        usage_since: UsageSince | None = None,
        *,
        slot_ttl_seconds: float,
        window_start: WindowStart | None = None,
        clock: Callable[[], datetime] = _utc_now,
        prefix: str = KEY_PREFIX,
    ) -> None:
        self._client = client
        self._usage_since = usage_since
        self._windows = Windows(window_start)
        self._clock = clock
        self._prefix = f"{prefix}:limit"
        self._slot_ttl = max(math.ceil(slot_ttl_seconds), _WINDOW_SECONDS)
        self._admit: Any = client.register_script(_ADMIT)
        self._settle: Any = client.register_script(_SETTLE)
        self._fallback = MemoryLimiter(usage_since, window_start=window_start, clock=clock)
        # Requests admitted by the fallback are settled there.
        self._local: set[str] = set()
        self._degraded = False

    async def admit(self, request_id: str, subjects: Sequence[Subject]) -> Sequence[QuotaUse]:
        now = self._clock()
        try:
            refusal, uses = await self._admit_shared(request_id, subjects, now)
        except _UNAVAILABLE:
            self._note_unavailable()
            if any(subject.requested_images and subject.limits.ipm is not None for subject in subjects):
                raise errors.GatewayError(503, "The shared image limit is temporarily unavailable.", error_type="server_error", code="image_limit_unavailable", headers={"retry-after": "1"}) from None
            counted_here = await self._fallback.admit(request_id, subjects)
            self._local.add(request_id)
            return counted_here
        self._note_available()
        if refusal is not None:
            raise refusal
        return uses

    async def settle(self, request_id: str, subjects: Sequence[Subject], tokens: int | None, cost: int | None = None) -> None:
        if request_id in self._local:
            self._local.discard(request_id)
            await self._fallback.settle(request_id, subjects, tokens, cost)
            return
        now = self._clock()
        minute = int(now.timestamp()) // _WINDOW_SECONDS
        keys: list[str] = []
        counted: list[int] = []
        for subject in subjects:
            for position, quota in enumerate(subject.quotas or (None,)):
                # Nothing is opened here: a window that closed while the call ran gets this call from the logs.
                window = self._windows.current(subject.id, quota, now) if quota is not None else None
                keys += [self._key(subject, "tokens", minute), self._key(subject, "running"), self._quota_key(subject, quota, window[0] if window is not None else None)]
                added = (tokens if quota.unit == TOKENS else cost) if quota is not None and window is not None else None
                counted += [1 if position == 0 and subject.limits.tpm is not None else 0, added or 0]
        try:
            await self._settle(keys=keys, args=[request_id, tokens or 0, _WINDOW_TTL_SECONDS, *counted])
        except _UNAVAILABLE:
            # The slot expires on its own; the tokens of this call are lost to the minute window only.
            self._note_unavailable()

    async def _admit_shared(self, request_id: str, subjects: Sequence[Subject], now: datetime) -> tuple[errors.GatewayError | None, list[QuotaUse]]:
        rows: list[_Row] = []
        for subject in subjects:
            for quota in subject.quotas or (None,):
                start, end = await self._windows.of(subject.id, quota, now) if quota is not None else (None, None)
                if quota is not None and start is not None:
                    await self._seed_quota(subject, quota, start)
                rows.append((subject, quota, start, end))
        seconds = int(now.timestamp())
        minute, retry_after = seconds // _WINDOW_SECONDS, _WINDOW_SECONDS - seconds % _WINDOW_SECONDS
        keys: list[str] = []
        limits: list[int] = []
        first: set[int] = set()
        for subject, quota, start, _end in rows:
            # The rates and the slots of a subject are counted once, on its first row.
            leads = id(subject) not in first
            first.add(id(subject))
            keys += [
                self._key(subject, "requests", minute),
                self._key(subject, "tokens", minute),
                self._key(subject, "running"),
                self._quota_key(subject, quota, start),
                self._key(subject, "images", minute),
            ]
            limits += [
                _limit(subject.limits.rpm) if leads else _UNSET,
                _limit(subject.limits.tpm) if leads else _UNSET,
                _limit(subject.limits.max_parallel) if leads else _UNSET,
                quota.limit if quota is not None else _UNSET,
                _limit(subject.limits.ipm) if leads else _UNSET,
                subject.requested_images if leads else 0,
            ]
        index, reason, *counts = await self._admit(keys=keys, args=[request_id, seconds, seconds + self._slot_ttl, _WINDOW_TTL_SECONDS, self._slot_ttl, *limits])
        index, reason = int(index), reason.decode() if isinstance(reason, bytes) else str(reason)
        uses = [QuotaUse(quota, int(used), end) for (_subject, quota, _start, end), used in zip(rows, counts, strict=True) if quota is not None and end is not None]
        if index < 0:
            return None, uses
        subject, quota, _start, end = rows[index]
        if reason == "quota":
            assert quota is not None and end is not None
            return QuotaSpent(QuotaUse(quota, int(counts[index]), end), uses, now), uses
        if reason == "tokens":
            assert subject.limits.tpm is not None
            return errors.rate_limit_exceeded(subject.label, "tokens", subject.limits.tpm, retry_after), uses
        if reason.startswith("images:"):
            assert subject.limits.ipm is not None
            return errors.rate_limit_exceeded(subject.label, "images", subject.limits.ipm, retry_after, remaining=int(reason.split(":")[1])), uses
        if reason == "requests":
            assert subject.limits.rpm is not None
            return errors.rate_limit_exceeded(subject.label, "requests", subject.limits.rpm, retry_after), uses
        assert subject.limits.max_parallel is not None
        return errors.concurrency_limit_exceeded(subject.label, subject.limits.max_parallel), uses

    async def _seed_quota(self, subject: Subject, quota: Quota, start: datetime) -> None:
        key = self._quota_key(subject, quota, start)
        if await self._client.get(key) is not None:
            return
        used = await self._usage_since(subject.id, quota.unit, start) if self._usage_since is not None else 0
        # Another process may have seeded it meanwhile; its count already includes later calls.
        await self._client.set(key, used, ex=_QUOTA_TTL_SECONDS, nx=True)

    def _key(self, subject: Subject, counter: str, minute: int | None = None) -> str:
        base = f"{self._prefix}:{subject.kind}:{subject.id}:{counter}"
        return base if minute is None else f"{base}:{minute}"

    def _quota_key(self, subject: Subject, quota: Quota | None, start: datetime | None) -> str:
        """The counter of one window of one quota; a row without a quota names a key nothing touches."""
        unit, window, opened = (quota.unit, quota.window, int(start.timestamp())) if quota is not None and start is not None else ("none", "none", 0)
        # Older USD counters may have been seeded by rounding a window total.
        # Rebuild only those counters from the per-call ledger on first use.
        suffix = ":v2" if unit == USD else ""
        return f"{self._prefix}:{subject.kind}:{subject.id}:quota:{unit}:{window}:{opened}{suffix}"

    def _note_unavailable(self) -> None:
        if not self._degraded:
            self._degraded = True
            logger.warning("model gateway: Redis is unavailable; limits are counted in this process until it answers again", exc_info=True)

    def _note_available(self) -> None:
        if self._degraded:
            self._degraded = False
            logger.warning("model gateway: Redis answers again; limits are shared between processes")


class RedisCooldowns:
    """Tells every data plane process which deployments are resting.

    Only the cooldown itself is shared. Each process still decides from its own
    recent calls when a deployment should rest, as each LiteLLM instance does.
    """

    def __init__(self, client: RedisClient, *, prefix: str = KEY_PREFIX) -> None:
        self._client = client
        self._prefix = f"{prefix}:cooldown"

    async def mark(self, model_id: str, seconds: float) -> None:
        """Rest a deployment everywhere for ``seconds``."""
        if seconds <= 0:
            return
        try:
            await self._client.set(f"{self._prefix}:{model_id}", "1", ex=max(math.ceil(seconds), 1))
        except _UNAVAILABLE:
            logger.debug("model gateway: could not share a cooldown", exc_info=True)

    async def resting(self, model_ids: Sequence[str]) -> set[str]:
        """Which of these deployments another process (or this one) put to rest."""
        if not model_ids:
            return set()
        try:
            values = await self._client.mget([f"{self._prefix}:{model_id}" for model_id in model_ids])
        except _UNAVAILABLE:
            return set()
        return {model_id for model_id, value in zip(model_ids, values, strict=True) if value is not None}


class RedisAffinity:
    """Tells every data plane process which deployment a conversation stays with (``affinity.SharedAffinity``).

    Losing it costs a cold prompt cache at worst, so a Redis that does not
    answer is passed over without a word to the caller.
    """

    def __init__(self, client: RedisClient, *, prefix: str = KEY_PREFIX) -> None:
        self._client = client
        self._prefix = f"{prefix}:affinity"

    async def get(self, key: str) -> str | None:
        try:
            value = await self._client.get(f"{self._prefix}:{key}")
        except _UNAVAILABLE:
            return None
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        return value if isinstance(value, str) and value else None

    async def put(self, key: str, model_id: str, seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            await self._client.set(f"{self._prefix}:{key}", model_id, ex=max(math.ceil(seconds), 1))
        except _UNAVAILABLE:
            logger.debug("model gateway: could not share a conversation's deployment", exc_info=True)
