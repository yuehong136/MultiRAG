"""A separate process that sends committed notifications. Nothing in the API starts it.

A batch is claimed and committed before anything is sent, so no lock is held
while Valkey answers. A crash between sending and marking sends again. That is
allowed, because a hint cannot start a Run twice or change an event.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.run_models import RunEvent, RunOutbox
from api.run_platform.commands import Refused
from api.run_platform.execution import Sessions
from api.run_platform.ledger import authority, clock
from api.run_platform.stream import publish

LOGGER = logging.getLogger(__name__)
_BATCH = 100
# Another dispatcher sends the batch of a crashed one after this.
_CLAIM = timedelta(seconds=30)
_SLOWEST = timedelta(seconds=60)
_IDLE = 0.5


@dataclass(frozen=True, slots=True)
class Notice:
    event_id: str
    topic: str
    run_id: str
    seq: int
    created_at: datetime

    @property
    def key(self) -> tuple[str, str]:
        return self.event_id, self.topic

    @property
    def message(self) -> tuple[str, dict[str, str]]:
        return self.topic, {"event_id": self.event_id, "run_id": self.run_id, "seq": str(self.seq)}


async def claim(db: AsyncSession, generation: str, *, limit: int = _BATCH) -> list[Notice]:
    """Take due notifications that no other dispatcher holds, and hide them for a while."""
    await authority(db, generation, lock=True)
    due = (
        sa.select(RunOutbox.event_id, RunOutbox.topic, RunEvent.run_id, RunEvent.seq, RunEvent.created_at)
        .join(RunEvent, RunEvent.id == RunOutbox.event_id)
        .where(RunOutbox.published_at.is_(None), RunOutbox.next_at <= sa.func.clock_timestamp())
        .order_by(RunOutbox.next_at, RunOutbox.event_id)
        .limit(limit)
        .with_for_update(of=RunOutbox, skip_locked=True)
    )
    found = [Notice(*row._tuple()) for row in await db.execute(due)]
    if found:
        await db.execute(_these(found).values(next_at=await clock(db) + _CLAIM))
    return found


def _these(notices: Sequence[Notice]) -> sa.Update:
    keys = [notice.key for notice in notices]
    return sa.update(RunOutbox).where(sa.tuple_(RunOutbox.event_id, RunOutbox.topic).in_(keys), RunOutbox.published_at.is_(None)).execution_options(synchronize_session=False)


async def settle(db: AsyncSession, generation: str, notices: Sequence[Notice], *, sent: bool) -> None:
    """Mark what was sent, or wait as long again as each event has waited already."""
    await authority(db, generation, lock=True)
    now = await clock(db)
    if sent:
        await db.execute(_these(notices).values(published_at=now))
        return
    for notice in notices:
        delay = min(_SLOWEST, max(timedelta(seconds=1), now - notice.created_at))
        await db.execute(_these([notice]).values(next_at=now + delay))


async def dispatch(sessions: Sessions, redis: Redis, generation: str) -> tuple[int, bool]:
    """One batch. Returns its size and whether Valkey accepted it."""
    async with sessions() as db, db.begin():
        notices = await claim(db, generation)
    if not notices:
        return 0, True
    try:
        await publish(redis, generation, [notice.message for notice in notices])
        sent = True
    except (RedisError, OSError) as error:
        LOGGER.warning("run_event=publish_failed count=%d error=%s", len(notices), type(error).__name__)
        sent = False
    async with sessions() as db, db.begin():
        await settle(db, generation, notices, sent=sent)
    return len(notices), sent


async def backlog(db: AsyncSession, generation: str) -> timedelta:
    """The age of the oldest notification that was never sent."""
    await authority(db, generation, lock=False)
    oldest = await db.scalar(sa.select(sa.func.min(RunEvent.created_at)).join(RunOutbox, RunOutbox.event_id == RunEvent.id).where(RunOutbox.published_at.is_(None)))
    return await clock(db) - oldest if oldest else timedelta()


async def serve(sessions: Sessions, redis: Redis, generation: str, leaving: asyncio.Event) -> None:
    reported = time.monotonic()
    LOGGER.info("run_event=dispatcher_started")
    while not leaving.is_set():
        size, sent = 0, True
        try:
            size, sent = await dispatch(sessions, redis, generation)
            if time.monotonic() - reported > 60:
                reported = time.monotonic()
                async with sessions() as db, db.begin():
                    age = await backlog(db, generation)
                if age > _SLOWEST:
                    LOGGER.error("run_event=outbox_backlog oldest_seconds=%d", age.total_seconds())
        except (Refused, SQLAlchemyError, OSError) as error:
            LOGGER.warning("run_event=dispatch_failed error=%s", type(error).__name__)
            sent = False
        if size < _BATCH or not sent:
            pause = _IDLE if sent else 2.0
            try:
                await asyncio.wait_for(leaving.wait(), pause * random.uniform(0.8, 1.2))
            except TimeoutError:
                continue
