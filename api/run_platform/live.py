"""Follow one Run over HTTP. PostgreSQL alone knows what has happened, and Valkey only makes it quicker.

Each process has one subscription and one short query for everybody who is
connected. A quiet stream holds no connection to the database. Closing a
stream never touches its Run.
"""

from __future__ import annotations

import asyncio
import logging
import random
import signal
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from api.db.run_models import Run
from api.run_platform.access import Access
from api.run_platform.canvas import existing
from api.run_platform.commands import Refused
from api.run_platform.execution import Sessions
from api.run_platform.ledger import authority
from api.run_platform.reading import following, require_cursor
from api.run_platform.schemas import RunEventEnvelope
from api.run_platform.stream import notices
from api.run_platform.views import EventPage
from common.app_config import RedisConfig

LOGGER = logging.getLogger(__name__)
_PAGE = 200
# Reading takes milliseconds, so a few connections serve everybody and leave the rest to the other routes.
_READERS = 4
_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Accel-Buffering": "no",
}

Authenticated = Callable[[AsyncSession], Awaitable[Access]]


@dataclass(frozen=True, slots=True)
class Tempo:
    """Seconds, and how many may be connected."""

    scan: float = 5.0
    beat: float = 15.0
    # A lost permission ends a stream after this at the latest.
    check: float = 30.0
    # A client then continues with its cursor, perhaps on a newer process.
    life: float = 600.0
    # Neither a client nor the database may hold a stream longer than this.
    patience: float = 10.0
    each: int = 4
    total: int = 500


@dataclass(eq=False, slots=True)
class _Watch:
    run_id: str
    person: str
    cursor: int
    news: asyncio.Event = field(default_factory=asyncio.Event)
    over: bool = False

    def tell(self, seq: int) -> None:
        if seq > self.cursor:
            self.news.set()

    def end(self) -> None:
        self.over = True
        self.news.set()


def _stopping() -> bool:
    """uvicorn waits for open responses, but tells nobody. Its signal handler knows, as in sse-starlette."""
    server = getattr(signal.getsignal(signal.SIGTERM), "__self__", None)
    return bool(getattr(server, "should_exit", False))


def _early(seconds: float) -> float:
    """Never later than promised, and not everybody at once."""
    return seconds * random.uniform(0.8, 1)


