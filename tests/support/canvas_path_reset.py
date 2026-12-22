"""A provider-free workflow with two real UserFillUp pause points."""

from typing import Any


def paused_dsl() -> dict[str, Any]:
    nodes = ["begin", "Message:draft", "UserFillUp:first", "Message:approved", "UserFillUp:second", "Message:answer"]
    params: list[dict[str, Any]] = [
        {"prologue": "Start"},
        {"content": ["Draft:{sys.query}"]},
        {"inputs": {"approval": {"type": "line", "name": "Approval"}}, "tips": "Approve {Message:draft@content}"},
        {"content": ["{Message:draft@content}/{UserFillUp:first@approval}"]},
        {"inputs": {"delivery": {"type": "line", "name": "Delivery"}}, "tips": "Deliver {Message:approved@content}"},
        {"content": ["{Message:draft@content}/{UserFillUp:first@approval}/{Message:approved@content}/{UserFillUp:second@delivery}"]},
    ]
    components = {}
    for index, (node, param) in enumerate(zip(nodes, params, strict=True)):
        components[node] = {
            "obj": {"component_name": "Begin" if node == "begin" else node.split(":")[0], "params": param},
            "upstream": nodes[index - 1 : index] if index else [],
            "downstream": nodes[index + 1 : index + 2],
        }
    # This node has not run, but a saved output must survive ordinary turns.
    components["Message:unvisited"] = {
        "obj": {"component_name": "Message", "params": {"content": ["Never run"], "stream": False, "outputs": {"content": {"type": "str", "value": "saved branch"}}}},
        "upstream": [],
        "downstream": [],
    }
    return {"components": components, "path": [], "history": [], "retrieval": []}


def paused_loop_dsl() -> dict[str, Any]:
    """Visit the same form twice, with a session save between each visit."""
    return {
        "components": {
            "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["Loop:repeat"]},
            "Loop:repeat": {"obj": {"component_name": "Loop", "params": {"maximum_loop_count": 2}}, "upstream": ["begin"], "downstream": ["Message:result"]},
            "LoopItem:step": {"obj": {"component_name": "LoopItem", "params": {}}, "parent_id": "Loop:repeat", "upstream": [], "downstream": ["UserFillUp:answer"]},
            "UserFillUp:answer": {
                "obj": {"component_name": "UserFillUp", "params": {"inputs": {"answer": {"type": "line", "name": "Answer"}}}},
                "parent_id": "Loop:repeat",
                "upstream": ["LoopItem:step"],
                "downstream": [],
            },
            "Message:result": {"obj": {"component_name": "Message", "params": {"content": ["Result: {UserFillUp:answer@answer}"]}}, "upstream": ["Loop:repeat"], "downstream": []},
        },
        "path": [],
        "history": [],
        "retrieval": [],
    }


def dag_dsl(edges: dict[str, list[str]]) -> dict[str, Any]:
    """Use real side effects for invocation counts and distinct terminal messages."""
    components: dict[str, Any] = {}
    variables: dict[str, Any] = {}
    for node, downstream in edges.items():
        kind, _, name = node.partition(":")
        params: dict[str, Any] = {}
        if kind == "VariableAssigner":
            variables[name] = {"type": "number", "value": 0}
            params["variables"] = [{"variable": f"env.{name}", "operator": "+=", "parameter": 1}]
        elif kind == "Message":
            params["content"] = [name]
        components[node] = {
            "obj": {"component_name": "Begin" if node == "begin" else kind, "params": params},
            "upstream": [source for source, targets in edges.items() if node in targets],
            "downstream": downstream,
        }
    # Draft runs consume the Web serializer's initialized globals directly.
    globals_ = {"sys.query": "", "sys.user_id": "", "sys.conversation_turns": 0, "sys.files": [], "sys.file_refs": [], "sys.history": []}
    globals_.update({f"env.{name}": variable["value"] for name, variable in variables.items()})
    return {"components": components, "variables": variables, "globals": globals_, "path": [], "history": [], "retrieval": []}
