"""Exercise the real tool adapters without third-party network access."""

import json
import logging
from collections.abc import Iterator
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from agent.canvas import Canvas
from agent.component.agent_with_tools import Agent
from agent.tools import deepl, pubmed, wikipedia
from agent.tools.base import LLMToolPluginCallSession
from core.utils.redis_conn import REDIS_CONN


@pytest.fixture
def tool_canvas(monkeypatch: pytest.MonkeyPatch) -> Iterator[Canvas]:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    monkeypatch.delenv("DEEPL_AUTH_KEY", raising=False)
    components = {
        "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["DeepL:translate"]},
        "DeepL:translate": {"obj": {"component_name": "DeepL", "params": {}}, "upstream": ["begin"], "downstream": []},
    }
    runtime = Canvas(json.dumps({"components": components, "path": [], "history": [], "retrieval": []}), tenant_id="owner")
    try:
        yield runtime
    finally:
        runtime._thread_pool.shutdown(wait=True)


def test_wikipedia_keeps_successful_page_and_reports_each_failure(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    wiki = wikipedia.wikipedia
    monkeypatch.setattr(wiki, "set_lang", Mock())
    monkeypatch.setattr(wiki, "search", Mock(return_value=["many", "gone", "broken", "valid"]))
    monkeypatch.setattr(
        wiki,
        "page",
        Mock(
            side_effect=[
                wiki.exceptions.DisambiguationError("many", ["one", "two", "three", "four", "five", "six"]),
                wiki.exceptions.PageError("gone"),
                RuntimeError("transport failed"),
                SimpleNamespace(title="valid", url="https://example.org/article", summary="Survived"),
            ]
        ),
    )
    node = wikipedia.Wikipedia(tool_canvas, "Wikipedia:tool", wikipedia.WikipediaParam())
    with caplog.at_level(logging.INFO):
        assert "Survived" in node.invoke(query="example")
    assert "disambiguation" in caplog.text and "five" in caplog.text and "six" not in caplog.text
    assert "page not found" in caplog.text and "gone" in caplog.text
    assert any(r.exc_info and "broken" in r.getMessage() for r in caplog.records)
    assert len(tool_canvas.get_reference()["chunks"]) == 1


@pytest.mark.parametrize(
    "authors,expected",
    [
        ("<Author><LastName>Khan</LastName><ForeName>Furqan</ForeName></Author><Author><LastName>Smith</LastName><ForeName>Jane</ForeName></Author>", "Furqan Khan, Jane Smith"),
        ("<Author><LastName>Chen</LastName></Author>", "Chen"),
        ("", "Unknown Authors"),
    ],
)
def test_pubmed_authors_in_references(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch, authors: str, expected: str) -> None:
    xml = f"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>123</PMID>
    <Article><ArticleTitle>Study</ArticleTitle><AuthorList>{authors}</AuthorList>
    <Journal><Title>Research</Title></Journal></Article></MedlineCitation>
    <PubmedData><ArticleIdList><ArticleId IdType="doi">10.1000/example</ArticleId></ArticleIdList></PubmedData>
    </PubmedArticle></PubmedArticleSet>"""
    monkeypatch.setattr(pubmed, "Entrez", SimpleNamespace(esearch=Mock(), read=Mock(return_value={"IdList": ["123"]}), efetch=Mock(return_value=BytesIO(xml.encode()))))
    param = pubmed.PubMedParam()
    param.max_retries = 0
    param.delay_after_error = 0
    node = pubmed.PubMed(tool_canvas, "PubMed:tool", param)
    node.invoke(query="study")
    assert not node.error()
    chunk = next(iter(tool_canvas.get_reference()["chunks"].values()))
    assert f"Authors: {expected}" in chunk["content"]
    assert "Journal: Research" in chunk["content"] and "DOI: 10.1000/example" in chunk["content"]
    assert chunk["url"].endswith("/123")


@pytest.mark.parametrize("name", ["source_lang", "target_lang"])
def test_deepl_validates_languages(name: str) -> None:
    param = deepl.DeepLParam()
    param.check()
    setattr(param, name, "XX")
    with pytest.raises(ValueError):
        param.check()


async def test_deepl_canvas_and_tool_session(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("DEEPL_AUTH_KEY", "test-credential")
    translate = Mock(return_value=SimpleNamespace(text="Hello"))
    client = Mock(return_value=SimpleNamespace(translate_text=translate))
    monkeypatch.setattr(deepl.deepl, "Translator", client)
    events = [e async for e in tool_canvas.run(query="你好")]
    assert events[-1]["event"] == "workflow_finished"
    assert events[-1]["data"]["outputs"]["formalized_content"] == "Hello"
    translate.assert_called_once_with("你好", source_lang="ZH", target_lang="EN-GB")
    client.assert_called_once_with("test-credential")
    parent = object.__new__(Agent)
    parent._canvas = tool_canvas
    parent._id = "Agent:parent"
    tool = parent._load_tool_obj({"component_name": "DeepL", "name": "translate", "params": {"target_lang": "DE"}})
    assert tool.get_meta()["function"]["name"] == "deepl_translate"
    calls: list[dict[str, Any]] = []
    session = LLMToolPluginCallSession({"deepl_translate": tool}, partial(Mock()), emit=lambda event, data: calls.append(data))
    translate.side_effect = RuntimeError("rejected test-credential")
    assert await session.tool_call_async("deepl_translate", {"query": "你好"}) == "DeepL translation failed"
    assert calls[-1]["status"] == "failed" and calls[-1]["error_code"] == "translation_failed"
    assert "test-credential" not in caplog.text + str(calls) + str(tool_canvas) + str(tool.get_meta())
    translate.side_effect = None
    translate.return_value = SimpleNamespace(text="Hallo")
    assert await session.tool_call_async("deepl_translate", {"query": "你好"}) == "Hallo"
    assert calls[-1]["status"] == "completed"
    translate.assert_called_with("你好", source_lang="ZH", target_lang="DE")


def test_deepl_missing_credentials_and_cancellation(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = tool_canvas.get_component_obj("DeepL:translate")
    client = Mock()
    monkeypatch.setattr(deepl.deepl, "Translator", client)
    assert "not configured" in tool.invoke(query="hello") and tool.error()
    client.assert_not_called()
    assert tool.invoke(query="") == "" and not tool.error()
    monkeypatch.setenv("DEEPL_AUTH_KEY", "test-only")

    def cancel(*args: Any, **kwargs: Any) -> SimpleNamespace:
        monkeypatch.setattr(tool_canvas, "is_canceled", lambda: True)
        return SimpleNamespace(text="late")

    client.return_value.translate_text.side_effect = cancel
    assert tool.invoke(query="hello") is None
    assert tool.output("formalized_content") == "" and "canceled" in tool.error()
