"""Exercise the same lookup and result handlers as Canvas without calling vendors."""

import json
from functools import partial
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest
import requests

from agent.canvas import Canvas, Graph
from agent.component import component_class
from agent.component.agent_with_tools import Agent, AgentParam
from agent.component.llm import LLM, LLMParam
from agent.tools import bgpt, googlescholar, tushare
from api.utils.agent_completion import normalize_agent_event


def tool(name: str) -> Any:
    instance = component_class(name).__new__(component_class(name))
    instance._param = component_class(name + "Param")()
    instance._canvas = MagicMock()
    instance.check_if_canceled = lambda *args: False
    instance._param.delay_after_error = 0
    return instance


def test_scholar_materializes_a_single_bounded_page(monkeypatch: pytest.MonkeyPatch) -> None:
    scholar = tool("GoogleScholar")
    scholar._param.top_n = 2

    def papers(*args: Any, **kwargs: Any) -> Any:
        for i in range(2):
            yield {"bib": {"title": str(i), "author": ["A"], "abstract": "summary"}, "pub_url": f"url{i}"}
        pytest.fail("requested another paper")

    monkeypatch.setattr(googlescholar.scholarly, "search_pubs", papers)
    scholar._invoke(query="stars")
    assert len(scholar.output("json")) == len(scholar._canvas.add_reference.call_args.args[0]) == 2
    assert scholar._invoke(query="") == ""
    assert scholar.output("json") == []


@pytest.mark.parametrize(("keyword", "expected"), [("", "C++ news"), ("result", "RESULT")])
def test_news_uses_literal_upstream_or_explicit_keyword(monkeypatch: pytest.MonkeyPatch, keyword: str, expected: str) -> None:
    news = tool("TuShare")
    news._param.keyword = keyword
    response = MagicMock()
    response.json.return_value = {"code": 0, "data": {"items": [["C++ news"], ["C news"], ["RESULT"], [None]], "fields": ["content"]}}
    monkeypatch.setattr(tushare.requests, "post", lambda **kwargs: response)
    news._invoke(content=["C++"])
    text = news.output("content")
    assert expected in text and "C news" not in text
    assert ("RESULT" in text) == bool(keyword)


def test_bgpt_retains_structured_evidence_and_references(monkeypatch: pytest.MonkeyPatch) -> None:
    search = tool("BGPT")
    search._param.top_n = "1"
    search._param.days_back = "45"
    search._param.api_key = "fixture"
    search._param.check()
    row = {"title": "Stars", "doi": "10.0/sample", "results_and_conclusions": "observations", "paper_limitations_and_biases": "small sample"}
    response = MagicMock(status_code=200)
    response.json.return_value = {"results": [row, {}]}
    post = MagicMock(return_value=response)
    monkeypatch.setattr(bgpt.requests, "post", post)
    search._invoke(query="  stars ")
    assert post.call_args.kwargs["json"] == {"query": "stars", "num_results": 1, "api_key": "fixture", "days_back": 45}
    assert search.output("json") == [row]
    chunk = search._canvas.add_reference.call_args.args[0][0]
    assert chunk["url"] == row["doi"] and chunk["docnm_kwd"] == "Stars"
    assert "small sample" in chunk["content"] and "observations" in chunk["content"]
    search._invoke(query="  ")
    assert search.output("json") == [] and post.call_count == 1
    search._invoke(query="stars", api_key="per-call")
    assert post.call_args.kwargs["json"]["api_key"] == "per-call" and search._param.api_key == "fixture"


@pytest.mark.parametrize(("status", "attempts"), [(401, 1), (429, 3), (500, 3)])
def test_bgpt_failure_does_not_leak_payload(monkeypatch: pytest.MonkeyPatch, status: int, attempts: int) -> None:
    search = tool("BGPT")
    search._param.max_retries = 2
    response = MagicMock(status_code=status)
    response.raise_for_status.side_effect = requests.HTTPError("private payload", response=response)
    post = MagicMock(return_value=response)
    monkeypatch.setattr(bgpt.requests, "post", post)
    with pytest.raises(RuntimeError, match=str(status)) as error:
        search._invoke(query="stars")
    assert "private" not in str(error.value)
    assert post.call_count == attempts and not search._canvas.add_reference.called


def test_state_and_wire_omit_deferred_handles() -> None:
    graph = Graph('{"components": {}}')
    handle = partial(str, Lock())
    graph.dsl["pending"] = [handle]
    graph.components["n"] = {"event": handle}
    with graph._thread_pool:
        saved = json.loads(str(graph))
    assert saved["pending"] == [None] and saved["components"]["n"]["event"] is None
    params = LLMParam()
    params.outputs = {"content": {"value": handle}, "table": {"value": pd.DataFrame({"rows": [1]})}}
    assert json.loads(str(params))["outputs"]["table"]["value"] == {"rows": {"0": 1}}
    assert json.loads(str(params))["outputs"]["content"]["value"] is None
    assert normalize_agent_event({"data": {"content": handle}})["data"]["content"] is None
    with pytest.raises(TypeError):
        normalize_agent_event({"data": {"content": object()}})


def test_cajal_template_supports_local_model_binding() -> None:
    template = json.loads((Path(__file__).resolve().parents[2] / "agent/templates/cajal_scientific_paper_agent.json").read_text())
    assert template["canvas_types"] == ["Agent", "Recommended"]
    dsl = template["dsl"]
    key = "Agent:NewPumasLick"
    params = dsl["components"][key]["obj"]["params"]
    form = next(node["data"]["form"] for node in dsl["graph"]["nodes"] if node["id"] == key)
    assert params["llm_id"] == form["llm_id"] == ""
    assert params["sys_prompt"] == form["sys_prompt"] and "LaTeX" in params["sys_prompt"]
    assert params["tools"][0]["component_name"] == "Retrieval" and params["tools"][0]["params"]["top_n"] == 10
    params["llm_id"] = "model:" + "1" * 32
    params["tools"][0]["params"]["kb_ids"] = ["a" * 32]
    canvas = Canvas(json.dumps(dsl), tenant_id="test")
    with canvas._thread_pool:
        assert canvas.get_component_obj(key).component_name == "Agent"


def test_fitted_user_turn_is_required() -> None:
    messages = [{"role": "user", "content": "q"}]
    fitted, error = LLM.fit_messages("system", messages, 0)
    assert not error and fitted[-1]["content"] == "q"
    for last in [{"role": "user", "content": " "}, {"role": "assistant", "content": "reply"}]:
        assert LLM.fit_messages("system", [*messages, last], 100)[1]
    llm = LLM.__new__(LLM)
    llm._param = LLMParam()
    llm._param.prompts = [{"role": "user", "content": "first"}, {"role": "user", "content": "{sys.query}"}]
    assert llm._sys_prompt_and_msg([{"role": "user", "content": ""}], {"sys.query": "q"})[0] == [{"role": "user", "content": "first"}, *messages]


@pytest.mark.parametrize(("kind", "param"), [(LLM, LLMParam), (Agent, AgentParam)])
async def test_empty_stream_stops_before_invoking_provider(kind: type, param: type) -> None:
    instance = kind.__new__(kind)
    instance._param = param()
    instance.chat_mdl = SimpleNamespace(max_length=100)
    stream = instance._stream_output_async if kind == LLM else instance.stream_output_with_tools_async
    result = [token async for token in stream("system", [{"role": "user", "content": " "}])]
    assert "empty" in instance.output("_ERROR")
    assert not result or result == [instance.output("_ERROR")]
