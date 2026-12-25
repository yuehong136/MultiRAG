"""Save the model turns of a leased Run and carry out their tool calls.

A reply is committed before any of its calls starts, and every call has one
row. Locks follow the order of the lease: Run, then progress and calls.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.progress import CallResult, ProgressUnreadable, SavedTurn, ToolChanged, ToolRequest, refusals
from api.db.run_models import Run, RunCommand, RunToolCall, RunTurn
from api.run_platform.actions import RELEASED, Registered, Wanted, action_digest, conclusion, key_digest, register
from api.run_platform.approvals import approved, propose
from api.run_platform.execution import Execution, text_digest
from api.run_platform.ledger import clock, state_conflict
from api.run_platform.sending import LATE, Sending
from api.run_platform.tools import ToolPolicy
from common.mcp_interactions import canonical_call_digest

# How long somebody who may not send waits for the one who may.
OBSERVE = 30.0
_NOT_DECLARED = "This tool may not be used here."
_NOT_SENT = "Nothing was sent by this call."


def _call_digest(request: ToolRequest, policy: ToolPolicy | None) -> str:
    if policy is not None and policy.action is not None:
        return action_digest(policy.action, request.arguments)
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
    asked = set(await db.scalars(sa.select(RunCommand.id).where(RunCommand.run_id == run.id, RunCommand.approval_ref.is_not(None), RunCommand.state == "open")))
    for call in await db.scalars(sa.select(RunToolCall).filter_by(**here)):
        turn_of = found.get(call.node_id, {}).get(call.turn)
        if turn_of is None or (call.document is not None and text_digest(call.document) != call.digest):
            raise ProgressUnreadable("A saved tool result is damaged")
        turn_of.tools[call.slot] = call.tool or ""
        if call.document is not None:
            turn_of.results[call.slot] = call.document
        turn_of.asks |= call.command_id in asked and call.role == "issuer" and call.document is None
    return found


class TurnJournal:
    """The part of a journal that a tool loop writes. One transaction per method, unless it says otherwise."""

    def __init__(self, execution: Execution, *, progressed: Callable[[], None] = lambda: None) -> None:
        self._execution = execution
        self._progressed = progressed

    def _wanted(self, requests: tuple[ToolRequest, ...]) -> tuple[list[Wanted], dict[int, str]]:
        """What the batch would change outside, and why it may not even be asked for."""
        wanted, reasons = [], {}
        for request in requests:
            if request.refusal is not None:
                continue
            policy = self._execution.policy(request)
            if policy is None:
                reasons[request.slot] = _NOT_DECLARED
            elif (action := policy.action) is not None:
                key = action.business_key(request.arguments)
                if key is None:
                    reasons[request.slot] = f"Give {' and '.join(action.key)} exactly, as text or as a whole number."
                else:
                    wanted.append(Wanted(request.slot, action, policy.revision, key_digest(key) if key else None, action_digest(action, request.arguments)))
        return wanted, reasons

    async def turn(self, step: int, node: str, number: int, document: str, requests: tuple[ToolRequest, ...]) -> SavedTurn:
        wanted, reasons = self._wanted(requests)
        async with self._execution.sessions() as db, db.begin():
            run = await self._execution.here(db, step, write=True)
            now = await clock(db)
            registered = Registered()
            if wanted and not refusals(requests, reasons):
                registered = await register(db, run, now, wanted)
            refused = {slot: requests[slot].render(CallResult("refused", reason)) for slot, reason in refusals(requests, reasons | registered.reasons).items()}
            place = {"run_id": run.id, "step": step, "node_id": node, "turn": number, "tenant_id": run.tenant_id}
            db.add(RunTurn(**place, document=document, digest=text_digest(document), saved_at=now))
            asks = False
            for request in requests:
                call = RunToolCall(**place, slot=request.slot, tool=request.target.name if request.target else None, args_digest=_call_digest(request, self._execution.policy(request)))
                if request.slot in registered.roles:
                    call.command_id, call.role = registered.roles[request.slot]
                    asks = await propose(db, self._execution, run, request, call) or asks
                if request.slot in refused:
                    call.document, call.digest, call.saved_at = refused[request.slot], text_digest(refused[request.slot]), now
                db.add(call)
        self._progressed()
        return SavedTurn(document, {request.slot: request.target.name if request.target else "" for request in requests}, refused, asks)

    async def approved(self, step: int, node: str, number: int, requests: tuple[ToolRequest, ...]) -> dict[int, str]:
        return await approved(self._execution, step, node, number, requests)

    async def perform(self, request: ToolRequest, invoke: Callable[[], Awaitable[CallResult]]) -> str:
        """Read, act or only watch, as the saved turn has decided. A read whose result was not saved is made again."""
        async with self._execution.sessions() as db, db.begin():
            await self._execution.here(db, request.step, write=False)
            call = await self._execution.slot(db, request)
            if call.document is not None:
                raise state_conflict()
            command_id, role = call.command_id, call.role
        policy = self._execution.policy(request)
        if policy is None or (policy.action is None) != (command_id is None):
            # A tool that was registered as an action must never be called as if it only read.
            raise ToolChanged("The declaration of a tool has changed")
        if command_id is None:
            return await self._save(request, (await invoke()).finished())
        if role == "observer":
            return await self._save(request, await self._observe(request, command_id))
        sending = asyncio.create_task(Sending(self._execution, request, policy, command_id, invoke).issue())
        try:
            return await asyncio.shield(sending)
        except asyncio.CancelledError:
            # Whoever cancels closes the session next. An answer on its way is worth a moment.
            await asyncio.wait({sending}, timeout=LATE)
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
            raise

    async def _observe(self, request: ToolRequest, command_id: str) -> CallResult:
        """Wait for the issuer, without any lock. Its reason and its text stay its own."""
        until = time.monotonic() + OBSERVE
        while True:
            async with self._execution.sessions() as db, db.begin():
                # Whoever may no longer use this graph does not learn the number either.
                await self._execution.allowed(db, request.step, lock=False)
                state, reference = await conclusion(db, command_id)
            if state == "applied":
                return CallResult("text", f"This action was already carried out. {_NOT_SENT}" + (f" Reference: {reference}" if reference else ""))
            if state in RELEASED:
                return CallResult("error", f"The run responsible for this action ended without carrying it out. {_NOT_SENT}", "action_not_sent")
            if state != "open":
                return CallResult("error", f"It is not known whether this action was carried out. {_NOT_SENT}", "action_not_sent")
            if time.monotonic() >= until:
                return CallResult("error", f"Another run is carrying out this action. {_NOT_SENT}", "action_not_sent")
            await asyncio.sleep(0.5)

    async def _save(self, request: ToolRequest, result: CallResult) -> str:
        document = request.render(result)
        async with self._execution.sessions() as db, db.begin():
            # Parallel calls share the Run lock, like parallel nodes.
            await self._execution.here(db, request.step, write=False)
            await self._execution.answer(db, request, document)
        return document
