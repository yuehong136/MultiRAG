"""Exercise real scheduling, components and serialized state across pauses."""

import asyncio
import json
import threading
from collections.abc import Iterator
from contextlib import nullcontext
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.component.message import Message
from agent.component.variable_assigner import VariableAssigner
from core.utils.redis_conn import REDIS_CONN
from tests.support.canvas_path_reset import dag_dsl, nested_assignment_dsl, paused_dsl, paused_loop_dsl


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Canvas]]:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    canvases: list[Canvas] = []
    yield canvases
    for canvas in canvases:
        canvas._thread_pool.shutdown(wait=True)


def load(runtime: list[Canvas], dsl: dict[str, Any]) -> Canvas:
    canvas = Canvas(json.dumps(dsl), tenant_id="unit-owner")
    runtime.append(canvas)
    return canvas


def messages(events: list[dict[str, Any]]) -> str:
    return "".join(event["data"]["content"] for event in events if event["event"] == "message")


async def test_two_pauses_keep_completed_outputs_without_recomputing(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    original = Message._invoke_async

    async def track(self: Message, **kwargs: Any) -> None:
        calls.append(self._id)
        await original(self, **kwargs)

    monkeypatch.setattr(Message, "_invoke_async", track)
    canvas = load(runtime, paused_dsl())
    first = [event async for event in canvas.run(query="email")]
    assert messages(first) == "Draft:email"
    assert first[-1]["event"] == "user_inputs" and first[-1]["data"]["tips"] == "Approve Draft:email"
    assert canvas.path == ["UserFillUp:first"]
    canvas = load(runtime, json.loads(str(canvas)))
    canvas.get_component_obj("UserFillUp:first").set_output("obsolete", "old result")
    events = canvas.run(query="confirm", inputs={"approval": {"value": "yes"}})
    assert (await anext(events))["event"] == "workflow_started"
    assert canvas.get_variable_value("UserFillUp:first@obsolete") is None
    assert canvas.get_variable_value("Message:draft@content") == "Draft:email"
    second = [event async for event in events]
    assert messages(second) == "Draft:email/yes"
    assert second[-1]["event"] == "user_inputs" and second[-1]["data"]["tips"] == "Deliver Draft:email/yes"
    assert canvas.path == ["UserFillUp:second"]
    canvas = load(runtime, json.loads(str(canvas)))
    final = [event async for event in canvas.run(query="send", inputs={"delivery": {"value": "sent"}})]
    assert messages(final) == "Draft:email/yes/Draft:email/yes/sent"
    assert final[-1]["event"] == "workflow_finished"
    assert calls == ["Message:draft", "Message:approved", "Message:answer"]
    assert canvas.get_variable_value("Message:unvisited@content") == "saved branch"
    assert [role for role, _ in canvas.history] == ["user", "user", "user", "assistant"]
    assert canvas.globals["sys.conversation_turns"] == 3


async def test_completed_path_is_reset_before_a_fresh_message(runtime: list[Canvas]) -> None:
    dsl = paused_dsl()
    dsl["components"]["Message:draft"]["downstream"] = []
    canvas = load(runtime, dsl)
    assert messages([event async for event in canvas.run(query="one")]) == "Draft:one"
    assert canvas.path == ["begin", "Message:draft"]
    canvas = load(runtime, json.loads(str(canvas)))
    canvas.get_component_obj("Message:draft").set_output("obsolete", "clear on rerun")
    events = canvas.run(query="two")
    assert (await anext(events))["event"] == "workflow_started"
    assert canvas.get_variable_value("Message:draft@content") is None
    assert canvas.get_variable_value("Message:draft@obsolete") is None
    assert canvas.get_variable_value("Message:unvisited@content") == "saved branch"
    assert messages([event async for event in events]) == "Draft:two"
    assert canvas.globals["sys.conversation_turns"] == 2


@pytest.mark.parametrize("keep_memory", [False, True])
def test_full_reset_clears_every_component_and_pending_path(runtime: list[Canvas], keep_memory: bool) -> None:
    dsl = paused_dsl()
    dsl["path"] = ["UserFillUp:second"]
    canvas = load(runtime, dsl)
    canvas.history = [["user", "prior user"]]
    canvas.memory = [["question", "answer", "summary"]]
    for component in canvas.components.values():
        component["obj"].set_input_value("runtime", "prior input")
        component["obj"].set_output("runtime", "prior output")
    canvas.reset(mem=keep_memory)
    assert canvas.path == []
    assert bool(canvas.history) is keep_memory and bool(canvas.memory) is keep_memory
    assert all(component["obj"].get_input_value("runtime") is None and component["obj"].output("runtime") is None for component in canvas.components.values())
    assert canvas.get_variable_value("Message:unvisited@content") is None


async def test_missing_pending_component_cannot_restart_workflow(runtime: list[Canvas]) -> None:
    canvas = load(runtime, paused_dsl())
    assert [event async for event in canvas.run(query="first")][-1]["event"] == "user_inputs"
    saved = json.loads(str(canvas))
    saved["path"] = ["UserFillUp:missing"]
    resumed = load(runtime, saved)
    with pytest.raises(ValueError, match="missing pending component"):
        await anext(resumed.run(query="continue"))
    assert resumed.globals["sys.conversation_turns"] == 1
    assert resumed.get_variable_value("Message:draft@content") == "Draft:first"


def test_initial_query_only_populates_begin_fields(runtime: list[Canvas]) -> None:
    dsl = paused_dsl()
    dsl["components"]["begin"]["obj"]["params"]["inputs"] = {"question": {"type": "line"}}
    canvas = load(runtime, dsl)
    begin = canvas.get_component_obj("begin")
    form = canvas.get_component_obj("UserFillUp:first")
    canvas.globals["sys.query"] = "request"
    asyncio.run(begin.invoke_async(inputs={}))
    assert begin.output("question") == "request"
    asyncio.run(form.invoke_async())
    assert "approval" not in form.output() and form.get_input_value("approval") is None
    canvas.globals["sys.query"] = {"question": {"value": False}, "ignored": "other"}
    asyncio.run(begin.invoke_async(inputs={}))
    assert begin.output("question") is False and "ignored" not in begin.get_input_elements()
    asyncio.run(begin.invoke_async(inputs={"question": {"value": "explicit"}}))
    assert begin.output("question") == "explicit"
    canvas.add_user_input({"问题": False})
    assert canvas.globals["sys.history"][-1] == 'user: {"问题": false}'


async def test_parallel_siblings_wait_for_both_outputs_before_join(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch) -> None:
    slow_started, fast_done = asyncio.Event(), asyncio.Event()
    completed: list[str] = []
    original = Message._invoke_async

    async def track(self: Message, **kwargs: Any) -> None:
        if self._id == "Message:slow":
            slow_started.set()
            await asyncio.wait_for(fast_done.wait(), timeout=5)
        if self._id == "Message:fast":
            await asyncio.wait_for(slow_started.wait(), timeout=5)
        await original(self, **kwargs)
        completed.append(self._id)
        if self._id == "Message:fast":
            fast_done.set()

    monkeypatch.setattr(Message, "_invoke_async", track)
    siblings = ["Message:slow", "Message:fast"]
    nodes = {"begin": {"obj": {"component_name": "Begin", "params": {"prologue": ""}}, "upstream": [], "downstream": siblings}}
    for node in siblings:
        nodes[node] = {"obj": {"component_name": "Message", "params": {"content": [node]}}, "upstream": ["begin"], "downstream": ["Message:join"]}
    nodes["Message:join"] = {"obj": {"component_name": "Message", "params": {"content": ["{Message:slow@content}+{Message:fast@content}"]}}, "upstream": siblings, "downstream": []}
    canvas = load(runtime, {"components": nodes, "path": [], "history": [], "retrieval": []})
    events = [event async for event in canvas.run(query="both")]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error
    assert completed == ["Message:fast", "Message:slow", "Message:join"]
    assert canvas.get_variable_value("Message:join@content") == "Message:slow+Message:fast"


@pytest.mark.parametrize(("raw", "expected"), [('{"nested":[0,false,null]}', {"nested": [0, False, None]}), ("[1,2]", [1, 2]), ({"value": 1}, {"value": 1}), ("{", "{"), (" ", " ")])
def test_declared_json_inputs_reach_begin_and_followup(runtime: list[Canvas], raw: Any, expected: Any) -> None:
    dsl = paused_dsl()
    dsl["components"]["begin"]["obj"]["params"]["inputs"] = {"payload": {"type": "object"}}
    canvas = load(runtime, dsl)
    for node in ("begin", "UserFillUp:first"):
        component = canvas.get_component_obj(node)
        asyncio.run(component.invoke_async(inputs={"payload": {"type": "object", "value": raw}, "note": {"type": "line", "value": "[1,2]"}}))
        assert component.output("payload") == expected
        assert component.output("note") == "[1,2]"


async def test_two_loop_pauses_survive_snapshot_and_restart(runtime: list[Canvas]) -> None:
    canvas = load(runtime, paused_loop_dsl())
    for _ in range(2):
        start = [event async for event in canvas.run(query="start")]
        assert start[-1]["event"] == "user_inputs", start
        canvas = load(runtime, json.loads(str(canvas)))
        first = [event async for event in canvas.run(query="answer", inputs={"answer": {"value": "first"}, "sibling": {"value": "unrelated"}})]
        assert first[-1]["event"] == "user_inputs"
        assert set(first[-1]["data"]["inputs"]) == {"answer"}
        assert first[-1]["data"]["inputs"]["answer"].get("value") is None
        canvas = load(runtime, json.loads(str(canvas)))
        second = [event async for event in canvas.run(query="answer", inputs={"answer": {"value": "second"}})]
        assert second[-1]["event"] == "workflow_finished", second[-1]
        assert messages(second) == "Result: second"


def test_wait_form_reentry_clears_answers_but_keeps_optional_upload(runtime: list[Canvas]) -> None:
    dsl = paused_dsl()
    fields = dsl["components"]["UserFillUp:first"]["obj"]["params"]["inputs"]
    fields["optional"] = {"type": "file", "optional": True, "value": ["known-id"]}
    fields["required"] = {"type": "file", "value": ["old-id"]}
    form = load(runtime, dsl).get_component_obj("UserFillUp:first")
    asyncio.run(form.invoke_async(inputs={"approval": {"value": False}}))
    assert form.get_input_value("approval") is False and form.output("approval") is False
    asyncio.run(form.invoke_async())
    assert form.get_input_value("approval") is None
    assert form.get_input_value("required") is None
    assert form.get_input_value("optional") == ["known-id"]


async def test_fresh_turn_keeps_only_begin_and_unvisited_inputs(runtime: list[Canvas]) -> None:
    dsl = paused_dsl()
    dsl["components"]["Message:draft"]["downstream"] = []
    canvas = load(runtime, dsl)
    _ = [event async for event in canvas.run(query="first")]
    for name in ("begin", "Message:draft", "Message:unvisited"):
        canvas.get_component_obj(name).set_input_value("cached", "first")
    events = canvas.run(query="second")
    assert (await anext(events))["event"] == "workflow_started"
    assert canvas.get_component_obj("begin").get_input_value("cached") == "first"
    assert canvas.get_component_obj("Message:draft").get_input_value("cached") is None
    assert canvas.get_component_obj("Message:unvisited").get_input_value("cached") == "first"
    assert messages([event async for event in events]) == "Draft:second"


A, B, C, JOIN, X = (f"VariableAssigner:{name}" for name in ("a", "b", "c", "join", "x"))


def node_events(events: list[dict[str, Any]], kind: str) -> list[str]:
    return [event["data"]["component_id"] for event in events if event["event"] == kind]


@pytest.mark.parametrize("deep", [False, True])
async def test_dag_join_runs_once_after_all_active_predecessors(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch, deep: bool) -> None:
    edges = {"begin": [A, B], A: [JOIN, X], B: [C] if deep else [JOIN], JOIN: ["Message:answer"], X: [], "Message:answer": []}
    if deep:
        edges[C] = [JOIN]
    dsl = dag_dsl(edges)
    dsl["components"]["Message:answer"]["obj"]["params"]["content"] = ["count={env.join}"]
    canvas = load(runtime, dsl)
    canvas.reset()
    assert not canvas.get_component_obj(JOIN).get_input_elements()
    blocked, release = threading.Event(), threading.Event()
    calls: list[str] = []
    original = VariableAssigner._invoke

    def track(self: VariableAssigner, **kwargs: Any) -> None:
        calls.append(self._id)
        if self._id == C:
            blocked.set()
            assert release.wait(timeout=10)
        original(self, **kwargs)

    monkeypatch.setattr(VariableAssigner, "_invoke", track)
    events: list[dict[str, Any]] = []

    async def collect() -> None:
        async for event in canvas.run(query="join"):
            events.append(event)

    task = asyncio.create_task(collect())
    try:
        if deep:
            assert await asyncio.to_thread(blocked.wait, 5)
            assert JOIN not in node_events(events, "node_started")
            assert JOIN not in calls and canvas.globals["env.join"] == 0
    finally:
        release.set()
        await task
    expected = ["begin", A, B, X, *([C] if deep else []), JOIN, "Message:answer"]
    assert calls.count(JOIN) == 1 and canvas.globals["env.join"] == 1
    assert node_events(events, "node_started") == node_events(events, "node_finished") == canvas.path == expected
    assert messages(events) == "count=1"
    assert events[-1]["event"] == "workflow_finished" and not canvas.error


async def test_dag_ignores_unreachable_predecessor_and_isolated_draft(runtime: list[Canvas]) -> None:
    canvas = load(runtime, dag_dsl({"begin": [A], A: [JOIN], X: [JOIN], C: [], JOIN: ["Message:answer"], "Message:answer": []}))
    canvas.reset()
    events = [event async for event in canvas.run(query="drafts")]
    assert node_events(events, "node_started") == node_events(events, "node_finished") == canvas.path == ["begin", A, JOIN, "Message:answer"]
    assert canvas.globals["env.join"] == 1 and canvas.globals["env.x"] == canvas.globals["env.c"] == 0
    assert messages(events) == "answer"


@pytest.mark.parametrize("slow", ["Message:join", "Message:x"])
@pytest.mark.parametrize(
    ("left", "right", "ordered"),
    [
        (["Message:join", "Message:x"], ["Message:join"], ["Message:x", "Message:join"]),
        (["Message:x", "Message:join"], ["Message:join"], ["Message:x", "Message:join"]),
        (["Message:join"], ["Message:join", "Message:x"], ["Message:join", "Message:x"]),
        (["Message:join"], ["Message:x"], ["Message:join", "Message:x"]),
    ],
)
async def test_dag_multiple_terminals_keep_last_path_answer(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch, slow: str, left: list[str], right: list[str], ordered: list[str]) -> None:
    canvas = load(runtime, dag_dsl({"begin": [A, B], A: left, B: right, "Message:join": [], "Message:x": []}))
    canvas.reset()
    first_done = asyncio.Event()
    completed: list[str] = []
    original = Message._invoke_async

    async def track(self: Message, **kwargs: Any) -> None:
        if self._id == slow:
            await asyncio.wait_for(first_done.wait(), timeout=5)
        await original(self, **kwargs)
        completed.append(self._id)
        first_done.set()

    monkeypatch.setattr(Message, "_invoke_async", track)
    events = [event async for event in canvas.run(query="answers")]
    assert completed == [next(node for node in ordered if node != slow), slow]
    assert node_events(events, "node_started") == node_events(events, "node_finished") == canvas.path == ["begin", A, B, *ordered]
    assert messages(events) == "".join(node.split(":")[1] for node in ordered)
    assert events[-1]["event"] == "workflow_finished"
    expected = ordered[-1].split(":")[1]
    assert events[-1]["data"]["outputs"]["content"] == expected
    assert canvas.history[-1][1]["content"] == expected
    assert canvas.globals["sys.history"][-1] == f"assistant: {canvas.history[-1][1]}"


@pytest.mark.parametrize("problem", ["missing edge", "cycle", "draft input", "sibling input"])
async def test_invalid_dag_cannot_report_success_or_start_invalid_node(runtime: list[Canvas], problem: str) -> None:
    dsl = dag_dsl({"begin": [A], A: ["Message:answer"], X: [], "Message:answer": []})
    nodes = dsl["components"]
    if problem == "missing edge":
        nodes[A]["downstream"].append("Message:missing")
    elif problem == "cycle":
        nodes["Message:answer"]["downstream"] = [A]
    else:
        if problem == "sibling input":
            nodes[A]["downstream"].insert(0, X)
        nodes["Message:answer"]["obj"]["params"]["content"] = [f"{{{X}@result}}"]
    canvas = load(runtime, dsl)
    canvas.reset()
    events: list[dict[str, Any]] = []
    with pytest.raises(ValueError, match=r"missing|cycle|dependency"):
        async for event in canvas.run(query="invalid"):
            events.append(event)
            assert len(events) < 20
    assert "Message:answer" not in node_events(events, "node_started")
    assert not any(event["event"] == "workflow_finished" for event in events)
    assert all(role != "assistant" for role, _ in canvas.history)


async def test_dag_failed_predecessor_never_releases_join(runtime: list[Canvas]) -> None:
    dsl = dag_dsl({"begin": [A, B], A: [JOIN], B: [C], C: [JOIN], JOIN: ["Message:answer"], "Message:answer": []})
    dsl["components"][C]["obj"]["params"]["variables"] = [{}]
    canvas = load(runtime, dsl)
    events = [event async for event in canvas.run(query="error")]
    assert JOIN not in node_events(events, "node_started") and canvas.globals["env.join"] == 0
    assert canvas.error and not messages(events)
    assert not any(event["event"] == "workflow_finished" for event in events)
    assert [role for role, _ in canvas.history] == ["user"]


async def test_exception_goto_still_selects_only_the_error_path(runtime: list[Canvas]) -> None:
    dsl = dag_dsl({"begin": [A], A: [JOIN], JOIN: [], "Message:error": []})
    dsl["components"][A]["obj"]["params"].update(variables=[{}], exception_method="goto", exception_goto=["Message:error"])
    canvas = load(runtime, dsl)
    events = [event async for event in canvas.run(query="error")]
    assert node_events(events, "node_started") == ["begin", A, "Message:error"]
    assert messages(events) == "error" and events[-1]["event"] == "workflow_finished"


async def test_close_between_batches_does_not_release_pending_join(runtime: list[Canvas]) -> None:
    canvas = load(runtime, dag_dsl({"begin": [A, B], A: [JOIN], B: [C], C: [JOIN], JOIN: []}))
    events = canvas.run(query="close")
    async for event in events:
        assert event["event"] != "workflow_finished"
        if event["event"] == "node_finished" and event["data"]["component_id"] == C:
            await events.aclose()
            break
    else:
        pytest.fail("the longer branch never finished")
    assert JOIN not in canvas.path and canvas.globals["env.join"] == 0
    assert [role for role, _ in canvas.history] == ["user"]


@pytest.mark.parametrize("op", ["overwrite", "append", "extend", "target", "template", "missing"])
@pytest.mark.parametrize("first", [True, False])
async def test_assignment_checks_the_whole_batch_before_reading_draft_outputs(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch, op: str, first: bool) -> None:
    draft = "Message:draft"
    dsl = dag_dsl({"begin": [A, B] if first else [B, A], A: [], B: [], draft: []})
    ref = " {{Message:draft@payload.nested.items}} "
    assignment = {"variable": "env.b", "operator": op, "parameter": ref}
    if op == "target":
        assignment.update(variable=ref, operator="clear")
    elif op == "template":
        dsl["components"][B]["obj"]["params"]["variables"][0].update(operator="overwrite", parameter="sys.query")
        assignment.update(operator="set", parameter="text {Message:draft@content}")
    elif op == "missing":
        assignment.update(operator="overwrite", parameter="Message:missing@content")
    dsl["components"][B]["obj"]["params"]["variables"].append(assignment)
    canvas = load(runtime, dsl)
    canvas.get_component_obj(draft).set_output("payload", {"nested": {"items": ["inactive-preview"]}})

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("rejected batch read or invoked a component")

    monkeypatch.setattr(canvas.get_component_obj(draft), "output", forbidden)
    for node in (A, B):
        obj = canvas.get_component_obj(node)
        monkeypatch.setattr(obj, "thoughts", forbidden)
        monkeypatch.setattr(obj, "get_input", forbidden)
        monkeypatch.setattr(obj, "_invoke", forbidden)
    events: list[dict[str, Any]] = []
    with pytest.raises(ValueError, match="dependency"):
        async for event in canvas.run(query="invalid"):
            events.append(event)
    assert canvas.path == node_events(events, "node_started") == node_events(events, "node_finished") == ["begin"]
    assert canvas.globals["env.a"] == canvas.globals["env.b"] == 0
    assert "inactive-preview" not in json.dumps(events)


@pytest.mark.parametrize("failure", ["message", "descriptor", "arguments", "thoughts"])
async def test_late_input_error_precedes_all_batch_starts(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    bad = "Message:bad" if failure == "message" else B
    dsl = dag_dsl({"begin": [A, bad], A: [], bad: [], X: []})
    params = dsl["components"][bad]["obj"]["params"]
    if failure == "message":
        params["content"] = [f"{{{X}@preview}}"]
    elif failure == "descriptor":
        params["inputs"] = {"source": {"_cpn_id": X, "value": "inactive-preview"}}
    canvas = load(runtime, dsl)

    def fail_input(*args: Any, **kwargs: Any) -> None:
        raise ValueError("bad arguments")

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("must not read or invoke before admission")

    monkeypatch.setattr(canvas.get_component_obj(X), "output", unexpected)
    monkeypatch.setattr(canvas.get_component_obj(A), "_invoke", unexpected)
    if failure in {"arguments", "thoughts"}:
        monkeypatch.setattr(canvas.get_component_obj(bad), "get_input" if failure == "arguments" else "thoughts", fail_input)
    events: list[dict[str, Any]] = []
    with pytest.raises(ValueError, match="bad arguments" if failure in {"arguments", "thoughts"} else "dependency"):
        async for event in canvas.run(query="invalid"):
            events.append(event)
    assert node_events(events, "node_started") == node_events(events, "node_finished") == canvas.path == ["begin"]
    assert canvas.globals["env.a"] == 0


async def test_assignment_completed_nested_read_write_and_literals_resolve_once(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch) -> None:
    dsl = dag_dsl({"begin": [A], A: [B], B: [], X: []})
    dsl["globals"].update({"env.dest": "", "env.array": [], "env.literal": ""})
    dsl["components"][B]["obj"]["params"]["variables"] = [
        {"variable": "{{VariableAssigner:a@payload.nested.text}}", "operator": "overwrite", "parameter": "sys.query"},
        {"variable": "env.dest", "operator": "overwrite", "parameter": "{VariableAssigner:a@payload.nested.text}"},
        {"variable": "env.array", "operator": "append", "parameter": "env.dest"},
        {"variable": "env.array", "operator": "extend", "parameter": "VariableAssigner:a@payload.nested.items"},
        {"variable": "env.literal", "operator": "set", "parameter": "VariableAssigner:x@unused"},
        {"variable": "env.b", "operator": "set", "parameter": "{VariableAssigner:x@unused}"},
        {"variable": "VariableAssigner:a@payload.nested.number", "operator": "set", "parameter": "{VariableAssigner:x@unused}"},
    ]
    canvas = load(runtime, dsl)
    canvas.get_component_obj(A).set_output("payload", {"nested": {"text": "old", "items": ["second"], "number": 0}})
    obj = canvas.get_component_obj(B)
    get_input, get_value = obj.get_input, canvas.get_variable_value
    calls, refs = [], []

    def inputs() -> dict[str, Any]:
        calls.append(B)
        return get_input()

    def value(ref: str) -> Any:
        refs.append(ref)
        return get_value(ref)

    monkeypatch.setattr(obj, "get_input", inputs)
    monkeypatch.setattr(canvas, "get_variable_value", value)
    events = [event async for event in canvas.run(query="new")]
    assert calls == [B]
    assert refs.count("sys.query") == refs.count("{VariableAssigner:a@payload.nested.text}") == 1
    assert not any("VariableAssigner:x" in ref for ref in refs)
    assert node_events(events, "node_started") == node_events(events, "node_finished") == ["begin", A, B]
    assert canvas.get_component_obj(A).output("payload")["nested"]["text"] == canvas.globals["env.dest"] == "new"
    assert canvas.get_component_obj(A).output("payload")["nested"]["number"] == "{VariableAssigner:x@unused}"
    assert canvas.globals["env.array"] == ["new", "second"]
    assert canvas.globals["env.literal"] == "VariableAssigner:x@unused" and canvas.globals["env.b"] == "{VariableAssigner:x@unused}"


@pytest.mark.parametrize("change", ["clear", "overwrite", "set", "none", "increment"])
async def test_nested_assignment_checks_the_type_at_the_set_operation(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    canvas = load(runtime, nested_assignment_dsl(change))
    get, put = canvas.get_variable_value, canvas.set_variable_value
    reads: list[str] = []
    writes: list[str] = []

    def read(ref: str) -> Any:
        reads.append(ref)
        return get(ref)

    def write(ref: str, value: Any) -> None:
        writes.append(ref)
        put(ref, value)

    monkeypatch.setattr(canvas, "get_variable_value", read)
    monkeypatch.setattr(canvas, "set_variable_value", write)
    events: list[dict[str, Any]] = []
    if change in {"none", "increment"}:
        events = [event async for event in canvas.run(query="check")]
        assert node_events(events, "node_started") == node_events(events, "node_finished") == ["begin", A, B, "Message:answer"]
        assert writes == ["begin@payload", *(["{begin@payload.n}"] if change == "increment" else []), "begin@payload.n", "env.dest"]
        assert reads.count("begin@payload.n") == 2
        assert canvas.globals["env.dest"] == "copy:{Message:draft@content}"
        assert messages(events) == "dest=copy:{Message:draft@content}"
    else:
        with pytest.raises(ValueError, match="dependency"):
            async for event in canvas.run(query="check"):
                events.append(event)
        assert node_events(events, "node_started") == node_events(events, "node_finished") == ["begin", A]
        assert reads == ["begin@payload", "env.start"] and writes == ["begin@payload"]
        assert canvas.get_component_obj("begin").output("payload") == canvas.globals["env.start"] == {"n": 0}
        assert canvas.globals["env.dest"] == "initial" and canvas.globals["env.source"] == {"n": "after"}
        assert not messages(events) and canvas.history == [("user", "check")]
    assert "Message:draft@content" not in reads


@pytest.mark.parametrize(
    ("prior", "interpolates"),
    [
        ([("begin@payload", "clear", None)], True),
        ([(" {{begin@payload.left}} ", "overwrite", "env.source")], True),
        ([("begin@payload.left", "set", {"n": 42})], False),
        ([("begin@payload.left", "set", {"n": "changed"})], True),
        ([("begin@payload.left", "clear", None), ("begin@payload.left", "overwrite", "env.start")], False),
        ([("begin@payload.left.n", "set", "first"), ("begin@payload", "overwrite", "env.other")], False),
        ([("begin@payload.left.n", "clear", None)], False),
        ([("begin@payload.left.n", "/=", 0)], True),
        ([("begin@payload.left.n", "+=", 1)], False),
        ([("begin@payload.leftover", "clear", None)], False),
        ([("begin@payload.right", "clear", None)], False),
        ([("begin@payload2", "clear", None)], False),
        ([("env.source", "overwrite", "env.start"), ("begin@payload.left", "overwrite", "env.source")], False),
    ],
)
def test_nested_assignment_preview_respects_key_boundaries_and_replacements(runtime: list[Canvas], prior: list[tuple[str, str, Any]], interpolates: bool) -> None:
    canvas = load(runtime, nested_assignment_dsl("none"))
    canvas.globals["env.other"] = {"left": {"n": 9}}
    begin = canvas.get_component_obj("begin")
    begin.set_output("payload", {"left": {"n": 0}, "right": {"n": 1}, "leftover": {"n": 2}})
    begin.set_output("payload2", {"left": {"n": "other"}})
    obj = canvas.get_component_obj(B)
    template = {"variable": "{begin@payload.left.n}", "operator": "set", "parameter": "copy:{Message:draft@content}"}
    obj.get_param("variables")[:] = [*({"variable": ref, "operator": op, "parameter": value} for ref, op, value in prior), template]
    before = str(canvas)
    assert ("Message:draft@content" in list(obj.iter_variable_references())) is interpolates
    assert str(canvas) == before
    # Compare with the real operation on this isolated Canvas, independent of scheduling.
    obj._invoke()
    assert begin.output("payload")["left"]["n"] == ("copy:inactive-preview" if interpolates else template["parameter"])


@pytest.mark.parametrize("change", ["empty", "shared", "append", "drop-head", "drop-tail", "extend", "index", "json", "remove-first", "remove-last", "dynamic", "known-null", "list", "literal-json"])
async def test_nested_assignment_tracks_aliases_without_live_reads_or_writes(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    canvas = load(runtime, nested_assignment_dsl(change))
    events: list[dict[str, Any]] = []
    stream = canvas.run(query="check")
    async for event in stream:
        events.append(event)
        if event["event"] == "node_finished" and event["data"]["component_id"] == A:
            break
    begin = canvas.get_component_obj("begin")
    node = canvas.get_component_obj(B)
    before = str(canvas)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("preflight must not evaluate templates, run operators or use live getters/setters")

    with monkeypatch.context() as patch:
        for method in ("get_value_with_variable", "get_variable_value", "set_variable_value"):
            patch.setattr(canvas, method, unexpected)
        for method in ("_invoke", "_operate", "_clear", "_set", "_append", "_extend"):
            patch.setattr(node, method, unexpected)
        for method in ("output", "set_output"):
            patch.setattr(begin, method, unexpected)
        references = list(node.iter_variable_references())
    assert str(canvas) == before
    blocked = change in {"empty", "append", "drop-head", "drop-tail", "remove-first", "remove-last", "dynamic"}
    assert ("Message:draft@content" in references) is blocked
    if blocked:
        with pytest.raises(ValueError, match="dependency"):
            async for event in stream:
                events.append(event)
        assert node_events(events, "node_started") == node_events(events, "node_finished") == ["begin", A]
        assert begin.output("other") == canvas.globals["env.start"] == {"empty": {}, "append": [], "drop-head": [], "drop-tail": []}.get(change, 0)
        assert canvas.globals["env.dest"] == "initial" and not messages(events)
    else:
        events.extend([event async for event in stream])
        assert events[-1]["event"] == "workflow_finished"
        assert node_events(events, "node_started") == node_events(events, "node_finished") == ["begin", A, B, "Message:answer"]
        assert messages(events) == "dest=copy:{Message:draft@content}"


@pytest.mark.parametrize(
    ("operator", "parameter", "needs_source"),
    [
        ("append", "env.num", True),
        ("extend", "env.items", True),
        ("remove_first", None, True),
        ("remove_last", None, True),
        ("+=", 1, True),
        ("clear", None, True),
        ("overwrite", "env.num", False),
    ],
)
def test_unknown_rendered_child_is_not_a_stored_null(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch, operator: str, parameter: Any, needs_source: bool) -> None:
    canvas = load(runtime, nested_assignment_dsl("dynamic"))
    node = canvas.get_component_obj(B)
    node.get_param("variables")[2].update(operator=operator, parameter=parameter)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("preview rendered a template")

    monkeypatch.setattr(canvas, "get_value_with_variable", unexpected)
    refs = list(node.iter_variable_references())
    assert ("Message:draft@content" in refs) is needs_source
    assert canvas.globals["env.dest"] == "initial"


@pytest.mark.parametrize(
    ("method", "fails", "last", "answer"),
    [
        ("goto", True, "Message:error", "error"),
        ("goto", False, "Message:answer", "model reply"),
        ("comment", True, "Message:answer", "fallback"),
        ("", True, None, ""),
    ],
)
async def test_agent_round_error_uses_only_configured_edge(runtime: list[Canvas], monkeypatch: pytest.MonkeyPatch, method: str, fails: bool, last: str | None, answer: str) -> None:
    from agent.component.llm import LLM

    class Model:
        max_length = 4096

        async def async_chat(self, *args: Any, **kwargs: Any) -> str:
            return "**ERROR**: [GraphRunError] exceeds max steps" if fails else "model reply"

    model = Model()
    monkeypatch.setattr(LLM, "_load_chat_model", lambda self: (model, None))
    dsl = dag_dsl({"begin": ["Agent:test"], "Agent:test": ["Message:answer"], "Message:answer": [], "Message:error": []})
    nodes = dsl["components"]
    nodes["Agent:test"]["obj"]["params"].update(
        llm_id="fixture",
        prompts=[{"role": "user", "content": "{sys.query}"}],
        max_rounds=1,
        exception_method=method,
        exception_goto=["Message:error"] if method == "goto" else [],
        exception_default_value="fallback" if method == "comment" else "",
    )
    # A static successor in the unhandled case must not start. Handled
    # calls may have a streaming reader, but must resolve before dispatch.
    if method:
        nodes["Message:answer"]["obj"]["params"]["content"] = ["{Agent:test@content}"]
    if method == "goto":
        nodes["Message:error"]["upstream"] = ["Agent:test"]
    canvas = load(runtime, dsl)
    events = []
    with nullcontext() if last else pytest.raises(RuntimeError, match="Model execution failed"):
        async for event in canvas.run(query="question"):
            events.append(event)
    route = ["begin", "Agent:test"] + ([last] if last else [])
    assert node_events(events, "node_started") == route
    assert messages(events) == answer
    assert bool(canvas.error) == (last is None)
    if last:
        assert events[-1]["event"] == "workflow_finished"
