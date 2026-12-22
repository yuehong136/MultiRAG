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


def nested_assignment_dsl(change: str) -> dict[str, Any]:
    """Seed a completed output, then exercise ordered writes before a possible template read."""
    first, second = "VariableAssigner:a", "VariableAssigner:b"
    dsl = dag_dsl({"begin": [first], first: [second], second: ["Message:answer"], "Message:answer": [], "Message:draft": []})
    alias_inputs: dict[str, Any] = {"empty": {}, "shared": {"k": 1}, "append": [], "drop-head": [], "drop-tail": [], "extend": [], "index": [7], "json": '{"n":8}'}
    alias_inputs.update({"remove-first": 0, "remove-last": 0, "dynamic": 0, "known-null": '{"n":null}', "list": [7], "literal-json": 0})
    variables = {"obj": {"n": 7}, "start": alias_inputs.get(change, {"n": 0}), "source": {"n": "after"}, "dest": "initial", "num": 7, "items": [7]}
    for name, value in variables.items():
        kind = {dict: "object", str: "string", list: "array", int: "number"}[type(value)]
        dsl["variables"][name] = {"type": kind, "value": value}
        dsl["globals"]["env." + name] = value
    nodes = dsl["components"]
    nodes["Message:draft"]["obj"]["params"].update(content=["draft"], outputs={"content": {"type": "str", "value": "inactive-preview"}})
    nodes["Message:answer"]["obj"]["params"]["content"] = ["dest={env.dest}"]

    def op(target: str, operator: str, parameter: Any = None) -> dict[str, Any]:
        return {"variable": target, "operator": operator, "parameter": parameter}

    root = "begin@other" if change in alias_inputs else "begin@payload"
    nodes[first]["obj"]["params"]["variables"] = [op(root, "overwrite", "env.start")]
    target = "begin@payload.n"
    operations: list[dict[str, Any]] = []
    if change in {"empty", "shared"}:
        operations = [op("begin@payload", "overwrite", root), op(target, "overwrite", "env.num")]
        target = "begin@other.n"
    elif change in {"append", "extend", "drop-head", "drop-tail"}:
        operations = [op("begin@payload", "overwrite", root)]
        if change.startswith("drop-"):
            operations.append(op("begin@payload", "remove_first" if change == "drop-head" else "remove_last"))
        if change == "extend":
            operations.append(op("begin@payload", "extend", "env.items"))
        else:
            operations.append(op("begin@payload", "append", "env.num"))
        operations.append(op(root, "append", "env.dest"))
        target = root
    elif change in {"index", "json"}:
        target = "begin@payload"
        operations = [op(target, "overwrite", root + (".0" if change == "index" else ".n"))]
    elif change in {"remove-first", "remove-last", "list"}:
        target = root
        operations = [op(root, "remove_last" if change == "remove-last" else "remove_first"), op(root, "append", "env.num")]
    elif change in {"dynamic", "known-null", "literal-json"}:
        target = root
        if change == "known-null":
            operations = [op(root, "overwrite", root + ".n"), op(root, "append", "env.num")]
        else:
            text = "{env.obj}" if change == "dynamic" else '{"n":7}'
            operations = [op("begin@payload", "set", text), op(root, "overwrite", "begin@payload.n")]
            if change == "dynamic":
                operations.append(op(root, "append", "env.num"))
    elif change != "none":
        operations = [
            {"clear": op(root, "clear"), "overwrite": op("{{begin@payload}}", "overwrite", "env.source"), "set": op(root, "set", {"n": "after"}), "increment": op("{begin@payload.n}", "+=", 1)}[change]
        ]
    nodes[second]["obj"]["params"]["variables"] = [*operations, op(target, "set", "copy:{Message:draft@content}"), op("env.dest", "overwrite", target)]
    return dsl
