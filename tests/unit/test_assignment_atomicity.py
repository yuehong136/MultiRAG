"""Variable write isolation through the production operators, scheduler and serialized graph."""

import asyncio
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from agent.canvas import Canvas, Graph
from agent.component.message import Message
from agent.component.variable_assigner import VariableAssigner
from tests.support.canvas_path_reset import dag_dsl, paused_loop_dsl

A = "VariableAssigner:left"
B = "VariableAssigner:right"
ANSWER = "Message:answer"


def op(target: str, operator: str, value: Any = None) -> dict[str, Any]:
    return {"variable": target, "operator": operator, "parameter": value}


@pytest.fixture
def canvas(monkeypatch: pytest.MonkeyPatch) -> Iterator[Canvas]:
    monkeypatch.setattr(Graph, "is_canceled", lambda self: False)
    graph = Canvas(json.dumps(dag_dsl({"begin": [A, B], A: [ANSWER], B: [ANSWER], ANSWER: []})))
    graph.globals.update({"env.n": 7, "env.label": "seed", "env.source": {"nested": {"items": [1], "n": 0}}})
    payload = graph.globals["env.source"]
    graph.get_component_obj("begin").set_output("payload", payload)
    graph.get_component_obj("begin").set_output("alias", payload["nested"])
    graph.globals["env.items"] = payload["nested"]["items"]
    try:
        yield graph
    finally:
        graph._thread_pool.shutdown(wait=True)


def assign(graph: Canvas, node: str, *operations: Any) -> VariableAssigner:
    obj = graph.get_component_obj(node)
    assert isinstance(obj, VariableAssigner)
    obj.get_param("variables")[:] = operations
    return obj


def snapshot(graph: Canvas) -> dict[str, Any]:
    stored = json.loads(str(graph))
    return {
        "env": {k: v for k, v in stored["globals"].items() if k.startswith("env.")},
        "outputs": {k: v["value"] for k, v in stored["components"]["begin"]["obj"]["params"]["outputs"].items() if k in ("payload", "alias", "new")},
    }


@pytest.mark.parametrize(
    "failure",
    [
        {},
        None,
        op("env.n", "unknown", 1),
        op("env.n", "overwrite", "env.missing"),
        op("begin@blocked.child", "set", "value"),
        op("env.label", "set", "{env.missing}"),
    ],
)
def test_failed_node_does_not_publish_earlier_mutations_or_new_outputs(canvas: Canvas, failure: Any) -> None:
    payload = canvas.globals["env.source"]
    before = snapshot(canvas)
    obj = assign(
        canvas,
        A,
        op("env.left", "+=", 1),
        op("begin@new", "overwrite", "env.source"),
        op("begin@new.nested.n", "+=", 3),
        op("begin@alias.items", "append", "env.n"),
        op("env.label", "set", "{begin@new.nested.n}"),
        op("begin@blocked", "overwrite", "env.n"),
        failure,
    )
    result = asyncio.run(obj.invoke_async())
    assert result.get("_ERROR")
    assert snapshot(canvas) == before
    assert "blocked" not in canvas.get_component_obj("begin").output()
    assert canvas.globals["env.source"] is payload
    assert payload == {"nested": {"items": [1], "n": 0}}


def test_ordered_success_preserves_aliases_without_mutating_prior_values(canvas: Canvas) -> None:
    old = canvas.globals["env.source"]
    obj = assign(
        canvas,
        A,
        op("begin@new", "overwrite", "env.source"),
        op("begin@new.nested.n", "+=", 3),
        op("begin@alias.items", "append", "env.n"),
        op("env.label", "set", "seen:{begin@payload.nested.n} {env.items}"),
        op("begin@new.nested.ok", "overwrite", "env.label"),
    )
    assert not asyncio.run(obj.invoke_async()).get("_ERROR")
    assert old == {"nested": {"items": [1], "n": 0}}
    payload = canvas.globals["env.source"]
    assert payload is canvas.get_variable_value("begin@new") is canvas.get_variable_value("begin@payload")
    assert payload["nested"] is canvas.get_variable_value("begin@alias")
    assert payload["nested"]["items"] is canvas.globals["env.items"]
    assert payload == {"nested": {"items": [1, 7], "n": 3, "ok": "seen:3 [1, 7]"}}
    saved = snapshot(canvas)
    assert saved["env"]["env.source"] == saved["outputs"]["new"] == saved["outputs"]["payload"] == payload


