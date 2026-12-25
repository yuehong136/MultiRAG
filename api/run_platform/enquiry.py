"""Ask a receiver whether it knows an action of a cancelled Run.

One settler at a time has a turn, with a lease that ends no later than the
cutoff and is never extended. It may only call the declared lookup, with the
business key and nothing else. What it learns becomes a receipt, and whoever
decides about the Run reads it from there.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import MCPServer
from api.db.run_models import Run, RunCommand, RunLease, RunPermit, RunToolCall, RunTurn
from api.run_platform.access import Access
from api.run_platform.actions import action_digest, key_digest
from api.run_platform.canvas import Source, existing
from api.run_platform.domain import RunStatus
from api.run_platform.evidence import Finding, looked_up
from api.run_platform.execution import Sessions, text_digest
from api.run_platform.gate import Gate
from api.run_platform.lease import same_source
from api.run_platform.ledger import authority, clock, free_history, state_conflict
from api.run_platform.tools import Action, Tools
from common.mcp_tool_call_conn import MCPToolCallSession, send_gate
from common.misc_utils import thread_pool_exec

LOGGER = logging.getLogger(__name__)

TURN = timedelta(seconds=10)
# The next question about the same Run comes this long after the last answer.
PAUSE = timedelta(seconds=3)
ASK_WITHIN = 5.0
# Whoever lost the right to use a graph does not use its tools through the platform either.
_ASKED_FOR = ("user_requested", "superseded", "expired")


@dataclass(frozen=True, slots=True)
class Lead:
    """A cancelled Run with actions that nobody knows about yet. Read without locks."""

    run_id: str
    scope_id: str
    principal: dict[str, str]
    servers: frozenset[str]


@dataclass(frozen=True, slots=True)
class Question:
    command_id: str
    action: Action
    key: dict[str, Any] = field(repr=False)
    server: MCPServer = field(repr=False)
    headers: dict[str, str] | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class Enquiry:
    run_id: str
    fence: int
    access: Access
    questions: Sequence[Question] = field(repr=False)


async def leads(db: AsyncSession, generation: str, *, limit: int) -> list[Lead]:
    """Whose turn it could be. Who has not been asked for comes first, or a few that nobody knows would hold up all others."""
    await authority(db, generation, lock=False)
    now = sa.func.clock_timestamp()
    query = (
        sa.select(Run.id, Run.scope_id, RunLease.principal, sa.func.array_agg(sa.distinct(RunToolCall.tool)).label("tools"))
        .join(RunLease, RunLease.run_id == Run.id)
        .join(RunCommand, sa.and_(RunCommand.run_id == Run.id, RunCommand.state == "open"))
        .join(RunPermit, RunPermit.command_id == RunCommand.id)
        .join(RunToolCall, sa.and_(RunToolCall.command_id == RunCommand.id, RunToolCall.role == "issuer"))
        .where(
            Run.status == RunStatus.CANCEL_REQUESTED,
            Run.cancel_reason.in_(_ASKED_FOR),
            Run.cancel_cutoff > now,
            sa.or_(RunLease.until.is_(None), RunLease.until <= now),
            RunLease.principal.is_not(None),
        )
        .group_by(Run.id, RunLease.run_id)
        .order_by(RunLease.until.asc().nulls_first(), Run.cancel_at, Run.id)
        .limit(limit)
    )
    return [Lead(row.id, row.scope_id, row.principal, frozenset(tool.partition("/")[0] for tool in row.tools)) for row in await db.execute(query)]


async def _question(db: AsyncSession, source: Source, tools: Tools, command: RunCommand) -> Question | None:
    """The document of one command, if it can be proved that the saved turn still names exactly this action."""
    call = await db.scalar(sa.select(RunToolCall).where(RunToolCall.command_id == command.id, RunToolCall.role == "issuer"))
    if call is None:
        return None
    server_id, _, tool = (call.tool or "").partition("/")
    server = await db.get(MCPServer, server_id)
    policy = tools.find(server_id, tool, server.url) if server is not None else None
    turn = await db.get(RunTurn, (call.run_id, call.step, call.node_id, call.turn))
    if policy is None or policy.action is None or policy.revision != command.policy_revision or server is None or turn is None or text_digest(turn.document) != turn.digest:
        return None
    action = policy.action
    try:
        arguments = json.loads(json.loads(turn.document)["calls"][call.slot]["arguments"])
        headers = source.snapshot["components"][call.node_id]["obj"]["params"].get("custom_header")
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(arguments, dict) or action_digest(action, arguments) != command.args_digest:
        return None
    if not action.key:
        return Question(command.id, action, {action.key_argument: command.id}, server, headers)
    key = action.business_key(arguments)
    return Question(command.id, action, key, server, headers) if key is not None and key_digest(key) == command.business_key else None


async def take_turn(db: AsyncSession, access: Access, generation: str, lead: Lead, tools: Tools, *, owner: str) -> Enquiry | None:
    """Reserve the next question about one Run for a person who may still use its graph."""
    await authority(db, generation, lock=True)
    if not await free_history(db, lead.scope_id):
        return None
    run, source = await existing(db, access, lead.run_id, "interaction", lock=True)
    same_source(run, source)
    lease, now = await db.get(RunLease, run.id, populate_existing=True), await clock(db)
    if run.status != RunStatus.CANCEL_REQUESTED or run.cancel_cutoff is None or now >= run.cancel_cutoff or lease is None or (lease.until is not None and now < lease.until):
        return None
    # An even fence, because nobody executes the graph.
    run.fence += 2
    lease.owner, lease.until = owner, min(now + TURN, run.cancel_cutoff)
    commands = await db.scalars(
        sa.select(RunCommand).join(RunPermit, RunPermit.command_id == RunCommand.id).where(RunCommand.run_id == run.id, RunCommand.state == "open").order_by(RunCommand.created_at, RunCommand.id)
    )
    questions = [await _question(db, source, tools, command) for command in commands.all()]
    if None in questions:
        LOGGER.warning("run_event=not_asked run_id=%s count=%d", run.id, questions.count(None))
    return Enquiry(run.id, run.fence, access, [question for question in questions if question is not None])


async def _my_lease(db: AsyncSession, generation: str, enquiry: Enquiry, *, lock: bool) -> RunLease | None:
    """None if the Run has ended, or if it is somebody else's turn by now."""
    await authority(db, generation, lock=lock)
    run = await db.get(Run, enquiry.run_id, with_for_update=True if lock else None, populate_existing=True)
    lease = await db.get(RunLease, enquiry.run_id, populate_existing=True)
    if run is None or lease is None or run.status != RunStatus.CANCEL_REQUESTED or run.fence != enquiry.fence or lease.until is None or await clock(db) >= lease.until:
        return None
    return lease


