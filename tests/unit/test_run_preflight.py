"""The admission check agrees with what the real Canvas then does with the same graph."""

import json
import random
from collections.abc import Iterator
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from agent.canvas import Canvas
from api.run_platform import preflight
from api.run_platform.commands import Refused, Rejection
from api.run_platform.forms import first_position
from api.run_platform.preflight import GraphRefused, check_graph, executable_graph
from api.run_platform.tools import NO_TOOLS, ToolPolicy, Tools
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_turns import AGENT, END, agent_dsl
from tests.support.canvas_path_reset import dag_dsl, paused_loop_dsl
from tests.support.canvas_routes import ANSWER, DRAFT, FORM, JOIN, SWITCH, A, B, parallel_loop_dsl, route_dsl

_WEB = json.loads((Path(__file__).parents[1] / "fixtures/run_platform/v2/web_switch.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)


def choose(dsl: dict[str, Any], switch: str, *options: list[str]) -> None:
    """Make the Nth option selectable by setting one variable, with the last as the default."""
    name = switch.partition(":")[2]
    dsl["globals"][f"env.{name}"] = 0
    dsl["variables"][name] = {"type": "number", "value": 0}
    conditions = [{"logical_operator": "and", "items": [{"cpn_id": f"env.{name}", "operator": "=", "value": str(i)}], "to": to} for i, to in enumerate(options[:-1])]
    dsl["components"][switch]["obj"]["params"].update(conditions=conditions, end_cpn_ids=options[-1])


def refusal(dsl: dict[str, Any], tools: Tools = NO_TOOLS) -> dict[str, str] | None:
    try:
        check_graph(dsl, tools)
    except GraphRefused as error:
        return error.details
    return None


async def trace(dsl: dict[str, Any], picks: dict[str, int]) -> tuple[bool, set[str]]:
    """Run the graph for real. False only if a reference to unfinished work stopped it."""
    graph = json.loads(json.dumps(dsl))
    for switch, pick in picks.items():
        name = switch.partition(":")[2]
        graph["globals"][f"env.{name}"] = graph["variables"][name]["value"] = pick
    canvas = Canvas(json.dumps(graph), tenant_id="preflight-unit")
    started: set[str] = set()
    last = ""
    try:
        async for event in canvas.run(query="run"):
            last = event["event"]
            if last == "node_started":
                started.add(event["data"]["component_id"])
    except ValueError as error:
        assert str(error) == "Workflow input dependency has not completed"
        return False, started
    finally:
        canvas._thread_pool.shutdown(wait=True)
    assert not canvas.error and last == "workflow_finished"
    return True, started


async def runs(dsl: dict[str, Any], picks: dict[str, int]) -> bool:
    return (await trace(dsl, picks))[0]


DECLARED = Tools([ToolPolicy("mcp-a", "look", "read", "reusable"), ToolPolicy("mcp-a", "pay", "side_effect", "single_use"), ToolPolicy("mcp-a", "draft", "prepare", "reusable")])


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({}, None),
        ({"mcp": []}, "component_not_supported"),
        ({"tools": [{"component_name": "Email", "params": {}}]}, "component_not_supported"),
        ({"output_structure": {"type": "object"}}, "component_not_supported"),
        ({"outputs": {"structured": {"type": "object"}}}, "component_not_supported"),
        ({"visual_files_var": "sys.files"}, "component_not_supported"),
        ({"mcp": [{"mcp_id": "mcp-a", "tools": {}}]}, "tool_not_declared"),
        ({"mcp": [{"mcp_id": "mcp-b", "tools": {"look": {}}}]}, "tool_not_declared"),
        ({"mcp": [{"mcp_id": "mcp-a", "tools": {"look": {}, "other": {}}}]}, "tool_not_declared"),
        ({"mcp": [{"mcp_id": "mcp-a", "tools": {"draft": {}}}]}, "tool_not_declared"),
    ],
)
def test_only_an_agent_whose_every_tool_is_declared(change: dict[str, Any], reason: str | None) -> None:
    """Checking it reads no model and no server from the configuration tables."""
    dsl = agent_dsl({"mcp-a": ("look",)}, **change)
    assert refusal(dsl, DECLARED) == ({"reason": reason, "component_id": AGENT} if reason else None)
    # Without a declaration from the host there are no Agents at all.
    assert refusal(dsl) == {"reason": reason if reason == "component_not_supported" else "tool_not_declared", "component_id": AGENT}


