"""Exercise real scheduling, components and serialized state across pauses."""

import asyncio
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.component.message import Message
from agent.component.variable_assigner import VariableAssigner
from core.utils.redis_conn import REDIS_CONN
from tests.support.canvas_path_reset import dag_dsl, paused_dsl, paused_loop_dsl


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
    begin.invoke(inputs={})
    assert begin.output("question") == "request"
    form.invoke()
    assert "approval" not in form.output() and form.get_input_value("approval") is None
    canvas.globals["sys.query"] = {"question": {"value": False}, "ignored": "other"}
    begin.invoke(inputs={})
    assert begin.output("question") is False and "ignored" not in begin.get_input_elements()
    begin.invoke(inputs={"question": {"value": "explicit"}})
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
        component.invoke(inputs={"payload": {"type": "object", "value": raw}, "note": {"type": "line", "value": "[1,2]"}})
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
    form.invoke(inputs={"approval": {"value": False}})
    assert form.get_input_value("approval") is False and form.output("approval") is False
    form.invoke()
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
