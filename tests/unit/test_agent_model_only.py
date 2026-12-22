"""Canvas Agent helpers use the existing bundle without inheriting the action loop."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent.canvas import Canvas
from agent.component.llm import LLM
from api.db.services.llm_service import LLMBundle
from core.llm import chat, cv
from core.prompts.generator import tool_call_summary
from core.utils.redis_conn import REDIS_CONN
from tests.support.deferred_message import Probe, message_graph
from tests.support.openai_http import finish_test_logging, intercept_chat

TOOL = "<fixture-call>"
THOUGHT = "<fixture-reasoning>"
FAIL = "<fixture-503>"
VALID = '{"answer":0}'
USER = {"role": "user", "content": "question"}


class Script:
    """Intercept HTTP under the SDK. Even an unsolicited tool call must be inert on a pure request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, backend: str, answers: list[str]) -> None:
        self.calls: list[dict[str, Any]] = []
        self.pending = iter(answers)

        def respond(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "fixture.invalid"
            body = json.loads(request.content)
            self.calls.append(body)
            stream = bool(body.get("stream"))
            answer = next(self.pending)
            if answer == FAIL:
                return httpx.Response(503, json={"error": {"message": "503 controlled"}}, request=request)
            message: dict[str, Any] = {"role": "assistant", "content": answer}
            if answer == THOUGHT:
                message.update(content="", reasoning_content="reason")
            if answer == TOOL:
                tool = {"id": "test-call" if len(self.calls) == 1 else f"call-{len(self.calls)}", "type": "function", "function": {"name": "count_0", "arguments": "{}"}}
                if stream:
                    tool["index"] = 0
                message.update(content=None, tool_calls=[tool])
            result = {
                "id": "fixture",
                "created": 1,
                "model": "gpt-4o-mini",
                "object": "chat.completion.chunk" if stream else "chat.completion",
                "choices": [{"index": 0, "delta" if stream else "message": message, "finish_reason": "tool_calls" if answer == TOOL else "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            }
            if stream:
                return httpx.Response(200, text=f"data: {json.dumps(result)}\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json=result)

        intercept_chat(monkeypatch, respond)
        model: Any
        if backend == "lite":
            model = chat.LiteLLMBase("fixture", "gpt-4o-mini", "http://fixture.invalid/v1", provider="OpenAI", max_retries=0)
        else:
            model = chat.Base("fixture", "fixture", "http://fixture.invalid/v1", max_retries=0)
        model.max_rounds = 1
        self.model = model
        self.bundle = object.__new__(LLMBundle)
        if backend == "vision":
            vision = cv.Base(_tool_chat_model_factory=lambda: model)
            vision.async_client, vision.client, vision.model_name = model.async_client, model.client, "vision"
            self.bundle.mdl = vision
        else:
            self.bundle.mdl = model
        self.bundle.is_tools, self.bundle.langfuse, self.bundle.verbose_tool_use, self.bundle.max_length = True, None, False, 8192
        self.usage = AsyncMock(return_value=True)
        monkeypatch.setattr(self.bundle, "_record_usage_async", self.usage)
        self.probe = Probe(monkeypatch, "structured")
        monkeypatch.setattr(LLM, "_load_chat_model", lambda _: (self.bundle, None))

    def assert_tools(self, *expected: bool) -> None:
        assert [bool(call.get("tools")) for call in self.calls] == list(expected)
        for call, allowed in zip(self.calls, expected, strict=True):
            assert "allow_tools" not in call
            if not allowed:
                for options in (call, call.get("extra_body") or {}):
                    assert not options.keys() & {"tools", "tool_choice", "functions", "function_call", "parallel_tool_calls"}


@pytest.fixture
async def setup(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., tuple[Canvas, Script]]]:
    canvases = []
    monkeypatch.setattr(Canvas, "is_canceled", lambda _: False)
    monkeypatch.setattr(Canvas, "tool_use_callback", lambda *args, **kwargs: None)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)

    def build(backend: str, answers: list[str], kind: str = "Agent") -> tuple[Canvas, Script]:
        script = Script(monkeypatch, backend, answers)
        canvas = Canvas(json.dumps(message_graph(kind, "structured")), tenant_id="controlled")
        canvases.append((canvas, script))
        return canvas, script

    yield build
    for canvas, script in canvases:
        canvas._thread_pool.shutdown(wait=True)
        await script.bundle.aclose()
    await finish_test_logging()


@pytest.mark.parametrize("backend", ["base", "lite", "vision"])
@pytest.mark.parametrize("invalid", ["garbage", "[]", '{"other":1}', '{"answer":"wrong"}', '{"answer":1e999}'])
async def test_check_last_repair_and_keep_next_turn_authorized(setup: Any, backend: str, invalid: str) -> None:
    canvas, script = setup(backend, [TOOL, invalid, VALID, TOOL, VALID])
    for turn in ("first", "second"):
        events = [event async for event in canvas.run(query=turn)]
        assert events[-1]["event"] == "workflow_finished"
        assert canvas.get_component_obj("Agent:source").output("structured") == {"answer": 0}
    script.assert_tools(True, True, False, True, True)
    assert script.probe.tools == 2
    assert script.calls[2]["messages"][-1]["content"] == invalid
    assert sum(call.args[0] for call in script.usage.await_args_list) == 15


@pytest.mark.parametrize("kind", ["Agent", "LLM"])
async def test_persistent_mismatch_ends_without_success(setup: Any, kind: str) -> None:
    canvas, script = setup("base", ([TOOL] if kind == "Agent" else []) + ["{}", "wrong"], kind)
    events = []
    with pytest.raises(RuntimeError):
        async for event in canvas.run(query="first"):
            events.append(event)
    assert not any(event["event"] == "workflow_finished" for event in events)
    assert canvas.history == [("user", "first")]
    assert canvas.get_component_obj(kind + ":source").output()["structured"] is None
    script.assert_tools(*([True, True, False] if kind == "Agent" else [False, False]))
    assert script.probe.tools == int(kind == "Agent")


async def test_last_permitted_repair_is_checked_and_provider_tool_suggestion_is_inert(setup: Any) -> None:
    canvas, script = setup("base", [TOOL, "{}", "[]", VALID])
    agent = canvas.get_component_obj("Agent:source")
    agent._param.max_retries = 1
    assert await agent._invoke_async(user_prompt="question") == {"answer": 0}
    script.assert_tools(True, True, False, False)
    assert script.probe.tools == 1
    script.pending = iter([TOOL])
    assert "**ERROR**" in await agent._force_format_to_schema_async("{}", "format")
    script.assert_tools(True, True, False, False, False)
    assert script.probe.tools == 1


async def test_rewrite_and_cite_wrap_only_one_real_action(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    canvas, script = setup("base", ["rewritten", TOOL, "raw", "cited", "summary"])
    agent = canvas.get_component_obj("Agent:source")
    agent._param.cite = True
    reference = {"chunks": {0: {"id": "doc", "docnm_kwd": "title", "text": "evidence"}}, "doc_aggs": {}}
    monkeypatch.setattr(canvas, "get_reference", lambda: reference)
    messages = [USER, {"role": "assistant", "content": "prior"}] * 3 + [USER]
    assert [part async for part in agent.stream_output_with_tools_async("system", messages)] == ["cited"]
    assert await tool_call_summary(script.bundle, "count_0", {}, "counted") == "summary"
    script.assert_tools(False, True, True, False, False)
    assert script.probe.tools == 1
    assert script.calls[1]["messages"][-1]["content"] == "rewritten"
    assert script.calls[3]["messages"][-1]["content"] == "raw"
    assert "evidence" in script.calls[3]["messages"][0]["content"]


@pytest.mark.parametrize("backend", ["base", "lite"])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("final", ["answer", TOOL])
async def test_budget_final_request_includes_results_but_no_tools(setup: Any, backend: str, stream: bool, final: str) -> None:
    _, script = setup(backend, [TOOL, final])
    script.model.max_rounds = 0
    if stream:
        result = "".join([part async for part in script.bundle.async_chat_streamly_delta("system", [USER])])
    else:
        result = await script.bundle.async_chat("system", [USER])
    if final == TOOL:
        assert result.startswith("**ERROR**")
    else:
        assert result == "answer"
    script.assert_tools(True, False)
    assert script.probe.tools == 1
    assert {"role": "tool", "tool_call_id": "test-call", "content": "counted"} in script.calls[1]["messages"]


@pytest.mark.parametrize("backend", ["base", "lite", "vision"])
async def test_pure_stream_suspended_during_legal_request_does_not_unbind(setup: Any, backend: str) -> None:
    _, script = setup(backend, ["pure", TOOL, "normal"])
    conf = {"functions": [{"name": "bad"}], "extra_body": {"tool_choice": "auto", "parallel_tool_calls": True}}
    original = deepcopy(conf)
    pure = script.bundle.async_chat_streamly("", [USER], conf, allow_tools=False)
    assert await anext(pure) == "pure"
    assert await asyncio.create_task(script.bundle.async_chat("", [USER])) == "normal"
    # Some SDKs add an empty usage chunk. The cumulative answer must stay unchanged.
    async for item in pure:
        assert item == "pure"
    script.assert_tools(False, True, True)
    assert script.probe.tools == 1 and conf == original


@pytest.mark.parametrize("backend", ["base", "lite"])
async def test_reasoning_only_fallback_uses_plain_stream(setup: Any, backend: str) -> None:
    canvas, script = setup(backend, [THOUGHT, "plain"])
    agent = canvas.get_component_obj("Agent:source")
    pieces = [part async for part in agent._generate_streamly([{"role": "system", "content": "system"}, USER])]
    assert "".join(pieces) == "<think>reason</think>plain"
    script.assert_tools(True, False)
    assert script.probe.tools == 0


@pytest.mark.parametrize("answer", ['{"answer":false}', '{"answer":"</think> and ```json"}', "{}"])
async def test_explicit_optional_fields_and_json_literals_need_no_repair(setup: Any, answer: str) -> None:
    canvas, script = setup("base", [answer])
    agent = canvas.get_component_obj("Agent:source")
    agent._param.outputs["structured"] = {"schema": {"type": "object", "properties": {"answer": {"type": ["string", "boolean"]}}, "required": []}}
    assert await agent._invoke_async(user_prompt="question") == json.loads(answer)
    script.assert_tools(True)


async def test_schema_ref_does_not_retrieve_external_data_or_publish_a_fake_answer(setup: Any) -> None:
    canvas, script = setup("base", [VALID])
    agent = canvas.get_component_obj("Agent:source")
    agent._param.outputs["structured"]["properties"]["answer"] = {"$ref": "https://fixture.invalid/external.json"}
    assert await agent._invoke_async(user_prompt="question") is None
    assert agent.error() == "Invalid structured output schema"
    script.assert_tools(True)


async def test_plain_llm_uses_final_correction_and_preserves_turn_options(setup: Any) -> None:
    canvas, script = setup("base", ['{"answer":true}', VALID], "LLM")
    opts = {"enable_thinking": False, "limit": 0}
    events = [event async for event in canvas.run(query="first", chat_template_kwargs=opts)]
    assert events[-1]["event"] == "workflow_finished"
    assert canvas.get_component_obj("LLM:source").output("structured") == {"answer": 0}
    script.assert_tools(False, False)
    assert all(call["chat_template_kwargs"] == opts for call in script.calls)


async def test_local_json_repair_preserves_nested_required_values(setup: Any) -> None:
    canvas, script = setup("base", ["{answer: {id: 0}}"])
    agent = canvas.get_component_obj("Agent:source")
    agent._param.outputs["structured"]["properties"]["answer"] = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
    assert await agent._invoke_async(user_prompt="question") == {"answer": {"id": 0}}
    script.assert_tools(True)


async def test_invalid_schema_stops_before_tool_execution(setup: Any) -> None:
    canvas, script = setup("base", [TOOL, VALID])
    agent = canvas.get_component_obj("Agent:source")
    agent._param.outputs["structured"]["required"] = True
    await agent.invoke_async(user_prompt="question")
    assert agent.error() == "Invalid structured output schema"
    script.assert_tools()
    assert script.probe.tools == 0


@pytest.mark.parametrize("backend", ["base", "lite"])
@pytest.mark.parametrize("correction", [VALID, FAIL, TOOL])
async def test_parser_exception_uses_only_the_correction_request(setup: Any, monkeypatch: pytest.MonkeyPatch, backend: str, correction: str) -> None:
    canvas, script = setup(backend, [TOOL, "broken", correction])
    parser = Mock(side_effect=ValueError("parse failed"))
    monkeypatch.setattr("agent.component.llm.json_repair.loads", parser)
    agent = canvas.get_component_obj("Agent:source")
    result = await agent._invoke_async(user_prompt="question")
    parser.assert_called_once_with("broken")
    script.assert_tools(True, True, False)
    assert script.probe.tools == 1
    if correction == VALID:
        assert result == {"answer": 0} and not agent.error()
    else:
        assert agent.error() and result is None and agent.output()["structured"] is None


@pytest.mark.parametrize("backend", ["base", "lite"])
@pytest.mark.parametrize("stream", [False, True])
async def test_one_reflection_allows_two_tool_batches_then_only_a_summary(setup: Any, backend: str, stream: bool) -> None:
    # The editor counts reflection rounds beyond the initial request.
    _, script = setup(backend, [TOOL, TOOL, "summary"])
    if stream:
        answer = "".join([chunk async for chunk in script.bundle.async_chat_streamly_delta("system", [USER])])
    else:
        answer = await script.bundle.async_chat("system", [USER])
    script.assert_tools(True, True, False)
    assert answer == "summary" and script.probe.tools == 2
    tool_ids = [message["tool_call_id"] for message in script.calls[-1]["messages"] if message["role"] == "tool"]
    assert tool_ids == ["test-call", "call-2"]
