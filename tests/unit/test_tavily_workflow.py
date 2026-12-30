"""Exercise registered workflow nodes and the actual SDK with the HTTP boundary controlled."""

import asyncio
import json
from functools import partial
from typing import Any
from unittest.mock import Mock

import pytest
import requests

from agent.canvas import Canvas
from agent.tools.base import LLMToolPluginCallSession
from common.exceptions import TOOL_FAILED


def _canvas(monkeypatch: pytest.MonkeyPatch) -> Canvas:
    components = {
        name: {"obj": {"component_name": name, "params": params}, "downstream": [], "upstream": []}
        for name, params in (
            ("TavilySearch", {"query": "sys.query", "api_key": "stored", "topic": "news", "include_domains": ["example.org"]}),
            ("TavilyExtract", {"urls": "{sys.query}", "extract_depth": "advanced", "format": "text"}),
        )
    }
    canvas = Canvas(json.dumps({"components": components, "retrieval": []}), tenant_id="test")
    monkeypatch.setattr(canvas, "is_canceled", lambda: False)
    return canvas


def test_registered_tavily_schemas_export_string_arrays(monkeypatch: pytest.MonkeyPatch) -> None:
    canvas = _canvas(monkeypatch)
    for node, fields in (("TavilySearch", ("include_domains", "exclude_domains")), ("TavilyExtract", ("urls",))):
        params = canvas.get_component_obj(node)._param.get_meta()["function"]["parameters"]
        for key in fields:
            schema = params["properties"][key]
            assert schema["type"] == "array"
            assert schema["items"]["type"] == "string"
            assert (key in params["required"]) == (key == "urls")


async def test_search_and_extract_use_sdk_headers_and_references(monkeypatch: pytest.MonkeyPatch) -> None:
    canvas = _canvas(monkeypatch)
    search = canvas.get_component_obj("TavilySearch")
    extract = canvas.get_component_obj("TavilyExtract")
    assert search._param.get_input_form() == {"query": {"name": "Query", "type": "line"}}
    assert extract._param.get_input_form() == {"urls": {"name": "URLs", "type": "line"}}
    monkeypatch.setenv("TAVILY_API_KEY", "environment")
    calls: list[tuple[str, str, dict[str, Any]]] = []
    result = {"title": "Stars", "url": "https://example.org", "content": "evidence"}
    page = {"url": "https://example.org", "raw_content": "Observations"}

    def post(url: str, **kwargs: Any) -> Mock:
        request = json.loads(kwargs["data"])
        assert "api_key" not in request
        calls.append((url, kwargs["headers"]["Authorization"], request))
        response = Mock(status_code=200)
        response.json.return_value = {"results": [result if url.endswith("/search") else page]}
        return response

    monkeypatch.setattr(requests, "post", post)
    canvas.globals["sys.query"] = " stars "
    search._param.include_answer = True
    search._param.include_raw_content = True
    search._param.include_images = True
    await search.invoke_async(**search.get_input())
    assert search.output("json") == [result] and "evidence" in search.output("formalized_content")
    assert calls[0][0].endswith("/search") and calls[0][1] == "Bearer stored"
    assert calls[0][2]["include_answer"] is True and calls[0][2]["include_images"] is False and calls[0][2]["include_raw_content"] is False
    assert calls[0][2]["query"] == "stars" and calls[0][2]["include_domains"] == ["example.org"] and calls[0][2]["topic"] == "news"
    assert await search.invoke_async(query=" ") == "" and search.output("json") == [] and len(calls) == 1
    canvas.globals["sys.query"] = " https://example.org,\nhttps://example.com "
    assert await extract.invoke_async(**extract.get_input()) == [page]
    assert calls[1][0].endswith("/extract") and calls[1][1] == "Bearer environment"
    assert calls[1][2] == {"urls": ["https://example.org", "https://example.com"], "extract_depth": "advanced", "format": "text", "include_images": False}
    assert "Observations" in extract.output("formalized_content") and len(canvas.retrieval[-1]["chunks"]) == 2
    assert await extract.invoke_async(urls=["https://example.com"], api_key="override") == [page]
    assert calls[2][1] == "Bearer override"
    await search.invoke_async(query="planets", api_key="override", include_answer=False, include_raw_content=True, include_images=True)
    assert calls[3][1] == "Bearer override"
    assert calls[3][2]["include_answer"] is False and calls[3][2]["include_images"] is False and calls[3][2]["include_raw_content"] is False
    assert search._param.include_answer and search._param.include_raw_content and search._param.include_images


def test_extract_retries_cancel_and_error_privacy(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    canvas = _canvas(monkeypatch)
    extract = canvas.get_component_obj("TavilyExtract")
    extract._param.max_retries = 1
    extract._param.delay_after_error = 0
    post = Mock(side_effect=RuntimeError("private response"))
    monkeypatch.setattr(requests, "post", post)
    assert asyncio.run(extract.invoke_async(urls="https://example.org", api_key="controlled")) == "Tavily extraction failed"
    assert post.call_count == 2 and "private response" not in caplog.text and extract.output("json") == []
    monkeypatch.setattr(canvas, "is_canceled", lambda: True)
    assert asyncio.run(extract.invoke_async(urls="https://example.org")) is None and post.call_count == 2


@pytest.mark.parametrize(
    ("node", "name", "arguments", "failure"),
    [
        ("TavilySearch", "tavily", {"query": "stars"}, "Tavily search failed"),
        ("TavilyExtract", "tavily_extract", {"urls": ["https://example.org"]}, "Tavily extraction failed"),
    ],
)
async def test_agent_sees_safe_failure_but_node_keeps_error(node: str, name: str, arguments: dict[str, Any], failure: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    canvas = _canvas(monkeypatch)
    tool = canvas.get_component_obj(node)
    tool._param.max_retries = 0
    tool._param.api_key = "private-test-credential"
    post = Mock(side_effect=RuntimeError("private-provider-response"))
    monkeypatch.setattr(requests, "post", post)
    events: list[dict[str, Any]] = []
    session = LLMToolPluginCallSession({name: tool}, partial(lambda *_args, **_kwargs: None), emit=lambda _event, data: events.append(data))
    assert await session.tool_call_async(name, arguments) == TOOL_FAILED
    assert [event["status"] for event in events] == ["running", "failed"]
    assert events[0]["call_id"] == events[1]["call_id"]
    assert "_ERROR" not in tool.output()
    assert await tool.invoke_async(**arguments) == failure and tool.output("_ERROR") == failure
    assert tool.output("json") == [] and post.call_count == 2
    assert "private-" not in json.dumps(events) + caplog.text
    monkeypatch.setattr(canvas, "is_canceled", lambda: True)
    assert await tool.invoke_async(**arguments) is None and post.call_count == 2