class Live:
    """Everybody who follows a Run in this process. It is idle while nobody does."""

    def __init__(self, sessions: Sessions, redis: RedisConfig, generation: str, tempo: Tempo | None = None) -> None:
        self.tempo = tempo or Tempo()
        self._sessions = sessions
        self._generation = generation
        self._notices = notices(redis, generation)
        self._readers = asyncio.Semaphore(_READERS)
        self._watches: dict[str, set[_Watch]] = {}
        self._people: Counter[str] = Counter()
        self._work: asyncio.Task[None] | None = None

    async def open(self, run_id: str, after: int, authenticated: Authenticated) -> Response:
        """Raise ``Refused`` before anything is sent, or return the stream."""
        if self._people.total() >= self.tempo.total:
            raise Refused(429, "RUN_CAPACITY_EXCEEDED")
        person = await self.check(run_id, after, authenticated)
        # From here on without a pause, so that the count is right.
        if self._people.total() >= self.tempo.total or self._people[person] >= self.tempo.each:
            raise Refused(429, "RUN_CAPACITY_EXCEEDED")
        watch = _Watch(run_id, person, after)
        # Enter first and read afterwards. Whatever is committed in between is then told or read.
        watch.news.set()
        self._watches.setdefault(run_id, set()).add(watch)
        self._people[person] += 1
        if self._work is None:
            self._work = asyncio.create_task(self._tend())
        return _Stream(self, watch, authenticated)

    def leave(self, watch: _Watch) -> None:
        self._watches[watch.run_id].discard(watch)
        if not self._watches[watch.run_id]:
            del self._watches[watch.run_id]
        self._people[watch.person] -= 1
        if not self._people[watch.person]:
            del self._people[watch.person]
        if not self._watches and self._work is not None:
            self._work.cancel()
            self._work = None

    async def _reading(self, use: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
        async with asyncio.timeout(self.tempo.patience), self._readers, self._sessions() as db:
            await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            return await use(db)

    async def check(self, run_id: str, after: int, authenticated: Authenticated) -> str:
        """Everything that the first request had to pass."""

        async def use(db: AsyncSession) -> str:
            access = await authenticated(db)
            await authority(db, self._generation, lock=False)
            run, _ = await existing(db, access, run_id, "read", lock=False)
            require_cursor(run, after)
            return access.actor_ref

        person: str = await self._reading(use)
        return person

    async def read(self, run_id: str, after: int) -> EventPage:
        async def use(db: AsyncSession) -> EventPage:
            run = await db.get_one(Run, run_id)
            return await following(db, run, after, _PAGE)

        page: EventPage = await self._reading(use)
        return page

    async def _tend(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self._notices(self._tell))
            group.create_task(self._scan())

    def _tell(self, run_id: str, seq: int) -> None:
        for watch in self._watches.get(run_id, ()):
            watch.tell(seq)

    async def _scan(self) -> None:
        loop = asyncio.get_running_loop()
        due = loop.time() + self.tempo.scan
        while True:
            await asyncio.sleep(min(1, self.tempo.scan))
            if _stopping():
                for watches in self._watches.values():
                    for watch in watches:
                        watch.end()
            if loop.time() < due:
                continue
            due = loop.time() + self.tempo.scan
            query = sa.select(Run.id, Run.last_seq).where(Run.id.in_(list(self._watches)))
            try:
                async with asyncio.timeout(self.tempo.patience), self._sessions() as db:
                    found = [row._tuple() for row in await db.execute(query)]
            except (SQLAlchemyError, OSError) as error:
                LOGGER.warning("run_event=live_scan_failed error=%s", type(error).__name__)
                continue
            for run_id, seq in found:
                self._tell(run_id, seq)


class _Stream(Response):
    """Ends after the last event, when the permission is gone, and now and then. The client asks again with its cursor."""

    media_type = "text/event-stream"

    def __init__(self, live: Live, watch: _Watch, authenticated: Authenticated) -> None:
        super().__init__(headers=_HEADERS)
        del self.headers["content-length"]
        self._live = live
        self._watch = watch
        self._authenticated = authenticated

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        gone = asyncio.create_task(self._leaving(receive))
        try:
            await self._put(send, {"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            try:
                # Some proxies keep the headers back until there is a body.
                await self._say(send, ": listening\n\n")
                await self._follow(send)
            except (Refused, SQLAlchemyError, OSError) as error:
                # A timeout is an OSError too. The reason stays here, because the next request gets the answer.
                LOGGER.info("run_event=live_closed error=%s", type(error).__name__)
            await self._put(send, {"type": "http.response.body", "body": b"", "more_body": False})
        except TimeoutError:
            LOGGER.info("run_event=live_too_slow")
        finally:
            gone.cancel()
            self._live.leave(self._watch)

    async def _leaving(self, receive: Receive) -> None:
        while (await receive())["type"] != "http.disconnect":
            pass
        self._watch.end()

    async def _put(self, send: Send, message: dict[str, Any]) -> None:
        async with asyncio.timeout(self._live.tempo.patience):
            await send(message)

    async def _say(self, send: Send, text: str) -> None:
        await self._put(send, {"type": "http.response.body", "body": text.encode(), "more_body": True})

    async def _follow(self, send: Send) -> None:
        watch, tempo, now = self._watch, self._live.tempo, asyncio.get_running_loop().time
        check, end = now() + _early(tempo.check), now() + _early(tempo.life)
        while not watch.over and now() < end:
            if now() >= check:
                await self._live.check(watch.run_id, watch.cursor, self._authenticated)
                check = now() + _early(tempo.check)
            if watch.news.is_set():
                watch.news.clear()
                page = await self._live.read(watch.run_id, watch.cursor)
                for event in page.events:
                    await self._say(send, _wire(event))
                    watch.cursor = event.seq
                if watch.cursor < page.last_event_seq:
                    watch.news.set()
                elif page.terminal:
                    return
                continue
            beat = now() + tempo.beat
            try:
                async with asyncio.timeout_at(min(beat, check, end)):
                    await watch.news.wait()
            except TimeoutError:
                if now() >= beat:
                    await self._say(send, ": still here\n\n")


def _wire(event: RunEventEnvelope) -> str:
    return f"id: {event.seq}\nevent: {event.type}\ndata: {event.model_dump_json()}\n\n"
