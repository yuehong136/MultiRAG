"""Condition and exception routes using real components and retained side effects."""

from typing import Any

from tests.support.canvas_path_reset import dag_dsl
from tests.support.deferred_message import message_graph

A, B, C, JOIN, X = (f"VariableAssigner:{name}" for name in ("a", "b", "c", "join", "extra"))
SWITCH, FORM, ANSWER = "Switch:route", "UserFillUp:confirm", "Message:answer"
DRAFT = "Message:unused"
LOOP, ITEM = "Loop:repeat", "LoopItem:step"


def route_dsl(case: str, reverse: bool = False) -> dict[str, Any]:
    selected = [A, B]
    edges: dict[str, list[str]] = {"begin": [SWITCH], SWITCH: [A, B, DRAFT], A: [JOIN], B: [C], C: [JOIN], JOIN: [ANSWER], DRAFT: [JOIN], ANSWER: []}
    if case == "wide":
        edges[A] = [JOIN, X]
        edges[B] = [JOIN]
        edges[X] = []
    if case in ("late", "exception", "success"):
        edges["begin"] = [A, SWITCH]
        edges[SWITCH] = [B, DRAFT]
        selected = [B]
        edges[DRAFT] = []
        if case in ("exception", "success"):
            edges["begin"] = [A, B]
            edges[B] = [DRAFT]
            edges[DRAFT] = [JOIN]
    if case in ("pause", "pause-loop", "pause-iteration", "stale-resume"):
        edges[B] = [FORM]
        edges[FORM] = [C]
    if case in ("loop", "pause-loop", "iteration", "pause-iteration", "exit"):
        edges["begin"] = [LOOP]
        edges[LOOP] = [ANSWER]
        edges[ITEM] = [SWITCH]
        edges[JOIN] = []
        if case == "exit":
            edges[JOIN] = ["ExitLoop:break"]
            edges["ExitLoop:break"] = []
    if case in ("stale", "stale-resume"):
        edges[DRAFT] = []
    if reverse:
        selected.reverse()
        edges["begin"].reverse()
    dsl = dag_dsl(edges)
    nodes = dsl["components"]

    def params(node: str) -> dict[str, Any]:
        return nodes[node]["obj"]["params"]

    params(SWITCH).update(conditions=[{"logical_operator": "and", "items": [{"cpn_id": "sys.query", "operator": "=", "value": "run"}], "to": selected}], end_cpn_ids=[DRAFT])
    if case in ("exception", "success"):
        params(B).update(exception_method="goto", exception_goto=[C])
        if case == "exception":
            params(B)["variables"] = [{}]
    if FORM in nodes:
        params(FORM).update(inputs={"confirm": {"name": "Confirm", "type": "line"}}, tips="Continue?")
    if LOOP in nodes:
        for node, spec in nodes.items():
            if node not in ("begin", LOOP, ANSWER):
                spec["parent_id"] = LOOP
        params(LOOP)["maximum_loop_count"] = 2
        if "iteration" in case:
            nodes[LOOP]["obj"]["component_name"] = "Iteration"
            nodes[ITEM]["obj"]["component_name"] = "IterationItem"
            params(LOOP)["items_ref"] = "env.items"
            dsl["globals"]["env.items"] = [0, False]
            dsl["variables"]["items"] = {"type": "array", "value": [0, False]}
    if case.startswith("stale"):
        params(DRAFT)["outputs"] = {"content": {"type": "str", "value": "inactive-preview"}}
        params(C)["variables"] = [{"variable": "env.c", "operator": "overwrite", "parameter": DRAFT + "@content"}]
    params(ANSWER)["content"] = ["visited={env.join}"]
    return dsl


def stream_route(kind: str, parallel: bool) -> dict[str, Any]:
    dsl = message_graph(kind, "single")
    source = kind + ":source"
    graph = dsl["components"]
    graph[FORM] = route_dsl("pause")["components"][FORM]
    graph[FORM].update(downstream=[] if parallel else [source], upstream=[A] if parallel else ["begin"])
    if parallel:
        graph["begin"]["downstream"].append(A)
        graph[A] = route_dsl("deep")["components"][A]
        graph[A].update(downstream=[FORM], upstream=["begin"])
        dsl["globals"]["env.a"] = 0
    else:
        graph["begin"]["downstream"] = [FORM]
        graph[source]["upstream"] = [FORM]
    return dsl


def parallel_loop_dsl(iteration: bool, reverse: bool = False) -> dict[str, Any]:
    # A form arrives exactly when another branch re-enters the marker.
    dsl = dag_dsl({"begin": [A, LOOP] if reverse else [LOOP, A], A: [B], B: [C], C: [FORM], FORM: [JOIN], LOOP: [JOIN], ITEM: [X], X: [], JOIN: [ANSWER], ANSWER: []})
    nodes = dsl["components"]
    for key in (ITEM, X):
        nodes[key]["parent_id"] = LOOP
    nodes[FORM]["obj"]["params"].update(inputs={"confirm": {"name": "Answer", "type": "line"}})
    nodes[LOOP]["obj"]["params"]["maximum_loop_count"] = 2
    nodes[ANSWER]["obj"]["params"]["content"] = ["total={env.extra}/{env.join}"]
    if iteration:
        nodes[LOOP]["obj"].update(component_name="Iteration", params={"items_ref": "env.items", "outputs": {"seen": {"type": "array", "ref": ITEM + "@item", "value": []}}})
        nodes[ITEM]["obj"]["component_name"] = "IterationItem"
        dsl["globals"]["env.items"] = [0, False]
        dsl["variables"]["items"] = {"type": "array", "value": [0, False]}
    return dsl
