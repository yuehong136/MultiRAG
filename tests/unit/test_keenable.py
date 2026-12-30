"""Run the search node and Agent tool with only the provider transport replaced."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock

import pytest
import requests

from agent.canvas import Canvas
from agent.component import component_class
from agent.component.agent_with_tools import Agent
from agent.tools import keenable
from agent.tools.keenable import KeenableSearch, KeenableSearchParam


@pytest.fixture
def canvas(monkeypatch: pytest.MonkeyPatch) -> Iterator[Canvas]:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setenv("KEENABLE_API_URL", "http://127.0.0.1:8399/")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    components = {
        "begin": {"obj": {"component_name": "Begin", "params": {"prologue": "Start"}}, "upstream": [], "downstream": ["KeenableSearch:web"]},
        "KeenableSearch:web": {"obj": {"component_name": "KeenableSearch", "params": {"site": "example.org", "top_n": 2}}, "upstream": ["begin"], "downstream": []},
    }
    runtime = Canvas(json.dumps({"components": components, "path": [], "history": [], "retrieval": []}), tenant_id="owner")
    yield runtime
    runtime._thread_pool.shutdown(wait=True)


def response() -> requests.Response:
    res = requests.Response()
    res.status_code = 200
    res._content = json.dumps(
        {
            "results": [
                {"title": "first", "url": "https://example.org/a", "snippet": "use\n  this", "description": "ignore"},
                {"title": "second", "url": "https://example.org/b", "description": "fallback"},
                {"title": "third", "url": "https://example.org/c", "snippet": "more"},
            ]
        }
    ).encode()
    return res


async def test_public_node_and_references(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    call = Mock(return_value=response())
    monkeypatch.setattr(keenable.requests, "request", call)
    events = [event async for event in canvas.run(query="hello")]
    assert events[-1]["event"] == "workflow_finished"
    assert call.call_args.args == ("POST", "http://127.0.0.1:8399/v1/search/public")
    options = call.call_args.kwargs
    assert options["json"] == {"query": "hello", "mode": "pro", "site": "example.org"}
    assert "X-API-Key" not in options["headers"] and not options["allow_redirects"]
    assert len(events[-1]["data"]["outputs"]["json"]) == 2
    content = events[-1]["data"]["outputs"]["formalized_content"]
    assert "use this" in content and "fallback" in content and "ignore" not in content
    assert {item["url"] for item in canvas.get_reference()["chunks"].values()} == {"https://example.org/a", "https://example.org/b"}


async def test_agent_tool_server_credential_and_retry(canvas: Canvas, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("KEENABLE_API_KEY", "private-test-value")
    parent = object.__new__(Agent)
    parent._canvas = canvas
    parent._id = "Agent:parent"
    tool = parent._load_tool_obj(
        {"component_name": "KeenableSearch", "name": "search", "params": {"mode": "realtime", "use_server_key": True, "max_retries": 1, "delay_after_error": 0, "site": "example.org"}}
    )
    assert isinstance(tool, KeenableSearch)
    assert tool.get_meta()["function"]["name"] == "keenable_search"
    assert tool._param.top_n == 10
    call = Mock(side_effect=[requests.Timeout("private-test-value"), response()])
    monkeypatch.setattr(keenable.requests, "request", call)
    content = await tool.invoke_async(query="hello", site="elsewhere.org")
    assert call.call_count == 2 and "fallback" in content
    assert call.call_args.args[1].endswith("/v1/search")
    assert call.call_args.kwargs["headers"]["X-API-Key"] == "private-test-value"
    assert call.call_args.kwargs["json"] == {"query": "hello", "site": "example.org", "mode": "realtime"}
    assert "private-test-value" not in caplog.text + str(tool) + str(tool.get_meta())


def test_failure_and_cancellation_do_not_publish_stale_results(canvas: Canvas, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    tool = canvas.get_component_obj("KeenableSearch:web")
    call = Mock(side_effect=requests.Timeout("private-test-value"))
    monkeypatch.setattr(keenable.requests, "request", call)
    tool.set_output("json", [{"title": "stale"}])
    assert "timed out" in asyncio.run(tool.invoke_async(query="hello"))
    assert "private-test-value" not in caplog.text + str(tool.output())
    assert tool.output("json") == [] and tool.error()
    assert asyncio.run(tool.invoke_async(query="")) == "" and not tool.error()

    def cancel(*args: Any, **kwargs: Any) -> requests.Response:
        monkeypatch.setattr(canvas, "is_canceled", lambda: True)
        return response()

    call.side_effect = cancel
    assert asyncio.run(tool.invoke_async(query="hello")) is None
    assert tool.output("json") == [] and "canceled" in tool.error()
    assert not canvas.get_reference()["chunks"]
    assert asyncio.run(tool.invoke_async(query="later")) is None and call.call_count == 2


def test_parameter_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    assert component_class("KeenableSearchParam") is KeenableSearchParam
    param = KeenableSearchParam()
    param.check()
    param.mode = "realtime"
    with pytest.raises(ValueError, match="API key"):
        param.check()
    param.api_key = "local"
    param.check()
    param.top_n = 0
    with pytest.raises(ValueError):
        param.check()
    monkeypatch.setenv("KEENABLE_API_URL", "http://example.org")
    with pytest.raises(ValueError, match="HTTPS"):
        keenable._base_url()


def test_blank_query_and_whitespace_snippet(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    call = Mock(return_value=response())
    monkeypatch.setattr(keenable.requests, "request", call)
    tool = canvas.get_component_obj("KeenableSearch:web")
    assert asyncio.run(tool.invoke_async(query="  ")) == ""
    assert not tool.error() and tool.output("json") == [] and not canvas._has_reference()
    call.assert_not_called()
    assert keenable._result_content({"snippet": " \n ", "description": " A\nB  "}) == "A B"
    tool._param.site = "{sys.query}"
    canvas.globals["sys.query"] = " saved.example "
    assert "fallback" in asyncio.run(tool.invoke_async(query="  find report  ", site="override.example"))
    assert call.call_args.kwargs["json"] == {"query": "find report", "site": "saved.example", "mode": "pro"}


async def test_search_references_survive_message_end_and_json_aggregation(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils.agent_completion import AgentCompletionAccumulator, normalize_agent_event

    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setenv("KEENABLE_API_URL", "http://127.0.0.1:8399/")
    call = Mock(return_value=response())
    monkeypatch.setattr(keenable.requests, "request", call)
    components = {
        "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["KeenableSearch:web"]},
        "KeenableSearch:web": {"obj": {"component_name": "KeenableSearch", "params": {"top_n": 2}}, "upstream": ["begin"], "downstream": ["Message:answer"]},
        "Message:answer": {"obj": {"component_name": "Message", "params": {"content": ["{KeenableSearch:web@formalized_content}"]}}, "upstream": ["KeenableSearch:web"], "downstream": []},
    }
    runtime = Canvas(json.dumps({"components": components, "history": [], "path": [], "retrieval": []}), tenant_id="owner")
    try:
        events = [normalize_agent_event(event) async for event in runtime.run(query="  find  ")]
        end = next(event["data"] for event in events if event["event"] == "message_end")
        ref = end["reference"]
        assert ref["total"] == len(ref["chunks"]) == len(ref["doc_aggs"]) == 2
        assert {item["url"] for item in ref["chunks"].values()} == {"https://example.org/a", "https://example.org/b"}
        aggregate = AgentCompletionAccumulator()
        for event in events:
            aggregate.add(event)
        assert aggregate.finish(require_terminal=True)["data"]["reference"] == ref
        assert json.loads(str(runtime))["retrieval"][-1] == ref
        second = [event async for event in runtime.run(query="   ")]
        assert "reference" not in next(event["data"] for event in second if event["event"] == "message_end")
        assert call.call_count == 1
    finally:
        runtime._thread_pool.shutdown(wait=True)