def test_an_agent_has_the_routes_of_any_component() -> None:
    """The answer reads a node that only runs when the Agent fails, so only that route can finish."""
    other = "Message:other"

    def graph(**routes: Any) -> dict[str, Any]:
        dsl = agent_dsl({"mcp-a": ("look",)}, **routes)
        dsl["components"][END]["obj"]["params"]["content"] = [f"{{{other}@content}}"]
        dsl["components"][other] = {"obj": {"component_name": "Message", "params": {"content": ["sorry"]}}, "upstream": [AGENT], "downstream": []}
        return dsl

    assert refusal(graph(), DECLARED) == {"reason": "dependency_not_completed", "component_id": END, "requires": other}
    assert refusal(graph(exception_method="goto", exception_goto=[other]), DECLARED) is None


def dependent(edge: bool = True, *, reads: bool = True) -> dict[str, Any]:
    """A and B are both offered. B reads A. Selecting B alone never runs A."""
    first, second = "Message:first", "Message:second"
    dsl = dag_dsl({"begin": [SWITCH], SWITCH: [first, second], first: [second] if edge else [], second: []})
    if reads:
        dsl["components"][second]["obj"]["params"]["content"] = ["got {Message:first@content}"]
    choose(dsl, SWITCH, [second], [first, second])
    return dsl


async def test_unselected_dependency_is_refused_and_really_fails() -> None:
    dsl = dependent()
    assert refusal(dsl) == {"reason": "branch_dependency_not_selected", "switch_id": SWITCH, "component_id": "Message:second", "requires": "Message:first"}
    assert not await runs(dsl, {SWITCH: 0})
    assert await runs(dsl, {SWITCH: 1})


@pytest.mark.parametrize("saved", ["alone", "both"])
async def test_graph_saved_by_the_editor(saved: str) -> None:
    dsl = _WEB[saved]
    first_position(dsl)
    expected = {"reason": "branch_dependency_not_selected", "switch_id": SWITCH, "component_id": "Message:b", "requires": "Message:a"}
    assert refusal(dsl) == (expected if saved == "alone" else None)
    canvas = Canvas(json.dumps(dsl), tenant_id="preflight-unit")
    try:
        assert [event async for event in canvas.run(query="only-b")][-1]["event"] == "user_inputs"
        resumed = [event["event"] async for event in canvas.run(query="only-b", inputs={"approved": {"value": "yes"}})] if saved == "both" else []
        if saved == "both":
            assert resumed[-1] == "workflow_finished" and canvas.history[-1][1]["content"] == "B needs A"
        else:
            with pytest.raises(ValueError, match="dependency has not completed"):
                [event async for event in canvas.run(query="only-b", inputs={"approved": {"value": "yes"}})]
    finally:
        canvas._thread_pool.shutdown(wait=True)


async def test_selecting_the_dependency_as_well_is_accepted() -> None:
    dsl = dependent()
    choose(dsl, SWITCH, ["Message:first", "Message:second"], ["Message:first"])
    assert refusal(dsl) is None
    assert await runs(dsl, {SWITCH: 0}) and await runs(dsl, {SWITCH: 1})


async def test_skipping_a_step_joined_only_by_an_edge_is_legal() -> None:
    dsl = dependent(reads=False)
    assert refusal(dsl) is None
    assert await runs(dsl, {SWITCH: 0})


async def test_reference_without_an_edge_is_refused_for_every_route() -> None:
    dsl = dag_dsl({"begin": ["Message:first", "Message:second"], "Message:first": [], "Message:second": []})
    dsl["components"]["Message:second"]["obj"]["params"]["content"] = ["{Message:first@content}"]
    assert refusal(dsl) == {"reason": "dependency_not_completed", "component_id": "Message:second", "requires": "Message:first"}
    assert not await runs(dsl, {})


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case", ["deep", "wide", "late", "exception", "success", "pause", "loop", "pause-loop", "iteration", "pause-iteration", "exit"])
def test_every_working_route_is_accepted(case: str, reverse: bool) -> None:
    assert refusal(route_dsl(case, reverse)) is None


@pytest.mark.parametrize("dsl", [paused_loop_dsl(), parallel_loop_dsl(False), parallel_loop_dsl(True)], ids=["form-loop", "parallel-loop", "parallel-iteration"])
def test_forms_inside_loops_are_accepted(dsl: dict[str, Any]) -> None:
    assert refusal(dsl) is None


@pytest.mark.parametrize("case", ["stale", "stale-resume"])
def test_saved_preview_of_an_unselected_branch_is_not_an_input(case: str) -> None:
    details = refusal(route_dsl(case))
    assert details and details["reason"] == "branch_dependency_not_selected" and details["requires"] == DRAFT


def test_loop_body_may_need_a_choice_made_inside_it() -> None:
    dsl = route_dsl("loop")
    dsl["components"][JOIN]["obj"]["params"]["variables"] = [{"variable": "env.join", "operator": "overwrite", "parameter": A + "@x"}]
    details = refusal(dsl)
    assert details == {"reason": "branch_dependency_not_selected", "switch_id": SWITCH, "component_id": JOIN, "requires": A}


