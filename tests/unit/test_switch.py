"""Switch branches run through the real Canvas scheduler without model calls."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import pytest

from agent.canvas import Canvas
from core.utils.redis_conn import REDIS_CONN


def switch_dsl(conditions: list[dict[str, Any]]) -> dict[str, Any]:
    targets = ["Message:case", "Message:later", "Message:else"]
    components = {
        "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["Switch:route"]},
        "Switch:route": {
            "obj": {"component_name": "Switch", "params": {"conditions": conditions, "end_cpn_ids": ["Message:else"]}},
            "upstream": ["begin"],
            "downstream": targets,
        },
    }
    for target in targets:
        components[target] = {
            "obj": {"component_name": "Message", "params": {"content": [target], "stream": False}},
            "upstream": ["Switch:route"],
            "downstream": [],
        }
    return {"components": components, "path": [], "history": [], "retrieval": [], "graph": {"nodes": [{"id": target, "data": {"name": target}} for target in targets]}}


@pytest.fixture
def canvases(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Canvas]]:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    created: list[Canvas] = []
    yield created
    for canvas in created:
        canvas._thread_pool.shutdown(wait=True)


def load(canvases: list[Canvas], conditions: list[dict[str, Any]]) -> Canvas:
    canvas = Canvas(json.dumps(switch_dsl(conditions)), tenant_id="switch-unit")
    canvases.append(canvas)
    return canvas


def assert_branch(canvas: Canvas, events: list[dict[str, Any]], target: str) -> None:
    assert events[-1]["event"] == "workflow_finished"
    assert [event["data"]["content"] for event in events if event["event"] == "message"] == [target]
    assert canvas.path == ["begin", "Switch:route", target]
    branch = canvas.get_component_obj("Switch:route")
    assert branch.output("_next") == [target]
    assert branch.output("next") == [target]
    assert branch.error() is None


@pytest.mark.parametrize("logical_operator", ["and", "or"])
@pytest.mark.parametrize("items", [[], [{"cpn_id": "", "operator": "=", "value": "yes"}]])
async def test_empty_condition_reaches_else(canvases: list[Canvas], logical_operator: str, items: list[dict[str, Any]]) -> None:
    canvas = load(canvases, [{"logical_operator": logical_operator, "items": items, "to": ["Message:case"]}])
    events = [event async for event in canvas.run(query="question")]
    assert_branch(canvas, events, "Message:else")


async def test_empty_condition_does_not_hide_later_matching_branch(canvases: list[Canvas]) -> None:
    canvas = load(
        canvases,
        [
            {"logical_operator": "and", "items": [{"cpn_id": "", "operator": "=", "value": "yes"}], "to": ["Message:case"]},
            {"logical_operator": "and", "items": [{"cpn_id": "begin@answer", "operator": "=", "value": "yes"}], "to": ["Message:later"]},
        ],
    )
    events = [event async for event in canvas.run(query="question", inputs={"answer": {"value": "yes"}})]
    assert_branch(canvas, events, "Message:later")


@pytest.mark.parametrize("answer, expected", [(0, "0"), ("", "")])
async def test_evaluated_falsy_value_still_matches(canvases: list[Canvas], answer: int | str, expected: str) -> None:
    canvas = load(canvases, [{"logical_operator": "and", "items": [{"cpn_id": "begin@answer", "operator": "=", "value": expected}], "to": ["Message:case"]}])
    events = [event async for event in canvas.run(query="question", inputs={"answer": {"value": answer}})]
    assert_branch(canvas, events, "Message:case")


@pytest.mark.parametrize("logical_operator, target", [("and", "Message:else"), ("or", "Message:case")])
async def test_evaluated_and_or_conditions_keep_their_logic(canvases: list[Canvas], logical_operator: str, target: str) -> None:
    canvas = load(
        canvases,
        [
            {
                "logical_operator": logical_operator,
                "items": [{"cpn_id": "sys.query", "operator": "=", "value": value} for value in ["no", "yes"]],
                "to": ["Message:case"],
            }
        ],
    )
    events = [event async for event in canvas.run(query="yes")]
    assert_branch(canvas, events, target)


def test_canceled_switch_does_not_choose_else(canvases: list[Canvas], monkeypatch: pytest.MonkeyPatch) -> None:
    canvas = load(canvases, [{"logical_operator": "and", "items": [], "to": ["Message:case"]}])
    monkeypatch.setattr(canvas, "is_canceled", lambda: True)
    branch = canvas.get_component_obj("Switch:route")
    asyncio.run(branch.invoke_async())
    assert branch.error() == "Task has been canceled"
    assert not branch.output("_next")
    assert not branch.output("next")


@pytest.mark.parametrize("matched", [True, False])
async def test_switch_ignores_removed_nodes_in_either_route(canvases: list[Canvas], matched: bool) -> None:
    route = ["deleted", "Message:later", None, "Message:case", "gone"]
    dsl = switch_dsl([{"logical_operator": "and", "items": [{"cpn_id": "sys.query", "operator": "=", "value": "go"}], "to": route if matched else ["Message:else"]}])
    if not matched:
        dsl["components"]["Switch:route"]["obj"]["params"]["end_cpn_ids"] = route
    canvas = Canvas(json.dumps(dsl), tenant_id="switch-unit")
    canvases.append(canvas)
    events = [event async for event in canvas.run(query="go" if matched else "other")]
    assert canvas.path == ["begin", "Switch:route", "Message:later", "Message:case"]
    assert [event["data"]["component_id"] for event in events if event["event"] == "node_started"] == canvas.path
    assert [event["data"]["content"] for event in events if event["event"] == "message"] == ["Message:later", "Message:case"]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error


async def test_switch_missing_route_fails_without_success_or_else(canvases: list[Canvas]) -> None:
    canvas = load(canvases, [{"logical_operator": "and", "items": [{"cpn_id": "sys.query", "operator": "=", "value": "go"}], "to": ["gone", "removed"]}])
    events = [event async for event in canvas.run(query="go")]
    assert canvas.error and "Switch" in canvas.error
    assert events[-1]["event"] == "node_finished" and events[-1]["data"]["error"] == canvas.error
    assert not any(event["event"] in {"message", "message_end", "workflow_finished", "user_inputs"} for event in events)
    assert canvas.path == ["begin", "Switch:route"]
    assert [role for role, _ in canvas.history] == ["user"]


async def test_switch_mixed_forms_resume_pending_nodes_once_in_order(canvases: list[Canvas]) -> None:
    route = ["removed", "Message:later", "UserFillUp:b", "gone", "Message:case", "formA", "deleted"]
    dsl = switch_dsl([{"logical_operator": "and", "items": [{"cpn_id": "sys.query", "operator": "=", "value": "go"}], "to": route}])
    for key, name in [("UserFillUp:b", "second"), ("formA", "first")]:
        dsl["components"][key] = {
            "obj": {"component_name": "UserFillUp", "params": {"inputs": {name: {"type": "line", "name": name}}, "tips": name}},
            "upstream": ["Switch:route"],
            "downstream": [],
        }
    dsl["components"]["Message:later"]["obj"]["params"]["content"] = ["{formA@first}/{UserFillUp:b@second}"]
    canvas = Canvas(json.dumps(dsl), tenant_id="switch-unit")
    canvases.append(canvas)
    paused = [event async for event in canvas.run(query="go")]
    assert paused[-1]["event"] == "user_inputs" and list(paused[-1]["data"]["inputs"]) == ["second", "first"]
    assert not any(event["event"] in {"workflow_finished", "message"} for event in paused)
    pending = ["UserFillUp:b", "formA", "Message:later", "Message:case"]
    assert canvas.path == pending
    restored = Canvas(str(canvas), tenant_id="switch-unit")
    canvases.append(restored)
    events = [event async for event in restored.run(query="resume", inputs={"first": {"value": "one"}, "second": {"value": "two"}})]
    assert [event["data"]["component_id"] for event in events if event["event"] == "node_started"] == pending
    assert [event["data"]["content"] for event in events if event["event"] == "message"] == ["one/two", "Message:case"]
    assert events[-1]["event"] == "workflow_finished" and not restored.error
    fresh = Canvas(str(restored), tenant_id="switch-unit")
    canvases.append(fresh)
    events = [event async for event in fresh.run(query="another turn")]
    assert [event["data"]["component_id"] for event in events if event["event"] == "node_started"] == ["begin", "Switch:route", "Message:else"]


@pytest.mark.parametrize(
    "left,operator,right,target",
    [
        (None, "contains", "foo", "else"),
        ("text", "contains", None, "case"),
        (None, "not contains", "nil", "case"),
        (None, "start with", None, "case"),
        (123, "end with", "23", "case"),
        (123, "contains", "x", "else"),
    ],
)
async def test_string_conditions_normalize_both_operands(canvases: list[Canvas], monkeypatch: pytest.MonkeyPatch, left: object, operator: str, right: object, target: str) -> None:
    canvas = load(canvases, [{"logical_operator": "and", "items": [{"cpn_id": "source@value", "operator": operator, "value": right}], "to": ["Message:case"]}])
    original = canvas.get_variable_value
    monkeypatch.setattr(canvas, "get_variable_value", lambda name: left if name == "source@value" else original(name))
    events = [event async for event in canvas.run(query="question")]
    assert_branch(canvas, events, f"Message:{target}")
