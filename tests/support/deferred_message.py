"""Canvas with a controlled model and one local tool. Real scheduling, tool session and Message rendering."""

import asyncio
from collections.abc import AsyncIterator
from threading import Event
from typing import Any

import pytest

from agent.component.agent_with_tools import Agent
from agent.component.llm import LLM
from tests.support.canvas_path_reset import dag_dsl

FIRST = "Message:first"
LAST = "Message:last"
COPY = "VariableAssigner:copy"
FAILURE = "**ERROR**: controlled failure"


def message_graph(kind: str, case: str) -> dict[str, Any]:
    source = kind + ":source"
    targets = [FIRST]
    if case in ("mixed", "business-first"):
        targets = [FIRST, COPY] if case == "mixed" else [COPY, FIRST]
    if case in ("parallel", "parallel-error", "unused-first"):
        targets.append(LAST)
    edges = {"begin": [source], source: targets, FIRST: []}
    if COPY in targets:
        edges[COPY] = [LAST]
    if case in ("indirect", "via-first"):
        via = "VariableAssigner:via"
        edges["begin"] = [via, source] if case == "via-first" else [source, via]
        edges[via] = [COPY]
        edges[COPY] = [LAST]
    if case == "nonterminal":
        edges[FIRST] = [COPY]
        edges[COPY] = [LAST]
    if case in ("parallel", "parallel-error", "unused-first", "goto") or COPY in edges:
        edges[LAST] = []
    second = kind + ":second"
    if case.startswith("pair-"):
        edges["begin"].append(second)
        edges[second] = [FIRST]
    if case.startswith("duo-"):
        _, layout, order, _ = case.split("-")
        edges["begin"] = [source, second] if order == "ab" else [second, source]
        edges[second] = [FIRST]
        if layout != "one":
            edges[LAST] = []
            if layout in ("fan", "mixed"):
                targets.append(LAST)
            if layout == "fan":
                edges[second].append(LAST)
            if layout == "split":
                edges[second] = [LAST]
    dsl = dag_dsl(edges)
    nodes = dsl["components"]
    model = nodes[source]["obj"]["params"]
    model.update(llm_id="test", sys_prompt="system", cite=False, max_retries=0, prompts=[{"role": "user", "content": "{sys.query}"}])
    if kind == "Agent":
        model.update(tools=[{"component_name": "Fixture", "params": {}}])
    ref = "{" + source + "@content}"
    content = "A[" + ref + "]"
    if case.startswith("pair-"):
        nodes[second]["obj"]["params"].update(model)
        content = "A" + ref + ", B{" + second + "@content}"
    elif case in ("unused", "unused-first"):
        content = "fixed"
    elif case == "repeat":
        content = ref + "/" + ref
    elif case == "structured":
        model["outputs"] = {"structured": {"type": "object", "properties": {"answer": {"type": "number"}}}}
        content = "number={" + source + "@structured.answer}"
    elif case == "goto":
        model.update(exception_method="goto", exception_goto=[LAST])
    elif case == "default":
        model.update(exception_method="comment", exception_default_value="fallback")
    nodes[FIRST]["obj"]["params"].update(content=[content], stream=case != "plain")
    if LAST in nodes:
        nodes[LAST]["obj"]["params"]["content"] = ["recovered" if case == "goto" else "B[{env.copy}]" if COPY in nodes else "B[" + ref + "]"]
    if COPY in nodes:
        nodes[COPY]["obj"]["params"]["variables"] = [{"variable": "env.copy", "operator": "overwrite", "parameter": source + "@content"}]
    if case.startswith("duo-"):
        nodes[second]["obj"]["params"].update(model)
        other = "{" + second + "@content}"
        if layout == "split":
            nodes[LAST]["obj"]["params"]["content"] = ["D" + other]
        else:
            nodes[FIRST]["obj"]["params"]["content"] = ["A" + ref + ", B" + other]
            if LAST in nodes:
                nodes[LAST]["obj"]["params"]["content"] = ["C" + ref + ("D" + other if layout == "fan" else "")]
    return dsl


class Probe:
    """Test-owned model boundary. Tools run through the producer's actual call session."""

    def __init__(self, patch: pytest.MonkeyPatch, case: str) -> None:
        self.case = case
        self.calls: list[str] = []
        self.producers: list[str] = []
        self.prompts: list[str] = []
        self.tools = 0
        self.blocked = Event()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.release = asyncio.Event()
        self.closed = Event()
        self.answer = "alpha-beta"
        self.close_count = 0

        def load(node: LLM) -> tuple[Any, Any]:
            return node.chat_mdl or Model(self, node._id), None

        patch.setattr(LLM, "_load_chat_model", load)
        patch.setattr(Agent, "_load_tool_obj", lambda node, spec: Tool(self))


