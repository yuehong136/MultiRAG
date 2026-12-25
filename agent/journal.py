"""What an executor and the keeper of its progress say to each other.

No component, model or graph is loaded for it, so a process that only finds out
what became of an action can use it as well.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

# The meaning of a saved step. Raise it whenever batches, joins, loops, the tool
# loop of a model or the result of a resumable component change, because a step
# saved before that change could then repeat or skip work without any error. Saved
# samples of the current engine in tests/fixtures/agent_progress prove that it
# still continues them.
ENGINE = 3


class ProgressError(RuntimeError):
    """The step is not committed. Only the last saved boundary may be continued."""


class ProgressUnreadable(ProgressError):
    """The saved step is missing, damaged or foreign. Trying again cannot help."""


class ProgressUnsavable(ProgressError):
    """This workflow holds a value that no process could restore. Trying again cannot help."""

    code = "value_not_supported"


class ModelUnsupported(ProgressUnsavable):
    code = "model_not_supported"


class ToolChanged(ProgressUnsavable):
    """The host has changed what it says about a tool since the model asked for it."""

    code = "tool_not_declared"


class OutcomeUnknown(ProgressError):
    """An action may have been carried out, and nobody can tell. The model must not go on as if it knew."""


class ApprovalRequired(ProgressError):
    """A person has to confirm an action first. The other nodes of the batch still end and save their results."""


class Halted(BaseException):
    """Carries ``reason`` out of a node, past every ``except Exception`` between a tool and Canvas."""

    def __init__(self, reason: ProgressError) -> None:
        super().__init__(type(reason).__name__)
        self.reason = reason


def raise_failure(outcomes: Iterable[Any]) -> None:
    """Every node of the batch has ended and saved what it could. Report the first failure, and a missing approval last."""
    waiting: ApprovalRequired | None = None
    for outcome in outcomes:
        if isinstance(outcome, Halted):
            if isinstance(outcome.reason, ApprovalRequired):
                waiting = outcome.reason
                continue
            raise outcome.reason
        if isinstance(outcome, BaseException):
            raise outcome
    if waiting is not None:
        raise waiting


@dataclass(frozen=True, slots=True)
class ToolTarget:
    """The tool behind the name that the model used."""

    server: str
    tool: str
    session: Any = field(repr=False, compare=False)

    @property
    def name(self) -> str:
        return f"{self.server}/{self.tool}"


@dataclass(frozen=True, slots=True)
class CallResult:
    """How one tool call ended, as the loop reads it. ``refused`` never started."""

    kind: Literal["text", "error", "failed", "refused"]
    text: str = field(default="", repr=False)
    code: str = ""
    unknown: bool = False
    # A stop came first, and it may have closed the session under this call.
    cut: bool = False

    def finished(self) -> CallResult:
        if self.cut:
            raise ProgressError("The executor was stopped")
        return self

    def fields(self) -> dict[str, Any]:
        return {"kind": self.kind, "text": self.text, "code": self.code, "unknown": self.unknown}

    @classmethod
    def of(cls, content: Mapping[str, Any]) -> CallResult:
        if content["kind"] not in {"text", "error", "failed", "refused"}:
            raise ValueError("kind")
        return cls(content["kind"], str(content["text"]), str(content["code"]), content["unknown"] is True)


@dataclass(frozen=True, slots=True)
class ToolRequest:
    """One call of a batch. ``refusal`` says why it can never start, and ``render`` gives the text to save."""

    step: int
    node: str
    turn: int
    slot: int
    target: ToolTarget | None
    arguments: dict[str, Any] = field(repr=False)
    refusal: str | None = field(repr=False)
    render: Callable[[CallResult], str] = field(repr=False, compare=False)


@dataclass(slots=True)
class SavedTurn:
    """One reply of a model, the tool behind each of its calls, and the calls that have ended."""

    document: str = field(repr=False)
    tools: dict[int, str]
    results: dict[int, str] = field(repr=False)
    # Whether some of its calls need a person's approval before any of them may start.
    asks: bool = False


_HELD = "Not executed: another tool call in this batch was refused, so nothing in it was started."


def refusals(requests: Iterable[ToolRequest], reasons: Mapping[int, str]) -> dict[int, str]:
    """Start a whole batch or none of it. Empty if every call may start."""
    known = {request.slot: request.refusal for request in requests} | dict(reasons)
    if not any(known.values()):
        return {}
    return {slot: reason or _HELD for slot, reason in known.items()}


class Journal(Protocol):
    """Each call is one transaction, and returns only after it is committed."""

    async def boundary(self, step: int, document: str) -> None: ...

    async def result(self, step: int, node: str, document: str) -> None: ...

    async def pause(self, step: int, document: str, forms: tuple[str, ...]) -> None: ...

    async def turn(self, step: int, node: str, number: int, document: str, requests: tuple[ToolRequest, ...]) -> SavedTurn:
        """Save a reply before any of its calls starts. A refused batch has a result for every call."""
        ...

    async def approved(self, step: int, node: str, number: int, requests: tuple[ToolRequest, ...]) -> dict[int, str]:
        """Return if the batch may start, or raise ``ApprovalRequired``. A declined batch has a result for every call."""
        ...

    async def perform(self, request: ToolRequest, invoke: Callable[[], Awaitable[CallResult]]) -> str:
        """Carry out one call of a saved turn, and return its saved result."""
        ...
