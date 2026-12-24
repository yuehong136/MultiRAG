"""Save the model turns of a leased Run and carry out their tool calls.

A reply is committed before any of its calls starts, and every call has one
row. Locks follow the order of the lease: Run, then progress and calls.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.progress import CallResult, ProgressUnreadable, SavedTurn, ToolRequest, refusals
from api.db.run_models import Run, RunProgress, RunToolCall, RunTurn
from api.run_platform.lease import Held, held_run
from api.run_platform.ledger import clock, state_conflict
from api.run_platform.tools import Tools
from common.mcp_interactions import canonical_call_digest

Sessions = async_sessionmaker[AsyncSession]


def text_digest(document: str) -> str:
    return hashlib.sha256(document.encode()).hexdigest()


def _call_digest(request: ToolRequest) -> str:
    server, tool = (request.target.server, request.target.tool) if request.target else ("", "")
    return canonical_call_digest(mcp_server_id=server, resource_name="", resource_uri="", tool_name=tool, arguments=request.arguments)


async def saved_turns(db: AsyncSession, run: Run, step: int) -> dict[str, dict[int, SavedTurn]]:
    """Every turn of the current step, exactly as it was written."""
    here = {"run_id": run.id, "step": step}
    found: dict[str, dict[int, SavedTurn]] = {}
    for turn in await db.scalars(sa.select(RunTurn).filter_by(**here)):
        if text_digest(turn.document) != turn.digest:
            raise ProgressUnreadable("A saved model turn is damaged")
        found.setdefault(turn.node_id, {})[turn.turn] = SavedTurn(turn.document, {}, {})
    for call in await db.scalars(sa.select(RunToolCall).filter_by(**here)):
        turn_of = found.get(call.node_id, {}).get(call.turn)
        if turn_of is None or (call.document is not None and text_digest(call.document) != call.digest):
            raise ProgressUnreadable("A saved tool result is damaged")
        turn_of.tools[call.slot] = call.tool or ""
        if call.document is not None:
            turn_of.results[call.slot] = call.document
    return found


class TurnJournal:
    """The part of a journal that a tool loop writes. One transaction per method, unless it says otherwise."""

    def __init__(self, sessions: Sessions, generation: str, held: Held, tools: Tools, *, progressed: Callable[[], None] = lambda: None) -> None:
        self._sessions = sessions
        self._generation = generation
        self._held = held
        self._tools = tools
        self._progressed = progressed

    async def _here(self, db: AsyncSession, step: int, *, write: bool) -> Run:
        """Lock the Run and prove that this step is still the current one."""
        run, lease = await held_run(db, self._generation, self._held, write=write)
        if await db.scalar(sa.select(RunProgress.step).where(RunProgress.run_id == run.id)) != step:
            raise state_conflict()
        if write:
            # A saved turn is progress. Nobody has to ask the model for it again.
            lease.takeovers = 0
        return run

    async def turn(self, step: int, node: str, number: int, document: str, requests: tuple[ToolRequest, ...]) -> SavedTurn:
        async with self._sessions() as db, db.begin():
            run = await self._here(db, step, write=True)
            reasons = {request.slot: "This tool may not be used here." for request in requests if request.target and self._tools.find(request.target.server, request.target.tool) is None}
            refused = {slot: requests[slot].render(CallResult("refused", reason)) for slot, reason in refusals(requests, reasons).items()}
            now = await clock(db)
            place = {"run_id": run.id, "step": step, "node_id": node, "turn": number, "tenant_id": run.tenant_id}
            db.add(RunTurn(**place, document=document, digest=text_digest(document), saved_at=now))
            for request in requests:
                call = RunToolCall(**place, slot=request.slot, tool=request.target.name if request.target else None, args_digest=_call_digest(request))
                if request.slot in refused:
                    call.document, call.digest, call.saved_at = refused[request.slot], text_digest(refused[request.slot]), now
                db.add(call)
        self._progressed()
        return SavedTurn(document, {request.slot: request.target.name if request.target else "" for request in requests}, refused)

    async def perform(self, request: ToolRequest, invoke: Callable[[], Awaitable[CallResult]]) -> str:
        """A tool that only reads needs no permit. If its result was not saved, it is asked again."""
        document = request.render((await invoke()).finished())
        async with self._sessions() as db, db.begin():
            # Parallel calls share the Run lock, like parallel nodes.
            run = await self._here(db, request.step, write=False)
            call = await db.get(RunToolCall, (run.id, request.step, request.node, request.turn, request.slot), with_for_update=True, populate_existing=True)
            if call is None or call.document is not None:
                raise state_conflict()
            call.document, call.digest, call.saved_at = document, text_digest(document), await clock(db)
        return document
