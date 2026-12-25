"""Strict, transport-independent requests for the Run admission pilot."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal, NoReturn, Self, TypedDict
from uuid import uuid4

from pydantic import ConfigDict, Field, RootModel, ValidationError, model_validator, with_config

from api.run_platform.domain import DesiredRunState, RunStatus
from api.run_platform.schemas import AwareDatetime, RunContractModel

Identifier = Annotated[str, Field(min_length=1, max_length=32, pattern=r"^[a-zA-Z0-9_-]+$")]
Version = Annotated[int, Field(ge=1, le=2**53 - 1)]
Operation = Literal["message", "interaction", "cancel", "retry"]
MAX_REQUEST_BYTES = 65536
ROOT = "/api/v2/runs"


class CanvasTarget(RunContractModel):
    type: Literal["multirag.canvas"]
    id: Identifier
    mode: Literal["draft", "published", "session"]
    revision: Identifier | None = None
    thread_id: Identifier | None = None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        for name, mode in (("revision", "published"), ("thread_id", "session")):
            required = self.mode == mode
            if (name in self.model_fields_set) != required or (required and getattr(self, name) is None):
                raise ValueError("Invalid target revision or thread")
        return self


class MessageBinding(RunContractModel):
    operation: Literal["message"]
    target: CanvasTarget
    history_revision: Annotated[int, Field(ge=0, le=2**53 - 1)]


class RunBinding(RunContractModel):
    operation: Literal["cancel", "retry"]
    run_id: Identifier


class InteractionBinding(RunContractModel):
    operation: Literal["interaction"]
    run_id: Identifier
    interaction_id: Identifier
    revision: Version


Binding = Annotated[MessageBinding | RunBinding | InteractionBinding, Field(discriminator="operation")]


class BindingDocument(RootModel[Binding]):
    """One discriminator for public input and trusted stored bindings."""


class TextPart(RunContractModel):
    type: Literal["text"]
    text: Annotated[str, Field(min_length=1, max_length=16384)]


class MessageInput(RunContractModel):
    parts: Annotated[list[TextPart], Field(min_length=1, max_length=1)]


class CreateRun(MessageBinding):
    input: MessageInput


class SubmitInteraction(RunContractModel):
    interaction_id: Identifier
    revision: Version
    response: dict[str, dict[str, str | int | float | bool]]


class CancelRun(RunContractModel):
    reason_code: Literal["user_requested", "superseded"]
    observed_run_version: Version | None = None

    @model_validator(mode="after")
    def check_observation(self) -> Self:
        if "observed_run_version" in self.model_fields_set and self.observed_run_version is None:
            raise ValueError("Expected a version")
        return self


class RetryRun(RunContractModel):
    operation: Literal["retry"]


Command = CreateRun | SubmitInteraction | CancelRun | RetryRun


def command_binding(command: Command, run_id: str | None) -> Binding:
    if isinstance(command, CreateRun):
        return MessageBinding(operation=command.operation, target=command.target, history_revision=command.history_revision)
    if not run_id:
        invalid()
    if isinstance(command, SubmitInteraction):
        return InteractionBinding(operation="interaction", run_id=run_id, interaction_id=command.interaction_id, revision=command.revision)
    return RunBinding(operation="retry" if isinstance(command, RetryRun) else "cancel", run_id=run_id)


class Ticket(RunContractModel):
    reservation: str


class Receipt(RunContractModel):
    request_ref: Identifier
    operation: Operation
    status: Literal["reserved", "accepted", "closed_accepted", "closed_unused"]
    first_use_until: AwareDatetime
    replay_until: AwareDatetime
    server_time: AwareDatetime
    next_action: Literal["recover_original", "observe", "confirm_new_intent"]
    run_id: Identifier | None = None


class Reservation(Receipt):
    request_key: str | None = None


@with_config(ConfigDict(extra="forbid", strict=True))
class FormField(TypedDict):
    type: Literal["line", "paragraph", "number", "boolean"]
    optional: bool


class Waiting(RunContractModel):
    interaction_id: Identifier
    revision: Version
    expires_at: AwareDatetime
    forms: dict[str, dict[str, FormField]]
    # Confirmation records that a person has to decide about. The interaction command cannot answer them.
    approvals: list[Identifier] | None = None


class RunState(RunContractModel):
    id: Identifier
    status: RunStatus
    version: Version


class RunSnapshot(RunState):
    desired_state: DesiredRunState
    last_event_seq: Version
    thread_id: Identifier
    turn_id: Identifier
    history_revision: int
    target: CanvasTarget
    created_at: AwareDatetime
    updated_at: AwareDatetime
    started_at: AwareDatetime | None = None
    terminal_at: AwareDatetime | None = None
    interaction: Waiting | None = None
    previous_id: Identifier | None = None


class RunResult(RunContractModel):
    run: RunSnapshot | RunState
    request_ref: Identifier | None = None


class ErrorBody(RunContractModel):
    code: str
    message: str
    trace_id: str
    details: dict[str, str]


class Rejection(RunContractModel):
    error: ErrorBody


@dataclass(frozen=True, slots=True)
class Reply:
    status: int
    body: RunContractModel
    location: str | None = None


class Refused(Exception):
    """Public errors contain only allowlisted codes and component IDs, never cause or input."""

    def __init__(self, status: int, code: str, *, pending: bool = False, details: dict[str, str] | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.pending = pending
        self.details = details or {}

    def reply(self) -> Reply:
        details = {"reason": "request_outcome_pending", "next_action": "retry_lookup"} if self.pending else self.details
        message = "Request outcome pending." if self.pending else "Run request could not be fulfilled."
        return Reply(self.status, Rejection(error=ErrorBody(code=self.code, message=message, trace_id=uuid4().hex, details=details)))


def unavailable(*, pending: bool = False) -> NoReturn:
    raise Refused(503, "RUN_CONTROL_PLANE_UNAVAILABLE", pending=pending)


def invalid() -> NoReturn:
    raise Refused(400, "RUN_REQUEST_INVALID")


def hidden() -> NoReturn:
    raise Refused(404, "RUN_NOT_FOUND")


def canonical(value: object) -> bytes:
    return json.dumps(value, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _unique(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in fields:
        if key in result:
            invalid()
        result[key] = value
    return result


def _finite(token: str) -> float:
    value = float(token)
    try:
        if not math.isfinite(value) or Decimal(token) != Decimal(str(value)):
            invalid()
    except InvalidOperation:
        invalid()
    return value


def _validate_strings(value: object, depth: int = 0) -> None:
    if depth > 24:
        invalid()
    if isinstance(value, str):
        if "\0" in value:
            invalid()
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _validate_strings(item, depth + 1)
    elif isinstance(value, dict):
        for key, field in value.items():
            _validate_strings(key, depth + 1)
            _validate_strings(field, depth + 1)


def decode(raw: bytes) -> dict[str, Any]:
    """Retain object pairs until duplicate checks, including escaped names."""
    try:
        if len(raw) > MAX_REQUEST_BYTES:
            invalid()
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_float=_finite, parse_constant=_finite)
        if not isinstance(data, dict):
            invalid()
        _validate_strings(data)
        return data
    except (ValueError, OverflowError, RecursionError):
        invalid()


def binding_from(data: dict[str, Any]) -> Binding:
    if data.get("operation") == "regenerate":
        raise Refused(422, "RUN_OPERATION_UNSUPPORTED")
    try:
        return BindingDocument.model_validate(data, strict=True).root
    except ValidationError:
        invalid()


def check_window(issued: datetime, first: datetime, replay: datetime, accepted: bool, now: datetime) -> None:
    if now < issued:
        unavailable()
    if now >= (replay if accepted else first):
        raise Refused(410, "REQUEST_KEY_CLOSED")
