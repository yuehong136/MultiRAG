"""What every write of one executor has in common: its lease, its step and its rights."""

from __future__ import annotations

import asyncio
import hashlib
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.journal import ToolRequest
from api.db.run_models import Run, RunProgress, RunToolCall
from api.run_platform.access import Access
from api.run_platform.canvas import existing
from api.run_platform.lease import Held, held_run, same_source
from api.run_platform.ledger import authority, clock, state_conflict
from api.run_platform.tools import ToolPolicy, Tools

Sessions = async_sessionmaker[AsyncSession]


def loop_factory() -> asyncio.AbstractEventLoop:
    # Async psycopg cannot run on the Proactor loop.
    return asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()


def text_digest(document: str) -> str:
    return hashlib.sha256(document.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Execution:
    sessions: Sessions = field(repr=False)
    access: Access
    generation: str
    held: Held
    tools: Tools = field(repr=False)
    stopped: Callable[[], bool] = field(default=lambda: False, repr=False)

    async def here(self, db: AsyncSession, step: int, *, write: bool) -> Run:
        """Lock the Run and prove that this step is still the current one."""
        run, lease = await held_run(db, self.generation, self.held, write=write)
        if await db.scalar(sa.select(RunProgress.step).where(RunProgress.run_id == run.id)) != step:
            raise state_conflict()
        if write:
            # A saved turn is progress. Nobody has to ask the model for it again.
            lease.takeovers = 0
        return run

    async def allowed(self, db: AsyncSession, step: int, *, lock: bool) -> Run:
        """The same, for a person who may still run this very graph. Without locks it may be a moment old."""
        if lock:
            await authority(db, self.generation, lock=True)
        _, source = await existing(db, self.access, self.held.run_id, "interaction", lock=lock)
        run = await self.here(db, step, write=False)
        same_source(run, source)
        return run

    def policy(self, request: ToolRequest) -> ToolPolicy | None:
        """What is declared about the tool, if its session still talks to the declared server."""
        target = request.target
        return self.tools.find(target.server, target.tool, getattr(target.session, "server_url", "")) if target else None

    async def slot(self, db: AsyncSession, request: ToolRequest) -> RunToolCall:
        """The row of one call. The caller holds the lock of the Run."""
        call = await db.get(RunToolCall, (self.held.run_id, request.step, request.node, request.turn, request.slot), with_for_update=True, populate_existing=True)
        if call is None:
            raise state_conflict()
        return call

    async def answer(self, db: AsyncSession, request: ToolRequest, document: str) -> None:
        """Save the result of one call, once. The same text again means that its first commit was not heard of."""
        call, digest = await self.slot(db, request), text_digest(document)
        if call.document is not None:
            if call.digest != digest:
                raise state_conflict()
            return
        call.document, call.digest, call.saved_at = document, digest, await clock(db)

    async def surely[T](self, write: Callable[[AsyncSession], Awaitable[T]]) -> T:
        """Commit once, although the answer to a commit can be lost. ``write`` must recognize its own rows."""
        for left in (2, 1, 0):
            try:
                async with self.sessions() as db, db.begin():
                    return await write(db)
            except (SQLAlchemyError, OSError):
                if not left:
                    raise
                await asyncio.sleep(0.2)
        raise AssertionError("unreachable")
