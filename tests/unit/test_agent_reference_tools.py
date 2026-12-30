"""Exercise the real tool adapters without third-party network access."""

import asyncio
import json
import logging
from collections.abc import Iterator
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import requests

from agent.canvas import Canvas
from agent.component.agent_with_tools import Agent
from agent.tools import arxiv, deepl, github, pubmed, qweather, searxng, wencai, wikipedia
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
        assert "Survived" in asyncio.run(node.invoke_async(query="example"))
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
    asyncio.run(node.invoke_async(query="study"))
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
    assert "not configured" in asyncio.run(tool.invoke_async(query="hello")) and tool.error()
    client.assert_not_called()
    assert asyncio.run(tool.invoke_async(query="")) == "" and not tool.error()
    monkeypatch.setenv("DEEPL_AUTH_KEY", "test-only")

    def cancel(*args: Any, **kwargs: Any) -> SimpleNamespace:
        monkeypatch.setattr(tool_canvas, "is_canceled", lambda: True)
        return SimpleNamespace(text="late")

    client.return_value.translate_text.side_effect = cancel
    assert asyncio.run(tool.invoke_async(query="hello")) is None
    assert tool.output("formalized_content") == "" and "canceled" in tool.error()


async def test_reference_nodes_use_canvas_parameters_and_publish_structured_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    xml = b"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>7</PMID><Article>
        <ArticleTitle>The <i>Moon</i></ArticleTitle><Abstract>
        <AbstractText>First.</AbstractText><AbstractText>Second.</AbstractText></Abstract></Article>
        </MedlineCitation></PubmedArticle></PubmedArticleSet>"""
    monkeypatch.setattr(pubmed, "Entrez", SimpleNamespace(email="unchanged", esearch=Mock(), read=Mock(return_value={"IdList": ["7"]}), efetch=Mock(return_value=BytesIO(xml))))
    wiki = wikipedia.wikipedia
    monkeypatch.setattr(wiki, "set_lang", Mock())
    monkeypatch.setattr(wiki, "search", Mock(return_value=["Mond"]))
    monkeypatch.setattr(wiki, "page", Mock(return_value=SimpleNamespace(title="Mond", url="https://example.org/Mond", summary="Satellite")))
    nodes = {
        "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["Wikipedia:search"]},
        "Wikipedia:search": {"obj": {"component_name": "Wikipedia", "params": {"language": "de", "top_n": 2}}, "upstream": ["begin"], "downstream": ["PubMed:search"]},
        "PubMed:search": {"obj": {"component_name": "PubMed", "params": {"email": "owner@example.org", "top_n": 3}}, "upstream": ["Wikipedia:search"], "downstream": []},
    }
    canvas = Canvas(json.dumps({"components": nodes, "history": [], "path": [], "retrieval": []}), tenant_id="owner")
    try:
        events = [event async for event in canvas.run(query="moon")]
        assert not canvas.error and events[-1]["event"] == "workflow_finished"
        wiki.set_lang.assert_called_once_with("de")
        wiki.search.assert_called_once_with("moon", results=2)
        assert canvas.get_variable_value("Wikipedia:search@json") == [{"title": "Mond", "url": "https://example.org/Mond", "content": "Satellite"}]
        pubmed.Entrez.esearch.assert_called_once_with(db="pubmed", retmax=3, term="moon", email="owner@example.org")
        pubmed.Entrez.efetch.assert_called_once_with(db="pubmed", id="7", retmode="xml", email="owner@example.org")
        assert pubmed.Entrez.email == "unchanged"
        paper = events[-1]["data"]["outputs"]["json"][0]
        assert paper["title"] == "The Moon" and paper["url"].endswith("/7")
        assert "Abstract: First. Second." in paper["content"]
        assert {c["url"] for c in canvas.get_reference()["chunks"].values()} == {"https://example.org/Mond", paper["url"]}
        for name in ("Wikipedia:search", "PubMed:search"):
            node = canvas.get_component_obj(name)
            assert set(node.get_meta()["function"]["parameters"]["properties"]) == {"query"}
            assert await node.invoke_async(query=" ") == ""
            assert node.output("json") == [] and node.output("formalized_content") == ""
    finally:
        canvas._thread_pool.shutdown(wait=True)


def test_empty_pubmed_search_skips_fetch(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pubmed, "Entrez", SimpleNamespace(esearch=Mock(), read=Mock(return_value={"IdList": []}), efetch=Mock()))
    node = pubmed.PubMed(tool_canvas, "PubMed:tool", pubmed.PubMedParam())
    assert asyncio.run(node.invoke_async(query="missing")) == ""
    pubmed.Entrez.efetch.assert_not_called()
    assert node.output("json") == []


def test_wikipedia_retries_failed_pages_and_distinguishes_no_hits(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    wiki = wikipedia.wikipedia
    monkeypatch.setattr(wiki, "set_lang", Mock())
    monkeypatch.setattr(wiki, "search", Mock(return_value=["broken"]))
    monkeypatch.setattr(wiki, "page", Mock(side_effect=RuntimeError("transport failed")))
    param = wikipedia.WikipediaParam()
    param.max_retries, param.delay_after_error = 1, 0
    node = wikipedia.Wikipedia(tool_canvas, "Wikipedia:tool", param)
    asyncio.run(node.invoke_async(query="example"))
    assert wiki.page.call_count == 2
    assert node.error() and node.output("json") == []
    wiki.search.return_value = []
    node.reset()
    asyncio.run(node.invoke_async(query="no match"))
    assert not node.error() and node.output("json") == []


def test_pubmed_rejects_provider_error_and_closes_handles(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    search, fetch = BytesIO(), BytesIO(b"<PubmedArticleSet><ERROR>failed</ERROR></PubmedArticleSet>")
    monkeypatch.setattr(pubmed, "Entrez", SimpleNamespace(esearch=Mock(return_value=search), read=Mock(return_value={"IdList": ["7"]}), efetch=Mock(return_value=fetch)))
    param = pubmed.PubMedParam()
    param.max_retries = 0
    node = pubmed.PubMed(tool_canvas, "PubMed:tool", param)
    asyncio.run(node.invoke_async(query="study"))
    assert search.closed and fetch.closed
    assert node.error() and node.output("json") == []


def _json_response(data: Any, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(data).encode()
    response._content_consumed = True
    return response


def test_arxiv_publishes_structured_results_and_preserves_first_citation(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    paper = SimpleNamespace(title="Paper", authors=[SimpleNamespace(name="Alice")], pdf_url="https://example.test/p", summary="Summary", entry_id="p")
    client = Mock()
    client.results.return_value = [paper]
    monkeypatch.setattr(arxiv.arxiv, "Client", lambda: client)
    params = arxiv.ArXivParam()
    params.sort_by = "lastUpdatedDate"
    params.top_n = 3
    node = arxiv.ArXiv(tool_canvas, "ArXiv:test", params)
    assert "Summary" in asyncio.run(node.invoke_async(query="models"))
    search = client.results.call_args.args[0]
    assert search.query == "models" and search.max_results == 3 and search.sort_by == arxiv.arxiv.SortCriterion.LastUpdatedDate
    assert node.output("json") == [{"title": "Paper", "authors": ["Alice"], "pdf_url": "https://example.test/p", "summary": "Summary", "entry_id": "p"}]
    # Repeated search after a session JSON round-trip must not replace the source.
    tool_canvas.retrieval = json.loads(json.dumps(tool_canvas.retrieval))
    paper.pdf_url = "https://example.test/other"
    asyncio.run(node.invoke_async(query="other"))
    refs = tool_canvas._build_message_end(node)["reference"]
    assert len(refs["chunks"]) == len(refs["doc_aggs"]) == 1
    assert next(iter(refs["chunks"].values()))["url"] == refs["doc_aggs"]["Paper"]["url"] == "https://example.test/p"
    assert asyncio.run(node.invoke_async(query=" ")) == "" and node.output("json") == []
    assert client.results.call_count == 2


def test_github_literal_query_retries_and_clears_results(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = {"name": "Project", "description": "A library", "html_url": "https://example.test/g", "watchers": 42, "id": 2**60 + 7}
    get = Mock(side_effect=[requests.Timeout(), _json_response({"items": [repo]}), _json_response({"message": "bad"}), _json_response({"message": "bad"})])
    monkeypatch.setattr(requests, "get", get)
    params = github.GitHubParam()
    params.max_retries, params.delay_after_error, params.top_n = 1, 0, 1
    node = github.GitHub(tool_canvas, "GitHub:test", params)
    query = "C++ #id &per_page=100"
    assert "stars:42" in asyncio.run(node.invoke_async(query=query))
    assert get.call_count == 2
    assert get.call_args.kwargs["params"] == {"q": query, "sort": "stars", "order": "desc", "per_page": 1}
    assert not get.call_args.kwargs["allow_redirects"] and node.output("json") == [repo]
    assert "Invalid GitHub" in asyncio.run(node.invoke_async(query=query))
    assert node.error() and node.output("json") == [] and node.output("formalized_content") == ""
    assert asyncio.run(node.invoke_async(query="")) == "" and not node.error()
    params.top_n = 101
    with pytest.raises(ValueError):
        params.check()


def test_searxng_uses_pinned_saved_url_and_raw_data(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = {"title": "Source", "content": "MultiRAG content ![img](data:image/png;base64,AAAA) remains", "url": "https://example.test/s", "score": 0.9}
    params = searxng.SearXNGParam()
    params.update({"top_n": "1", "searxng_url": "https://search.example.test/"})
    params.check()
    node = searxng.SearXNG(tool_canvas, "SearXNG:test", params)
    get = Mock(side_effect=[_json_response({"results": [raw, raw]}), _json_response({}, 302), _json_response(None), _json_response({"results": [42]})])
    monkeypatch.setattr(requests, "get", get)
    with monkeypatch.context() as patched:
        resolve = Mock(return_value=("search.example.test", "8.8.8.8"))
        patched.setattr(searxng, "assert_url_is_safe", resolve)
        assert "MultiRAG content  remains" in asyncio.run(node.invoke_async(query="query", searxng_url="https://other.invalid"))
        assert get.call_args.args[0] == "https://search.example.test/search"
        resolve.assert_called_once_with("https://search.example.test")
        assert get.call_args.kwargs["allow_redirects"] is False
        assert node.output("json") == [raw]
        assert 94 in tool_canvas.get_reference()["chunks"]
        assert "Unexpected SearXNG" in asyncio.run(node.invoke_async(query="other")) and node.output("json") == []
        assert "invalid response from SearXNG" in asyncio.run(node.invoke_async(query="invalid")) and node.output("json") == []
        assert "invalid results format from SearXNG" in asyncio.run(node.invoke_async(query="malformed")) and node.output("json") == []
    params.searxng_url = "http://127.0.0.1"
    assert "blocked" in asyncio.run(node.invoke_async(query="blocked"))
    assert get.call_count == 4


@pytest.mark.parametrize(
    "kind,period,endpoint,payload,expected",
    [
        ("weather", "now", "weather/now", {"now": {"temp": 10}}, "{'temp': 10}"),
        ("weather", "3d", "weather/3d", {"daily": [{"temp": 1}, {"temp": 2}]}, "{'temp': 1}\n{'temp': 2}"),
        ("indices", "now", "indices/1d", {"daily": [{"date": "day", "name": "UV", "category": "low", "text": "fine"}]}, "day\nUV: low, fine"),
        ("airquality", "now", "air/now", {"now": {"aqi": 1}}, "{'aqi': 1}"),
    ],
)
async def test_qweather_agent_tool_keeps_credentials_out_of_calls(
    tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str, period: str, endpoint: str, payload: dict[str, Any], expected: str
) -> None:
    parent = object.__new__(Agent)
    parent._canvas = tool_canvas
    parent._id = "Agent:parent"
    params = {"web_apikey": "test-credential", "user_type": "paid", "lang": "en", "type": kind, "time_period": period}
    tool = parent._load_tool_obj({"component_name": "QWeather", "name": "weather", "params": params})
    meta = tool.get_meta()["function"]
    assert meta["name"] == "qweather" and list(meta["parameters"]["properties"]) == ["query"]
    assert tool.get_input_form()["query"]["name"] == "Location"
    calls: list[dict[str, Any]] = []
    session = LLMToolPluginCallSession({"qweather": tool}, partial(Mock()), emit=lambda event, data: calls.append(data))
    get = Mock(side_effect=[requests.ConnectionError("https://test/?key=test-credential"), _json_response({"code": "200", "location": [{"id": "42"}]}), _json_response({"code": "200", **payload})])
    monkeypatch.setattr(requests, "get", get)
    query = {"query": "City &key=other + #"}
    assert await session.tool_call_async("qweather", query) == "QWeather request failed"
    assert calls[-1]["status"] == "failed" and calls[-1]["error_code"] == "weather_request_failed"
    assert await session.tool_call_async("qweather", query) == expected
    assert calls[-1]["status"] == "completed"
    assert "test-credential" not in caplog.text + str(calls) + str(meta)
    assert get.call_args_list[1].kwargs["params"] == {"key": "test-credential", "location": query["query"]}
    req = get.call_args.kwargs
    assert req["url"] == "https://api.qweather.com/v7/" + endpoint and req["allow_redirects"] is False
    assert req["params"] == {"key": "test-credential", "location": "42", "lang": "en", **({"type": "0"} if kind == "indices" else {})}
    assert tool.output("formalized_content") == expected
    assert await tool.invoke_async(query="") == "" and tool.output("formalized_content") == ""


def test_qweather_validates_parameters_retries_and_cancels(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    params = qweather.QWeatherParam()
    with pytest.raises(ValueError, match="API key"):
        params.check()
    params.web_apikey = "fixture"
    params.max_retries, params.delay_after_error = 1, 0
    tool = qweather.QWeather(tool_canvas, "QWeather:test", params)

    def cancel(*args: Any, **kwargs: Any) -> requests.Response:
        monkeypatch.setattr(tool_canvas, "is_canceled", lambda: True)
        return _json_response({"code": "200", "location": [{"id": "42"}]})

    get = Mock(side_effect=[requests.Timeout(), _json_response({"code": "404"}), _json_response({"code": "200", "location": [{"id": "42"}]}), _json_response({"code": "555"})])
    monkeypatch.setattr(requests, "get", get)
    assert asyncio.run(tool.invoke_async(query="unknown")) == "**Error** " + params.error_code["404"] and get.call_count == 2
    assert asyncio.run(tool.invoke_async(query="bad")) == "**Error** QWeather API returned code 555."
    get.side_effect = cancel
    assert asyncio.run(tool.invoke_async(query="late")) is None and "canceled" in tool.error()
    assert get.call_count == 5 and tool.output("formalized_content") == ""


async def test_saved_wencai_does_not_report_a_successful_empty_search(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    get = Mock()
    monkeypatch.setattr(requests, "get", get)
    params = wencai.WenCaiParam()
    params.query_type = "fund"
    node = wencai.WenCai(tool_canvas, "WenCai:saved", params)
    assert await node.invoke_async(query="") == "" and not node.error()
    assert await node.invoke_async(query="funds") == node.error() == "WenCai is unavailable"
    assert node.output("report") == ""
    calls: list[dict[str, Any]] = []
    session = LLMToolPluginCallSession({"iwencai": node}, partial(Mock()), emit=lambda event, data: calls.append(data))
    assert await session.tool_call_async("iwencai", {"query": "stocks"}) == "WenCai is unavailable"
    assert calls[-1]["status"] == "failed" and calls[-1]["error_code"] == "tool_unavailable"
    get.assert_not_called()


@pytest.mark.parametrize("name", ["BGPT", "Google", "GoogleScholar", "SearXNG", "Wikipedia", "ArXiv", "PubMed", "GitHub"])
def test_search_budget_counts_complete_blocks_only_for_applicable_tools(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    from agent.tools import base, bgpt, google, googlescholar

    modules = {"BGPT": bgpt, "Google": google, "GoogleScholar": googlescholar, "SearXNG": searxng, "Wikipedia": wikipedia, "ArXiv": arxiv, "PubMed": pubmed, "GitHub": github}
    module = modules[name]
    node = getattr(module, name)(tool_canvas, f"{name}:search", getattr(module, f"{name}Param")())
    monkeypatch.setattr(base, "_REFERENCE_TOKEN_BUDGET", 64)
    rows = [
        {"title": "small", "content": "one"},
        {"title": "very long title " * 100, "content": "two"},
        {"title": "later", "content": "three"},
    ]
    node._retrieve_chunks(rows, get_title=lambda row: row["title"], get_url=lambda row: "https://example.invalid/", get_content=lambda row: row["content"])
    prompt = node.output("formalized_content")
    assert "small" in prompt and "one" in prompt
    if name in {"ArXiv", "PubMed", "GitHub"}:
        assert "very long title" in prompt and "later" in prompt
    else:
        assert "very long title" not in prompt and "two" not in prompt and "later" not in prompt
        assert base.num_tokens_from_string(prompt) <= 64 * 0.97
    # The frontend still sees all successful records even when the prompt is truncated.
    assert tool_canvas.get_reference()["total"] == 3
    assert len(tool_canvas.get_reference()["doc_aggs"]) == 3


@pytest.mark.parametrize(
    ("status", "payload", "want"),
    [
        (403, {"message": "API rate limit exceeded for private-address."}, "API rate limit exceeded"),
        (429, {}, "API rate limit exceeded"),
        (422, {"message": "Validation Failed", "errors": ["private-address"]}, "Validation Failed"),
        (200, {"message": "Invalid query"}, "Invalid query"),
        (403, {"message": "Bearer private-address"}, "GitHub search returned HTTP 403"),
        (200, {"items": None}, "Invalid GitHub search results"),
        (200, {"items": [{}]}, "Invalid GitHub repository"),
        (200, [], "Invalid GitHub search results"),
    ],
)
async def test_github_failed_search_is_safe_and_retryable(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int, payload: Any, want: str) -> None:
    get = Mock(side_effect=[_json_response(payload, status), _json_response(payload, status), _json_response({"items": []})])
    monkeypatch.setattr(requests, "get", get)
    node = github.GitHub(tool_canvas, "GitHub:test", github.GitHubParam())
    assert await node.invoke_async(query="q") == want
    assert node.output("_ERROR") == want
    calls: list[dict[str, Any]] = []
    session = LLMToolPluginCallSession({"github_search": node}, partial(Mock()), emit=lambda event, data: calls.append(data))
    assert await session.tool_call_async("github_search", {"query": "q"}) == want
    assert calls[-1]["status"] == "failed" and calls[-1]["error_code"] == "github_search_failed"
    assert "private-address" not in caplog.text + str(calls) + str(node.output())
    await node.invoke_async(query="q")
    assert not node.error() and node.output("json") == []


async def test_querit_search_raw_metadata_and_reference_filter(tool_canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from agent.tools.querit import QueritSearch, QueritSearchParam

    source = {
        "search_id": 11099848653006015581,
        "context": {"rewritten": "weather"},
        "results": {
            "result": [
                {"title": "News", "url": "https://example.org/report", "snippet": "one ![img](data:image/png;base64,AAAA) two", "extra": True},
                {"snippet": "![img](data:image/png;base64,AAAA)"},
                None,
                {"snippet": "界" * 10001},
                {"title": "missing text"},
            ]
        },
    }
    monkeypatch.setenv("QUERIT_API_KEY", "local-only")
    monkeypatch.setattr(QueritSearch, "_client", staticmethod(lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=source)))))
    tool = QueritSearch(tool_canvas, "QueritSearch:news", QueritSearchParam())
    formatted = await tool.invoke_async(query="weather")
    assert "Title: News" in formatted and "one  two" in formatted and "data:image" not in formatted
    assert tool.output("json") == source and tool.output("formalized_content") == formatted
    chunks = list(tool_canvas.get_reference()["chunks"].values())
    assert [item["content"] for item in chunks] == ["one  two", "界" * 10000]
    assert chunks[0]["similarity"] == 1 and chunks[0]["url"] == "https://example.org/report"
