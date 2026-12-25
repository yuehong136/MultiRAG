"""Record the tool loop of one Agent node and replay it in another process.

The journal decides whether a batch may start and how each call is carried
out. Nothing here knows about commands, permits or a database.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from functools import partial
from typing import Any

from agent.journal import CallResult, Halted, ModelUnsupported, ProgressError, ProgressUnreadable, ProgressUnsavable, ToolRequest, ToolTarget
from agent.progress import TurnProgress
from common.exceptions import TaskCanceledException, ToolError, UnknownToolOutcome
from common.mcp_tool_call_conn import MCPToolBinding
from core.llm.chat_model.tool_history import ToolResult
from core.llm.tool_turns import SavedCall, SavedChoice, SavedFunction, SavedMessage


class _Failed(Exception):
    """The tool raised something that was never written for the model to read."""


def _raised(result: CallResult) -> Any:
    """What the loop received from this call, whether it ran just now or in another process."""
    if result.kind == "text":
        return UnknownToolOutcome(result.text) if result.unknown else result.text
    if result.kind == "failed":
        raise _Failed
    raise ToolError(result.text, code=result.code)


class AgentTurns:
    """``TurnRecorder`` for one node of the current step."""

    def __init__(self, progress: TurnProgress, node: str, targets: Mapping[str, ToolTarget]) -> None:
        self._progress = progress
        self._node = node
        self._targets = targets
        self._saved = progress.turns.setdefault(node, {})
        self._opening: list[dict[str, Any]] | None = None
        self._requests: dict[tuple[int, int], ToolRequest] = {}
        # The calls of the current batch that have not ended, and the sign that there are none.
        self._running = 0
        self._idle = asyncio.Event()

    def _read(self, document: str, turn: int, slot: int | None = None) -> dict[str, Any]:
        content = self._progress.open(document)
        if (content["node"], content["turn"], content.get("slot")) != (self._node, turn, slot):
            raise ValueError("place")
        return content

    async def _write[T](self, write: Awaitable[T]) -> T:
        try:
            return await write
        except ProgressError as error:
            raise Halted(error) from error
        except Exception as error:
            failure = ProgressError("The model turn was not saved")
            failure.__cause__ = error
            raise Halted(failure) from error

    async def opening(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if 0 not in self._saved:
            # The loop goes on to extend the list itself.
            self._opening = [dict(message) for message in history]
            return history
        try:
            messages: list[dict[str, Any]] = self._read(self._saved[0].document, 0)["opening"]
            if not messages or not all(isinstance(message, dict) for message in messages):
                raise ValueError("opening")
        except (KeyError, TypeError, ValueError) as error:
            raise Halted(ProgressUnreadable("The saved model turn cannot be read")) from error
        return messages

    async def saved(self, turn: int) -> SavedChoice | None:
        if self._progress.stopped():
            raise Halted(ProgressError("The executor was stopped"))
        if turn not in self._saved:
            return None
        try:
            content = self._read(self._saved[turn].document, turn)
            calls = [SavedCall(str(call["id"]), SavedFunction(str(call["name"]), str(call["arguments"])), call["index"]) for call in content["calls"]]
            return SavedChoice(SavedMessage(str(content["content"]), str(content["reasoning"]), calls), content["finish"])
        except (KeyError, TypeError, ValueError) as error:
            raise Halted(ProgressUnreadable("The saved model turn cannot be read")) from error

    def _request(self, turn: int, slot: int, item: ToolResult) -> ToolRequest:
        _, name, args, _, error = item
        target = self._targets.get(name)
        refusal = str(error) if error is not None else None if target is not None else f"Tool {name} does not exist"
        return ToolRequest(self._progress.step, self._node, turn, slot, target, args, refusal, partial(self._render, turn, slot))

    async def keep(self, turn: int, choice: SavedChoice, batch: list[ToolResult]) -> list[ToolResult]:
        requests = tuple(self._request(turn, slot, item) for slot, item in enumerate(batch))
        self._requests.update({(turn, request.slot): request for request in requests})
        if turn not in self._saved:
            message = choice.message
            content = {
                "opening": self._opening if turn == 0 else None,
                "content": message.content,
                "reasoning": message.reasoning_content,
                "finish": choice.finish_reason,
                "calls": [{"id": call.id, "index": call.index, "name": call.function.name, "arguments": call.function.arguments} for call in message.tool_calls],
            }
            try:
                document = self._progress.dump({"node": self._node, "turn": turn, **content})
            except ProgressError as error:
                raise Halted(error) from error
            except (TypeError, ValueError) as error:
                raise Halted(ProgressUnsavable("A model turn cannot be saved")) from error
            self._saved[turn] = await self._write(self._progress.journal.turn(self._progress.step, self._node, turn, document, requests))
        saved = self._saved[turn]
        if saved.asks:
            saved.results.update(await self._write(self._progress.journal.approved(self._progress.step, self._node, turn, requests)))
            saved.asks = False
        results = {slot: self._result(turn, slot) for slot in saved.results}
        if any(result.kind == "refused" for result in results.values()):
            return [(call, name, args, None, ToolError(results[slot].text, code="batch_rejected")) for slot, (call, name, args, _, _) in enumerate(batch)]
        self._running = len(batch)
        self._idle.clear()
        return batch

    def _render(self, turn: int, slot: int, result: CallResult) -> str:
        # A result that arrives after a stop can still be evidence. The journal decides what to do with it.
        return self._progress.dump({"node": self._node, "turn": turn, "slot": slot, **result.fields()}, late=True)

    def _result(self, turn: int, slot: int) -> CallResult:
        try:
            return CallResult.of(self._read(self._saved[turn].results[slot], turn, slot))
        except (KeyError, TypeError, ValueError) as error:
            raise Halted(ProgressUnreadable("The saved tool result cannot be read")) from error

    async def call(self, turn: int, slot: int, invoke: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await self._call(turn, slot, invoke)
        except Halted as error:
            halted = error
        finally:
            self._running -= 1
            if self._running <= 0:
                self._idle.set()
        # The loop cancels the other calls and Canvas closes their sessions. Let them
        # end first, or an action that is on its way would lose its answer.
        await self._idle.wait()
        raise halted

    async def _call(self, turn: int, slot: int, invoke: Callable[[], Awaitable[Any]]) -> Any:
        saved = self._saved[turn]
        if slot not in saved.results:
            request = self._requests[turn, slot]
            if request.target is None or saved.tools.get(slot) != request.target.name:
                # The same alias would now reach another tool.
                raise Halted(ProgressUnreadable("A tool of the saved model turn has changed"))
            saved.results[slot] = await self._write(self._progress.journal.perform(request, partial(self._invoke, invoke)))
        return _raised(self._result(turn, slot))

    async def _invoke(self, invoke: Callable[[], Awaitable[Any]]) -> CallResult:
        try:
            value = await invoke()
        except (TaskCanceledException, ProgressError):
            raise
        except ToolError as error:
            result = CallResult("error", str(error), error.code)
        except Exception:
            result = CallResult("failed", unknown=True)
        else:
            if not isinstance(value, str):
                raise ProgressUnsavable("A tool result that is not text cannot be saved")
            result = CallResult("text", str(value), unknown=isinstance(value, UnknownToolOutcome))
        return replace(result, cut=self._progress.stopped())


def recorder_for(canvas: Any, node: str, tools: Mapping[str, Any], bundle: Any) -> AgentTurns | None:
    """The recorder of this node, or None in a run whose progress is not saved."""
    progress = getattr(canvas, "_progress", None)
    if not isinstance(progress, TurnProgress):
        return None
    if bundle.is_tools and not getattr(bundle.mdl, "keeps_tool_call_text", False):
        raise Halted(ModelUnsupported("This model interface hides broken tool calls"))
    targets = {alias: ToolTarget(tool.mcp_server_id, tool.original_name, tool.session) for alias, tool in tools.items() if isinstance(tool, MCPToolBinding)}
    if targets.keys() != tools.keys():
        raise Halted(ProgressUnsavable("This Agent has a tool whose calls cannot be saved"))
    return AgentTurns(progress, node, targets)
