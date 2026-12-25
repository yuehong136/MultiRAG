"""Valkey carries hints without content. Losing all of them only costs the time until the next scan."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, ResponseError

from common.app_config import RedisConfig

LOGGER = logging.getLogger(__name__)
# Only spreads the hints over the workers. Nothing is ever acknowledged or claimed again.
_GROUP = "workers"
_KEEP = 10_000
_BLOCK = 2_000


def streams(generation: str) -> dict[str, str]:
    """One pair for each ledger, so two of them can share a server without waking each other."""
    return {"ready": f"run:v2:{generation}:ready", "event": f"run:v2:{generation}:events"}


def client(config: RedisConfig, *, timeout: float = 1.0) -> Redis:
    """Every call ends in about ``timeout`` seconds, and the caller decides about another attempt."""
    host, _, port = config.host.rpartition(":")
    return Redis(
        host=host or config.host,
        port=int(port) if host else 6379,
        db=config.db,
        username=config.username or None,
        password=config.password or None,
        decode_responses=True,
        socket_connect_timeout=timeout,
        socket_timeout=timeout,
        retry=Retry(NoBackoff(), 0),
    )


async def publish(redis: Redis, generation: str, messages: Sequence[tuple[str, dict[str, str]]]) -> None:
    """All or an error. After an error some may have arrived, and all are sent again."""
    names = streams(generation)
    async with redis.pipeline(transaction=False) as pipe:
        for topic, fields in messages:
            entry: dict[Any, Any] = {**fields}
            pipe.xadd(names[topic], entry, maxlen=_KEEP, approximate=True)
        await pipe.execute()


def hints(config: RedisConfig, generation: str) -> Callable[[Callable[[], None], asyncio.Event], Coroutine[Any, Any, None]]:
    ready = streams(generation)["ready"]

    async def listen(wake: Callable[[], None], free: asyncio.Event) -> None:
        # Longer than the server blocks, or every quiet moment would look like a failure.
        redis = client(config, timeout=2 * _BLOCK / 1000)
        try:
            while True:
                await free.wait()
                try:
                    if await redis.xreadgroup(_GROUP, "worker", {ready: ">"}, count=1, block=_BLOCK, noack=True):
                        wake()
                except ResponseError as error:
                    if not str(error).startswith(("NOGROUP", "UNBLOCKED")):
                        LOGGER.warning("run_event=hints_refused error=%s", type(error).__name__)
                        await asyncio.sleep(5)
                    await _create(redis, ready)
                    # Whatever arrived before the group existed is found by a scan.
                    wake()
                except (RedisError, OSError) as error:
                    LOGGER.warning("run_event=hints_unavailable error=%s", type(error).__name__)
                    await asyncio.sleep(5)
        finally:
            await redis.aclose()

    return listen


def notices(config: RedisConfig, generation: str) -> Callable[[Callable[[str, int], None]], Coroutine[Any, Any, None]]:
    """Every reader sees every notice, unlike the hints for the workers."""
    name = streams(generation)["event"]

    async def listen(tell: Callable[[str, int], None]) -> None:
        redis = client(config, timeout=2 * _BLOCK / 1000)
        last = ""
        try:
            while True:
                try:
                    if not last:
                        newest = await redis.xrevrange(name, count=1)
                        last = str(newest[0][0]) if newest else "0-0"
                    for _, entries in await redis.xread({name: last}, count=500, block=_BLOCK) or []:
                        for last, fields in entries:
                            tell(fields["run_id"], int(fields["seq"]))
                except (RedisError, OSError, KeyError, ValueError) as error:
                    LOGGER.warning("run_event=notices_unavailable error=%s", type(error).__name__)
                    # Whatever is missed until then is found by a scan.
                    last = ""
                    await asyncio.sleep(5)
        finally:
            await redis.aclose()

    return listen


async def _create(redis: Redis, ready: str) -> None:
    try:
        await redis.xgroup_create(ready, _GROUP, id="$", mkstream=True)
    except (RedisError, OSError) as error:
        if not str(error).startswith("BUSYGROUP"):
            await asyncio.sleep(1)
