"""What is known about an action that was allowed to leave.

Whoever sends it, takes it over or closes its Run reads the same rows and comes
to the same conclusion. Time that has passed proves nothing, and neither does a
receiver that has found nothing.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.run_models import RunCommand, RunPermit, RunReceipt, RunSend
from api.run_platform.tools import Action
from common.mcp_tool_call_conn import Departure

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


@dataclass(frozen=True, slots=True)
class Weighed:
    """All that PostgreSQL knows about one command."""

    # Requests that may have left. Without one nobody was ever allowed to send it.
    attempts: int
    finding: Finding | None
    contradictory: bool = False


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


async def weigh(db: AsyncSession, command_id: str) -> Weighed:
    """Read the receipts as well as the requests, because a replaced executor may have added either."""
    outcomes = list(await db.scalars(sa.select(RunSend.outcome).join(RunPermit, RunPermit.id == RunSend.permit_id).where(RunPermit.command_id == command_id)))
    receipts = list(await db.scalars(sa.select(RunReceipt).where(RunReceipt.command_id == command_id).order_by(RunReceipt.observed_at, RunReceipt.proof_digest)))
    if len(outcomes) > 1:
        # One request can be refused and another one carried out.
        receipts = [receipt for receipt in receipts if receipt.verdict == "applied"]
    if len({receipt.verdict for receipt in receipts}) > 1:
        return Weighed(len(outcomes), None, contradictory=True)
    if receipts:
        one = receipts[0]
        verdict: Verdict = "applied" if one.verdict == "applied" else "not_applied"
        return Weighed(len(outcomes), Finding(verdict, "lookup" if one.source == "lookup" else "response", one.proof_digest, one.reference))
    # Only the process that tried to send it can have written this.
    return Weighed(len(outcomes), Finding("not_applied") if outcomes == ["not_sent"] else None)


async def record(db: AsyncSession, command: RunCommand, finding: Finding, now: datetime, attempt: int | None = None) -> Weighed:
    """Add what somebody has just learned. The caller holds the lock of the command."""
    if finding.source is not None:
        row = {"command_id": command.id, "source": finding.source, "proof_digest": finding.proof, "verdict": finding.verdict, "reference": finding.reference, "observed_at": now}
        await db.execute(insert(RunReceipt).values(**row).on_conflict_do_nothing())
    if attempt is not None:
        permit = sa.select(RunPermit.id).where(RunPermit.command_id == command.id).scalar_subquery()
        await db.execute(sa.update(RunSend).where(RunSend.permit_id == permit, RunSend.attempt == attempt, RunSend.ended_at.is_(None)).values(ended_at=now, outcome=finding.outcome))
    weighed = await weigh(db, command.id)
    if weighed.attempts == 1 and finding.source is not None and {command.state, finding.verdict} == {"applied", "not_applied"}:
        # Its state was settled by something that left no receipt.
        return Weighed(weighed.attempts, None, contradictory=True)
    return weighed
