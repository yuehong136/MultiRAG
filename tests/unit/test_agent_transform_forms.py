"""The saved form and the actual async debug/run path must agree."""

import json
from typing import Any

import pytest

from agent.canvas import Canvas


@pytest.fixture(autouse=True)
def local_canvas(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)


def graph(kind: str, **params: Any) -> Canvas:
    return Canvas(
        json.dumps(
            {
                "components": {
                    "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["node_1"]},
                    "node_1": {"obj": {"component_name": kind, "params": params}, "upstream": ["begin"], "downstream": []},
                },
                "globals": {"sys.query": "", "sys.user_id": "", "sys.conversation_turns": 0, "sys.files": [], "sys.history": [], "env.target": "unchanged", "env.source": False},
                "path": [],
                "retrieval": [],
            }
        )
    )


async def test_variable_assignment_debug_input_is_ephemeral() -> None:
    saved = [{"variable": "env.target", "operator": "set", "parameter": "constant"}]
    canvas = graph("VariableAssigner", variables=saved)
    with canvas._thread_pool:
        assert canvas.get_component_input_form("node_1") == {"items": {"name": "Items", "type": "line"}}
        node = canvas.get_component_obj("node_1")
        test = [{"variable": "env.target", "operator": "overwrite", "parameter": "env.source"}]
        result = await node.invoke_async(items=json.dumps(test))
        assert not result.get("_ERROR")
        assert canvas.globals["env.target"] is False and node._param.variables == saved
        await node.invoke_async()
        assert canvas.globals["env.target"] == "constant"
        bad = await node.invoke_async(items=json.dumps([*test, {}]))
        assert bad.get("_ERROR") and canvas.globals["env.target"] == "constant"


@pytest.mark.parametrize("method", ["split", "merge"])
async def test_transform_debug_and_real_workflow(method: str) -> None:
    script = "{{ sys.query }} + {sys.query}" if method == "merge" else "{env.ignored}"
    canvas = graph("StringTransform", method=method, split_ref="sys.query", script=script, delimiters=[","])
    with canvas._thread_pool:
        node = canvas.get_component_obj("node_1")
        if method == "merge":
            assert canvas.get_component_input_form("node_1") == {"sys.query": {"name": "sys.query", "type": "line"}}
            debug = await node.invoke_async(**{"sys.query": "{env.source}"})
            assert debug["result"] == "{env.source} + {env.source}"
        else:
            assert canvas.get_component_input_form("node_1") == {"line": {"name": "String", "type": "line"}}
            canvas.globals["sys.query"] = "unused"
            assert (await node.invoke_async(line=""))["result"] == [""]
        events = [event async for event in canvas.run(query="one,two")]
        assert events[-1]["event"] == "workflow_finished" and not canvas.error
        assert node.output("result") == ("one,two + one,two" if method == "merge" else ["one", "two"])
        assert node._param.script == script


@pytest.mark.parametrize("query", ["begin@obj@name", ["{{ begin@obj@name }}"], ["{begin@obj@name} {env.more}", "env.more"]])
async def test_data_form_and_invocation_use_same_reference_names(query: str | list[str]) -> None:
    canvas = graph("DataOperations", operations="select_keys", select_keys=["count"], query=query)
    with canvas._thread_pool:
        node = canvas.get_component_obj("node_1")
        form = canvas.get_component_input_form("node_1")
        assert form["begin@obj@name"] == {"name": "begin@obj@name", "type": "line"}
        keys = ["begin@obj@name"]
        if isinstance(query, list) and len(query) > 1:
            keys.append("env.more")
        assert list(form) == keys
        canvas.get_component_obj("begin").set_output("obj@name", {"count": 1})
        canvas.globals["env.more"] = {"count": 0}
        expected = [{"count": 1}] + ([{"count": 0}, {"count": 0}] if len(keys) > 1 else [])
        assert (await node.invoke_async())["result"] == expected
        debug = await node.invoke_async(**{"begin@obj@name": '[{"count":false}]'})
        assert debug["result"] == [{"count": False}, *expected[1:]]
        assert node._param.query == query


def test_constant_forms_need_no_runtime_values() -> None:
    for canvas in [graph("StringTransform", method="merge", script="constant"), graph("DataOperations", query=[])]:
        with canvas._thread_pool:
            assert canvas.get_component_input_form("node_1") == {}


async def test_list_query_debug_then_saved_run() -> None:
    canvas = graph("ListOperations", query="env.source", operations="head", operations_version=2, n=2)
    with canvas._thread_pool:
        assert canvas.get_component_input_form("node_1") == {"query": {"name": "Query", "type": "line"}}
        canvas.globals["env.source"] = ["saved"]
        node = canvas.get_component_obj("node_1")
        for raw in ["[false,0,2]", [False, 0, 2]]:
            result = await node.invoke_async(query=raw)
            assert result["result"] == [False, 0] and result["first"] is False and result["last"] == 0
        invalid = await node.invoke_async(query="{}")
        assert invalid["_ERROR"] and invalid["result"] == []
        result = await node.invoke_async()
        assert result["result"] == ["saved"] and not result.get("_ERROR")


async def test_variable_aggregator_debug_then_saved_run() -> None:
    groups = [{"group_name": "answer", "variables": ["env.source", {"value": "env.target"}]}]
    canvas = graph("VariableAggregator", groups=groups)
    with canvas._thread_pool:
        assert canvas.get_component_input_form("node_1") == {"variables": {"name": "Variables", "type": "line"}}
        node = canvas.get_component_obj("node_1")
        for raw in [json.dumps([False, 0, {"nested": True}]), {"env.target": {"nested": True}}]:
            result = await node.invoke_async(variables=raw)
            assert result["answer"] == {"nested": True}
        invalid = await node.invoke_async(variables="true")
        assert invalid["_ERROR"] and not invalid.get("answer")
        result = await node.invoke_async()
        assert result["answer"] == "unchanged" and not result.get("_ERROR") and node._param.groups == groups
