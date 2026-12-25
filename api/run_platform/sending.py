"""Send one registered action at most once, and find out what became of it.

The only permit of a command is committed together with the record of its first
request, and the request leaves after that. Whoever finds a permit without an
outcome asks the receiver and sends nothing. The one exception is a receiver
that applies a key only once. There the same request may be repeated, under the
same permit and after its own record.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Literal
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agent.progress import CallResult, OutcomeUnknown, ProgressError, ProgressUnreadable, ProgressUnsavable, ToolRequest
from api.db.run_models import Run, RunCommand, RunPermit, RunReceipt, RunSend
from api.run_platform.actions import action_digest
from api.run_platform.commands import Refused
from api.run_platform.execution import Execution
from api.run_platform.ledger import authority, clock, state_conflict
from api.run_platform.tools import Action, ToolPolicy
from common.exceptions import ToolError
from common.mcp_tool_call_conn import Departure, send_gate
from common.misc_utils import thread_pool_exec

LOGGER = logging.getLogger(__name__)
# A process can be frozen right behind any check, so this only narrows the gap.
SEND_WITHIN = timedelta(seconds=10)
RECONCILE = 30.0
ASK = 10.0
ATTEMPTS = 3
# How long a cancelled executor waits for an answer that is already on its way.
LATE = 20.0

Verdict = Literal["applied", "not_applied"]
Outcome = Literal["applied", "refused", "not_sent", "unknown"]


@dataclass(frozen=True, slots=True)
class Finding:
    """Something certain about a command. Without a ``source`` its receiver never heard of it."""

    verdict: Verdict
    source: Literal["response", "lookup"] | None = None
    proof: str = ""
    reference: str | None = None

    @property
    def outcome(self) -> Outcome:
        return "applied" if self.verdict == "applied" else "refused" if self.source else "not_sent"


class _Declined(Exception):
    """This request may not leave, and that is no failure of the Run. The text says why, for the model."""


def _proof(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _fields(result: Any) -> dict[str, Any]:
    """The structured answer. Some servers wrap theirs in one field."""
    content = getattr(result, "structured_content", None)
    if isinstance(content, dict) and content.keys() == {"result"}:
        content = content["result"]
    return content if isinstance(content, dict) else {}


def _reference(action: Action, result: Any) -> str | None:
    value = _fields(result).get(action.reference)
    if getattr(result, "is_error", True) or isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return "".join(letter for letter in str(value) if letter.isprintable()).strip()[:256] or None


def answered(action: Action, seen: Departure, *, first: bool) -> Finding | None:
    """What the answer to the action itself proves.

    A refusal speaks for its own request. It proves that nothing happened only
    if there was no other one, which may still be on its way.
    """
    fields, reference = _fields(seen.result), _reference(action, seen.result)
    refused = isinstance(code := fields.get("code"), str) and code in action.refusals
    if refused != (reference is not None):
        if reference is not None:
            return Finding("applied", "response", _proof(fields), reference)
        return Finding("not_applied", "response", _proof(fields)) if first else None
    if first and seen.result is None:
        if seen.never_left:
            return Finding("not_applied")
        if seen.status in (401, 403):
            return Finding("not_applied", "response", _proof(seen.status))
    return None


def looked_up(action: Action, seen: Departure) -> Finding | None:
    """An empty answer proves nothing, because the action may still be on its way."""
    reference = _reference(action, seen.result)
    return Finding("applied", "lookup", _proof(_fields(seen.result)), reference) if reference else None


class _Gate:
    """Lets one call leave, once ``allow`` has committed that it may. The call waits on the loop of its session."""

    def __init__(self, tool: str, allow: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]) -> None:
        self.seen: Departure | None = None
        self.failure: Exception | None = None
        self._tool = tool
        self._allow = allow
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._used = False
        self._shut = False

    def shut(self) -> None:
        """Nobody waits for this call any more."""
        with self._lock:
            self._used = self._shut = True

    async def _decide(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._allow(arguments)
        except Exception as error:
            self.failure = error
            raise

    async def open(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._used or name != self._tool:
                raise ToolError("This call may not leave", code="not_sent")
            self._used = True
        started = time.monotonic()
        allowed = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._decide(arguments), self._loop))
        if self._shut or time.monotonic() - started > SEND_WITHIN.total_seconds():
            raise ToolError("This call may no longer leave", code="not_sent")
        return allowed

    def closed(self, seen: Departure) -> None:
        self.seen = seen


@dataclass(frozen=True, slots=True)
class _Standing:
    """What PostgreSQL knows about the command right now."""

    attempts: int
    # The receiver still promises that one more request with this key changes nothing.
    repeatable: bool
    finding: Finding | None


class Sending:
    """One call of the Run that is responsible for its command."""

    def __init__(self, execution: Execution, request: ToolRequest, policy: ToolPolicy, command_id: str, invoke: Callable[[], Awaitable[CallResult]]) -> None:
        if policy.action is None or request.target is None or not getattr(request.target.session, "obeys_send_gate", False):
            raise ProgressUnsavable("This session cannot hold a call back")
        self._execution = execution
        self._request = request
        self._policy = policy
        self._action: Action = policy.action
        self._command_id = command_id
        self._invoke = invoke
        self._tool = request.target.tool
        self._session = request.target.session
        # Chosen before the first try, so that a lost commit is recognized.
        self._permit_id = uuid4().hex

    async def issue(self) -> str:
        """Carry the action out, and return the saved result of its call."""
        if (await self._standing()).attempts:
            # Somebody was allowed to send it. Whether that happened, only the receiver knows.
            return await self._settle()
        gate, result, trouble = _Gate(self._tool, self._permit), None, None
        try:
            with send_gate(gate):
                result = await self._invoke()
        except Exception as error:
            trouble = error
        finally:
            gate.shut()
        if gate.seen is not None:
            if (finding := answered(self._action, gate.seen, first=True)) is not None:
                return await self._conclude(finding, attempt=1, result=result if gate.seen.result is not None else None)
            await self._note(1, "unknown")
            return await self._settle()
        reason = "Its server could not be reached."
        if isinstance(gate.failure, _Declined):
            reason = str(gate.failure)
        elif (failure := gate.failure or trouble) is not None:
            raise failure
        elif self._execution.stopped():
            raise ProgressError("The executor was stopped")
        # The permit exists if the call was let out too late, and then nobody can tell.
        return await self._withdraw(reason) or await self._settle()

    async def _settle(self) -> str:
        """Ask until the receiver knows the action. Time that has passed proves nothing."""
        until, pause = time.monotonic() + RECONCILE, 0.5
        while True:
            if self._execution.stopped():
                raise ProgressError("The executor was stopped")
            standing = await self._standing()
            if standing.finding is not None:
                return await self._conclude(standing.finding)
            if (left := until - time.monotonic()) <= 0:
                raise OutcomeUnknown("Nobody knows whether an action was carried out")
            seen, _ = await self._call(self._action.lookup, self._ask, min(left, ASK))
            if seen is not None and (finding := looked_up(self._action, seen)) is not None:
                return await self._conclude(finding)
            if standing.repeatable and (left := until - time.monotonic()) > 0:
                attempt = standing.attempts + 1
                seen, result = await self._call(self._tool, partial(self._repeat, attempt), left)
                if seen is not None and (finding := answered(self._action, seen, first=False)) is not None:
                    return await self._conclude(finding, attempt=attempt, result=result if seen.result is not None else None)
                await self._note(attempt, "unknown")
            await asyncio.sleep(max(0.0, min(pause, until - time.monotonic())))
            pause = min(2 * pause, 5.0)

    async def _call(self, tool: str, allow: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]], limit: float) -> tuple[Departure | None, CallResult | None]:
        """One call in a session of its own, because the first one may have broken with its connection."""
        gate, result = _Gate(tool, allow), None
        session = await asyncio.to_thread(self._session.again)
        try:
            with send_gate(gate):
                async with asyncio.timeout(limit):
                    result = CallResult("text", str(await thread_pool_exec(session.tool_call, tool, dict(self._request.arguments), limit)))
        except TimeoutError:
            pass
        finally:
            gate.shut()
            await session.close()
        if gate.failure is not None and not isinstance(gate.failure, _Declined):
            raise gate.failure
        return gate.seen, result

    def _arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Tell a tool without a document number which command this is."""
        return arguments | ({self._action.key_argument: self._command_id} if self._action.key_argument else {})

    async def _ask(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """The lookup gets the key and nothing else."""
        given = self._arguments(arguments)
        return {name: given[name] for name in self._action.key or (self._action.key_argument,)}

    async def _command(self, db: AsyncSession) -> RunCommand:
        return await db.get_one(RunCommand, self._command_id, with_for_update=True, populate_existing=True)

    async def _allowed(self, db: AsyncSession, arguments: dict[str, Any]) -> tuple[Run, RunCommand, RunPermit | None]:
        """Decide everything again under the locks: lease, step, person, graph, tool and arguments."""
        run = await self._execution.allowed(db, self._request.step, lock=True)
        command, call = await self._command(db), await self._execution.slot(db, self._request)
        if (command.run_id, command.state, call.command_id, call.role, call.document) != (run.id, "open", command.id, "issuer", None):
            raise state_conflict()
        if self._policy.revision != command.policy_revision:
            raise _Declined("The declaration of this tool has changed.")
        if action_digest(self._action, arguments) != command.args_digest or call.args_digest != command.args_digest:
            raise ProgressUnreadable("The arguments of an action have changed")
        return run, command, await db.scalar(sa.select(RunPermit).where(RunPermit.command_id == command.id))

    async def _permit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        async def write(db: AsyncSession) -> None:
            _, command, permit = await self._allowed(db, arguments)
            if permit is not None:
                if permit.id != self._permit_id:
                    raise state_conflict()
                return
            if command.approval_ref is not None:
                approvals = self._execution.tools.approvals
                if approvals is None or not await approvals.consume(db, command.approval_ref, command.args_digest):
                    raise _Declined("The approval of this action is no longer valid.")
            now, fence = await clock(db), self._execution.held.fence
            db.add(
                RunPermit(
                    id=self._permit_id,
                    command_id=command.id,
                    fence=fence,
                    args_digest=command.args_digest,
                    policy_revision=command.policy_revision,
                    approval_ref=command.approval_ref,
                    issued_at=now,
                    send_before=now + SEND_WITHIN,
                )
            )
            await db.flush()
            db.add(RunSend(permit_id=self._permit_id, attempt=1, fence=fence, started_at=now))

        await self._execution.surely(write)
        return self._arguments(arguments)

    def _promised(self, permit: RunPermit, now: datetime) -> bool:
        return self._action.idempotent is not None and now < permit.issued_at + self._action.idempotent

    async def _repeat(self, attempt: int, arguments: dict[str, Any]) -> dict[str, Any]:
        """Leave to send the same request again. The promise of the receiver counts from the first one."""

        async def write(db: AsyncSession) -> None:
            _, _, permit = await self._allowed(db, arguments)
            now, fence = await clock(db), self._execution.held.fence
            if permit is None or not self._promised(permit, now):
                raise _Declined("The receiver no longer promises to apply this once.")
            prior = await db.get(RunSend, (permit.id, attempt), populate_existing=True)
            if prior is None:
                db.add(RunSend(permit_id=permit.id, attempt=attempt, fence=fence, started_at=now))
            elif prior.fence != fence or prior.ended_at is not None:
                raise state_conflict()

        await self._execution.surely(write)
        return self._arguments(arguments)

    async def _standing(self) -> _Standing:
        """Read receipts as well, because a replaced executor may have added one."""
        async with self._execution.sessions() as db, db.begin():
            # Whoever lost the right to use this graph does not ask its tools either.
            await self._execution.allowed(db, self._request.step, lock=False)
            command = await db.get_one(RunCommand, self._command_id, populate_existing=True)
            if command.state == "conflict":
                raise OutcomeUnknown("The receiver has contradicted itself")
            if command.state != "open":
                raise state_conflict()
            permit = await db.scalar(sa.select(RunPermit).where(RunPermit.command_id == command.id))
            attempts = await db.scalar(sa.select(sa.func.count()).select_from(RunSend).where(RunSend.permit_id == permit.id)) if permit is not None else 0
            repeatable = permit is not None and (attempts or 0) < ATTEMPTS and self._promised(permit, await clock(db))
            receipts = sa.select(RunReceipt).where(RunReceipt.command_id == command.id)
            if (attempts or 0) > 1:
                receipts = receipts.where(RunReceipt.verdict == "applied")
            receipt = await db.scalar(receipts.order_by(RunReceipt.verdict != "applied", RunReceipt.observed_at).limit(1))
        finding = (
            None
            if receipt is None
            else Finding("applied" if receipt.verdict == "applied" else "not_applied", "lookup" if receipt.source == "lookup" else "response", receipt.proof_digest, receipt.reference)
        )
        return _Standing(attempts or 0, repeatable, finding)

    def _document(self, finding: Finding, result: CallResult | None) -> str:
        """What the model reads. The receipt has to be kept, even if the answer itself cannot be."""
        number = f" Reference: {finding.reference}" if finding.reference else ""
        if finding.verdict == "applied":
            told = CallResult("text", f"This action was carried out.{number}")
        else:
            told = CallResult("error", "Nothing was changed. " + ("The receiver refused this call." if finding.source else "The receiver could not be reached."), "action_not_applied")
        if finding.source == "response" and result is not None and result.kind == "text" and not result.unknown:
            try:
                return self._request.render(CallResult("text", result.text))
            except ProgressUnsavable:
                LOGGER.warning("run_event=answer_too_large run_id=%s", self._execution.held.run_id)
        return self._request.render(told)

    async def _conclude(self, finding: Finding, *, attempt: int | None = None, result: CallResult | None = None) -> str:
        """Commit the receipt, the state of the command and the result of the call at once."""
        document = self._document(finding, result)

        async def write(db: AsyncSession) -> str:
            await self._execution.here(db, self._request.step, write=False)
            command = await self._command(db)
            if await self._add(db, command, finding, attempt):
                command.state, command.settled_at = "conflict", command.settled_at or await clock(db)
            elif command.state == "open":
                command.state, command.settled_at = finding.verdict, await clock(db)
            if command.state == finding.verdict:
                await self._execution.answer(db, self._request, document)
            return command.state

        try:
            state = await self._execution.surely(write)
        except Refused:
            await self._late(finding, attempt)
            raise
        if state != finding.verdict:
            raise OutcomeUnknown("The receiver has contradicted itself")
        return document

    async def _add(self, db: AsyncSession, command: RunCommand, finding: Finding, attempt: int | None) -> bool:
        """Add what is known. True if it contradicts what was known before, which only a person can resolve."""
        now, permit = await clock(db), sa.select(RunPermit.id).where(RunPermit.command_id == command.id).scalar_subquery()
        if finding.source is not None:
            row = {"command_id": command.id, "source": finding.source, "proof_digest": finding.proof, "verdict": finding.verdict, "reference": finding.reference, "observed_at": now}
            await db.execute(insert(RunReceipt).values(**row).on_conflict_do_nothing())
        if attempt is not None:
            await db.execute(sa.update(RunSend).where(RunSend.permit_id == permit, RunSend.attempt == attempt, RunSend.ended_at.is_(None)).values(ended_at=now, outcome=finding.outcome))
        if (await db.scalar(sa.select(sa.func.count()).select_from(RunSend).where(RunSend.permit_id == permit)) or 0) > 1:
            # One request can be refused and another one carried out.
            return False
        known = {finding.verdict, *await db.scalars(sa.select(RunReceipt.verdict).where(RunReceipt.command_id == command.id))}
        return len(known | ({command.state} & {"applied", "not_applied"})) > 1

    async def _late(self, finding: Finding, attempt: int | None) -> None:
        """The Run belongs to somebody else by now, or has ended. Keep the evidence and change nothing else."""
        if finding.source is None:
            return

        async def write(db: AsyncSession) -> None:
            await authority(db, self._execution.generation, lock=True)
            command = await self._command(db)
            if await self._add(db, command, finding, attempt) and command.settled_at is not None:
                LOGGER.error("run_event=receipt_conflict run_id=%s command_id=%s", self._execution.held.run_id, self._command_id)
                # The key can belong to a new command by now. Then the receipts alone have to tell.
                with contextlib.suppress(IntegrityError):
                    async with db.begin_nested():
                        command.state = "conflict"

        try:
            await self._execution.surely(write)
        except (Refused, SQLAlchemyError, OSError) as error:
            LOGGER.warning("run_event=receipt_lost run_id=%s command_id=%s error=%s", self._execution.held.run_id, self._command_id, type(error).__name__)

    async def _note(self, attempt: int, outcome: Outcome) -> None:
        async def write(db: AsyncSession) -> None:
            await authority(db, self._execution.generation, lock=True)
            permit = sa.select(RunPermit.id).where(RunPermit.command_id == self._command_id).scalar_subquery()
            await db.execute(sa.update(RunSend).where(RunSend.permit_id == permit, RunSend.attempt == attempt, RunSend.ended_at.is_(None)).values(ended_at=await clock(db), outcome=outcome))

        await self._execution.surely(write)

    async def _withdraw(self, reason: str) -> str | None:
        """Give up a command that nobody was allowed to send. None if a permit exists after all."""
        document = self._request.render(CallResult("error", f"{reason} Nothing was sent.", "action_not_sent"))

        async def write(db: AsyncSession) -> bool:
            await self._execution.here(db, self._request.step, write=False)
            command = await self._command(db)
            if await db.scalar(sa.select(RunPermit.id).where(RunPermit.command_id == command.id)) is not None:
                return False
            if command.state == "open":
                command.state, command.settled_at = "withdrawn", await clock(db)
            await self._execution.answer(db, self._request, document)
            return True

        return document if await self._execution.surely(write) else None
