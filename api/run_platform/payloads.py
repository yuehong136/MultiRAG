"""What every event of a Run carries. Nothing else is ever written, so a reader can rely on it.

A client still has to accept kinds that it does not know, because a later
release may add some.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, RootModel

from api.run_platform.commands import Identifier, Version, Waiting
from api.run_platform.schemas import RunContractModel, RunEventEnvelope, RunEventOf


class NoData(RunContractModel):
    """The kind already says everything."""


class Accepted(RunContractModel):
    operation: Literal["message", "retry"]
    target_type: Literal["multirag.canvas"]
    mode: Literal["draft", "published", "session"]


class Started(RunContractModel):
    stage: Literal["graph", "form_checkpoint"]


class Submitted(RunContractModel):
    interaction_id: Identifier
    revision: Version
    form_count: int


class AnswerPart(RunContractModel):
    type: Literal["text"]
    text: str


class Answer(RunContractModel):
    parts: Annotated[list[AnswerPart], Field(min_length=1)] | None = None
    # The history was erased. The event stays, because its number does.
    redacted: Literal[True] | None = None


class Completed(RunContractModel):
    snapshot_seq: Version


class Failed(RunContractModel):
    code: str


class Outcomes(RunContractModel):
    """How many actions of a Run ended in each way. Contradictions count as unknown."""

    applied: int
    not_applied: int
    unknown: int


class Interrupted(RunContractModel):
    code: str
    actions: Outcomes | None = None


class CancelRequested(RunContractModel):
    reason_code: str


class Cancelled(RunContractModel):
    stage: Literal["no_dispatch", "settled"]
    actions: Outcomes | None = None


# Named, so that generated types have names too.
class RunAccepted(RunEventOf[Literal["run.accepted"], Accepted]): ...


class RunQueued(RunEventOf[Literal["run.queued"], NoData]): ...


class RunStarted(RunEventOf[Literal["run.started"], Started]): ...


class InteractionRequired(RunEventOf[Literal["interaction.required"], Waiting]): ...


class InteractionSubmitted(RunEventOf[Literal["interaction.submitted"], Submitted]): ...


class MessageSnapshot(RunEventOf[Literal["message.snapshot"], Answer]): ...


class RunCompleted(RunEventOf[Literal["run.completed"], Completed]): ...


class RunFailed(RunEventOf[Literal["run.failed"], Failed]): ...


class RunInterrupted(RunEventOf[Literal["run.interrupted"], Interrupted]): ...


class RunCancelRequested(RunEventOf[Literal["run.cancel_requested"], CancelRequested]): ...


class RunCancelled(RunEventOf[Literal["run.cancelled"], Cancelled]): ...


KnownEvent = Annotated[
    RunAccepted | RunQueued | RunStarted | InteractionRequired | InteractionSubmitted | MessageSnapshot | RunCompleted | RunFailed | RunInterrupted | RunCancelRequested | RunCancelled,
    Field(discriminator="type"),
]


class _Known(RootModel[KnownEvent]):
    """One discriminator for everything that is written."""


def require_known(envelope: RunEventEnvelope) -> None:
    """Raise unless a client that was generated from the schema can read this event."""
    _Known.model_validate_json(envelope.model_dump_json())
