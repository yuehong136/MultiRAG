"""A separate process that ends cancelled Runs and closes what nobody answered in time.

Deciding never waits for a receiver, so one that does not answer cannot hold up
an end. Nothing here can continue a graph, ask a model or send an action. If
every settler is gone, the Runs wait, and the first one that is back goes on.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from api.run_platform.access import Background
from api.run_platform.commands import Refused
from api.run_platform.enquiry import Enquiry, Lead, Question, ask, end_turn, leads, take_turn
from api.run_platform.execution import Sessions
from api.run_platform.maintenance import advance_day, collect_receipts, day_is_over, overdue, seal_expired, settle_ownerless
from api.run_platform.settling import settle, testify, unfinished
from api.run_platform.tools import NO_TOOLS, Tools

LOGGER = logging.getLogger(__name__)
BATCH = 100


@dataclass(frozen=True, slots=True)
class Pace:
    """Trial values. A Run has to be seen, asked about and ended within 40 seconds."""

    busy: float = 1.0
    idle: float = 5.0
    # Runs that one settler decides about, or asks about, at the same time.
    decisions: int = 4
    enquiries: int = 16
    # One receiver that does not answer must leave room for the others.
    per_server: int = 4
    avoid: float = 10.0
    # Used-up keys and old receipts can wait longer than a person can.
    sweep: float = 60.0


@dataclass(frozen=True, slots=True)
class Clerk:
    """What a trusted process brings along. Without declared tools it asks nobody."""

    sessions: Sessions = field(repr=False)
    generation: str
    background: Background = field(repr=False)
    tools: Tools = field(default=NO_TOOLS, repr=False)


class Settler:
    def __init__(self, clerk: Clerk, pace: Pace | None = None) -> None:
        self._clerk = clerk
        self._pace = pace or Pace()
        self._name = f"{socket.gethostname()[:40]}:{os.getpid()}:{uuid4().hex[:8]}"
        self._asking: dict[str, asyncio.Task[None]] = {}
        self._servers: Counter[str] = Counter()
        self._avoid: dict[str, float] = {}
        self._deciding = asyncio.Semaphore(self._pace.decisions)
        self._swept = -float("inf")

    async def run(self, leaving: asyncio.Event) -> None:
        """Work until ``leaving`` is set. A question on its way is worth a moment, a decision needs none."""
        LOGGER.info("run_event=settler_started name=%s", self._name)
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(self._repeat(self._decide, leaving))
                group.create_task(self._repeat(self._enquire, leaving))
                group.create_task(self._repeat(self._tidy, leaving))
        finally:
            for task in list(self._asking.values()):
                task.cancel()
            await asyncio.gather(*self._asking.values(), return_exceptions=True)

    async def _repeat(self, step: Callable[[], Awaitable[bool]], leaving: asyncio.Event) -> None:
        while not leaving.is_set():
            try:
                pause = self._pace.busy if await step() else self._pace.idle
            except (Refused, SQLAlchemyError, OSError) as error:
                LOGGER.warning("run_event=settler_step_failed step=%s error=%s", step.__name__, type(error).__name__)
                pause = self._pace.busy
            try:
                # Spread the settlers, or all of them ask at the same moment.
                await asyncio.wait_for(leaving.wait(), pause * random.uniform(0.8, 1.2))
            except TimeoutError:
                continue

    async def _decide(self) -> bool:
        async with self._clerk.sessions() as db, db.begin():
            found, left = await unfinished(db, self._clerk.generation, limit=500)
        await asyncio.gather(*(self._settle(run_id) for run_id in found))
        return left

    async def _settle(self, run_id: str) -> None:
        async with self._deciding:
            try:
                async with self._clerk.sessions() as db, db.begin():
                    result = await settle(db, self._clerk.generation, run_id)
            except (Refused, SQLAlchemyError, OSError) as error:
                LOGGER.warning("run_event=settle_failed run_id=%s error=%s", run_id, type(error).__name__)
                return
        if result in ("cancelled", "interrupted"):
            LOGGER.info("run_event=settled run_id=%s result=%s", run_id, result)

    async def _tidy(self) -> bool:
        """Close what nobody has answered in time, begin the new UTC day, and forget what may be forgotten."""
        sessions, generation = self._clerk.sessions, self._clerk.generation
        async with sessions() as db, db.begin():
            late, over = await overdue(db, generation, limit=500), await day_is_over(db, generation)
        if over:
            async with sessions() as db, db.begin():
                LOGGER.info("run_event=day_began day=%s", await advance_day(db, generation))
        for run_id, version, waiting in late:
            await self._expire(run_id, version, waiting)
        if time.monotonic() - self._swept >= self._pace.sweep:
            for step in (seal_expired, collect_receipts):
                await self._sweep(step)
            self._swept = time.monotonic()
        return bool(late)

    async def _sweep(self, step: Callable[..., Awaitable[int]]) -> None:
        total, count = 0, BATCH
        while count == BATCH:
            async with self._clerk.sessions() as db, db.begin():
                count = await step(db, self._clerk.generation, limit=BATCH)
            total += count
        if total:
            LOGGER.info("run_event=swept step=%s count=%d", step.__name__, total)

    async def _expire(self, run_id: str, version: int, waiting: tuple[str, int]) -> None:
        try:
            async with self._clerk.sessions() as db, db.begin():
                if await settle_ownerless(db, self._clerk.generation, run_id, expected_version=version, waiting=waiting):
                    LOGGER.info("run_event=wait_expired run_id=%s", run_id)
        except (Refused, SQLAlchemyError, OSError) as error:
            LOGGER.warning("run_event=expiry_failed run_id=%s error=%s", run_id, type(error).__name__)

    async def _enquire(self) -> bool:
        if not self._clerk.tools.act:
            # Nobody has told this process whom it may ask.
            return False
        now = time.monotonic()
        self._avoid = {run_id: until for run_id, until in self._avoid.items() if until > now}
        async with self._clerk.sessions() as db, db.begin():
            found = await leads(db, self._clerk.generation, limit=500)
        for lead in found:
            if len(self._asking) >= self._pace.enquiries:
                break
            if lead.run_id in self._asking or lead.run_id in self._avoid or any(self._servers[server] >= self._pace.per_server for server in lead.servers):
                continue
            self._servers.update(lead.servers)
            self._asking[lead.run_id] = asyncio.create_task(self._follow(lead))
        return bool(found) or bool(self._asking)

    async def _follow(self, lead: Lead) -> None:
        """Have one turn, and never fail for more than this Run."""
        try:
            await self._ask(lead)
        except Exception as error:
            # Also a refusal, because its person may no longer use this graph.
            self._avoid[lead.run_id] = time.monotonic() + self._pace.avoid
            LOGGER.warning("run_event=enquiry_failed run_id=%s error=%s", lead.run_id, type(error).__name__)
        finally:
            self._servers.subtract(lead.servers)
            del self._asking[lead.run_id]

    async def _ask(self, lead: Lead) -> None:
        clerk = self._clerk
        access = clerk.background(lead.principal)
        async with clerk.sessions() as db, db.begin():
            enquiry = await take_turn(db, access, clerk.generation, lead, clerk.tools, owner=self._name)
        if enquiry is None:
            return
        if not enquiry.questions:
            self._avoid[lead.run_id] = time.monotonic() + self._pace.avoid
            return
        answers = await asyncio.gather(*(self._answer(enquiry, question) for question in enquiry.questions), return_exceptions=True)
        if any(answer is True for answer in answers):
            await self._settle(lead.run_id)
        self._raise(answers)
        async with clerk.sessions() as db, db.begin():
            await end_turn(db, clerk.generation, enquiry)

    async def _answer(self, enquiry: Enquiry, question: Question) -> bool:
        clerk = self._clerk
        finding = await ask(clerk.sessions, clerk.generation, enquiry, question)
        if finding is None:
            return False
        async with clerk.sessions() as db, db.begin():
            await testify(db, clerk.generation, question.command_id, finding)
        return True

    @staticmethod
    def _raise(answers: Iterable[bool | BaseException]) -> None:
        for answer in answers:
            if isinstance(answer, BaseException):
                raise answer
