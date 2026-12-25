"""Which Run is responsible for an action outside. One row per action, whoever asked for it first.

The Run that registers a command issues it. Every later Run only observes. A
key is free again once it is proved that nothing happened, or when the issuer
ends before it was allowed to send. Lock the own Run first, then the commands
in the order of their keys, and never the Run of somebody else.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.run_models import Run, RunCommand, RunPermit, RunReceipt, RunToolCall
from api.run_platform.commands import unavailable
from api.run_platform.evidence import weigh
from api.run_platform.tools import Action
from common.mcp_interactions import canonical_call_digest

Role = Literal["issuer", "observer"]
# What nobody knows for certain about the actions of a Run. Only "waiting" can still change by itself.
Left = Literal["nothing", "waiting", "contradicted"]
# In these states nothing has happened and nothing can happen any more.
RELEASED = ("not_applied", "withdrawn")

_OTHER_ARGUMENTS = "This business key already belongs to an action with other arguments."
_TAKEN = "This business key is already in use."
_OBSERVED = "This action belonged to another run. Only a new run can take it over."


@dataclass(frozen=True, slots=True)
class Wanted:
    """One call that would change something. ``key`` and ``digest`` say what, without its text."""

    slot: int
    action: Action
    revision: str
    key: str | None
    digest: str


def action_digest(action: Action, arguments: Mapping[str, Any]) -> str:
    """The same for every connection to the account. The platform sets ``key_argument`` itself."""
    given = {name: value for name, value in arguments.items() if name != action.key_argument}
    return canonical_call_digest(mcp_server_id=action.account, resource_name=action.account, resource_uri="", tool_name=action.operation, arguments=given)


def key_digest(key: Mapping[str, Any]) -> str:
    """A number and its text are the same document."""
    return hashlib.sha256(json.dumps([str(value) for value in key.values()]).encode()).hexdigest()


@dataclass(slots=True)
class Registered:
    """The command and role of each slot, or the reason why the batch may not start."""

    roles: dict[int, tuple[str, Role]] = field(default_factory=dict)
    reasons: dict[int, str] = field(default_factory=dict)


async def register(db: AsyncSession, run: Run, now: datetime, wanted: Sequence[Wanted]) -> Registered:
    """Take every action of a batch that nobody has taken yet, or none. The caller holds the lock of its Run."""
    found = Registered()
    async with db.begin_nested() as attempt:
        for one in sorted(wanted, key=lambda one: (one.action.account, one.action.operation, one.key or "", one.slot)):
            command, created = await _claim(db, run, now, one)
            if created and await _observed_before(db, run, one):
                found.reasons[one.slot] = _OBSERVED
            elif command.tenant_id != run.tenant_id:
                found.reasons[one.slot] = _TAKEN
            elif command.args_digest != one.digest:
                found.reasons[one.slot] = _OTHER_ARGUMENTS
            else:
                found.roles[one.slot] = (command.id, "issuer" if created else "observer")
        if found.reasons:
            await attempt.rollback()
            found.roles.clear()
    return found


async def _claim(db: AsyncSession, run: Run, now: datetime, one: Wanted) -> tuple[RunCommand, bool]:
    place = {"account_ref": one.action.account, "operation": one.action.operation}
    # The holder can let go of the key between the two statements. Nobody does that for ever.
    for _ in range(8):
        command_id = uuid4().hex
        key = one.key or key_digest({"command": command_id})
        values = {"id": command_id, "tenant_id": run.tenant_id, "run_id": run.id, **place, "business_key": key, "args_digest": one.digest}
        # It waits for a transaction that is about to take or to release the same key.
        stmt = insert(RunCommand).values(**values, policy_revision=one.revision, state="open", created_at=now).on_conflict_do_nothing().returning(RunCommand.id)
        if await db.scalar(stmt) is not None:
            return await db.get_one(RunCommand, command_id), True
        held = sa.select(RunCommand).filter_by(**place, business_key=key).where(RunCommand.state.not_in(RELEASED)).with_for_update(read=True).execution_options(populate_existing=True)
        if (command := await db.scalar(held)) is not None:
            return command, False
    unavailable()


async def _observed_before(db: AsyncSession, run: Run, one: Wanted) -> bool:
    """Whoever only watched an action does not get it when its issuer is gone."""
    if one.key is None:
        return False
    watched = (
        sa.select(RunToolCall.slot)
        .join(RunCommand, RunCommand.id == RunToolCall.command_id)
        .where(
            RunToolCall.run_id == run.id,
            RunToolCall.role == "observer",
            RunCommand.run_id != run.id,
            RunCommand.account_ref == one.action.account,
            RunCommand.operation == one.action.operation,
            RunCommand.business_key == one.key,
        )
        .limit(1)
    )
    return await db.scalar(watched) is not None


async def conclusion(db: AsyncSession, command_id: str) -> tuple[str, str | None]:
    """The state of a command and the number that its receiver gave it. Nothing else about its issuer."""
    command = await db.get_one(RunCommand, command_id, populate_existing=True)
    receipt = sa.select(RunReceipt.reference).where(RunReceipt.command_id == command_id, RunReceipt.verdict == "applied").order_by(RunReceipt.observed_at).limit(1)
    return command.state, await db.scalar(receipt)


async def unsettled(db: AsyncSession, run_id: str) -> bool:
    """Whether something of this Run may have happened outside, and nobody knows it for certain."""
    query = sa.select(RunCommand.id).join(RunPermit, RunPermit.command_id == RunCommand.id).where(RunCommand.run_id == run_id, RunCommand.state.in_(("open", "conflict")))
    return await db.scalar(query.limit(1)) is not None


async def lock_commands(db: AsyncSession, *where: sa.ColumnElement[bool]) -> list[RunCommand]:
    """In the same order as in ``register``, whatever the collation of the database."""
    order = [column.collate("C") for column in (RunCommand.account_ref, RunCommand.operation, RunCommand.business_key)]
    return list(await db.scalars(sa.select(RunCommand).where(*where).order_by(*order).with_for_update().execution_options(populate_existing=True)))


async def assess(db: AsyncSession, run_id: str, now: datetime, *, last: bool = False) -> Left:
    """Apply the evidence to every open command of a Run that may send nothing more, and say what is left.

    The caller holds the lock of the Run, and flushes before the commands are
    read again. ``last`` gives up on what is still not known.
    """
    commands = await lock_commands(db, RunCommand.run_id == run_id, RunCommand.state.in_(("open", "conflict")))
    for command in commands:
        if command.state == "conflict":
            continue
        weighed = await weigh(db, command.id)
        if not weighed.attempts:
            command.state = "withdrawn"
        elif weighed.contradictory:
            command.state = "conflict"
        elif weighed.finding is not None:
            command.state = weighed.finding.verdict
        elif last:
            command.state = "unknown"
        else:
            continue
        command.settled_at = now
    states = {command.state for command in commands}
    return "waiting" if "open" in states else "contradicted" if "conflict" in states else "nothing"


async def tally(db: AsyncSession, run_id: str) -> dict[str, int]:
    """What became of everything that was allowed to leave, for the public end of a Run. Empty if nothing was."""
    query = sa.select(RunCommand.state, sa.func.count()).join(RunPermit, RunPermit.command_id == RunCommand.id).where(RunCommand.run_id == run_id).group_by(RunCommand.state)
    found = {"applied": 0, "not_applied": 0, "unknown": 0}
    rows = [(state, count) for state, count in await db.execute(query)]
    for state, count in rows:
        found[state if state in found else "unknown"] += count
    return found if rows else {}


async def close_commands(db: AsyncSession, run: Run, now: datetime, *, completed: bool) -> None:
    """The Run ends in this transaction. Give up what it was never allowed to send."""
    # The caller may be halfway through a transition, which must not be flushed yet.
    with db.no_autoflush:
        if completed and await unsettled(db, run.id):
            # The caller had to find out first. An answer must not hide this.
            unavailable()
        await assess(db, run.id, now, last=True)
