"""Check a frozen graph before its Run is admitted.

Every route comes from the production ``MultiBranch``. No component is invoked
and no template or stored value is read. A graph is refused only when a step
must fail. Everything else is still checked batch by batch while it runs.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from itertools import product
from typing import Any

from agent.canvas import Canvas
from agent.component.variable_assigner import VariableAssigner
from agent.multibranch import MultiBranch
from api.run_platform.forms import validate_position
from api.run_platform.tools import NO_TOOLS, Tools
from common.variable_utils import normalize_variable_ref

# Their state is only inputs and outputs. An Agent also saves its turns, and is checked further.
_RESUMABLE = {"Begin", "UserFillUp", "Switch", "VariableAssigner", "Loop", "LoopItem", "ExitLoop", "Iteration", "IterationItem", "Message", "Agent"}
_BODY = {"Loop": "LoopItem", "Iteration": "IterationItem"}
_MESSAGE_EFFECTS = ("memory_ids", "auto_play", "output_format")
# Parts of an Agent whose work is not saved turn by turn.
_AGENT_EXTRAS = ("tools", "output_structure", "json_output", "visual_files_var")
# Combinations of undecided routes to follow. A larger graph is left to the runtime checks.
_MAX_STEPS = 5_000

_ID = re.compile(r"\w[\w:-]{0,127}")

_State = tuple[tuple[str, ...], frozenset[str]]


class GraphRefused(ValueError):
    """Names the reason and component IDs only, never configuration or text."""

    def __init__(self, reason: str, **ids: str) -> None:
        super().__init__(reason)
        self.details = {"reason": reason, **ids}


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Invalid or unsupported graph.")


def _mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Invalid or unsupported graph.")
    return value


def _ids(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("Invalid or unsupported graph.")
    return value


def _obj(node: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    obj = _mapping(node.get("obj"))
    kind = obj.get("component_name")
    if not isinstance(kind, str):
        raise ValueError("Invalid or unsupported graph.")
    return kind, _mapping(obj.get("params"))


def _successors(node: dict[str, Any], components: dict[str, Any]) -> list[str]:
    kind, params = _obj(node)
    targets = _ids(node.get("downstream", []))
    if kind == "Switch":
        # The scheduler follows the saved choices and skips a deleted one.
        conditions = params.get("conditions")
        _require(isinstance(conditions, list))
        choices = [target for item in conditions or [] for target in _ids(_mapping(item).get("to"))]
        targets = [target for target in choices + _ids(params.get("end_cpn_ids")) if target in components]
    if params.get("exception_method") and params.get("exception_goto"):
        targets = targets + _ids(params["exception_goto"])
    return targets


def mentioned_servers(snapshot: dict[str, Any]) -> set[str]:
    """The MCP servers of every Agent, also of one that nothing leads to."""
    found: set[str] = set()
    components = snapshot.get("components")
    for node in components.values() if isinstance(components, dict) else ():
        servers = _obj(_mapping(node))[1].get("mcp")
        found.update(str(_mapping(server).get("mcp_id")) for server in (servers if isinstance(servers, list) else ()))
    return found


def _check_agent(key: str, params: dict[str, Any], tools: Tools, urls: Mapping[str, str] | None) -> None:
    """Only an Agent whose every tool belongs to a declared MCP server."""
    servers, outputs = params.get("mcp"), params.get("outputs")
    if not isinstance(servers, list) or not servers or any(params.get(name) for name in _AGENT_EXTRAS) or (isinstance(outputs, dict) and outputs.get("structured")):
        raise GraphRefused("component_not_supported", component_id=key)
    for server in servers:
        names, server_id = _mapping(_mapping(server).get("tools")), str(server.get("mcp_id"))
        url = None if urls is None else urls.get(server_id, "")
        if not names or any(tools.find(server_id, name, url) is None for name in names):
            raise GraphRefused("tool_not_declared", component_id=key)


def executable_graph(snapshot: dict[str, Any], tools: Tools = NO_TOOLS, urls: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Keep only what Begin can reach. A disconnected draft is neither checked nor built.

    ``urls`` says where the servers of ``mentioned_servers`` are now.
    """
    components = _mapping(_mapping(snapshot).get("components"))
    starts = {(node.get("parent_id"), _obj(node)[0]): key for key, node in reversed(components.items()) if isinstance(node, dict) and node.get("parent_id")}
    kept: set[str] = set()
    pending = ["begin"]
    while pending:
        key = pending.pop()
        if key in kept:
            continue
        _require(_ID.fullmatch(key) is not None)
        kept.add(key)
        node = components.get(key)
        if node is None:
            raise GraphRefused("component_not_supported", component_id=key)
        node = _mapping(node)
        kind, params = _obj(node)
        if kind not in _RESUMABLE or (kind == "Begin") != (key == "begin") or (kind == "Message" and any(params.get(name) for name in _MESSAGE_EFFECTS)):
            raise GraphRefused("component_not_supported", component_id=key)
        if kind == "Message":
            # The interactive canvas can infer a reply from the previous node.
            # A resumable run needs an explicit template for dependency analysis.
            _require(bool(params.get("content")))
        if kind == "Agent":
            _check_agent(key, params, tools, urls)
        if kind == "UserFillUp":
            try:
                validate_position(snapshot, (key,))
            except ValueError:
                raise GraphRefused("component_not_supported", component_id=key) from None
        parent = node.get("parent_id")
        if parent:
            _require(isinstance(parent, str) and parent != key)
            pending.append(parent)
        if kind in _BODY.values():
            owner = _obj(_mapping(components.get(parent or "")))[0]
            _require(_BODY.get(owner) == kind)
        if kind in _BODY:
            start = starts.get((key, _BODY[kind]))
            if start is None:
                raise ValueError("Invalid or unsupported graph.")
            pending.append(start)
        pending.extend(_successors(node, components))
    edges = ("upstream", "downstream")
    return snapshot | {
        "components": {key: node | {side: [other for other in node[side] if other in kept] for side in edges if isinstance(node.get(side), list)} for key, node in components.items() if key in kept}
    }


