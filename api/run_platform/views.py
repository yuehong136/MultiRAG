"""What a client reads, apart from the answers to its commands. Only shapes, so that generating a schema loads nothing else."""

from __future__ import annotations

from typing import Literal

from api.run_platform.commands import Identifier
from api.run_platform.domain import RunStatus
from api.run_platform.schemas import AwareDatetime, RunContractModel, RunEventEnvelope


class TargetView(RunContractModel):
    """Whether a person may start this Agent now, and if not, why."""

    agent_id: Identifier
    available: bool
    revision: Identifier | None = None
    reason: str | None = None
    component_id: str | None = None


class RunEntry(RunContractModel):
    id: Identifier
    status: RunStatus
    revision: Identifier | None = None
    # The beginning of what this person has asked. Gone after the history was erased.
    excerpt: str | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    terminal_at: AwareDatetime | None = None


class RunPage(RunContractModel):
    """The latest first. The next page starts before the last one of these."""

    runs: list[RunEntry]
    more: bool


class EventPage(RunContractModel):
    events: list[RunEventEnvelope]
    # What the client has after this page.
    cursor: int
    last_event_seq: int
    # The Run has ended, so there is nothing behind ``last_event_seq``.
    terminal: bool


class ActionView(RunContractModel):
    """One action of a Run as its owner may see it. ``sent`` says that it was allowed to leave."""

    id: Identifier
    operation: str
    state: Literal["open", "applied", "not_applied", "withdrawn", "unknown", "conflict"]
    sent: bool
    reference: str | None = None


class ActionPage(RunContractModel):
    actions: list[ActionView]
