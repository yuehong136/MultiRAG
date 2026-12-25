"""What a host keeps of a tool loop, so that another process continues it word for word.

The loop asks its recorder at four places and is unchanged without one. A
recorder ends the loop by raising a ``BaseException`` of its own, because an
ordinary exception would become a failed tool or an error text for the model.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from core.llm.chat_model.tool_history import ToolResult


@dataclass(slots=True)
class SavedFunction:
    name: str
    # The text of the model, never the decoded value. The checks read it again.
    arguments: str


@dataclass(slots=True)
class SavedCall:
    id: str
    function: SavedFunction
    index: int | None = None
    type: str = "function"


@dataclass(frozen=True, slots=True)
class SavedMessage:
    content: str
    reasoning_content: str
    tool_calls: list[SavedCall]


@dataclass(frozen=True, slots=True)
class SavedChoice:
    """One model reply with the attributes of an SDK choice that the loop reads."""

    message: SavedMessage
    finish_reason: str | None = None

    @classmethod
    def of(cls, content: str, reasoning: str = "", calls: list[Any] | None = None, finish_reason: str | None = None) -> SavedChoice:
        saved = [SavedCall(call.id, SavedFunction(call.function.name, call.function.arguments), getattr(call, "index", None)) for call in calls or ()]
        return cls(SavedMessage(content, reasoning, saved), finish_reason)


@runtime_checkable
class TurnRecorder(Protocol):
    """Every method returns only after its write is committed."""

    async def opening(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The messages the loop began with. They hold times and other text that would differ now."""
        ...

    async def saved(self, turn: int) -> SavedChoice | None:
        """The reply of this turn, or None if the model still has to be asked."""
        ...

    async def keep(self, turn: int, choice: SavedChoice, batch: list[ToolResult]) -> list[ToolResult]:
        """Save a reply before any of its calls starts. A refused batch comes back as errors.

        Called for a replayed turn too. The final reply has an empty batch.
        """
        ...

    async def call(self, turn: int, slot: int, invoke: Callable[[], Awaitable[Any]]) -> Any:
        """Return or raise the saved outcome, or invoke the tool and save what it did."""
        ...
