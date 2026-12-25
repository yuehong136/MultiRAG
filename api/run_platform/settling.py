"""End a cancelled Run whose actions may have left, from committed evidence alone.

Nobody who writes here can send anything, load a graph or ask a model. A
decision takes the locks in the same order as everybody else and reads the
evidence and the clock behind them. So it does not matter who decides, or how
often one of them has been replaced.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.run_models import Run, RunCommand, RunPermit, RunReceipt, RunSend
from api.run_platform.domain import RunStatus
from api.run_platform.evidence import Finding, record
from api.run_platform.ledger import authority, clock, conclude, free_history

LOGGER = logging.getLogger(__name__)

# "busy" means that somebody else holds one of its locks. Come back later.
Settled = Literal["busy", "ended", "waiting", "cancelled", "interrupted"]


async def unfinished(db: AsyncSession, generation: str, *, limit: int) -> tuple[list[str], bool]:
    """The cancelled Runs that are worth a decision now, and whether there are any at all.

    Only a guess without locks. It saves looking at everything again while
    nothing has changed.
    """
    await authority(db, generation, lock=False)
    known = sa.or_(
        sa.exists().where(RunReceipt.command_id == RunCommand.id),
        sa.exists().where(RunSend.permit_id == RunPermit.id, RunSend.outcome == "not_sent"),
    )
    in_the_dark = sa.exists().where(RunCommand.run_id == Run.id, RunCommand.state == "open", RunPermit.command_id == RunCommand.id, ~known)
    due = sa.or_(Run.cancel_cutoff <= sa.func.clock_timestamp(), ~in_the_dark)
    rows = list(await db.execute(sa.select(Run.id, due).where(Run.status == RunStatus.CANCEL_REQUESTED).order_by(due.desc(), Run.updated_at, Run.id).limit(limit)))
    return [run_id for run_id, ready in rows if ready], bool(rows)


async def settle(db: AsyncSession, generation: str, run_id: str) -> Settled:
    """Decide about one cancelled Run. Whoever holds its locks does not hold up the others."""
    await authority(db, generation, lock=True)
    if not await free_history(db, await db.scalar(sa.select(Run.scope_id).where(Run.id == run_id))):
        return "busy"
    run = await db.scalar(sa.select(Run).where(Run.id == run_id).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if run is None:
        return "busy"
    if run.status != RunStatus.CANCEL_REQUESTED:
        return "ended"
    if not await conclude(db, run, await clock(db)):
        return "waiting"
    return "cancelled" if run.status == RunStatus.CANCELLED else "interrupted"


async def testify(db: AsyncSession, generation: str, command_id: str, finding: Finding, attempt: int | None = None) -> None:
    """Keep the evidence of somebody who may not decide about the Run, or no longer.

    An open command is left to whoever decides. If its Run has ended without
    knowing, the command learns the truth now. The end of the Run stays as it is.
    """
    await authority(db, generation, lock=True)
    command = await db.get_one(RunCommand, command_id, with_for_update=True, populate_existing=True)
    now = await clock(db)
    weighed = await record(db, command, finding, now, attempt)
    if command.settled_at is None:
        return
    if weighed.contradictory:
        LOGGER.error("run_event=receipt_conflict run_id=%s command_id=%s", command.run_id, command_id)
        # The key can belong to a new command by now. Then the receipts alone have to tell.
        with contextlib.suppress(IntegrityError):
            async with db.begin_nested():
                command.state = "conflict"
    elif command.state == "unknown" and weighed.finding is not None:
        command.state, command.settled_at = weighed.finding.verdict, now
        LOGGER.info("run_event=settled_late run_id=%s command_id=%s state=%s", command.run_id, command_id, command.state)
