"""Trusted host functions that move a Run through its saved steps.

There is no worker, lease, takeover or route here. The host must keep one
executor per ``fence``. A write under an older fence, after a wait or after a
cancellation is refused inside its own transaction.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.canvas import Canvas
from agent.progress import TurnProgress
from api.db.run_models import Run, RunNodeResult, RunProgress
from api.run_platform.access import Access
from api.run_platform.canvas import conflict, existing
from api.run_platform.commands import unavailable
from api.run_platform.domain import RunStatus
from api.run_platform.forms import validate_answer, validate_position
from api.run_platform.ledger import MAX_WAIT, add_wait, append, authority, checked_position, claim, clock, last_wait, state_conflict
from api.run_platform.preflight import executable_graph

Outcome = Literal["waiting_input", "finished", "stopped"]
Sessions = async_sessionmaker[AsyncSession]
Emit = Callable[[int, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Held:
    """Execution of one Run, valid only while the Run keeps this fence."""

    run_id: str
    fence: int


@dataclass(frozen=True, slots=True)
class Work:
    """Everything one executor may read. All of it is private."""

    tenant_id: str
    agent_id: str
    graph_digest: str
    snapshot: dict[str, Any] = field(repr=False)
    query: str = field(repr=False)
    step: int
    document: str | None = field(repr=False)
    results: dict[str, str] = field(repr=False)
    answers: dict[str, dict[str, Any]] | None = field(repr=False)


def _digest(document: str) -> str:
    return hashlib.sha256(document.encode()).hexdigest()


async def _held(db: AsyncSession, generation: str, held: Held, *, write: bool) -> Run:
    await authority(db, generation, lock=True)
    run = await db.get(Run, held.run_id, with_for_update={"read": not write}, populate_existing=True)
    if run is None or run.status != RunStatus.RUNNING or run.fence != held.fence or run.cancel_at is not None:
        raise state_conflict()
    return run


async def begin(db: AsyncSession, access: Access, generation: str, run_id: str, *, expected_version: int) -> Held:
    """Start a queued Run, or continue it with the answer it was waiting for."""
    run, _, prior = await claim(db, access, generation, run_id, expected_version)
    row = await db.get(RunProgress, run.id, with_for_update=True, populate_existing=True)
    now = await clock(db)
    if prior is None:
        if row is not None or run.started_at is not None:
            raise state_conflict()
        db.add(RunProgress(run_id=run.id, tenant_id=run.tenant_id, step=0, graph_digest=run.graph_digest, event_seq=run.last_seq, saved_at=now))
    elif row is None or prior.checkpoint.get("progress") != row.step:
        raise state_conflict()
    run.fence += 1
    await append(db, run, now, "run.started", target=RunStatus.RUNNING, data={"stage": "graph"})
    return Held(run.id, run.fence)


async def load(db: AsyncSession, access: Access, generation: str, held: Held) -> Work:
    """Read the last committed step again under a fresh authorization.

    Missing, damaged or foreign progress stops here. The latest draft is never
    used in place of the frozen graph.
    """
    await authority(db, generation, lock=True)
    _, source = await existing(db, access, held.run_id, "interaction", lock=True)
    run = await _held(db, generation, held, write=False)
    if not source.scope or source.scope.frozen or source.digest != run.graph_digest or source.scope.history_revision != run.history_revision:
        raise conflict()
    row = await db.get(RunProgress, run.id, populate_existing=True)
    if row is None or run.payload is None or row.graph_digest != run.graph_digest or (row.document is not None and _digest(row.document) != row.digest):
        unavailable()
    results = {}
    for result in await db.scalars(sa.select(RunNodeResult).where(RunNodeResult.run_id == run.id)):
        if result.step != row.step or _digest(result.document) != result.digest:
            unavailable()
        results[result.node_id] = result.document
    answers = None
    prior = await last_wait(db, run, lock=False)
    if prior is not None and prior.applied_at is None:
        check = checked_position(prior, run)
        if prior.state != "submitted" or prior.response is None or check.get("progress") != row.step:
            unavailable()
        validate_answer(check["forms"], prior.response)
        answers = prior.response
    elif row.submission_id != (prior.submission_id if prior else None):
        unavailable()
    return Work(
        tenant_id=run.tenant_id,
        agent_id=source.canvas.id,
        graph_digest=run.graph_digest,
        snapshot=source.snapshot,
        query=run.payload["input"]["parts"][0]["text"],
        step=row.step,
        document=row.document,
        results=results,
        answers=answers,
    )


class PostgresJournal:
    """One transaction per call. A refused or failed call leaves the previous step."""

    def __init__(self, sessions: Sessions, generation: str, held: Held, snapshot: dict[str, Any], *, lifetime: timedelta = timedelta(minutes=30)) -> None:
        if not timedelta() < lifetime <= MAX_WAIT:
            unavailable()
        self._sessions = sessions
        self._generation = generation
        self._held = held
        self._snapshot = snapshot
        self._lifetime = lifetime

    async def boundary(self, step: int, document: str) -> None:
        async with self._sessions() as db, db.begin():
            await self._advance(db, step, document)

    async def pause(self, step: int, document: str, forms: tuple[str, ...]) -> None:
        async with self._sessions() as db, db.begin():
            run, row, now, occurrence = await self._advance(db, step, document)
            check = {"v": 2, "forms": validate_position(self._snapshot, forms), "occurrence": occurrence + 1, "progress": step, "applied_submission": row.submission_id}
            await add_wait(db, run, now, check, self._lifetime)
            row.event_seq = run.last_seq

    async def result(self, step: int, node: str, document: str) -> None:
        async with self._sessions() as db, db.begin():
            # Parallel nodes share this lock. A new step or fence waits for them.
            run = await _held(db, self._generation, self._held, write=False)
            if await db.scalar(sa.select(RunProgress.step).where(RunProgress.run_id == run.id)) != step:
                raise state_conflict()
            db.add(RunNodeResult(run_id=run.id, step=step, node_id=node, document=document, digest=_digest(document), saved_at=await clock(db)))

    async def _advance(self, db: AsyncSession, step: int, document: str) -> tuple[Run, RunProgress, datetime, int]:
        run = await _held(db, self._generation, self._held, write=True)
        prior = await last_wait(db, run, lock=True)
        row = await db.get(RunProgress, run.id, with_for_update=True, populate_existing=True)
        if row is None or row.step != step - 1 or row.graph_digest != run.graph_digest:
            raise state_conflict()
        now = await clock(db)
        if prior is not None and prior.applied_at is None:
            # The answered step has finished, so its answer is used exactly once.
            if prior.state != "submitted" or checked_position(prior, run).get("progress") != row.step:
                unavailable()
            prior.applied_at = now
            row.submission_id = prior.submission_id
        await db.execute(sa.delete(RunNodeResult).where(RunNodeResult.run_id == run.id))
        row.step, row.document, row.digest, row.event_seq, row.saved_at = step, document, _digest(document), run.last_seq, now
        await db.flush()
        return run, row, now, prior.occurrence if prior else 0


async def advance(sessions: Sessions, access: Access, generation: str, held: Held, *, user_id: str | None = None, emit: Emit | None = None, lifetime: timedelta = timedelta(minutes=30)) -> Outcome:
    """Execute until the next form, the end or an unhandled node error.

    ``emit`` receives the step of every event. The events of a step that was not
    committed are sent again as a group after a restart. Reaching the end only
    saves it. The Run stays ``running`` because nothing here may finish one.
    """
    async with sessions() as db, db.begin():
        work = await load(db, access, generation, held)
    progress = TurnProgress(
        PostgresJournal(sessions, generation, held, work.snapshot, lifetime=lifetime),
        work.graph_digest,
        step=work.step,
        document=work.document,
        results=work.results,
        answers=work.answers,
    )
    canvas = Canvas(json.dumps(executable_graph(work.snapshot)), tenant_id=work.tenant_id, task_id=held.run_id, canvas_id=work.agent_id, progress=progress)
    outcome: Outcome = "stopped"
    async with aclosing(canvas.run(query=work.query, user_id=user_id)) as events:
        async for event in events:
            if emit is not None:
                await emit(progress.step, event)
            if event["event"] == "user_inputs":
                outcome = "waiting_input"
            elif event["event"] == "workflow_finished" and not canvas.error:
                outcome = "finished"
    return outcome
