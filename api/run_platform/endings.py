"""The end of a Run is one transaction: answer, terminal state, events, history and lease."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.progress import finished_answer
from api.db.run_models import CanvasScope, Run, RunProgress
from api.run_platform.access import Access
from api.run_platform.actions import unsettled
from api.run_platform.canvas import existing
from api.run_platform.commands import Refused, hidden
from api.run_platform.domain import RunStatus
from api.run_platform.lease import Held, end_interrupted, held_run, same_source
from api.run_platform.ledger import append, authority, cancel, clock, release
from api.run_platform.progress import checked_document

_WITHDRAWN = {"RUN_NOT_FOUND": "revoked", "TARGET_REVISION_CONFLICT": "source_changed"}


def withdrawn(refusal: Refused) -> str | None:
    """Why this Run may not go on, or None when nothing was decided about it."""
    return _WITHDRAWN.get(refusal.code)


async def finish(db: AsyncSession, access: Access, generation: str, held: Held, *, error: str | None = None) -> None:
    """Publish the answer of a graph that is through, or a safe code for one that failed.

    The answer comes from the committed step, never from the memory of this
    process. Only a completed Run becomes part of the history.
    """
    await authority(db, generation, lock=True)
    _, source = await existing(db, access, held.run_id, "interaction", lock=True)
    run, _ = await held_run(db, generation, held, write=True)
    same_source(run, source)
    if await unsettled(db, run.id):
        # Neither an answer nor another error may hide that something could have happened outside.
        await end_interrupted(db, run, "outcome_unknown")
        return
    now = await clock(db)
    if error is None:
        answer = finished_answer(checked_document(await db.get(RunProgress, run.id, populate_existing=True)))
        await append(db, run, now, "message.snapshot", data={"parts": [{"type": "text", "text": answer}]})
    await release(db, run)
    run.fence += 1
    if error is not None:
        await append(db, run, now, "run.failed", target=RunStatus.FAILED, data={"code": error})
        return
    if source.scope is not None:
        source.scope.history_revision += 1
    await append(db, run, now, "run.completed", target=RunStatus.COMPLETED, data={"snapshot_seq": run.last_seq})


async def withdraw(db: AsyncSession, access: Access, generation: str, run_id: str) -> bool:
    """Cancel a Run that its person may no longer continue. Decided again under the locks."""
    await authority(db, generation, lock=True)
    scope_id = await db.scalar(sa.select(Run.scope_id).where(Run.id == run_id))
    if scope_id is None:
        hidden()
    await db.get(CanvasScope, scope_id, with_for_update={"key_share": True}, populate_existing=True)
    try:
        run, source = await existing(db, access, run_id, "interaction", lock=True)
        same_source(run, source)
        return False
    except Refused as refusal:
        reason = withdrawn(refusal)
        if reason is None:
            raise
    run = await db.get_one(Run, run_id, with_for_update=True, populate_existing=True)
    if run.status not in {RunStatus.QUEUED, RunStatus.RUNNING}:
        return False
    await cancel(db, run, "governance:" + reason, reason, None)
    return True
