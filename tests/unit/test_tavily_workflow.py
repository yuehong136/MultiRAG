"""Exercise registered workflow nodes and the actual SDK with the HTTP boundary controlled."""

import json
from typing import Any
from unittest.mock import Mock

import pytest
import requests

from agent.canvas import Canvas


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
    await search.invoke_async(**search.get_input())
    assert search.output("json") == [result] and "evidence" in search.output("formalized_content")
    assert calls[0][0].endswith("/search") and calls[0][1] == "Bearer stored"
    assert calls[0][2]["query"] == "stars" and calls[0][2]["include_domains"] == ["example.org"] and calls[0][2]["topic"] == "news"
    assert await search.invoke_async(query=" ") == "" and search.output("json") == [] and len(calls) == 1
    canvas.globals["sys.query"] = " https://example.org,\nhttps://example.com "
    assert await extract.invoke_async(**extract.get_input()) == [page]
    assert calls[1][0].endswith("/extract") and calls[1][1] == "Bearer environment"
    assert calls[1][2] == {"urls": ["https://example.org", "https://example.com"], "extract_depth": "advanced", "format": "text", "include_images": False}
    assert "Observations" in extract.output("formalized_content") and len(canvas.retrieval[-1]["chunks"]) == 2
    assert await extract.invoke_async(urls=["https://example.com"], api_key="override") == [page]
    assert calls[2][1] == "Bearer override"
    await search.invoke_async(query="planets", api_key="override")
    assert calls[3][1] == "Bearer override"


def test_extract_retries_cancel_and_error_privacy(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    canvas = _canvas(monkeypatch)
    extract = canvas.get_component_obj("TavilyExtract")
    extract._param.max_retries = 1
    extract._param.delay_after_error = 0
    post = Mock(side_effect=RuntimeError("private response"))
    monkeypatch.setattr(requests, "post", post)
    assert extract.invoke(urls="https://example.org", api_key="controlled") == "Tavily extraction failed"
    assert post.call_count == 2 and "private response" not in caplog.text and extract.output("json") == []
    monkeypatch.setattr(canvas, "is_canceled", lambda: True)
    assert extract.invoke(urls="https://example.org") is None and post.call_count == 2
