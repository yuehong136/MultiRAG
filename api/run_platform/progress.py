"""Move a leased Run through its saved steps.

A write under an older fence, without a valid lease, after a wait or after a
cancellation is refused inside its own transaction.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.canvas import Canvas
from agent.journal import ApprovalRequired, ProgressError, ProgressUnreadable, SavedTurn
from agent.progress import TurnProgress
from api.db.run_models import Run, RunInteraction, RunNodeResult, RunProgress
from api.run_platform.access import Access
from api.run_platform.approvals import ask
from api.run_platform.canvas import existing, server_urls
from api.run_platform.commands import Refused, unavailable
from api.run_platform.execution import Execution, Sessions, text_digest
from api.run_platform.forms import validate_answer, validate_position
from api.run_platform.lease import Held, held_run, same_source
from api.run_platform.ledger import MAX_WAIT, add_wait, authority, checked_position, clock, last_wait, state_conflict
from api.run_platform.preflight import executable_graph, mentioned_servers
from api.run_platform.tools import NO_TOOLS, Tools
from api.run_platform.turns import TurnJournal, saved_turns
from common.exceptions import TaskCanceledException

# "failed" is an error that the graph does not handle. "stopped" decides nothing.
Outcome = Literal["waiting_input", "finished", "failed", "stopped"]
Emit = Callable[[int, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Work:
    """Everything one executor may read. All of it is private."""

    tenant_id: str
    agent_id: str
    graph_digest: str
    snapshot: dict[str, Any] = field(repr=False)
    urls: dict[str, str] = field(repr=False)
    query: str = field(repr=False)
    step: int
    document: str | None = field(repr=False)
    results: dict[str, str] = field(repr=False)
    turns: dict[str, dict[int, SavedTurn]] = field(repr=False)
    answers: dict[str, dict[str, Any]] | None = field(repr=False)


def checked_document(row: RunProgress | None) -> str | None:
    """The saved text exactly as it was written. None before the first step."""
    if row is None or (row.document is not None and text_digest(row.document) != row.digest):
        raise ProgressUnreadable("The saved progress is missing or damaged")
    return row.document


async def load(db: AsyncSession, access: Access, generation: str, held: Held) -> Work:
    """Read the last committed step again under a fresh authorization.

    Missing, damaged or foreign progress is ``ProgressUnreadable``. The latest
    draft is never used in place of the frozen graph.
    """
    await authority(db, generation, lock=True)
    _, source = await existing(db, access, held.run_id, "interaction", lock=True)
    run, _ = await held_run(db, generation, held, write=False)
    same_source(run, source)
    row = await db.get(RunProgress, run.id, populate_existing=True)
    document = checked_document(row)
    if row is None or run.payload is None or row.graph_digest != run.graph_digest:
        raise ProgressUnreadable("The saved progress does not belong to this Run")
    results = {}
    for result in await db.scalars(sa.select(RunNodeResult).where(RunNodeResult.run_id == run.id)):
        if result.step != row.step or text_digest(result.document) != result.digest:
            raise ProgressUnreadable("A saved node result is damaged")
        results[result.node_id] = result.document
    answers = None
    prior = await last_wait(db, run, lock=False, forms=True)
    if prior is not None and prior.applied_at is None:
        answers = _submitted(prior, run, row.step)
    elif row.submission_id != (prior.submission_id if prior else None):
        raise ProgressUnreadable("The saved progress used another answer")
    return Work(
        tenant_id=run.tenant_id,
        agent_id=source.canvas.id,
        graph_digest=run.graph_digest,
        snapshot=source.snapshot,
        urls=await server_urls(db, mentioned_servers(source.snapshot)),
        query=run.payload["input"]["parts"][0]["text"],
        step=row.step,
        document=document,
        results=results,
        # The turns of a finished node have done their work.
        turns={node: turns for node, turns in (await saved_turns(db, run, row.step)).items() if node not in results},
        answers=answers,
    )


def _submitted(wait: RunInteraction, run: Run, step: int) -> dict[str, dict[str, Any]]:
    try:
        check = checked_position(wait, run)
        if wait.state != "submitted" or wait.response is None or check.get("progress") != step:
            unavailable()
        validate_answer(check["forms"], wait.response)
    except (Refused, KeyError, TypeError, ValueError) as error:
        raise ProgressUnreadable("The submitted answer does not fit the saved progress") from error
    return wait.response


class PostgresJournal(TurnJournal):
    """One transaction per call. A refused or failed call leaves the previous step."""

    def __init__(
        self,
        execution: Execution,
        snapshot: dict[str, Any],
        *,
        lifetime: timedelta = timedelta(minutes=30),
        progressed: Callable[[], None] = lambda: None,
    ) -> None:
        if not timedelta() < lifetime <= MAX_WAIT:
            unavailable()
        super().__init__(execution, progressed=progressed)
        self._snapshot = snapshot
        self._lifetime = lifetime

    async def boundary(self, step: int, document: str) -> None:
        async with self._execution.sessions() as db, db.begin():
            await self._advance(db, step, document)

    async def pause(self, step: int, document: str, forms: tuple[str, ...]) -> None:
        async with self._execution.sessions() as db, db.begin():
            run, row, now, occurrence = await self._advance(db, step, document)
            check = {"v": 2, "forms": validate_position(self._snapshot, forms), "occurrence": occurrence + 1, "progress": step, "applied_submission": row.submission_id}
            await add_wait(db, run, now, check, self._lifetime)
            row.event_seq = run.last_seq

    async def result(self, step: int, node: str, document: str) -> None:
        async with self._execution.sessions() as db, db.begin():
            # Parallel nodes share this lock. A new step or fence waits for them.
            run = await self._execution.here(db, step, write=False)
            db.add(RunNodeResult(run_id=run.id, step=step, node_id=node, document=document, digest=text_digest(document), saved_at=await clock(db)))

    async def _advance(self, db: AsyncSession, step: int, document: str) -> tuple[Run, RunProgress, datetime, int]:
        run, lease = await held_run(db, self._execution.generation, self._execution.held, write=True)
        latest, prior = await last_wait(db, run, lock=True), await last_wait(db, run, lock=True, forms=True)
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
        if latest is not None and latest.applied_at is None:
            # The last approval of the step that has just finished.
            latest.applied_at = now
        await db.execute(sa.delete(RunNodeResult).where(RunNodeResult.run_id == run.id))
        lease.takeovers = 0
        row.step, row.document, row.digest, row.event_seq, row.saved_at = step, document, text_digest(document), run.last_seq, now
        await db.flush()
        return run, row, now, latest.occurrence if latest else 0


async def advance(
    sessions: Sessions,
    access: Access,
    generation: str,
    held: Held,
    *,
    user_id: str | None = None,
    emit: Emit | None = None,
    stopped: Callable[[], bool] = lambda: False,
    leaving: Callable[[], bool] = lambda: False,
    lifetime: timedelta = timedelta(minutes=30),
    tools: Tools = NO_TOOLS,
    progressed: Callable[[], None] = lambda: None,
) -> Outcome:
    """Execute until the next form or approval, the end, an unhandled node error or a stop.

    ``emit`` receives the step of every event. The events of a step that was not
    committed are sent again as a group after a restart. Reaching the end only
    saves it, and ``finish`` ends the Run. ``progressed`` tells of a saved model
    turn. ``stopped`` gives up at once, and ``leaving`` at the next saved step.
    Nodes run in threads that cannot be ended, so this returns only when they
    have. Give each Run a loop of its own.
    """
    async with sessions() as db, db.begin():
        work = await load(db, access, generation, held)
    execution = Execution(sessions, access, generation, held, tools, stopped)
    progress = TurnProgress(
        PostgresJournal(execution, work.snapshot, lifetime=lifetime, progressed=progressed),
        work.graph_digest,
        step=work.step,
        document=work.document,
        results=work.results,
        turns=work.turns,
        answers=work.answers,
        stopped=stopped,
        leaving=leaving,
    )
    canvas = Canvas(json.dumps(executable_graph(work.snapshot, tools, work.urls)), tenant_id=work.tenant_id, task_id=held.run_id, canvas_id=work.agent_id, progress=progress)
    outcome: Outcome = "failed"
    asking = False
    try:
        async with aclosing(canvas.run(query=work.query, user_id=user_id)) as events:
            async for event in events:
                if emit is not None:
                    await emit(progress.step, event)
                if event["event"] == "user_inputs":
                    outcome = "waiting_input"
                elif event["event"] == "workflow_finished" and not canvas.error:
                    outcome = "finished"
    except ApprovalRequired:
        asking = not progress.stopped()
    except (TaskCanceledException, ProgressError):
        if not progress.stopped():
            raise
    finally:
        canvas._thread_pool.shutdown(wait=True)
    if asking:
        return "waiting_input" if await ask(execution, progress.step) else "stopped"
    return "stopped" if outcome == "failed" and progress.stopped() else outcome