def test_explicit_error_text_and_operator_error_strings_retain_python_contract(canvas: Canvas) -> None:
    obj = assign(canvas, A, op("env.n", "/=", 0), op("env.label", "set", "previous={env.n}"), op("env.n", "set", "ERROR:VARIABLE_NOT_LIST"))
    assert not asyncio.run(obj.invoke_async()).get("_ERROR")
    assert canvas.globals["env.label"] == "previous=ERROR:DIVIDE_BY_ZERO"
    assert canvas.globals["env.n"] == "ERROR:VARIABLE_NOT_LIST"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("left", "right"),
    [
        (op("{{env.n}}", "+=", 1), op("env.n", "+=", 2)),
        (op("env.n", "+=", 1), op("env.label", "set", "copy:{env.n}")),
        (op("env.n", "+=", 1), op("env.label", "overwrite", "env.n")),
        (op("begin@payload", "clear"), op("begin@payload.nested.n", "+=", 1)),
        (op("begin@payload.nested.n", "+=", 1), op("begin@alias.n", "+=", 1)),
        (op("begin@alias.items", "append", "env.n"), op("env.items", "append", "env.n")),
        (op("begin@alias.n", "+=", 1), op("env.label", "set", "copy:{env.source}")),
        (op("env.items", "append", "env.n"), op("env.label", "overwrite", "begin@payload.nested.items.0")),
    ],
)
async def test_conflicts_are_rejected_before_any_sibling_starts(canvas: Canvas, monkeypatch: pytest.MonkeyPatch, left: dict[str, Any], right: dict[str, Any], reverse: bool) -> None:
    assign(canvas, A, left)
    assign(canvas, B, right)
    if reverse:
        canvas.components["begin"]["downstream"].reverse()
    before = snapshot(canvas)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("conflict must be known before invocation")

    monkeypatch.setattr(VariableAssigner, "_invoke", unexpected)
    events = []
    with pytest.raises(ValueError, match="Conflicting variable assignments"):
        async for event in canvas.run(query="test"):
            events.append(event)
    for kind in ("node_started", "node_finished"):
        assert [e["data"]["component_id"] for e in events if e["event"] == kind] == ["begin"]
    assert not any(e["event"] == "workflow_finished" for e in events)
    assert canvas.path == ["begin"]
    assert snapshot(canvas) == before