@dataclass(frozen=True, slots=True)
class _Outcome:
    option: tuple[str, ...] | None = None
    ended: bool = False
    error: bool = False
    # Fails at runtime for a reason that is not an incomplete reference.
    unknown: bool = False


@dataclass(frozen=True, slots=True)
class _Step:
    choices: tuple[tuple[str, tuple[str, ...]], ...]
    # None ends the search along this route without a refusal.
    following: _State | None


@dataclass(frozen=True, slots=True)
class _Failure:
    component_id: str
    requires: str

    def ids(self) -> dict[str, str]:
        # A typed reference can hold arbitrary text. Return it only if it reads as an ID.
        return {"component_id": self.component_id} | ({"requires": self.requires} if _ID.fullmatch(self.requires) else {})


def _references(obj: Any) -> Iterator[str]:
    if not isinstance(obj, VariableAssigner):
        yield from obj.iter_variable_references()
        return
    # Whether a "set" template is read depends on the value it replaces. Only
    # a destination and a source operand are always read.
    variables = obj.get_param("variables")
    for item in variables if isinstance(variables, list) else ():
        if isinstance(item, dict) and isinstance(item.get("variable"), str):
            yield item["variable"]
            if item.get("operator") in {"overwrite", "append", "extend"} and isinstance(item.get("parameter"), str):
                yield item["parameter"]


def _shape(node: dict[str, Any]) -> dict[str, Any]:
    """Building an Agent loads its model and its servers. Its routes are those of any component."""
    kind, params = _obj(node)
    if kind != "Agent":
        return node
    routes = {name: value for name, value in params.items() if name.startswith("exception_")}
    return node | {"obj": {"component_name": "Message", "params": {"content": [""]} | routes}}


