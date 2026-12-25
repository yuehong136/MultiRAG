"""Save and restore one turn's progress outside the process that executes it.

Canvas reports each batch boundary and each finished node. The journal decides
where they go and may refuse a write. Nothing here schedules, retries or opens
a connection.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, Protocol

from agent.component.assignment_state import _VariableWrites, changed_slots

if TYPE_CHECKING:
    from agent.canvas import Canvas
    from agent.component.base import ComponentBase

# The meaning of a saved step. Raise it whenever batches, joins, loops, the tool
# loop of a model or the result of a resumable component change, because a step
# saved before that change could then repeat or skip work without any error. Saved
# samples of the current engine in tests/fixtures/agent_progress prove that it
# still continues them.
ENGINE = 3
_MAX_TEXT = 4 * 1024 * 1024
_STATE = ("globals", "history", "retrieval", "memory")
_VALUES = {"inputs", "outputs", "debug_inputs"}
# PostgreSQL cannot keep these in a JSONB event.
_UNSTORABLE = re.compile("[\0\ud800-\udfff]")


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


@dataclass(frozen=True, slots=True)
class Place:
    pending: list[str]
    completed: set[str]
    last: str | None


class _Table:
    """Number each container once, so two references to one list stay one list."""

    def __init__(self, known: list[Any]) -> None:
        # The references keep every id valid while it is a key.
        self.items = list(known)
        self.copies: dict[int, int] = {}
        self._index = {id(item): index for index, item in enumerate(known)}
        self._seen: set[int] = set()
        self._reached: list[int] = []

    def index(self, value: Any) -> int:
        """Only for a container that is already part of the saved boundary."""
        if id(value) not in self._index:
            raise ProgressUnsavable("A workflow value is not part of the saved progress")
        return self._index[id(value)]

    def cell(self, value: Any) -> Any:
        if value is None or type(value) in (str, bool, int) or (type(value) is float and math.isfinite(value)):
            return value
        if type(value) not in (list, dict):
            raise ProgressUnsavable(f"A workflow value of type {type(value).__name__} cannot be saved")
        if id(value) in self.copies:
            return {"c": self.copies[id(value)]}
        index = self._index.setdefault(id(value), len(self.items))
        if index == len(self.items):
            self.items.append(value)
        if index not in self._seen:
            self._seen.add(index)
            self._reached.append(index)
        return {"o": index}

    def shallow(self, value: Any) -> list[Any] | dict[str, Any]:
        if isinstance(value, list):
            return [self.cell(item) for item in value]
        if any(type(key) is not str for key in value):
            raise ProgressUnsavable("A workflow value with a non-text key cannot be saved")
        return {key: self.cell(item) for key, item in value.items()}

    def drain(self) -> dict[int, list[Any] | dict[str, Any]]:
        """Read every container reachable from the cells taken so far."""
        cells: dict[int, list[Any] | dict[str, Any]] = {}
        for index in self._reached:  # grows as nested containers are found
            cells[index] = self.shallow(self.items[index])
        return cells


def _same(left: Any, right: Any) -> bool:
    if type(left) is not type(right) or len(left) != len(right):
        return False
    if isinstance(left, dict):
        if list(left) != list(right):
            return False
        left, right = left.values(), right.values()
    # 1, 1.0 and True are equal but are not the same workflow value.
    return all(type(a) is type(b) and a == b for a, b in zip(left, right, strict=True))


def _value(cell: Any, items: list[Any], copies: Mapping[int, Any] | None = None) -> Any:
    if not isinstance(cell, dict):
        return cell
    ((tag, index),) = cell.items()
    if type(index) is not int or index < 0:
        raise ValueError(tag)
    if tag == "c" and copies is not None:
        return copies[index]
    if tag != "o":
        raise ValueError(tag)
    return items[index]


def _fill(target: Any, cells: Any, items: list[Any], copies: Mapping[int, Any] | None = None) -> None:
    if type(target) is not type(cells):
        raise ValueError("container")
    target.clear()
    if isinstance(target, list):
        target.extend(_value(cell, items, copies) for cell in cells)
    else:
        target.update((key, _value(cell, items, copies)) for key, cell in cells.items())


def _settings(canvas: Canvas) -> tuple[list[Any], list[Any]]:
    """Containers of the frozen configuration, in graph order.

    A loop can assign its configured list itself. Both processes must then
    name the same object. Its content always comes from the frozen graph.
    """
    table = _Table([])
    for component in canvas.components.values():
        for name, value in vars(component["obj"]._param).items():
            if name not in _VALUES and type(value) in (list, dict):
                table.cell(value)
    cells = table.drain()
    return table.items, [cells[index] for index in range(len(table.items))]


def _touched(canvas: Canvas, node: str) -> list[str]:
    """A loop resets its marker. An item appends to the outputs its loop collects."""
    obj = canvas.get_component_obj(node)
    kind = obj.component_name.lower()
    related = obj.get_start() if kind in {"loop", "iteration"} else canvas.components[node].get("parent_id") if kind == "iterationitem" else None
    return [node, related] if related else [node]


def _save_values(table: _Table, obj: ComponentBase) -> dict[str, Any]:
    saved: dict[str, Any] = {}
    for side in ("inputs", "outputs"):
        cells = saved[side] = {}
        for name, slot in obj.get_param(side).items():
            if not isinstance(slot, dict) or "value" not in slot:
                continue
            value = slot["value"]
            if side == "outputs" and name == "_created_time" and isinstance(value, float):
                # The monotonic clock of this process means nothing to another.
                value = time.perf_counter() - value
            if side == "outputs" and name == "content" and isinstance(value, partial):
                # A Message picked its template but reads the values only
                # after every assignment of this batch has been published.
                if value.func != getattr(obj, "_stream", None) or value.keywords or len(value.args) != 1 or type(value.args[0]) is not str:
                    raise ProgressUnsavable("An unread stream cannot be saved")
                cells[name] = {"t": value.args[0]}
            else:
                cells[name] = table.cell(value)
    if obj.component_name.lower() == "iterationitem":
        saved["index"] = obj._idx
    return saved


def _load_values(obj: ComponentBase, saved: dict[str, Any], items: list[Any]) -> None:
    for name, cell in saved["inputs"].items():
        obj.set_input_value(name, _value(cell, items))
    for name, cell in saved["outputs"].items():
        if name == "content" and isinstance(cell, dict) and "t" in cell:
            value: Any = partial(obj._stream, str(cell["t"]))
        else:
            value = _value(cell, items)
        if name == "_created_time" and isinstance(value, float):
            value = time.perf_counter() - value
        obj.set_output(name, value)
    # Invocation clears a saved preview. A restored node has been invoked.
    obj._param.debug_inputs = {}
    if obj.component_name.lower() == "iterationitem":
        if type(saved["index"]) is not int:
            raise ValueError("index")
        obj._idx = saved["index"]


def _save_writes(table: _Table, writes: _VariableWrites) -> dict[str, Any]:
    originals = [(table.index(original), original, local) for original, local in writes.copies.values()]
    table.copies = {id(local): index for index, _, local in originals}
    aliases = {id(local): original for _, original, local in originals}
    copies = []
    for index, original, local in originals:
        changed = changed_slots(original, local, aliases)
        copies.append([index, None if changed is None else table.shallow(changed)])
    return {"copies": copies, "roots": {key: table.cell(writes.roots[key]) for key in writes.replaced}}


def _load_writes(writes: _VariableWrites, saved: dict[str, Any], items: list[Any], copies: dict[int, Any]) -> None:
    for index, changed in saved["copies"]:
        if isinstance(changed, list):
            _fill(copies[index], changed, items, copies)
        elif changed is not None:
            copies[index].update((key, _value(cell, items, copies)) for key, cell in changed.items())
    for key, cell in saved["roots"].items():
        writes.roots[key] = _value(cell, items, copies)
        writes.replaced[key] = None


def finished_answer(document: str | None) -> str:
    """Everything the turn has said, once its last step is saved. Ready for an event."""
    try:
        content = json.loads(document or "")
        if content["v"] == ENGINE and not content["pending"] and content["last"] is not None:
            return _UNSTORABLE.sub("\ufffd", str(content["answer"]))
    except (KeyError, TypeError, ValueError) as error:
        raise ProgressUnreadable("The saved answer cannot be read") from error
    raise ProgressUnreadable("The saved turn has not reached its end")


class TurnProgress:
    """One turn of one frozen graph. ``document`` is None before its first step.

    ``stopped`` is asked wherever v1 would ask for a cancellation. ``leaving``
    asks for the same at the next saved step, so that no work is lost. Neither
    may block or become false again.
    """

    def __init__(
        self,
        journal: Journal,
        graph: str,
        *,
        step: int = 0,
        document: str | None = None,
        results: Mapping[str, str] | None = None,
        answers: Mapping[str, dict[str, Any]] | None = None,
        turns: Mapping[str, dict[int, SavedTurn]] | None = None,
        stopped: Callable[[], bool] = lambda: False,
        leaving: Callable[[], bool] = lambda: False,
    ) -> None:
        self.step = step
        self.answers = answers
        self._stopped = stopped
        self._leaving = leaving
        self._left = False
        # The outputs keep only the last text of a Message. A loop can speak many times.
        self._answer = ""
        self.journal = journal
        self.turns = dict(turns or {})
        self._graph = graph
        self._document = document
        self._results = dict(results or {})
        self._fixed: tuple[list[Any], list[Any]] = [], []
        self._items: list[Any] = []
        self._cells: list[Any] = []

    def stopped(self) -> bool:
        return self._left or self._stopped()

    def dump(self, content: dict[str, Any], *, step: int | None = None, late: bool = False) -> str:
        if not late and self.stopped():
            # A node may have ended early because of it. That is not a result.
            raise ProgressError("The executor was stopped")
        head = {"v": ENGINE, "graph": self._graph, "step": self.step if step is None else step}
        document = json.dumps(head | content, separators=(",", ":"), allow_nan=False)
        if len(document) > _MAX_TEXT:
            raise ProgressUnsavable("The workflow progress is too large")
        return document

    def open(self, document: str) -> dict[str, Any]:
        content = json.loads(document)
        if type(content["v"]) is not int or (content["v"], content["graph"], content["step"]) != (ENGINE, self._graph, self.step):
            raise ValueError("version")
        return content

    def restore(self, canvas: Canvas) -> Place | None:
        """Load the saved boundary into a newly built Canvas, or None for a new turn."""
        self._fixed = _settings(canvas)
        if self._document is None:
            if self.step or self._results or self.turns or self.answers:
                raise ProgressUnreadable("The saved progress is missing")
            return None
        try:
            content = self.open(self._document)
            fixed, cells = self._fixed
            self._items = [*fixed, *([] if isinstance(saved, list) else {} for saved in content["objects"])]
            self._cells = [*cells, *content["objects"]]
            for item, saved in zip(self._items[len(fixed) :], content["objects"], strict=True):
                _fill(item, saved, self._items)
            pending, completed, last = content["pending"], set(content["completed"]), content["last"]
            nodes = canvas.components.keys()
            if len(fixed) != content["settings"] or nodes != content["nodes"].keys() or not nodes >= {*pending, *completed, *([] if last is None else [last])}:
                raise ValueError("graph")
            if not self._results.keys() | self.turns.keys() <= set(pending) or (last is None and not pending):
                raise ValueError("results")
            for name in _STATE:
                setattr(canvas, name, _value(content["state"][name], self._items))
            for node, saved in content["nodes"].items():
                _load_values(canvas.get_component_obj(node), saved, self._items)
            canvas.message_id = str(content["message_id"])
            self._answer = str(content["answer"])
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
            raise ProgressUnreadable("The saved progress cannot be read") from error
        return Place(pending, completed, last)

    def say(self, data: dict[str, Any]) -> None:
        """Collect one message event as v1 joins them. The next boundary saves it."""
        marker = "<think>" if data.get("start_to_think") else "</think>" if data.get("end_to_think") else ""
        self._answer += str(data.get("content") or "") + marker

    async def boundary(self, canvas: Canvas, pending: list[str], completed: set[str], last: str | None) -> None:
        await self._advance(canvas, pending, completed, last, None)

    async def pause(self, canvas: Canvas, forms: list[str], completed: set[str], last: str | None) -> None:
        """The next step begins with these forms. Their answers arrive with the next process."""
        await self._advance(canvas, canvas.path, completed, last, tuple(forms))

    async def _advance(self, canvas: Canvas, pending: list[str], completed: set[str], last: str | None, forms: tuple[str, ...] | None) -> None:
        fixed, cells = self._fixed
        table = _Table(fixed)
        history = [list(entry) if isinstance(entry, tuple) else entry for entry in canvas.history]
        state = {name: table.cell(history if name == "history" else getattr(canvas, name)) for name in _STATE}
        nodes = {node: _save_values(table, component["obj"]) for node, component in canvas.components.items()}
        if not all(_same(table.shallow(item), saved) for item, saved in zip(fixed, cells, strict=True)):
            raise ProgressUnsavable("A component changed the frozen configuration")
        reached = table.drain()
        objects = [reached[index] for index in range(len(fixed), len(table.items))]
        step = self.step + 1
        document = self.dump(
            {
                "pending": pending,
                "completed": sorted(completed),
                "last": last,
                "message_id": canvas.message_id,
                "answer": self._answer,
                "settings": len(fixed),
                "objects": objects,
                "state": state,
                "nodes": nodes,
            },
            step=step,
        )
        try:
            if forms is None:
                await self.journal.boundary(step, document)
            else:
                await self.journal.pause(step, document, forms)
        except Exception as error:
            raise ProgressError("The workflow progress was not saved") from error
        self.step, self._items, self._cells = step, table.items, [*cells, *objects]
        self._results, self.turns, self.answers = {}, {}, None
        self._left = self._leaving()

    async def keep(self, canvas: Canvas, node: str, writes: list[_VariableWrites]) -> None:
        """Save one finished node. An unhandled error or a cancellation is not a result."""
        obj = canvas.get_component_obj(node)
        if error := obj.error():
            handler = obj.exception_handler()
            if "Task has been canceled" in str(error) or not handler or not (handler["goto"] or handler["default_value"]):
                return
            writes = []
        table = _Table(self._items)
        # One invocation stages its assignments at most once.
        assigned = _save_writes(table, writes[0]) if writes else None
        nodes = {key: _save_values(table, canvas.get_component_obj(key)) for key in _touched(canvas, node)}
        known = len(self._items)
        reached = table.drain()
        document = self.dump(
            {
                "node": node,
                "objects": [reached[index] for index in range(known, len(table.items))],
                "changed": [[index, cells] for index, cells in reached.items() if index < known and not _same(cells, self._cells[index])],
                "nodes": nodes,
                "writes": assigned,
            },
        )
        try:
            await self.journal.result(self.step, node, document)
        except Exception as error:
            raise ProgressError("The node result was not saved") from error

    def reuse(self, canvas: Canvas, node: str, writes: list[_VariableWrites]) -> bool:
        """Apply a result of the interrupted batch instead of invoking the node again."""
        document = self._results.get(node)
        if document is None:
            return False
        try:
            content = self.open(document)
            if content["node"] != node or list(content["nodes"]) != _touched(canvas, node):
                raise ValueError("node")
            items = [*self._items, *([] if isinstance(saved, list) else {} for saved in content["objects"])]
            staged, assigned = _VariableWrites(canvas), content["writes"]
            # A new container can already hold this node's own copies.
            copies = {index: staged.copy_value(self._items[index]) for index, _ in assigned["copies"]} if assigned else {}
            for index, saved in [*enumerate(content["objects"], len(self._items)), *content["changed"]]:
                _fill(items[index], saved, items, copies)
            for key, saved in content["nodes"].items():
                _load_values(canvas.get_component_obj(key), saved, items)
            if assigned:
                _load_writes(staged, assigned, items, copies)
                writes.append(staged)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
            raise ProgressUnreadable("The saved node result cannot be read") from error
        return True
