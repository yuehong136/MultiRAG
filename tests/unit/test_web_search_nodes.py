"""Exercise the registered search nodes with provider SDK calls controlled."""

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from agent.canvas import Canvas
from agent.tools import duckduckgo, google, googlescholar


def node(monkeypatch: pytest.MonkeyPatch, name: str, **params: Any) -> tuple[Canvas, Any]:
    components = {name: {"obj": {"component_name": name, "params": params}, "downstream": [], "upstream": []}}
    canvas = Canvas(json.dumps({"components": components, "retrieval": []}), tenant_id="test")
    monkeypatch.setattr(canvas, "is_canceled", lambda: False)
    canvas.globals["sys.query"] = " stars "
    return canvas, canvas.get_component_obj(name)


async def test_google_serpapi_form_query_and_failure_privacy(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    canvas, search = node(monkeypatch, "Google", api_key="private-key", q="sys.query", start=8, num=4, max_retries=0)
    assert set(search.get_input_form()) == {"q", "start", "num"}
    sdk = MagicMock()
    monkeypatch.setattr(google, "GoogleSearch", sdk)
    row = {"title": "Space", "link": "https://example.org", "about_this_result": {"source": {"description": "first"}}}
    sdk.return_value.get_dict.return_value = {"organic_results": [row]}
    await search.invoke_async(**search.get_input())
    assert search.output("json") == [row] and "first" in search.output("formalized_content")
    assert next(iter(canvas.retrieval[-1]["chunks"].values()))["url"] == row["link"]
    assert sdk.call_args.args[0] == {"engine": "google", "google_domain": "google.com", "api_key": "private-key", "q": "stars", "num": 4, "start": 8, "gl": "us", "hl": "en"}
    await search.invoke_async(q="second", api_key="override", start=0, num=2, country="cn", language="zh-cn")
    assert sdk.call_args.args[0] == {"engine": "google", "google_domain": "google.com", "api_key": "override", "q": "second", "num": 2, "start": 0, "gl": "cn", "hl": "zh-cn"}
    assert await search.invoke_async(q=" ") == "" and search.output("json") == []
    sdk.return_value.get_dict.return_value = {"error": "private-key"}
    assert await search.invoke_async(q="third") == "Google search failed"
    assert "private-key" not in caplog.text and search.output("formalized_content") == ""
    assert sdk.call_args.args[0]["api_key"] == "private-key" and sdk.call_count == 3


async def test_duckduckgo_channel_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    canvas, search = node(monkeypatch, "DuckDuckGo", query="sys.query", channel="news", top_n=3)
    assert search.get_input_form()["channel"]["options"] == ["general", "news"]
    sdk = MagicMock()
    monkeypatch.setattr(duckduckgo, "DDGS", sdk)
    ddgs = sdk.return_value.__enter__.return_value
    ddgs.news.return_value = [{"title": "News", "url": "https://example.org", "body": "news content"}]
    ddgs.text.return_value = [{"title": "Web", "href": "https://example.com", "body": "web content"}]
    await search.invoke_async(**search.get_input())
    ddgs.news.assert_called_once_with("stars", max_results=3)
    assert "news content" in search.output("formalized_content")
    await search.invoke_async(query="more", channel="general", top_n=1)
    ddgs.text.assert_called_once_with("more", max_results=1)
    assert "web content" in search.output("formalized_content")
    assert {row["url"] for row in canvas.retrieval[-1]["chunks"].values()} == {"https://example.org", "https://example.com"}
    assert await search.invoke_async(query=" ") == "" and search.output("json") == []


async def test_scholar_per_call_overrides_do_not_mutate_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    canvas, search = node(monkeypatch, "GoogleScholar", query="sys.query", sort_by="date", year_low=2020, year_high=2024, top_n=2, patents=False)
    sdk = MagicMock(return_value=[{"bib": {"title": "Title", "author": ["Name"], "abstract": "article"}, "pub_url": "https://example.org"}] * 2)
    monkeypatch.setattr(googlescholar.scholarly, "search_pubs", sdk)
    assert list(search.get_input_form()) == ["query"]
    await search.invoke_async(query="now", patents=True, sort_by="relevance", top_n=1, year_low=2022)
    sdk.assert_called_once_with("now", year_low=2022, year_high=2024, sort_by="relevance", patents=True)
    assert len(search.output("json")) == 1
    await search.invoke_async(**search.get_input())
    sdk.assert_called_with("stars", year_low=2020, year_high=2024, sort_by="date", patents=False)
    assert len(search.output("json")) == 2 and "article" in search.output("formalized_content")
    assert next(iter(canvas.retrieval[-1]["chunks"].values()))["url"] == "https://example.org"
