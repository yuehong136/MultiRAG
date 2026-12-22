"""A resumable form followed by one state change and one local tool."""

from typing import Any

FORM = "UserFillUp:review"
WRITE = "VariableAssigner:collect"


def workflow() -> dict[str, Any]:
    from tests.support.deferred_message import FIRST, message_graph

    graph = message_graph("Agent", "plain")
    graph["variables"]["decisions"] = {"type": "array", "value": []}
    graph["globals"]["env.decisions"] = []
    nodes = graph["components"]
    nodes["begin"]["downstream"] = [FORM]
    nodes[FORM] = {"upstream": ["begin"], "downstream": [WRITE], "obj": {"component_name": "UserFillUp", "params": {"inputs": {"decision": {"type": "line", "name": "Decision"}}}}}
    assignment = {"variable": "env.decisions", "operator": "append", "parameter": f"{FORM}@decision"}
    nodes[WRITE] = {"upstream": [FORM], "downstream": ["Agent:source"], "obj": {"component_name": "VariableAssigner", "params": {"variables": [assignment]}}}
    nodes["Agent:source"]["upstream"] = [WRITE]
    nodes[FIRST]["obj"]["params"]["content"] = ["{UserFillUp:review@decision}:{Agent:source@content}"]
    return graph