@pytest.mark.parametrize("source", ["begin@payload.nested", "begin@new", "begin@payload.missing"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_sibling_paths_merge_even_if_parent_is_new(canvas: Canvas, monkeypatch: pytest.MonkeyPatch, source: str, reverse: bool) -> None:
    assign(canvas, A, op(f"{source}.left", "overwrite", "env.n"), op("env.left", "+=", 1))
    assign(canvas, B, op(f"{source}.right", "overwrite", "env.n"), op("env.right", "set", "{env.left}"))
    if reverse:
        canvas.components["begin"]["downstream"].reverse()
    barrier = threading.Barrier(2, timeout=8)
    original = VariableAssigner._operate

    def parallel(self: VariableAssigner, variable: Any, operator: str, parameter: Any) -> Any:
        if operator == "overwrite":
            barrier.wait()
        return original(self, variable, operator, parameter)

    monkeypatch.setattr(VariableAssigner, "_operate", parallel)
    events = [event async for event in canvas.run(query="test")]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error
    assert canvas.globals["env.left"] == 1 and canvas.globals["env.right"] == "{env.left}"
    output = canvas.get_variable_value(source)
    assert output["left"] == output["right"] == 7
    if source == "begin@payload.nested":
        assert output is canvas.get_variable_value("begin@alias")
        assert output["n"] == 0 and output["items"] == [1]
    restored = Canvas(str(canvas))
    try:
        assert restored.get_variable_value(source) == output
    finally:
        restored._thread_pool.shutdown(wait=True)


async def test_independent_success_is_not_rolled_back_by_failed_sibling(canvas: Canvas) -> None:
    assign(canvas, A, op("begin@payload.nested.left", "overwrite", "env.n"), op("env.left", "+=", 1), {})
    assign(canvas, B, op("begin@alias.right", "overwrite", "env.n"), op("env.right", "+=", 1))
    events = [event async for event in canvas.run(query="test")]
    assert canvas.error and not any(e["event"] == "workflow_finished" for e in events)
    assert canvas.globals["env.left"] == 0 and canvas.globals["env.right"] == 1
    assert canvas.get_variable_value("begin@payload.nested") == {"items": [1], "n": 0, "right": 7}
    assert canvas.get_variable_value("begin@alias") is canvas.get_variable_value("begin@payload.nested")


async def test_readers_never_observe_uncommitted_mutations(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    node = assign(canvas, A, op("env.items", "append", "env.n"), op("begin@alias.n", "+=", 1), op("env.left", "+=", 1))
    entered, release = threading.Event(), threading.Event()
    original = canvas.set_variable_value

    def write(ref: str, value: Any) -> None:
        original(ref, value)
        if ref == "begin@alias.n":
            entered.set()
            assert release.wait(10)

    monkeypatch.setattr(canvas, "set_variable_value", write)
    before = snapshot(canvas)
    task = asyncio.create_task(node.invoke_async())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert snapshot(canvas) == before
    finally:
        release.set()
        result = await task
    assert not result.get("_ERROR")
    assert canvas.globals["env.items"] == [1, 7] and canvas.globals["env.left"] == 1


@pytest.mark.parametrize("case", ["append", "nested", "through-list", "read", "rendered"])
@pytest.mark.parametrize("reverse", [True, False])
async def test_new_aliases_created_in_a_node_still_conflict_with_siblings(canvas: Canvas, case: str, reverse: bool) -> None:
    if reverse:
        canvas.components["begin"]["downstream"].reverse()
    if case == "nested":
        assign(canvas, A, op("begin@new", "overwrite", "env.source"), op("begin@new.nested.n", "+=", 1))
        assign(canvas, B, op("env.label", "overwrite", "begin@alias.n"))
    elif case == "through-list":
        canvas.globals["env.aliases"] = [canvas.globals["env.items"]]
        assign(canvas, A, op("begin@new", "overwrite", "env.aliases"), op("env.left", "overwrite", "begin@new.0"), op("env.left", "append", "env.n"))
        assign(canvas, B, op("env.label", "overwrite", "begin@alias.items.0"))
    else:
        assign(canvas, A, op("env.left", "overwrite", "env.items"), op("env.left", "append", "env.n"))
        if case == "append":
            assign(canvas, B, op("env.right", "overwrite", "env.items"), op("env.right", "append", "env.n"))
        elif case == "read":
            assign(canvas, B, op("env.label", "overwrite", "env.items"))
        else:
            assign(canvas, B, op("env.label", "set", "copied={env.source}"))
    before = snapshot(canvas)
    events = []
    with pytest.raises(ValueError, match="Conflicting variable assignments"):
        async for event in canvas.run(query="test"):
            events.append(event)
    assert [e["data"]["component_id"] for e in events if e["event"] == "node_started"] == ["begin"]
    assert before == snapshot(canvas)


async def test_empty_aliased_roots_separate_on_nested_write(canvas: Canvas) -> None:
    empty: dict[str, Any] = {}
    obj = canvas.get_component_obj("begin")
    obj.set_output("payload", empty)
    obj.set_output("alias", empty)
    assign(canvas, A, op("begin@payload.k", "overwrite", "env.n"))
    assign(canvas, B, op("begin@alias.k", "overwrite", "env.left"))
    events = [e async for e in canvas.run(query="test")]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error
    assert obj.output("payload") == {"k": 7} and obj.output("alias") == {"k": 0} and empty == {}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case", ["empty", "new-alias", "nonempty", "reader"])
async def test_child_write_depends_on_whether_the_aliased_root_is_empty(canvas: Canvas, case: str, reverse: bool) -> None:
    if reverse:
        canvas.components["begin"]["downstream"].reverse()
    shared = {"seed": 1} if case == "nonempty" else {}
    obj = canvas.get_component_obj("begin")
    obj.set_output("payload", {"inner": shared})
    obj.set_output("alias", shared)
    if case == "new-alias":
        canvas.globals["env.blank"] = shared
        obj.set_output("payload", {"seed": 1})
        assign(canvas, A, op("begin@payload.inner", "overwrite", "env.blank"), op("begin@payload.inner.left", "overwrite", "env.n"))
    else:
        assign(canvas, A, op("begin@payload.inner.left", "overwrite", "env.n"))
    assign(canvas, B, op("env.label", "overwrite", "begin@alias.right") if case == "reader" else op("begin@alias.right", "overwrite", "env.left"))
    if case in ("empty", "new-alias"):
        before = snapshot(canvas)
        # Whichever runs first would decide if the root detaches or stays shared.
        events = []
        with pytest.raises(ValueError, match="Conflicting variable assignments"):
            async for event in canvas.run(query="test"):
                events.append(event)
        assert [e["data"]["component_id"] for e in events if e["event"] == "node_started"] == ["begin"]
        assert snapshot(canvas) == before and obj.output("alias") is shared and shared == {}
        return
    events = [event async for event in canvas.run(query="test")]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error
    assert obj.output("alias") is obj.output("payload")["inner"]
    if case == "reader":
        assert canvas.globals["env.label"] is None and obj.output("alias") == {"left": 7}
    else:
        assert obj.output("alias") == {"seed": 1, "left": 7, "right": 0}
    assert "left" not in shared and "right" not in shared


def test_late_worker_after_timeout_cannot_publish(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    from common.connection_utils import timeout

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    node = assign(canvas, A, op("env.items", "append", "env.n"), op("env.left", "+=", 1))
    before = snapshot(canvas)
    original = canvas.set_variable_value

    def write(ref: str, value: Any) -> None:
        original(ref, value)
        if ref == "env.left":
            entered.set()
            try:
                assert release.wait(timeout=5)
            finally:
                finished.set()

    monkeypatch.setattr(canvas, "set_variable_value", write)
    monkeypatch.setenv("ENABLE_TIMEOUT_ASSERTION", "1")
    method = "_evaluate" if hasattr(VariableAssigner, "_evaluate") else "_invoke"
    body = getattr(VariableAssigner, method).__wrapped__
    monkeypatch.setattr(VariableAssigner, method, timeout(0.25, 1)(body))
    try:
        result = asyncio.run(node.invoke_async())
        assert entered.is_set() and "timed out" in result["_ERROR"]
        assert snapshot(canvas) == before
    finally:
        release.set()
        assert finished.wait(timeout=5)
    assert snapshot(canvas) == before


def test_bad_late_setter_does_not_publish_earlier_writes(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    node = assign(canvas, A, op("env.left", "+=", 1), op("begin@payload.nested.n", "+=", 1), op("env.items", "append", "env.n"))
    before = snapshot(canvas)
    original = canvas.set_variable_value

    def write(ref: str, value: Any) -> None:
        original(ref, value)
        if ref == "env.items":
            raise RuntimeError("late write failed")

    monkeypatch.setattr(canvas, "set_variable_value", write)
    assert asyncio.run(node.invoke_async())["_ERROR"] == "late write failed"
    assert snapshot(canvas) == before


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("ref", ["env.left", "begin@alias.n", "env.source", "env.right"])
async def test_declared_message_reads_cannot_race_assigners(canvas: Canvas, reverse: bool, stream: bool, ref: str) -> None:
    order = [A, ANSWER]
    if reverse:
        order.reverse()
    canvas.components["begin"]["downstream"] = order
    canvas.components[A]["downstream"] = []
    assign(canvas, A, op("env.left", "+=", 1), op("begin@payload.nested.n", "+=", 1))
    message = canvas.get_component_obj(ANSWER)
    assert isinstance(message, Message)
    message._param.content = ["seen={" + ref + "}"]
    message._param.stream = stream
    if ref == "env.right":
        events = [event async for event in canvas.run(query="test")]
        assert events[-1]["event"] == "workflow_finished" and not canvas.error
        assert message.output("content") == "seen=0"
        assert canvas.globals["env.left"] == 1
    else:
        events = []
        with pytest.raises(ValueError, match="Conflicting variable assignments"):
            async for event in canvas.run(query="test"):
                events.append(event)
        assert [e["data"]["component_id"] for e in events if e["event"] == "node_started"] == ["begin"]
        assert canvas.globals["env.left"] == 0 and canvas.get_variable_value("begin@alias.n") == 0


def test_mutable_under_tuple_is_not_changed_on_failure(canvas: Canvas) -> None:
    nested = [1]
    canvas.get_component_obj("begin").set_output("wrapper", (nested,))
    node = assign(canvas, A, op("env.left", "overwrite", "begin@wrapper.0"), op("env.left", "append", "env.n"), {})
    assert asyncio.run(node.invoke_async()).get("_ERROR")
    assert nested == [1]
    assert canvas.get_variable_value("begin@wrapper.0") == [1] and canvas.globals["env.left"] == 0


async def test_recursive_result_fails_only_its_owner(canvas: Canvas) -> None:
    canvas.globals["env.cycle"] = []
    assign(canvas, A, op("env.left", "+=", 1), op("env.cycle", "append", "env.cycle"))
    assign(canvas, B, op("env.right", "+=", 1))
    events = [event async for event in canvas.run(query="test")]
    assert canvas.error and not any(e["event"] == "workflow_finished" for e in events)
    assert canvas.globals["env.cycle"] == [] and canvas.globals["env.left"] == 0 and canvas.globals["env.right"] == 1
    assert canvas.get_component_obj(A).error() and not canvas.get_component_obj(B).error()
    assert "env.cycle" in json.loads(str(canvas))["globals"]


@pytest.mark.parametrize("reverse", [False, True])
async def test_new_object_keys_follow_batch_order_despite_opposite_finish(canvas: Canvas, monkeypatch: pytest.MonkeyPatch, reverse: bool) -> None:
    order = [A, B] if not reverse else [B, A]
    canvas.components["begin"]["downstream"] = order
    assign(canvas, A, op("begin@new.left", "overwrite", "env.n"))
    assign(canvas, B, op("begin@new.right", "overwrite", "env.n"))
    finish = threading.Event()
    invoke = VariableAssigner._invoke

    def wait_for_peer(self: VariableAssigner, **kwargs: Any) -> None:
        if self._id == order[0]:
            assert finish.wait(5)
        invoke(self, **kwargs)
        if self._id == order[1]:
            finish.set()

    monkeypatch.setattr(VariableAssigner, "_invoke", wait_for_peer)
    events = [e async for e in canvas.run(query="test")]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error
    assert list(canvas.get_variable_value("begin@new")) == [step.split(":")[1] for step in order]


async def test_failed_node_cannot_leave_a_recursive_alias_on_an_unwritten_root(canvas: Canvas) -> None:
    canvas.globals["env.cycle"] = canvas.globals["env.saved"] = []
    assign(canvas, A, op("env.left", "+=", 1), op("env.cycle", "append", "env.cycle"), op("env.cycle", "clear"))
    assign(canvas, B, op("env.right", "+=", 1))
    events = [event async for event in canvas.run(query="test")]
    assert canvas.error and not any(e["event"] == "workflow_finished" for e in events)
    assert canvas.globals["env.saved"] == [] and canvas.globals["env.left"] == 0 and canvas.globals["env.right"] == 1
    assert canvas.get_component_obj(A).error() and not canvas.get_component_obj(B).error()


async def test_unused_output_shape_does_not_block_a_valid_write(canvas: Canvas) -> None:
    canvas.components["begin"]["downstream"] = [A]
    canvas.get_component_obj(B)._param.outputs = None
    assign(canvas, A, op("env.items", "append", "env.n"))
    events = [e async for e in canvas.run(query="test")]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error
    assert canvas.globals["env.items"] == [1, 7]


def test_clearing_a_detached_temporary_cycle_can_still_commit(canvas: Canvas) -> None:
    canvas.globals["env.temp"] = []
    node = assign(canvas, A, op("env.left", "+=", 1), op("env.temp", "append", "env.temp"), op("env.temp", "clear"))
    assert not asyncio.run(node.invoke_async()).get("_ERROR")
    assert canvas.globals["env.temp"] == [] and canvas.globals["env.left"] == 1
    assert json.loads(str(canvas))["globals"]["env.temp"] == []


async def test_exception_default_does_not_turn_failed_writes_into_success(canvas: Canvas) -> None:
    node = assign(canvas, A, op("env.items", "append", "env.n"), op("env.left", "+=", 1), {})
    node._param.exception_method = "comment"
    node._param.exception_default_value = "fallback"
    assign(canvas, B, op("env.right", "+=", 1))
    events = [event async for event in canvas.run(query="test")]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error
    assert node.output("result") == "fallback"
    assert canvas.globals["env.items"] == [1] and canvas.globals["env.left"] == 0
    assert canvas.globals["env.right"] == 1


@pytest.mark.parametrize("restore", [True, False])
async def test_loop_turns_preserve_runtime_types_and_leave_initial_values_intact(monkeypatch: pytest.MonkeyPatch, restore: bool) -> None:
    monkeypatch.setattr(Graph, "is_canceled", lambda self: False)
    dsl = paused_loop_dsl()
    nodes = dsl["components"]
    loop = "Loop:repeat"
    form = "UserFillUp:answer"
    initial = {"n": 0, "seen": [], "ready": False}
    nodes[loop]["obj"]["params"]["loop_variables"] = [{"variable": "payload", "type": "object", "input_mode": "constant", "value": initial}]
    operations = [op(loop + "@payload.n", "+=", 1), op(loop + "@payload.seen", "append", form + "@answer"), op(loop + "@payload.ready", "set", True)]
    nodes[form]["downstream"] = [A]
    nodes[A] = {"obj": {"component_name": "VariableAssigner", "params": {"variables": operations}}, "parent_id": loop, "upstream": [form], "downstream": []}
    graph = Canvas(json.dumps(dsl))
    try:
        for _ in range(2):
            start = [event async for event in graph.run(query="start")]
            assert start[-1]["event"] == "user_inputs" and graph.get_variable_value(loop + "@payload") == initial
            seen: list[str] = []
            for answer in ("first", "second"):
                if restore:
                    graph._thread_pool.shutdown(wait=True)
                    graph = Canvas(str(graph))
                previous = graph.get_variable_value(loop + "@payload")
                events = [event async for event in graph.run(query="answer", inputs={"answer": {"value": answer}})]
                assert events[-1]["event"] == ("user_inputs" if answer == "first" else "workflow_finished")
                assert [e["data"]["component_id"] for e in events if e["event"] == "node_started"].count(A) == 1
                assert previous["seen"] == seen
                seen.append(answer)
                value = graph.get_variable_value(loop + "@payload")
                assert value == {"n": len(seen), "seen": seen, "ready": True}
                assert value["ready"] is True and type(value["n"]) is int
                assert graph.get_component_obj(loop).get_param("loop_variables")[0]["value"] == initial
                assert json.loads(str(graph))["components"][loop]["obj"]["params"]["outputs"]["payload"]["value"] == value
    finally:
        graph._thread_pool.shutdown(wait=True)


async def test_canceled_batch_cannot_publish_when_executor_finishes(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    canvas.components["begin"]["downstream"] = [A]
    assign(canvas, A, op("env.left", "+=", 1), op("env.items", "append", "env.n"))
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    original = canvas.set_variable_value
    invoke = VariableAssigner._invoke

    def write(ref: str, value: Any) -> None:
        original(ref, value)
        if ref == "env.items":
            entered.set()
            assert release.wait(8)

    def observe_return(self: VariableAssigner, **kwargs: Any) -> None:
        try:
            invoke(self, **kwargs)
        finally:
            done.set()

    async def run() -> None:
        async for event in canvas.run(query="test"):
            assert event["event"] != "workflow_finished"

    monkeypatch.setattr(canvas, "set_variable_value", write)
    monkeypatch.setattr(VariableAssigner, "_invoke", observe_return)
    before = snapshot(canvas)
    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(entered.wait, 4)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        assert await asyncio.to_thread(done.wait, 4)
    assert snapshot(canvas) == before


async def test_marked_canceled_before_publish_discards_the_batch(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    from common.exceptions import TaskCanceledException

    cancelled = threading.Event()
    original = canvas.set_variable_value

    def write(ref: str, value: Any) -> None:
        original(ref, value)
        if ref == "env.left":
            cancelled.set()

    monkeypatch.setattr(canvas, "is_canceled", cancelled.is_set)
    monkeypatch.setattr(canvas, "set_variable_value", write)
    assign(canvas, A, op("env.items", "append", "env.n"), op("env.left", "+=", 1))
    assign(canvas, B, op("env.right", "+=", 1))
    before = snapshot(canvas)
    with pytest.raises(TaskCanceledException):
        async for event in canvas.run(query="test"):
            assert event["event"] != "workflow_finished"
    assert cancelled.is_set() and snapshot(canvas) == before


async def test_a_node_reporting_a_late_error_cannot_publish(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    original = VariableAssigner._invoke

    def fail_late(self: VariableAssigner, **kwargs: Any) -> None:
        original(self, **kwargs)
        if self._id == A:
            raise RuntimeError("after preparing writes")

    monkeypatch.setattr(VariableAssigner, "_invoke", fail_late)
    assign(canvas, A, op("env.items", "append", "env.n"), op("env.left", "+=", 1))
    assign(canvas, B, op("env.right", "+=", 1))
    events = [event async for event in canvas.run(query="test")]
    assert canvas.error and not any(e["event"] == "workflow_finished" for e in events)
    assert canvas.globals["env.left"] == 0 and canvas.globals["env.items"] == [1]
    assert canvas.globals["env.right"] == 1


@pytest.mark.parametrize("ref", ["env.n", "begin@alias.n", "json"])
async def test_overflow_cannot_leave_an_unserializable_assignment(canvas: Canvas, ref: str) -> None:
    operations = [op(ref, "set", 1e308), op(ref, "*=", 2)]
    if ref == "json":
        canvas.get_component_obj("begin").set_output("encoded", '{"items":[1e400]}')
        operations = [op("env.n", "overwrite", "begin@encoded.items")]
    assign(canvas, A, op("env.left", "+=", 1), op("env.items", "append", "env.n"), *operations)
    assign(canvas, B, op("env.right", "+=", 1))
    events = [event async for event in canvas.run(query="test")]
    json.dumps(json.loads(str(canvas)), allow_nan=False)
    assert canvas.error and not any(event["event"] == "workflow_finished" for event in events)
    assert canvas.globals["env.n"] == 7 and canvas.globals["env.items"] == [1]
    assert canvas.globals["env.left"] == 0 and canvas.globals["env.right"] == 1
    assert canvas.get_variable_value("begin@alias.n") == 0
