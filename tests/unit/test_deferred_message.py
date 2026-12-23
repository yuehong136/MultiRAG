"""Real Canvas, Message, Agent tool dispatch and model streaming boundary."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from agent.canvas import Canvas
from common.exceptions import TaskCanceledException
from core.utils.redis_conn import REDIS_CONN
from tests.support.deferred_message import COPY, FIRST, Probe, message_graph


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str, str], tuple[Canvas, Probe]]]:
    canvases = []
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)

    def make(kind: str, case: str) -> tuple[Canvas, Probe]:
        probe = Probe(monkeypatch, case)
        canvas = Canvas(json.dumps(message_graph(kind, case)), tenant_id="controlled")
        canvases.append(canvas)
        return canvas, probe

    yield make
    for canvas in canvases:
        canvas._thread_pool.shutdown(wait=True)


def answer(events: list[dict[str, Any]]) -> str:
    return "".join(e["data"]["content"] for e in events if e["event"] == "message")


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("case", ["unused", "mixed", "business-first", "parallel", "nonterminal", "repeat", "plain", "unused-first", "structured", "default", "goto", "single"])
async def test_consumer_shapes(build: Any, kind: str, case: str) -> None:
    canvas, probe = build(kind, case)
    events = [e async for e in canvas.run(query="check")]
    assert not canvas.error and events[-1]["event"] == "workflow_finished"
    assert probe.calls == (["stream"] if case in ("single", "repeat") else ["eager"])
    assert probe.tools == int(kind == "Agent")
    expected = {
        "unused": "fixed",
        "unused-first": "fixedB[alpha-beta]",
        "repeat": "alpha-beta/alpha-beta",
        "structured": "number=7",
        "default": "A[fallback]",
        "goto": "recovered",
    }.get(case, "A[alpha-beta]" + ("B[alpha-beta]" if case in ("parallel", "mixed", "business-first", "nonterminal") else ""))
    assert answer(events) == expected
    for label in ("node_started", "node_finished"):
        assert sorted(e["data"]["component_id"] for e in events if e["event"] == label) == sorted(set(canvas.path))
    assert not callable(canvas.get_component_obj(kind + ":source").output("content"))


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("end", ["finish", "close", "cancel", "signal"])
async def test_first_delta_before_completion_and_close(build: Any, monkeypatch: pytest.MonkeyPatch, kind: str, end: str) -> None:
    canvas, probe = build(kind, "blocked")
    stream: AsyncIterator[dict[str, Any]] = canvas.run(query="one")
    events = []
    async with asyncio.timeout(8):
        async for event in stream:
            events.append(event)
            if event["event"] == "message" and event["data"]["content"] == "alpha":
                break
        assert probe.blocked.is_set() and not probe.closed.is_set()
        assert answer(events) == "A[alpha"
        if end == "close":
            await stream.aclose()
        elif end == "cancel":
            task = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif end == "signal":
            monkeypatch.setattr(canvas, "is_canceled", lambda: True)
            probe.release.set()
            with pytest.raises(TaskCanceledException):
                async for event in stream:
                    events.append(event)
        else:
            probe.release.set()
            events.extend([event async for event in stream])
            assert answer(events) == "A[alpha-beta]" and events[-1]["event"] == "workflow_finished"
    assert probe.close_count == 1
    if end != "finish":
        assert not any(e["event"] in ("workflow_finished", "message_end") for e in events)
        assert canvas.history == [("user", "one")]
        assert not callable(canvas.get_component_obj(kind + ":source").output("content"))
        assert not callable(canvas.get_component_obj(FIRST).output("content"))


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("case", ["failure", "raised"])
async def test_partial_failure_terminates_both_steps(build: Any, kind: str, case: str) -> None:
    canvas, p = build(kind, case)
    events = []
    with pytest.raises(RuntimeError):
        async for e in canvas.run(query="check"):
            events.append(e)
    assert p.close_count == 1 and answer(events) == "A[alpha"
    assert not any(e["event"] in ("message_end", "workflow_finished") for e in events)
    assert [e["data"]["component_id"] for e in events if e["event"] == "node_finished" and e["data"]["error"]] == [kind + ":source", FIRST]
    assert canvas.history == [("user", "check")]
    assert canvas.get_component_obj(FIRST).error() and canvas.get_component_obj(kind + ":source").error()


@pytest.mark.parametrize("case", ["single", "parallel"])
async def test_each_turn_owns_its_result(build: Any, case: str) -> None:
    canvas, p = build("Agent", case)
    first = [e async for e in canvas.run(query="first")]
    p.answer = "alpha-next"
    second = [e async for e in canvas.run(query="second")]
    assert answer(first) == "A[alpha-beta]" + ("B[alpha-beta]" if case == "parallel" else "")
    assert answer(second) == answer(first).replace("beta", "next")
    assert len(p.calls) == p.tools == 2


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("case", ["indirect", "via-first", "other-model", "random", "jinja", "draft"])
async def test_other_consumers_and_renderers(monkeypatch: pytest.MonkeyPatch, kind: str, case: str) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    p = Probe(monkeypatch, case)
    source = kind + ":source"
    dsl = message_graph(kind, "indirect" if case == "draft" else case)
    nodes = dsl["components"]
    msg = nodes[FIRST]["obj"]["params"]
    if case == "draft":
        nodes["begin"]["downstream"] = [source]
        nodes["VariableAssigner:via"]["upstream"] = []
    elif case == "other-model":
        sink = "LLM:sink"
        nodes[source]["downstream"].append(sink)
        params = {"llm_id": "test", "cite": False, "max_retries": 0, "prompts": [{"role": "user", "content": "read {" + source + "@content}"}]}
        nodes[sink] = {"obj": {"component_name": "LLM", "params": params}, "upstream": [source], "downstream": []}
    elif case == "random":
        msg["content"].append("fixed")
        monkeypatch.setattr("agent.component.message.random.choice", lambda seq: seq[-1])
    elif case == "jinja":
        msg["content"] = ["{% if true %}A[{" + source + "@content}]{% endif %}"]
    canvas = Canvas(json.dumps(dsl), tenant_id="controlled")
    try:
        events = [event async for event in canvas.run(query="hello")]
        assert events[-1]["event"] == "workflow_finished" and not canvas.error
        assert p.calls == (["stream"] if case == "draft" else ["eager", "eager"] if case == "other-model" else ["eager"])
        assert p.tools == int(kind == "Agent")
        if case == "other-model":
            assert p.prompts[-1] == "read alpha-beta"
        if case in ("indirect", "via-first"):
            assert canvas.globals["env.copy"] == "alpha-beta"
        assert answer(events) == ("fixed" if case == "random" else "A[alpha-beta]" + ("B[alpha-beta]" if case in ("indirect", "via-first") else ""))
    finally:
        canvas._thread_pool.shutdown(wait=True)


async def test_model_error_closes_actual_bundle_provider(monkeypatch: pytest.MonkeyPatch, db: Any) -> None:
    import core.llm as providers
    from agent.component.llm import LLM
    from api.db.services.llm_service import LLMBundle
    from api.db.services.tenant_llm_service import TenantLangfuseService

    opened = []
    closed = []
    retained = []

    class Provider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def async_chat_streamly(self, *args: Any, **kwargs: Any) -> AsyncIterator[str]:
            async def tokens() -> AsyncIterator[str]:
                try:
                    opened.append(asyncio.current_task())
                    yield "prefix"
                    yield "**ERROR**: fixture"
                    pytest.fail("continued reading the failed stream")
                finally:
                    closed.append(asyncio.current_task())

            retained.append(tokens())
            return retained[-1]

    monkeypatch.setattr(providers, "ChatModel", {"Ollama": Provider})
    monkeypatch.setattr(TenantLangfuseService, "filter_by_tenant", classmethod(lambda cls, *args, **kwargs: None))
    config = {"llm_name": "fixture", "llm_factory": "Ollama", "mdl_type": "chat", "api_key": "fixture", "is_tools": False, "api_base": "http://fixture.invalid"}
    bundle = LLMBundle(db, "tenant", config)
    monkeypatch.setattr(LLM, "_load_chat_model", lambda self: (bundle, None))
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    canvas = Canvas(json.dumps(message_graph("LLM", "single")), tenant_id="tenant")
    try:
        events = []
        with pytest.raises(RuntimeError, match="Model stream failed"):
            async for event in canvas.run(query="check"):
                events.append(event)
        assert answer(events) == "A[prefix"
        assert len(closed) == 1 and closed == opened
    finally:
        for stream in retained:
            await stream.aclose()
        await bundle.aclose()
        canvas._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("case", ["pair-first", "pair-second", "pair-success", "pair-close", "pair-before"])
async def test_shared_terminal_releases_every_stream(build: Any, kind: str, case: str) -> None:
    canvas, probe = build(kind, case)
    ids = [kind + ":source", kind + ":second", FIRST]
    events = []
    stream = canvas.run(query="check")
    if case in ("pair-close", "pair-before"):
        probe.case = "blocked"
        async for event in stream:
            events.append(event)
            if case == "pair-before" and event["event"] == "node_started" and event["data"]["component_id"] == FIRST:
                break
            if case == "pair-close" and event["event"] == "message" and event["data"]["content"] == "alpha":
                break
        await stream.aclose()
    elif case == "pair-success":
        events = [event async for event in stream]
        assert answer(events) == "Aalpha-beta, Balpha-beta"
    else:
        with pytest.raises(RuntimeError, match="Model stream failed"):
            async for event in stream:
                events.append(event)
    expected = {"pair-before": 0, "pair-first": 1, "pair-close": 1}.get(case, 2)
    assert probe.producers == ids[:expected] and probe.close_count == expected
    assert probe.tools == (expected if kind == "Agent" else 0)
    assert all(not callable(canvas.get_component_obj(node).output("content")) for node in ids)
    if case != "pair-success":
        assert canvas.history == [("user", "check")]
        assert not any(e["event"] in ("workflow_finished", "message_end") for e in events)
        assert canvas.get_component_obj(ids[1]).error()
        if case == "pair-second":
            assert canvas.get_component_obj(ids[0]).output("content") == "alpha-beta"
        else:
            assert canvas.get_component_obj(ids[0]).error()


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
async def test_bare_set_literal_does_not_take_ownership(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    probe = Probe(monkeypatch, "single")
    dsl = message_graph(kind, "via-first")
    literal = kind + ":source@content"
    dsl["components"][COPY]["obj"]["params"]["variables"] = [{"variable": "env.copy", "operator": "set", "parameter": literal}]
    canvas = Canvas(json.dumps(dsl), tenant_id="controlled")
    try:
        events = [e async for e in canvas.run(query="check")]
        assert canvas.globals["env.copy"] == literal
        assert answer(events) == f"A[alpha-beta]B[{literal}]"
        assert probe.calls == ["stream"] and probe.tools == int(kind == "Agent")
    finally:
        canvas._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize("layout", ["fan", "mixed", "one", "split"])
@pytest.mark.parametrize("order", ["ab", "ba"])
@pytest.mark.parametrize("fault", ["source", "second", "both"])
async def test_parallel_failure_finishes_exactly_the_started_invocations(build: Any, layout: str, order: str, fault: str) -> None:
    canvas, probe = build("Agent", f"duo-{layout}-{order}-{fault}")
    events = []
    with pytest.raises(RuntimeError, match=r"Model (execution|stream) failed"):
        async for event in canvas.run(query="check"):
            events.append(event)
    starts = [e["data"]["component_id"] for e in events if e["event"] == "node_started"]
    ends = [e["data"] for e in events if e["event"] == "node_finished"]
    assert sorted(d["component_id"] for d in ends) == sorted(starts) == sorted(set(canvas.path))
    assert probe.tools == len(set(probe.producers))
    assert probe.close_count == probe.calls.count("stream")
    assert canvas.history == [("user", "check")]
    assert all(not callable(canvas.get_component_obj(node).output("content")) for node in starts)
    for step in ends:
        node = step["component_id"]
        if node.startswith("Agent:"):
            if node not in probe.producers:
                assert step["error"] == "Stream was not consumed."
            elif fault == "both" or node == f"Agent:{fault}":
                assert step["error"] in ("Model stream failed.", "Model execution failed.")
            else:
                assert not step["error"] and step["outputs"]["content"] in ("alpha-beta", "alpha-two")
    assert "controlled failure" not in json.dumps(events)


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("layout", ["leaf", "business", "duo-fan-ab-both", "duo-fan-ba-both"])
async def test_eager_failure_keeps_diagnostics_private_between_turns(monkeypatch: pytest.MonkeyPatch, kind: str, layout: str) -> None:
    from tests.support.deferred_message import FAILURE, eager_failure_graph

    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    probe = Probe(monkeypatch, layout if layout.startswith("duo-") else "failure")
    canvas = Canvas(json.dumps(eager_failure_graph(kind, layout)), tenant_id="controlled")
    models = canvas.components["begin"]["downstream"]
    try:
        events = [event async for event in canvas.run(query="check")]
        assert canvas.error == FAILURE
        assert canvas.public_error == "Model execution failed."
        assert all(canvas.get_component_obj(node).error() == canvas.error for node in models)
        assert FAILURE not in str(canvas) and FAILURE not in json.dumps(events)
        failed = [event["data"] for event in events if event["event"] == "node_finished" and event["data"]["error"]]
        assert [entry["component_id"] for entry in failed] == models
        assert all(entry["error"] == entry["outputs"]["_ERROR"] == "Model execution failed." for entry in failed)
        assert probe.calls == ["eager"] * len(models)
        assert not any(event["event"] == "workflow_finished" for event in events)
        probe.case = "plain"
        events = [event async for event in canvas.run(query="retry")]
        assert events[-1]["event"] == "workflow_finished" and not canvas.error
        assert not any(canvas.get_component_obj(node).error() for node in models)
        assert not canvas.public_error and not canvas.model_failure
        assert len(probe.calls) == 2 * len(models)
        assert probe.tools == (2 * len(models) if kind == "Agent" else 0)
    finally:
        canvas._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_model_cancellation_is_distinct_from_a_provider_mention(monkeypatch: pytest.MonkeyPatch, kind: str, cancel: bool) -> None:
    from tests.support.deferred_message import FAILURE, eager_failure_graph

    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    probe = Probe(monkeypatch, "plain")
    probe.answer = FAILURE + " Task has been canceled"
    canvas = Canvas(json.dumps(eager_failure_graph(kind, "leaf")), tenant_id="controlled")
    try:
        producer = canvas.get_component_obj(kind + ":source")
        monkeypatch.setattr(producer, "is_canceled", lambda: cancel)
        events = [event async for event in canvas.run(query="check")]
        public = "Task has been canceled" if cancel else "Model execution failed."
        assert canvas.public_error == producer.output("_ERROR") == public
        assert canvas.error == producer.error() == ("Task has been canceled" if cancel else probe.answer)
        assert (events[-1]["event"] == "workflow_finished") is cancel
        assert probe.calls == ([] if cancel else ["eager"])
        assert probe.answer not in str(canvas) and probe.answer not in json.dumps(events)
    finally:
        canvas._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
def test_restored_model_error_is_not_a_variable_or_history_source(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    from tests.support.deferred_message import FAILURE, eager_failure_graph

    probe = Probe(monkeypatch, "plain")
    dsl = eager_failure_graph(kind, "goto-ref")
    source = kind + ":source"
    dsl["components"][source]["obj"]["params"]["outputs"] = {"_ERROR": {"value": FAILURE}, "content": {"value": "stale"}}
    canvas = Canvas(json.dumps(dsl), tenant_id="controlled")
    try:
        assert canvas.get_component_obj(source).error() == FAILURE
        assert canvas.get_variable_value(source + "@_ERROR") == "Model execution failed."
        assert canvas.get_variable_value(source + "@content") is None
        assert FAILURE not in str(canvas) and probe.calls == []
    finally:
        canvas._thread_pool.shutdown(wait=True)
