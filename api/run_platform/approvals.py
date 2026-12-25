"""Wait for a person before a batch of calls starts, and go on once it is decided.

The records belong to the approval service of the host. A confirmation is no
permit. It is used up in the transaction that issues one, after everything
else has been checked again. Until then the business key stays reserved.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.progress import ApprovalRequired, CallResult, ToolRequest
from api.db.run_models import Run, RunCommand, RunPermit, RunToolCall
from api.run_platform.actions import lock_commands
from api.run_platform.commands import unavailable
from api.run_platform.domain import RunStatus
from api.run_platform.execution import Execution, text_digest
from api.run_platform.ledger import MAX_WAIT, add_wait, append, asks_approval, authority, checked_position, clock, last_wait, locked_run
from api.run_platform.tools import Approvals, Confirmation, Proposal, Tools

_DECLINED = "This action was not approved. Nothing was sent."
_HELD = "Not executed: another action of this batch was not approved, so nothing in it was started."


def _service(tools: Tools) -> Approvals:
    if tools.approvals is None:
        unavailable()
    return tools.approvals


async def propose(db: AsyncSession, execution: Execution, run: Run, request: ToolRequest, call: RunToolCall) -> bool:
    """Ask for an approval in the transaction that registers the command. False if it needs none."""
    policy = execution.policy(request)
    if call.role != "issuer" or policy is None or policy.action is None or not policy.action.approval:
        return False
    if execution.access.principal is None:
        unavailable()
    command = await db.get_one(RunCommand, call.command_id)
    proposal = Proposal(
        run_id=run.id,
        command_id=command.id,
        tenant_id=run.tenant_id,
        principal=execution.access.principal,
        server_id=policy.server_id,
        tool=policy.tool,
        digest=command.args_digest,
        arguments=dict(request.arguments),
    )
    command.approval_ref = await _service(execution.tools).propose(db, proposal)
    return True


async def _records(db: AsyncSession, approvals: Approvals, refs: list[str]) -> tuple[set[str], dict[str, Confirmation]]:
    """The declined ones and those that nobody has decided yet. A record that is gone confirms nothing."""
    now, found = await clock(db), await approvals.read(db, refs)
    verdicts = {ref: found[ref].verdict(now) if ref in found else "declined" for ref in refs}
    return {ref for ref in refs if verdicts[ref] == "declined"}, {ref: found[ref] for ref in refs if verdicts[ref] == "pending"}


async def approved(execution: Execution, step: int, node: str, turn: int, requests: tuple[ToolRequest, ...]) -> dict[int, str]:
    """Return if every approval of a batch is there. If one was declined, nothing of the batch ever starts."""
    async with execution.sessions() as db, db.begin():
        # Looking is no progress. A host that dies here again and again must not go on for ever.
        run = await execution.here(db, step, write=False)
        place = (RunToolCall.run_id == run.id, RunToolCall.step == step, RunToolCall.node_id == node, RunToolCall.turn == turn)
        calls = list(await db.scalars(sa.select(RunToolCall).where(*place).order_by(RunToolCall.slot).with_for_update().execution_options(populate_existing=True)))
        if len(calls) != len(requests):
            unavailable()
        mine = {call.command_id for call in calls if call.role == "issuer"}
        commands = await lock_commands(db, RunCommand.id.in_(mine))
        permitted = await db.scalar(sa.select(RunPermit.id).where(RunPermit.command_id.in_(mine)).limit(1))
        if permitted is not None or any(call.document is not None for call in calls):
            # The batch has started before. From here on each permit decides for itself.
            return {}
        refs = {command.approval_ref: command.id for command in commands if command.approval_ref is not None}
        declined, pending = await _records(db, _service(execution.tools), list(refs))
        if not declined:
            if pending:
                raise ApprovalRequired("An action needs an approval")
            return {}
        now, refused = await clock(db), {refs[ref] for ref in declined}
        for command in commands:
            command.state, command.settled_at = "withdrawn", now
        results = {}
        for call, request in zip(calls, requests, strict=True):
            document = request.render(CallResult("refused", _DECLINED if call.role == "issuer" and call.command_id in refused else _HELD))
            call.document, call.digest, call.saved_at = document, text_digest(document), now
            results[call.slot] = document
        return results


async def ask(execution: Execution, step: int) -> bool:
    """End the execution until the approvals of this step are decided. False if it can go on at once."""
    async with execution.sessions() as db, db.begin():
        run = await execution.here(db, step, write=True)
        prior, answered = await last_wait(db, run, lock=True), await last_wait(db, run, lock=True, forms=True)
        here = sa.select(RunToolCall.command_id).where(RunToolCall.run_id == run.id, RunToolCall.step == step, RunToolCall.role == "issuer")
        query = sa.select(RunCommand.approval_ref).where(RunCommand.id.in_(here), RunCommand.state == "open", RunCommand.approval_ref.is_not(None))
        declined, pending = await _records(db, _service(execution.tools), [ref for ref in await db.scalars(query) if ref is not None])
        if declined or not pending:
            # Somebody was quicker than this executor.
            return False
        now = await clock(db)
        if prior is not None and asks_approval(prior) and prior.applied_at is None:
            prior.applied_at = now
        check = {
            "v": 3,
            "forms": {},
            "approvals": sorted(pending),
            "occurrence": prior.occurrence + 1 if prior else 1,
            "progress": step,
            "applied_submission": answered.submission_id if answered else None,
        }
        await add_wait(db, run, now, check, min(min(record.expires_at for record in pending.values()) - now, MAX_WAIT))
    return True


async def decide(db: AsyncSession, approvals: Approvals, generation: str, run_id: str, ref: str, change: Callable[[AsyncSession], Awaitable[bool]]) -> bool:
    """Let the approval service change one record, and queue the Run once it can go on.

    ``change`` checks the person and moves the record from "pending" with a
    compare-and-set. It runs while the Run cannot move, and only for an action
    that still waits. False if there was nothing left to decide.
    """
    await authority(db, generation, lock=True)
    run = await locked_run(db, run_id)
    if run is None or run.terminal_at is not None or run.cancel_at is not None:
        return False
    if await db.scalar(sa.select(RunCommand.id).where(RunCommand.run_id == run.id, RunCommand.approval_ref == ref, RunCommand.state == "open")) is None:
        return False
    wait, now = await last_wait(db, run, lock=True), await clock(db)
    waits = run.status == RunStatus.WAITING_INPUT and wait is not None and asks_approval(wait)
    if waits and wait is not None and now >= wait.expires_at:
        return False
    if not await change(db):
        return False
    if not waits or wait is None:
        # An executor still has the Run, and looks for itself before it waits.
        return True
    declined, pending = await _records(db, approvals, checked_position(wait, run)["approvals"])
    if declined or not pending:
        wait.state, wait.submitted_at, wait.submission_id, wait.response = "submitted", now, uuid4().hex, {}
        await append(db, run, now, "interaction.submitted", target=RunStatus.QUEUED, data={"interaction_id": wait.id, "revision": wait.revision, "form_count": 0})
    return True