class Tool:
    component_name = "Fixture"

    def __init__(self, probe: Probe) -> None:
        self.probe = probe

    def get_meta(self) -> dict[str, Any]:
        return {"type": "function", "function": {"name": "count", "parameters": {"type": "object", "properties": {}}}}

    async def invoke_async(self) -> str:
        self.probe.tools += 1
        return "counted"


class Model:
    max_length = 4096
    is_tools = True

    def __init__(self, probe: Probe, node: str) -> None:
        self.probe = probe
        self.node = node
        self.session: Any = None

    def bind_tools(self, session: Any, metadata: list[dict[str, Any]]) -> None:
        self.session = session

    async def generate(self, mode: str) -> str:
        p = self.probe
        p.calls.append(mode)
        p.producers.append(self.node)
        if self.session:
            assert await self.session.tool_call_async("count_0", {}) == "counted"
        if p.case == "eager-raise":
            raise RuntimeError("controlled failure")
        if p.case.startswith("duo-"):
            fault = p.case.split("-")[-1]
            if fault == "both" or self.node.endswith(":" + fault):
                return FAILURE
            if self.node.endswith(":second"):
                return "alpha-two"
        if (p.case == "pair-first" and self.node.endswith(":source")) or (p.case == "pair-second" and self.node.endswith(":second")):
            return FAILURE
        if p.case in ("default", "goto", "parallel-error", "failure"):
            return FAILURE
        if p.case == "structured":
            return '{"answer": 7}'
        return p.answer

    async def async_chat(self, *args: Any, **kwargs: Any) -> str:
        self.probe.prompts.append(args[1][-1]["content"])
        return await self.generate("eager")

    async def async_chat_streamly_delta(self, *args: Any, **kwargs: Any) -> AsyncIterator[str]:
        p = self.probe
        try:
            answer = await self.generate("stream")
            yield "alpha"
            if p.case == "blocked" or p.case.endswith("-block"):
                p.loop = asyncio.get_running_loop()
                p.blocked.set()
                async with asyncio.timeout(15):
                    await p.release.wait()
            if p.case == "raised":
                raise RuntimeError("controlled provider exception")
            yield answer if answer == FAILURE else answer.removeprefix("alpha")
        finally:
            p.close_count += 1
            p.closed.set()


def eager_failure_graph(kind: str, layout: str) -> dict[str, Any]:
    """A terminal model, a normal downstream step or two independently executed models."""
    source, second = kind + ":source", kind + ":second"
    if layout.startswith("goto"):
        dsl = message_graph(kind, "goto")
        nodes = dsl["components"]
        if layout in ("goto-ref", "goto-raise"):
            nodes[LAST]["obj"]["params"]["content"] = ["recovered:{" + source + "@_ERROR}"]
        elif layout == "goto-copy":
            branch = dag_dsl({COPY: [LAST], LAST: []})
            nodes[source]["obj"]["params"]["exception_goto"] = [COPY]
            nodes[COPY] = branch["components"][COPY]
            nodes[COPY]["obj"]["params"]["variables"] = [{"variable": "env.copy", "operator": "overwrite", "parameter": source + "@_ERROR"}]
            dsl["variables"]["copy"] = {"type": "string", "value": ""}
            dsl["globals"]["env.copy"] = ""
            nodes[LAST]["upstream"] = [COPY]
            nodes[LAST]["obj"]["params"]["content"] = ["recovered:{env.copy}"]
        return dsl
    parallel = layout.startswith("duo-")
    dsl = message_graph(kind, layout if parallel else "mixed")
    nodes = dsl["components"]
    if layout == "leaf-empty":
        # A blank Agent template falls back to sys.query. This valid reference
        # becomes blank only when the user's prompt is rendered.
        dsl["variables"]["blank"] = {"type": "string", "value": " "}
        dsl["globals"]["env.blank"] = " "
        nodes[source]["obj"]["params"]["prompts"] = [{"role": "user", "content": "{env.blank}"}]
    del nodes[FIRST], nodes[LAST]
    nodes[source]["downstream"] = [COPY] if layout == "business" else []
    if parallel:
        nodes[second]["downstream"] = []
    elif layout == "business":
        nodes[COPY]["downstream"] = []
    else:
        del nodes[COPY]
    return dsl