async def end_turn(db: AsyncSession, generation: str, enquiry: Enquiry) -> None:
    """Let anyone ask again after a pause. The lease can only become shorter."""
    lease = await _my_lease(db, generation, enquiry, lock=True)
    if lease is not None and lease.until is not None:
        lease.until = min(lease.until, await clock(db) + PAUSE)


async def ask(sessions: Sessions, generation: str, enquiry: Enquiry, question: Question) -> Finding | None:
    """One lookup in a session of its own. Everything but a number of the receiver means that nothing is known."""

    async def allow(arguments: dict[str, Any]) -> dict[str, Any]:
        async with sessions() as db, db.begin():
            if await _my_lease(db, generation, enquiry, lock=False) is None:
                raise state_conflict()
            run, source = await existing(db, enquiry.access, enquiry.run_id, "interaction", lock=False)
            same_source(run, source)
        # Whatever the session was given, only the key leaves.
        return dict(question.key)

    lookup, gate = question.action.lookup, Gate(question.action.lookup, allow)
    session = await asyncio.to_thread(MCPToolCallSession, question.server, question.server.variables, question.headers)
    try:
        with send_gate(gate):
            async with asyncio.timeout(ASK_WITHIN):
                await thread_pool_exec(session.tool_call, lookup, dict(question.key), ASK_WITHIN)
    except TimeoutError:
        pass
    finally:
        gate.shut()
        await session.close()
    if gate.failure is not None:
        # The session only reports an error in general.
        raise gate.failure
    return looked_up(question.action, gate.seen) if gate.seen is not None else None
