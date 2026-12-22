"""Use the component implementations, including actual increments and form snapshots."""

import json
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.component.variable_assigner import VariableAssigner
from core.utils.redis_conn import REDIS_CONN
from tests.support.canvas_path_reset import dag_dsl
from tests.support.canvas_routes import ANSWER, DRAFT, FORM, JOIN, SWITCH, A, B, C, parallel_loop_dsl, route_dsl, stream_route


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    invoked: list[str] = []
    original = VariableAssigner._invoke

    def track(self: VariableAssigner, **kwargs: Any) -> None:
        invoked.append(self._id)
        original(self, **kwargs)

    monkeypatch.setattr(VariableAssigner, "_invoke", track)
    yield invoked


def nodes(events: list[dict[str, Any]], kind: str) -> list[str]:
    return [e["data"]["component_id"] for e in events if e["event"] == kind]


async def turn(dsl: dict[str, Any], events: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    canvas = Canvas(json.dumps(dsl), tenant_id="route-unit")
    try:
        async for event in canvas.run(**kwargs):
            events.append(event)
            assert len(events) < 128, "Execution did not stop"
        return json.loads(str(canvas))
    finally:
        canvas._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize("case", ["deep", "wide", "late", "exception", "success", "pause", "loop", "pause-loop", "iteration", "pause-iteration", "exit"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_active_routes_run_once_per_round(calls: list[str], case: str, reverse: bool) -> None:
    dsl = route_dsl(case, reverse)
    events: list[dict[str, Any]] = []
    rounds = 2 if case in {"loop", "iteration", "pause-loop", "pause-iteration"} else 1
    saved = await turn(dsl, events, query="run")
    if "pause" in case:
        for idx in range(rounds):
            assert events[-1]["event"] == "user_inputs"
            assert saved["path"][0] == FORM and calls.count(JOIN) == idx
            saved = await turn(saved, events, query="run", inputs={"confirm": {"value": str(idx)}})
    assert events[-1]["event"] == "workflow_finished"
    starts = nodes(events, "node_started")
    assert Counter(starts) == Counter(nodes(events, "node_finished"))
    assert starts.count("begin") == 1 and starts.count(ANSWER) == 1
    assert calls.count(JOIN) == rounds == saved["globals"]["env.join"] == starts.count(JOIN)
    assert starts.count(SWITCH) == (0 if case in ("exception", "success") else rounds)
    assert starts.count(DRAFT) == int(case == "success")
    assert starts.count(C) == (0 if case in ("wide", "success") else rounds)
    if C in starts:
        assert starts.index(C) < starts.index(JOIN)
    assert saved["history"][-1][1]["content"] == f"visited={rounds}"


@pytest.mark.parametrize("case", ["stale", "stale-resume"])
async def test_unselected_output_never_becomes_a_ready_input(calls: list[str], case: str) -> None:
    dsl = route_dsl(case)
    events: list[dict[str, Any]] = []
    if case == "stale-resume":
        dsl = await turn(dsl, events, query="run")
    with pytest.raises(ValueError, match="dependency"):
        await turn(dsl, events, query="run", inputs={"confirm": {"value": "ok"}})
    assert C not in calls and JOIN not in calls
    assert C not in nodes(events, "node_started")
    assert "inactive-preview" not in json.dumps(events)


@pytest.mark.parametrize("reverse", [False, True])
async def test_frontier_waits_for_an_undecided_route_but_not_its_skipped_branch(calls: list[str], reverse: bool) -> None:
    dsl = route_dsl("late", reverse)
    dsl["components"][DRAFT]["downstream"] = []
    events: list[dict[str, Any]] = []
    saved = await turn(dsl, events, query="skip")
    assert calls == [A, JOIN]
    assert nodes(events, "node_started").count(DRAFT) == 1
    assert saved["globals"]["env.join"] == 1


async def test_ordinary_cycle_below_a_selected_branch_never_reinvokes(calls: list[str]) -> None:
    dsl = route_dsl("deep")
    dsl["components"][C]["downstream"] = [B]
    events: list[dict[str, Any]] = []
    with pytest.raises(ValueError, match="cycle"):
        await turn(dsl, events, query="run")
    assert calls.count(B) <= 1 and all(e["event"] != "workflow_finished" for e in events)


async def test_loop_may_choose_a_different_route_after_a_form(calls: list[str]) -> None:
    events: list[dict[str, Any]] = []
    saved = await turn(route_dsl("pause-loop"), events, query="run")
    assert events[-1]["event"] == "user_inputs"
    saved = await turn(saved, events, query="different", inputs={"confirm": {"value": "yes"}})
    assert events[-1]["event"] == "workflow_finished"
    assert calls.count(A) == 1 and calls.count(B) == 1 and calls.count(JOIN) == 2
    assert nodes(events, "node_started").count(DRAFT) == 1
    assert saved["history"][-1][1]["content"] == "visited=2"


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("parallel", [True, False])
async def test_streams_cannot_span_a_form_pause(calls: list[str], monkeypatch: pytest.MonkeyPatch, kind: str, parallel: bool) -> None:
    from tests.support.deferred_message import FIRST, Probe

    probe = Probe(monkeypatch, "single")
    dsl = stream_route(kind, parallel)
    source = kind + ":source"
    events: list[dict[str, Any]] = []
    paused = await turn(dsl, events, query="run")
    assert events[-1]["event"] == "user_inputs"
    assert probe.calls == (["eager"] if parallel else [])
    assert nodes(events, "node_finished").count(source) == int(parallel)
    saved = await turn(paused, events, query="run", inputs={"confirm": {"value": "ok"}})
    assert saved["history"][-1][1]["content"] == "A[alpha-beta]"
    assert probe.calls == (["eager"] if parallel else ["stream"])
    assert probe.tools == int(kind == "Agent")
    assert nodes(events, "node_started").count(FIRST) == 1
    assert Counter(nodes(events, "node_started")) == Counter(nodes(events, "node_finished"))


async def test_aggregator_skips_unselected_preview_even_after_a_form(calls: list[str]) -> None:
    aggregate = "VariableAggregator:joined"
    graph = dag_dsl({"begin": [SWITCH], SWITCH: [DRAFT, FORM], FORM: [aggregate], DRAFT: [aggregate], aggregate: [ANSWER], ANSWER: []})
    comps = graph["components"]
    comps[SWITCH]["obj"]["params"].update(conditions=[{"logical_operator": "and", "items": [], "to": [DRAFT]}], end_cpn_ids=[FORM])
    comps[FORM]["obj"]["params"].update(inputs={"text": {"type": "line", "name": "Answer"}})
    comps[DRAFT]["obj"]["params"].update(outputs={"content": {"value": "inactive-preview", "type": "str"}})
    comps[aggregate]["obj"]["params"].update(groups=[{"group_name": "answer", "variables": [{"value": DRAFT + "@content"}, {"value": FORM + "@text"}]}])
    comps[ANSWER]["obj"]["params"]["content"] = ["{VariableAggregator:joined@answer}"]
    events: list[dict[str, Any]] = []
    paused = await turn(graph, events, query="run")
    result = await turn(paused, events, query="answer", inputs={"text": {"value": "ok"}})
    assert result["history"][-1][1]["content"] == "ok"
    assert "inactive-preview" not in json.dumps(events)
    assert DRAFT not in nodes(events, "node_started")


async def test_cancelled_route_does_not_enter_the_exception_branch(calls: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    original = VariableAssigner._invoke

    def cancel(self: VariableAssigner, **kwargs: Any) -> None:
        if self._id == B:
            self.set_output("_ERROR", "Task has been canceled")
            return
        original(self, **kwargs)

    monkeypatch.setattr(VariableAssigner, "_invoke", cancel)
    events: list[dict[str, Any]] = []
    state = await turn(route_dsl("exception"), events, query="run")
    assert C not in calls and JOIN not in calls
    assert not any(role == "assistant" for role, _ in state["history"])


@pytest.mark.parametrize("short_circuit", [False, True])
async def test_switch_can_only_consume_a_selected_input(calls: list[str], short_circuit: bool) -> None:
    dsl = route_dsl("deep")
    dsl["components"][DRAFT]["obj"]["params"]["outputs"] = {"content": {"type": "str", "value": "inactive-preview"}}
    cond = dsl["components"][SWITCH]["obj"]["params"]["conditions"][0]
    cond["logical_operator"] = "or"
    cond["items"].append({"cpn_id": DRAFT + "@content", "operator": "not empty"})
    events: list[dict[str, Any]] = []
    await turn(dsl, events, query="run" if short_circuit else "skip")
    assert calls.count(JOIN) == int(short_circuit)
    assert ("workflow_finished" in [ev["event"] for ev in events]) == short_circuit
    assert "inactive-preview" not in json.dumps(events)
    assert Counter(nodes(events, "node_started")) == Counter(nodes(events, "node_finished"))


@pytest.mark.parametrize("target", ["valid", "partly-deleted", "deleted"])
async def test_categorize_routes_use_only_the_selected_live_nodes(calls: list[str], monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    dsl = route_dsl("deep")
    node = dsl["components"][SWITCH]["obj"]
    node["component_name"] = "Categorize"
    ids = {"valid": [A, B, A], "partly-deleted": ["missing", A, B], "deleted": ["missing"]}[target]
    node["params"] = {"category_description": {"Selected": {"to": ids}, "Other": {"to": [DRAFT]}}, "llm_id": "controlled"}
    seen: list[str] = []

    class Model:
        async def async_chat(self, system: str, messages: list[dict[str, Any]], config: dict[str, Any]) -> str:
            seen.append(messages[-1]["content"])
            return "Selected"

    async def build(*args: Any) -> Model:
        return Model()

    monkeypatch.setattr("agent.component.categorize.build_named_bundle_async", build)
    events: list[dict[str, Any]] = []
    await turn(dsl, events, query="run")
    assert len(seen) == 1 and "run" in seen[0]
    assert DRAFT not in nodes(events, "node_started") and "missing" not in nodes(events, "node_started")
    assert calls.count(JOIN) == int(target != "deleted")
    assert ("workflow_finished" in [ev["event"] for ev in events]) == (target != "deleted")


async def test_nested_loops_return_to_their_own_markers(calls: list[str]) -> None:
    from tests.support.canvas_routes import LOOP

    dsl = route_dsl("loop")
    outer, step = "Loop:outer", "LoopItem:outer"
    dsl["components"].update({key: obj for key, obj in dag_dsl({outer: [ANSWER], step: [LOOP]})["components"].items() if key in {outer, step}})
    components = dsl["components"]
    components["begin"]["downstream"] = [outer]
    components[outer]["obj"]["params"]["maximum_loop_count"] = 2
    components[step]["parent_id"] = outer
    components[LOOP].update(parent_id=outer, downstream=[])
    events: list[dict[str, Any]] = []
    state = await turn(dsl, events, query="run")
    assert calls.count(JOIN) == 4
    assert nodes(events, "node_started").count(LOOP) == 2
    assert Counter(nodes(events, "node_started")) == Counter(nodes(events, "node_finished"))
    assert state["history"][-1][1]["content"] == "visited=4"


async def test_caught_error_from_previous_round_does_not_steer_the_next(calls: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    dsl = route_dsl("loop")
    dsl["components"][B]["obj"]["params"].update(exception_method="goto", exception_goto=[DRAFT])
    original = VariableAssigner._invoke
    attempts: list[str] = []

    def fail_once(self: VariableAssigner, **kwargs: Any) -> None:
        if self._id == B and not attempts:
            attempts.append(B)
            raise RuntimeError("first")
        original(self, **kwargs)

    monkeypatch.setattr(VariableAssigner, "_invoke", fail_once)
    events: list[dict[str, Any]] = []
    await turn(dsl, events, query="run")
    assert nodes(events, "node_started").count(DRAFT) == 1
    assert calls.count(C) == 1 and calls.count(JOIN) == 2


async def test_wait_for_branch_before_prompting_for_join(calls: list[str]) -> None:
    dsl = route_dsl("pause")
    nodes_dsl = dsl["components"]
    nodes_dsl[A]["downstream"] = [FORM]
    nodes_dsl[B]["downstream"] = [C]
    nodes_dsl[C]["downstream"] = [FORM]
    nodes_dsl[FORM]["downstream"] = [JOIN]
    nodes_dsl[FORM]["obj"]["params"]["tips"] = "Ready after {env.c}"
    events: list[dict[str, Any]] = []
    saved = await turn(dsl, events, query="run")
    assert events[-1]["event"] == "user_inputs" and events[-1]["data"]["tips"] == "Ready after 1"
    assert saved["path"] == [FORM] and calls.count(C) == 1
    await turn(saved, events, query="next", inputs={"confirm": {"value": "yes"}})
    assert calls.count(JOIN) == 1 and nodes(events, "node_started").count(FORM) == 1


async def test_malformed_condition_has_failure_events_for_the_loop_and_marker(calls: list[str]) -> None:
    from tests.support.canvas_routes import ITEM, LOOP

    dsl = route_dsl("loop")
    dsl["components"][LOOP]["obj"]["params"]["loop_termination_condition"] = [{"operator": "empty"}]
    events: list[dict[str, Any]] = []
    await turn(dsl, events, query="run")
    assert [e["data"]["component_id"] for e in events if e["event"] == "node_finished" and e["data"]["error"]] == [ITEM, LOOP]
    assert Counter(nodes(events, "node_started")) == Counter(nodes(events, "node_finished"))
    assert calls == [] and all(e["event"] != "workflow_finished" for e in events)


async def test_loop_predicate_observes_executed_round_only(calls: list[str]) -> None:
    from tests.support.canvas_routes import LOOP

    dsl = route_dsl("loop")
    dsl["components"][JOIN]["downstream"] = [DRAFT]
    dsl["components"][DRAFT]["downstream"] = []
    dsl["components"][DRAFT]["obj"]["params"].update(content=["done"], outputs={"content": {"type": "str", "value": "old"}})
    dsl["components"][LOOP]["obj"]["params"]["loop_termination_condition"] = [{"variable": DRAFT + "@content", "operator": "not empty"}]
    events: list[dict[str, Any]] = []
    await turn(dsl, events, query="run")
    assert calls.count(JOIN) == 1 and nodes(events, "node_started").count(DRAFT) == 1
    assert events[-1]["event"] == "workflow_finished"


async def test_pause_with_two_forms_waits_for_both_before_reading_values(calls: list[str]) -> None:
    from copy import deepcopy

    second = "UserFillUp:second"
    dsl = route_dsl("pause")
    spec = dsl["components"]
    spec[A]["downstream"] = [second]
    spec[second] = deepcopy(spec[FORM])
    spec[second]["obj"]["params"]["inputs"] = {"other": {"name": "Second", "type": "line"}}
    spec[second].update(upstream=[A], downstream=[JOIN])
    spec[ANSWER]["obj"]["params"]["content"] = ["{UserFillUp:confirm@confirm}/{UserFillUp:second@other}/{env.join}"]
    events: list[dict[str, Any]] = []
    saved = await turn(dsl, events, query="run")
    assert set(events[-1]["data"]["inputs"]) == {"confirm", "other"}
    assert saved["path"] == [second, FORM]
    saved = await turn(saved, events, inputs={"confirm": {"value": "a"}, "other": {"value": "b"}})
    assert saved["history"][-1][1]["content"] == "a/b/1"
    assert Counter(nodes(events, "node_started")) == Counter(nodes(events, "node_finished"))


async def test_reentering_after_an_older_conditional_checkpoint(calls: list[str]) -> None:
    dsl = route_dsl("pause")
    events: list[dict[str, Any]] = []
    saved = await turn(dsl, events, query="run")
    # Older snapshots recorded discovery as an invocation.
    params = saved["components"][FORM]["obj"]["params"]
    params["outputs"]["_elapsed_time"] = {"type": "float", "value": 0.0}
    saved["path"].extend([JOIN, FORM])
    await turn(saved, events, inputs={"confirm": {"value": "yes"}})
    assert nodes(events, "node_started").count(FORM) == 1 and calls.count(JOIN) == 1
    assert events[-1]["event"] == "workflow_finished"


@pytest.mark.parametrize("iteration", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_marker_waiting_beside_form_keeps_its_progress(calls: list[str], iteration: bool, reverse: bool) -> None:
    from tests.support.canvas_routes import ITEM, LOOP, X

    events: list[dict[str, Any]] = []
    saved = await turn(parallel_loop_dsl(iteration, reverse), events, query="run")
    assert events[-1]["event"] == "user_inputs" and set(saved["path"]) == {FORM, ITEM}
    assert calls.count(X) == 1
    saved = await turn(saved, events, inputs={"confirm": {"value": "continue"}})
    assert saved["history"][-1][1]["content"] == "total=2/1" and calls.count(X) == 2
    assert Counter(nodes(events, "node_started")) == Counter(nodes(events, "node_finished"))
    if iteration:
        assert json.dumps(saved["components"][LOOP]["obj"]["params"]["outputs"]["seen"]["value"]) == "[0, false]"


async def test_missing_dependency_inside_loop_settles_parent_without_starting_reader(calls: list[str]) -> None:
    from tests.support.canvas_routes import LOOP

    graph = route_dsl("loop")
    graph["components"][C]["obj"]["params"]["variables"] = [{"variable": "env.c", "operator": "overwrite", "parameter": DRAFT + "@content"}]
    events: list[dict[str, Any]] = []
    with pytest.raises(ValueError, match="dependency"):
        await turn(graph, events, query="run")
    assert C not in calls and C not in nodes(events, "node_started")
    assert Counter(nodes(events, "node_started")) == Counter(nodes(events, "node_finished"))
    assert events[-1]["data"]["component_id"] == LOOP and events[-1]["data"]["error"]