def test_template_of_a_set_operation_is_left_to_the_runtime() -> None:
    dsl = dag_dsl({"begin": [A], A: [ANSWER], ANSWER: []})
    dsl["components"][A]["obj"]["params"]["variables"] = [{"variable": "env.a", "operator": "set", "parameter": "{Message:answer@content}"}]
    assert refusal(dsl) is None


def test_choice_whose_targets_were_deleted_is_left_to_the_runtime() -> None:
    dsl = dependent(reads=False)
    choose(dsl, SWITCH, ["Message:gone"], ["Message:first"])
    assert refusal(dsl) is None


def test_ordinary_cycle_is_left_to_the_runtime() -> None:
    assert refusal(dag_dsl({"begin": [A], A: [B], B: [A]})) is None


def test_disconnected_draft_is_neither_checked_nor_kept() -> None:
    dsl = dag_dsl({"begin": [FORM], FORM: [ANSWER], ANSWER: [], "Agent:draft": [ANSWER], "Unknown:draft": []})
    dsl["components"][FORM]["obj"]["params"].update(inputs={"confirm": {"name": "Confirm", "type": "line"}})
    assert refusal(dsl) is None
    graph = executable_graph(dsl)
    assert set(graph["components"]) == {"begin", FORM, ANSWER}
    assert graph["components"][ANSWER]["upstream"] == [FORM]
    assert "Agent:draft" in dsl["components"] and dsl["components"][ANSWER]["upstream"] == [FORM, "Agent:draft"]


_UNSUPPORTED: list[tuple[str, dict[str, Any]]] = [
    ("Agent:x", {}),
    ("LLM:x", {}),
    ("Invoke:x", {}),
    ("Begin:x", {}),
    ("message:x", {"content": ["x"]}),
    ("Message:x", {"content": ["x"], "memory_ids": ["m"]}),
    ("Message:x", {"content": ["x"], "auto_play": True}),
    ("Message:x", {"content": ["x"], "output_format": "pdf"}),
    ("UserFillUp:x", {"inputs": {"f": {"type": "file"}}}),
    ("UserFillUp:x", {"inputs": {"f": {"type": "line"}}, "tips": "{sys.query}"}),
    ("UserFillUp:x", {"inputs": {}}),
]


@pytest.mark.parametrize(("node", "params"), _UNSUPPORTED, ids=[f"{node}-{'-'.join(params)}" for node, params in _UNSUPPORTED])
@pytest.mark.parametrize("behind_switch", [False, True])
def test_anything_reachable_must_be_resumable(node: str, params: dict[str, Any], behind_switch: bool) -> None:
    dsl = dag_dsl({"begin": [SWITCH], SWITCH: [ANSWER, node], ANSWER: [], node: []} if behind_switch else {"begin": [node], node: []})
    dsl["components"][node]["obj"]["params"] = params
    if behind_switch:
        choose(dsl, SWITCH, [ANSWER], [node])
    assert refusal(dsl) == {"reason": "component_not_supported", "component_id": node}


def test_reason_reaches_the_client_without_configuration_text() -> None:
    dsl = dag_dsl({"begin": [ANSWER], ANSWER: []})
    dsl["components"][ANSWER]["obj"] = {"component_name": "VariableAssigner", "params": {"variables": [{"variable": "env.a", "operator": "overwrite", "parameter": "private words@x"}]}}
    details = refusal(dsl)
    assert details == {"reason": "dependency_not_completed", "component_id": ANSWER}
    reply = Refused(422, "RUN_OPERATION_UNSUPPORTED", details=details).reply()
    assert isinstance(reply.body, Rejection) and reply.status == 422
    assert reply.body.error.details == details and reply.body.error.message == "Run request could not be fulfilled."
    assert "private" not in reply.body.model_dump_json()


@pytest.mark.parametrize(
    "change",
    [
        lambda nodes: nodes.pop("begin"),
        lambda nodes: nodes.update({"begin": None}),
        lambda nodes: nodes["begin"].update(downstream="Message:answer"),
        lambda nodes: nodes["begin"].pop("obj"),
        lambda nodes: nodes[ANSWER].update(parent_id=ANSWER),
        lambda nodes: nodes[ANSWER].update(obj={"component_name": "LoopItem", "params": {}}),
        lambda nodes: nodes[ANSWER].update(obj={"component_name": "Loop", "params": {}}),
        lambda nodes: nodes[ANSWER].update(obj={"component_name": "Switch", "params": {"conditions": [{"to": None}], "end_cpn_ids": []}}),
        lambda nodes: nodes[ANSWER].update(obj={"component_name": "Message", "params": {"content": []}}),
        lambda nodes: nodes[ANSWER].update(obj={"component_name": "Message", "params": {}}),
    ],
)
def test_malformed_graph_is_a_plain_refusal(change: Any) -> None:
    dsl = dag_dsl({"begin": [ANSWER], ANSWER: []})
    change(dsl["components"])
    with pytest.raises(ValueError):
        check_graph(dsl)