class _Routes:
    def __init__(self, graph: dict[str, Any]) -> None:
        components = {key: _shape(node) for key, node in graph["components"].items()}
        canvas = Canvas(json.dumps({"components": components, "path": [], "history": [], "retrieval": [], "globals": {}, "variables": {}}))
        self.routes = MultiBranch(canvas)
        self.kinds = self.routes.kinds
        self.objects = {key: node["obj"] for key, node in canvas.components.items()}
        self.needs = {key: self._owners(_references(obj)) for key, obj in self.objects.items()}
        self.outcomes = {key: self._outcomes(key) for key in self.objects}
        self.reach: dict[str, frozenset[str]] = {}

    @staticmethod
    def _owners(references: Iterable[str]) -> list[str]:
        parts = [normalize_variable_ref(ref).partition("@") for ref in references]
        return list(dict.fromkeys(owner for owner, separator, _ in parts if separator))

    def _outcomes(self, key: str) -> list[_Outcome]:
        obj, kind = self.objects[key], self.kinds[key]
        if kind == "switch":
            targets = [item["to"] for item in obj.get_param("conditions")] + [obj.get_param("end_cpn_ids")]
            result = [_Outcome(option=option, unknown=not option) for option in dict.fromkeys(tuple(dict.fromkeys(self.routes._valid(to))) for to in targets)]
        elif kind in {"loopitem", "iterationitem"}:
            result = [_Outcome(), _Outcome(ended=True)]
        else:
            result = [_Outcome()]
        handler = obj.exception_handler()
        if handler and (handler["goto"] or handler["default_value"]):
            result.append(_Outcome(error=True))
        return result

    def _reachable(self, key: str) -> frozenset[str]:
        if key not in self.reach:
            seen: set[str] = set()
            stack = [key]
            while stack:
                node = stack.pop()
                if node in seen:
                    continue
                seen.add(node)
                stack.extend(self.routes._successors(node, selected=False))
                if self.kinds[node] in {"loop", "iteration"}:
                    stack.append(self.objects[node].get_start())
                if parent := self.routes.parents.get(node):
                    stack.append(parent)
            self.reach[key] = frozenset(seen)
        return self.reach[key]

    def _state(self, pending: list[str], completed: set[str]) -> _State:
        # A finished node matters only while something ahead can read it or run it again.
        ahead = frozenset[str]().union(*(self._reachable(key) for key in pending))
        used = ahead.union(owner for key in ahead for owner in self.needs[key])
        return tuple(sorted(set(pending))), frozenset(completed & used)

    def follow(self, state: _State) -> Iterator[_Step | _Failure]:
        pending, completed = state
        try:
            ready, waiting = self.routes.prepare_next_tasks(list(pending), set(completed))
        except ValueError:
            yield _Step((), None)
            return
        # Answers are read before the rest of the batch, as they are at runtime.
        if forms := [key for key in ready if self.kinds[key] == "userfillup"]:
            ready, waiting = forms, [key for key in ready if key not in forms] + waiting
        for key in ready:
            for owner in self.needs[key]:
                if owner not in completed:
                    yield _Failure(key, owner)
                    return
        for combination in product(*(self.outcomes[key] for key in ready)):
            chosen = dict(zip(ready, combination, strict=True))
            choices = tuple((key, outcome.option) for key, outcome in chosen.items() if outcome.option is not None)
            if any(outcome.unknown for outcome in combination):
                yield _Step(choices, None)
                continue
            for key, outcome in chosen.items():
                obj = self.objects[key]
                obj.set_output("_ERROR", "failed" if outcome.error else None)
                if self.kinds[key] == "switch":
                    obj.set_output("_next", list(outcome.option or ()))
                elif self.kinds[key] in {"loopitem", "iterationitem"}:
                    obj._idx = -1 if outcome.ended else 1
            done = set(completed)
            following = self.routes.advance(ready, waiting, done)[1]
            yield _Step(choices, self._state(following, done) if following else None)


def _first_failure(steps: dict[_State, list[_Step]], failures: dict[_State, _Failure], start: _State | None) -> _Failure | None:
    queue, seen = deque([start]), {start}
    while queue:
        state = queue.popleft()
        if state is None:
            continue
        if state in failures:
            return failures[state]
        for step in steps[state]:
            if step.following not in seen:
                seen.add(step.following)
                queue.append(step.following)
    return None


def check_graph(snapshot: dict[str, Any], tools: Tools = NO_TOOLS, urls: Mapping[str, str] | None = None) -> None:
    """Refuse a graph that must stop at an input nobody produced. Never add the missing step."""
    routes = _Routes(executable_graph(snapshot, tools, urls))
    start: _State = (("begin",), frozenset())
    steps: dict[_State, list[_Step]] = {}
    failures: dict[_State, _Failure] = {}
    sources: dict[_State | None, list[_State]] = {}
    queue, count = deque([start]), 0
    while queue:
        state = queue.popleft()
        if state in steps:
            continue
        steps[state] = []
        for step in routes.follow(state):
            if isinstance(step, _Failure):
                failures[state] = step
                break
            count += 1
            if count > _MAX_STEPS:
                return
            steps[state].append(step)
            sources.setdefault(step.following, []).append(state)
            if step.following is not None:
                queue.append(step.following)
    if not failures:
        return

    # Walk back from every way out. What is left can only end in a failure.
    finishing: set[_State | None] = {None}
    back: list[_State | None] = [None]
    while back:
        for source in sources.get(back.pop(), ()):
            if source not in finishing:
                finishing.add(source)
                back.append(source)

    if start not in finishing:
        if failure := _first_failure(steps, failures, start):
            raise GraphRefused("dependency_not_completed", **failure.ids())
        return
    open_options = {choice for state, moves in steps.items() for step in moves if step.following in finishing for choice in step.choices}
    closed = [(state, step, choice) for state, moves in steps.items() for step in moves for choice in step.choices if choice not in open_options]
    # Prefer the choice that closed the route over one made after it was closed.
    closed.sort(key=lambda item: item[0] not in finishing)
    for _, step, (switch, _) in closed:
        if failure := _first_failure(steps, failures, step.following):
            raise GraphRefused("branch_dependency_not_selected", switch_id=switch, **failure.ids())
