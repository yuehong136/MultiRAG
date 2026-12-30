"""Crawl4AI configuration and cleanup at the agent tool boundary."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from crawl4ai import BrowserConfig, CacheMode, CrawlerRunConfig

from agent.tools import crawler as module


@pytest.mark.parametrize("extract_type", ["html", "markdown", "content"])
@pytest.mark.parametrize("outcome", ["success", "no_extractor", "failure", "cancelled"])
async def test_crawler_uses_current_config_and_closes(monkeypatch: pytest.MonkeyPatch, extract_type: str, outcome: str) -> None:
    events: list[str] = []
    monkeypatch.setattr(module, "assert_url_is_safe", lambda _: ("public.example", "93.184.216.34"))

    class ControlledCrawler:
        def __init__(self, *, config: BrowserConfig) -> None:
            assert config.proxy_config.server.startswith("http://127.0.0.1:")
            assert not config.verbose and not config.ignore_https_errors
            self.crawler_strategy = self

        def set_hook(self, name: str, hook: Any) -> None:
            assert name == "on_page_context_created" and hook.__self__.pins == {"public.example": "93.184.216.34"}
            events.append("constructed")

        async def __aenter__(self) -> Any:
            events.append("entered")
            return self

        async def __aexit__(self, *args: Any) -> None:
            events.append("closed")

        async def arun(self, *, url: str, config: CrawlerRunConfig) -> Any:
            assert url == "https://public.example/article"
            assert config.cache_mode is CacheMode.BYPASS
            events.append("called")
            if outcome == "failure":
                raise RuntimeError("crawl failed")
            if outcome == "cancelled":
                raise asyncio.CancelledError
            if outcome == "no_extractor":
                return SimpleNamespace(success=True, status_code=200, cleaned_html="<p>body <strong>text</strong></p>", markdown="body **text**", extracted_content=None)
            return SimpleNamespace(success=True, status_code=200, cleaned_html="<p>page</p>", markdown="markdown page", extracted_content="content page")

    monkeypatch.setattr(module, "AsyncWebCrawler", ControlledCrawler)
    tool = object.__new__(module.Crawler)
    tool._param = SimpleNamespace(extract_type=extract_type)
    monkeypatch.setattr(tool, "check_if_canceled", lambda _context: False)
    if outcome == "success":
        assert await tool.get_web("https://public.example/article") == {"html": "<p>page</p>", "markdown": "markdown page", "content": "content page"}[extract_type]
    elif outcome == "no_extractor":
        assert await tool.get_web("https://public.example/article") == {"html": "<p>body <strong>text</strong></p>", "markdown": "body **text**", "content": "body text"}[extract_type]
    else:
        with pytest.raises(RuntimeError if outcome == "failure" else asyncio.CancelledError):
            await tool.get_web("https://public.example/article")
    assert events == ["constructed", "entered", "called", "closed"]


async def test_cancelled_crawler_does_not_allocate(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(**kwargs: Any) -> None:
        raise AssertionError("cancelled tool must not allocate a browser")

    monkeypatch.setattr(module, "AsyncWebCrawler", forbidden)
    tool = object.__new__(module.Crawler)
    monkeypatch.setattr(tool, "check_if_canceled", lambda _context: True)
    assert await tool.get_web("https://public.example/article") is None


async def test_crawler_agent_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock, Mock

    param = module.CrawlerParam()
    param.check()
    meta = param.get_meta()["function"]
    assert meta["name"] == "web_crawler" and meta["parameters"]["required"] == ["query"]
    assert param.query == "{sys.query}" and param.get_input_form()["query"]["type"] == "line"
    tool = object.__new__(module.Crawler)
    tool._param = param
    outputs: dict[str, Any] = {}
    monkeypatch.setattr(tool, "set_output", outputs.__setitem__)
    monkeypatch.setattr(tool, "check_if_canceled", lambda _: False)
    browser = Mock()
    monkeypatch.setattr(module, "AsyncWebCrawler", browser)
    assert await tool._invoke_async(query="") == outputs["formalized_content"] == ""
    assert await tool._invoke_async(query="http://127.0.0.1/") == outputs["_ERROR"] == "URL not valid"
    browser.assert_not_called()
    read = AsyncMock(return_value="article")
    monkeypatch.setattr(tool, "get_web", read)
    assert await tool._invoke_async(url="https://public.example") == outputs["formalized_content"] == "article"
    read.side_effect = RuntimeError("secret")
    assert await tool._invoke_async(query="https://public.example") == outputs["_ERROR"] and "secret" not in outputs["_ERROR"]
    monkeypatch.setattr(tool, "check_if_canceled", lambda _: True)
    assert await tool._invoke_async(query="https://public.example") is None and read.await_count == 2
    param.proxy = "http://127.0.0.1"
    with pytest.raises(ValueError, match="proxy"):
        param.check()