def test_missing_target_names_the_component() -> None:
    assert refusal(dag_dsl({"begin": ["Message:gone"]})) == {"reason": "component_not_supported", "component_id": "Message:gone"}


def test_many_independent_choices_stay_cheap_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    switches = [f"Switch:s{i}" for i in range(24)]
    edges: dict[str, list[str]] = {"begin": [switches[0]]}
    for i, switch in enumerate(switches):
        left, right, after = f"Message:l{i}", f"Message:r{i}", f"Message:j{i}"
        edges |= {switch: [left, right], left: [after], right: [after], after: switches[i + 1 : i + 2]}
    dsl = dag_dsl(edges)
    for i, switch in enumerate(switches):
        choose(dsl, switch, [f"Message:l{i}"], [f"Message:r{i}"])
    # Finished branches nobody reads are forgotten, so the choices do not multiply.
    monkeypatch.setattr(preflight, "_MAX_STEPS", 200)
    dsl["components"]["Message:j23"]["obj"]["params"]["content"] = ["{Message:l23@content}"]
    details = refusal(dsl)
    assert details and details["switch_id"] == "Switch:s23" and details["requires"] == "Message:l23"
    monkeypatch.setattr(preflight, "_MAX_STEPS", 10)
    assert refusal(dsl) is None


def _random_graph(seed: int) -> tuple[dict[str, Any], dict[str, list[list[str]]]]:
    pick = random.Random(seed)
    names = [("Switch:n" if pick.random() < 0.5 else "Message:n") + str(i) for i in range(pick.randint(5, 8))]
    names[-1] = f"Message:n{len(names) - 1}"
    edges: dict[str, list[str]] = {name: [] for name in ("begin", *names)}
    above: dict[str, set[str]] = {"begin": set()}
    for i, name in enumerate(names):
        parents = pick.sample(["begin", *names[:i]], min(i + 1, pick.randint(1, 3)))
        above[name] = set(parents).union(*(above[parent] for parent in parents))
        for parent in parents:
            edges[parent].append(name)
    for i, name in enumerate(names):
        if name.startswith("Switch") and not edges[name]:
            edges[name] = pick.sample(names[i + 1 :], 1)
    dsl = dag_dsl(edges)
    options: dict[str, list[list[str]]] = {}
    for i, name in enumerate(names):
        if name.startswith("Switch"):
            options[name] = [pick.sample(edges[name], pick.randint(1, max(1, len(edges[name]) - 1))) for _ in range(2)]
            choose(dsl, name, *options[name])
            continue
        # Read a sibling offered by the same choice, or something drawn upstream. Either can be left out.
        siblings = {other for targets in edges.values() if name in targets for other in targets}
        pool = [other for other in names[:i] if other.startswith("Message") and (other in siblings or (other in above[name] and pick.random() < 0.7))]
        if pool and pick.random() < 0.6:
            dsl["components"][name]["obj"]["params"]["content"] = [f"{{{pick.choice(pool)}@content}}"]
    return dsl, options


@pytest.fixture
def quiet(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    with caplog.at_level("CRITICAL"):
        yield


@pytest.mark.parametrize("block", range(3))
async def test_random_graphs_match_every_real_run(quiet: None, block: int) -> None:
    """Both directions: a refused choice fails in every run, and each other choice can succeed."""
    seen = {"accepted": 0, "branch_dependency_not_selected": 0, "dependency_not_completed": 0}
    for seed in range(block * 100, block * 100 + 100):
        dsl, options = _random_graph(seed)
        details = refusal(dsl)
        seen[details["reason"] if details else "accepted"] += 1
        results = []
        outcomes: dict[tuple[str, frozenset[str]], list[bool]] = {}
        for combination in product(*(range(len(targets)) for targets in options.values())):
            picks = dict(zip(options, combination, strict=True))
            succeeded, started = await trace(dsl, picks)
            results.append(succeeded)
            for switch in started & picks.keys():
                outcomes.setdefault((switch, frozenset(options[switch][picks[switch]])), []).append(succeeded)
        closed = {switch for (switch, _), done in outcomes.items() if not any(done)}
        if not any(results):
            assert details and details["reason"] == "dependency_not_completed", seed
        elif closed:
            assert details and details["reason"] == "branch_dependency_not_selected" and details["switch_id"] in closed, seed
        else:
            assert details is None, seed
    assert min(seen.values()) >= 3, seen
