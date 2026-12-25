"""An in-memory journal that keeps only text, and a driver that rebuilds Canvas after every stop."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from agent.canvas import Canvas
from agent.journal import CallResult, ProgressError, SavedTurn, ToolRequest, refusals
from agent.progress import TurnProgress
from common.exceptions import TaskCanceledException

GRAPH = "a" * 64
Answers = dict[str, dict[str, Any]]


class Lost(Exception):
    """The connection or the process ended here."""


@dataclass
class Memory:
    """What the database would hold. ``lose`` names the one write that is interrupted, and whether it had committed."""

    lose: tuple[int, bool] | None = None
    step: int = 0
    document: str | None = None
    results: dict[str, str] = field(default_factory=dict)
    turns: dict[str, dict[int, SavedTurn]] = field(default_factory=dict)
    forms: tuple[str, ...] | None = None
    answers: Answers | None = None
    applied: list[Answers] = field(default_factory=list)
    log: list[tuple[str, int, str]] = field(default_factory=list)
    writes: int = 0
    stopped: Callable[[], bool] = lambda: False
    leaving: Callable[[], bool] = lambda: False

    def _write(self, kind: str, step: int, node: str, commit: Callable[[], None]) -> None:
        self.writes += 1
        number, committed = self.lose or (0, False)
        if self.writes == number and not committed:
            self.log.append(("lost", step, node))
            raise Lost
        commit()
        self.log.append((kind, step, node))
        if self.writes == number:
            raise Lost

    def _next(self, step: int, document: str, forms: tuple[str, ...] | None) -> None:
        assert step == self.step + 1 and self.forms is None
        if self.answers is not None:
            self.applied.append(self.answers)
        self.step, self.document, self.results, self.turns, self.forms, self.answers = step, document, {}, {}, forms, None

    async def boundary(self, step: int, document: str) -> None:
        self._write("boundary", step, "", lambda: self._next(step, document, None))

    async def pause(self, step: int, document: str, forms: tuple[str, ...]) -> None:
        self._write("pause", step, "", lambda: self._next(step, document, forms))

    async def result(self, step: int, node: str, document: str) -> None:
        assert step == self.step and node not in self.results
        self._write("result", step, node, lambda: self.results.update({node: document}))

    async def turn(self, step: int, node: str, number: int, document: str, requests: tuple[ToolRequest, ...]) -> SavedTurn:
        assert step == self.step and number not in self.turns.get(node, {})
        refused = {slot: requests[slot].render(CallResult("refused", reason)) for slot, reason in refusals(requests, {}).items()}
        saved = SavedTurn(document, {request.slot: request.target.name if request.target else "" for request in requests}, refused)
        self._write("turn", step, node, lambda: self.turns.setdefault(node, {}).update({number: saved}))
        return deepcopy(saved)

    async def perform(self, request: ToolRequest, invoke: Callable[[], Awaitable[CallResult]]) -> str:
        document = request.render((await invoke()).finished())
        saved = self.turns[request.node][request.turn].results
        assert request.step == self.step and request.slot not in saved
        self._write("call", request.step, request.node, lambda: saved.update({request.slot: document}))
        return document

    def progress(self) -> TurnProgress:
        turns = {node: deepcopy(saved) for node, saved in self.turns.items() if node not in self.results}
        return TurnProgress(self, GRAPH, step=self.step, document=self.document, results=dict(self.results), answers=self.answers, turns=turns, stopped=self.stopped, leaving=self.leaving)


@dataclass
class Turn:
    canvas: Canvas
    events: list[tuple[int, dict[str, Any]]]
    error: Exception | None

    @property
    def ended(self) -> bool:
        return bool(self.events) and self.events[-1][1]["event"] == "workflow_finished"


async def run(dsl: dict[str, Any], progress: TurnProgress | None = None, *, stop_after: int | None = None, **inputs: Any) -> Turn:
    canvas = Canvas(json.dumps(dsl), tenant_id="progress-unit", progress=progress)
    turn = Turn(canvas, [], None)
    stream = canvas.run(**inputs)
    try:
        async for event in stream:
            turn.events.append((progress.step if progress else 0, event))
            assert len(turn.events) < 512, "Execution did not stop"
            if len(turn.events) == stop_after:
                break
    except (ProgressError, TaskCanceledException, ValueError, RuntimeError) as stopped:
        turn.error = stopped
    finally:
        await stream.aclose()
        canvas._thread_pool.shutdown(wait=True)
    return turn


async def drive(dsl: dict[str, Any], replies: Iterable[Answers] = (), *, memory: Memory | None = None, stop_after: int | None = None, query: str = "run") -> tuple[list[Turn], Memory]:
    """Use as many processes as it takes. Each one starts from the saved text alone."""
    memory = memory or Memory()
    waiting = iter(replies)
    turns: list[Turn] = []
    while True:
        turn = await run(dsl, memory.progress(), stop_after=stop_after, query=query)
        turns.append(turn)
        assert len(turns) < 32, "The run does not advance"
        if memory.forms is not None:
            memory.answers, forms, memory.forms = next(waiting), set(memory.forms), None
            assert memory.answers.keys() == forms
        elif stop_after is None and (turn.ended or not isinstance(turn.error, (ProgressError, TaskCanceledException))):
            return turns, memory
        stop_after = None


_CLOCKS = {"_created_time", "_elapsed_time", "created_at", "elapsed_time", "message_id", "task_id", "sys.date"}


def plain(value: Any) -> Any:
    """Drop clocks and random IDs. Keep field order, number types and everything else."""
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items() if key not in _CLOCKS}
    if isinstance(value, str):
        # sys.history keeps the text of a whole output, including its clocks.
        return re.sub(r"'_(created|elapsed)_time': [^,}]+", "", value)
    return [plain(item) for item in value] if isinstance(value, (list, tuple)) else value


def state(canvas: Canvas) -> str:
    """Everything a later turn can read, and which variables name one and the same container."""
    nodes = {}
    names: dict[int, list[str]] = {}

    def note(name: str, value: Any) -> None:
        if isinstance(value, (list, dict)):
            names.setdefault(id(value), []).append(name)

    for name, value in canvas.globals.items():
        note(name, value)
    for key, component in canvas.components.items():
        obj = component["obj"]
        nodes[key] = [{name: item.get("value") for name, item in obj.get_param("inputs").items()}, obj.output()]
        for name, value in obj.output().items():
            note(f"{key}@{name}", value)
    shared = sorted(sorted(group) for group in names.values() if len(group) > 1)
    return json.dumps([plain([canvas.globals, canvas.history, canvas.retrieval, canvas.memory, nodes]), canvas.path[-1:], shared], ensure_ascii=False)


def said(events: Iterable[dict[str, Any]]) -> str:
    """The answer as ``canvas_service`` of v1 joins it."""
    text = ""
    for event in events:
        if event["event"] == "message":
            data = event["data"]
            text += (data["content"] or "") + ("<think>" if data.get("start_to_think") else "</think>" if data.get("end_to_think") else "")
    return text


def story(turns: list[Turn]) -> str:
    """What a reader keeps when the events of an uncommitted step are replaced as a group.

    The saved wait itself asks for the form, so ``user_inputs`` is not needed.
    A tool shows itself only while it runs, never when its result is replayed.
    """
    return json.dumps(_kept(turns), ensure_ascii=False)


def _kept(turns: list[Turn]) -> list[list[Any]]:
    steps: dict[int, list[Any]] = {}
    for turn in turns:
        groups: dict[int, list[Any]] = {}
        for step, event in turn.events:
            if event["event"] not in {"user_inputs", "tool_call", "tool_result"}:
                groups.setdefault(step, []).append(plain(event))
        steps.update(groups)
    return [steps[key] for key in sorted(steps)]


def answer(turns: list[Turn]) -> str:
    return said(event for step in _kept(turns) for event in step)
