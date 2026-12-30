"""Querit contracts exercised through the actual tool and its public schema."""

import asyncio
import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from agent import tools
from agent.canvas import Canvas
from agent.tools.querit import QUERIT_SEARCH_URL, QueritSearch, QueritSearchParam
from core.utils.redis_conn import REDIS_CONN


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Iterator[QueritSearch]:
    monkeypatch.delenv("QUERIT_API_KEY", raising=False)
    monkeypatch.setattr(Canvas, "is_canceled", lambda _: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *_: None)
    components = {
        "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["QueritSearch:q"]},
        "QueritSearch:q": {"obj": {"component_name": "QueritSearch", "params": {"api_key": "node-secret", "delay_after_error": 0}}, "upstream": ["begin"], "downstream": []},
    }
    canvas = Canvas(json.dumps({"components": components, "path": [], "history": [], "retrieval": []}), tenant_id="owner")
    try:
        yield canvas.get_component("QueritSearch:q")["obj"]
    finally:
        canvas._thread_pool.shutdown(wait=True)


def install(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    monkeypatch.setattr(QueritSearch, "_client", staticmethod(lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))))


def test_defaults_and_dynamic_registration(node: QueritSearch, monkeypatch: pytest.MonkeyPatch) -> None:
    assert tools.QueritSearch is QueritSearch and tools.QueritSearchParam is QueritSearchParam
    meta = node.get_meta()["function"]
    assert meta["name"] == "querit_search" and "api_key" not in json.dumps(meta)
    assert meta["parameters"]["required"] == ["query"]
    names = {"query", "count", "chunks_per_doc", "site_include", "site_exclude", "language_include", "country_include", "time_range"}
    assert set(meta["parameters"]["properties"]) == set(node.get_input_form()) == names
    for name in names:
        if name.endswith(("_include", "_exclude")):
            assert meta["parameters"]["properties"][name]["items"] == {"type": "string"}
    monkeypatch.setenv("QUERIT_API_KEY", "env-secret")
    calls = []

    def supplier(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST" and str(req.url) == QUERIT_SEARCH_URL == "https://api.querit.ai/v1/search"
        assert req.headers["Authorization"] == "Bearer node-secret"
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={"results": {"result": []}, "search_id": 11099848653006015581})

    install(monkeypatch, supplier)
    assert asyncio.run(node.invoke_async(query="天气", api_key="ignored")) == ""
    assert calls == [{"query": "天气", "count": 10, "chunksPerDoc": 3}]
    assert node.output("json")["search_id"] == 11099848653006015581
    assert asyncio.run(node.invoke_async(query="")) == ""
    assert node.output("json") == {} and len(calls) == 1


async def test_defaults_override_only_when_present(node: QueritSearch, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUERIT_API_KEY", "  env-secret ")
    node._param.api_key = " "
    node._param.site_include = ["one.example"]
    node._param.site_exclude = ["two.example"]
    node._param.time_range = "w4"
    node._param.count = 30
    calls = []

    def reply(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer env-secret"
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={"results": {}})

    install(monkeypatch, reply)
    assert await node.invoke_async(query="a", count=2, chunks_per_doc=1, country_include=["CN", "NL"], language_include=["zh"]) == ""
    assert await node.invoke_async(query="b", chunks_per_doc=None, site_include=[], site_exclude=[], time_range="") == ""
    assert calls == [
        {
            "query": "a",
            "count": 2,
            "chunksPerDoc": 1,
            "filters": {
                "sites": {"include": ["one.example"], "exclude": ["two.example"]},
                "timeRange": {"date": "w4"},
                "geo": {"countries": {"include": ["CN", "NL"]}},
                "languages": {"include": ["zh"]},
            },
        },
        {"query": "b", "count": 30},
    ]
    assert node._param.site_include == ["one.example"] and node._param.time_range == "w4"


@pytest.mark.parametrize(
    "bad",
    [
        {"query": None},
        {"query": 1},
        {"count": 0},
        {"count": 1.2},
        {"count": True},
        {"chunks_per_doc": 0},
        {"chunks_per_doc": False},
        {"chunks_per_doc": 4},
        {"site_include": None},
        {"site_exclude": "a"},
        {"time_range": "d0"},
        {"time_range": "1w"},
        {"country_include": [0]},
        {"language_include": [None]},
    ],
)
def test_reject_invalid_runtime(node: QueritSearch, monkeypatch: pytest.MonkeyPatch, bad: dict[str, Any]) -> None:
    install(monkeypatch, lambda req: pytest.fail("unexpected external call"))
    assert "Querit" in asyncio.run(node.invoke_async(**{"query": "q", **bad}))
    assert node.error() and node.output("json") == {}
    node._param.api_key = ""
    assert "API key" in asyncio.run(node.invoke_async(query="q", api_key="ignored"))
    assert node.error()


@pytest.mark.parametrize("value", ["", "d1", "w2", "m3", "y1", "2025-02-01to2025-03-31"])
def test_node_validation(value: str) -> None:
    param = QueritSearchParam()
    param.time_range = value
    param.check()
    param.count = 1.5
    with pytest.raises(ValueError, match="count"):
        param.check()


@pytest.mark.parametrize("bad", [b"null", b"[]", b"{} trailing", b'{"results":null}', b'{"results":{"result":{}}}', b'{"error":"node-secret"}', b'{"_ERROR":"node-secret"}', b'{"answer":NaN}'])
async def test_malformed_response_never_retried(node: QueritSearch, monkeypatch: pytest.MonkeyPatch, bad: bytes, caplog: pytest.LogCaptureFixture) -> None:
    calls = []

    def supplier(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return httpx.Response(200, content=bad)

    install(monkeypatch, supplier)
    result = await node.invoke_async(query="a")
    assert node.error() and node.output("json") == {} and calls == ["POST"]
    assert "node-secret" not in result + caplog.text + node.error()


@pytest.mark.parametrize(("status", "attempts"), [(401, 1), (307, 1), (429, 3), (500, 3), (502, 3), (503, 3), (504, 3), (505, 1), (None, 3)])
async def test_error_safety_and_retries(node: QueritSearch, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int | None, attempts: int) -> None:
    calls = []

    def supplier(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        if status is None:
            raise httpx.ConnectError("private-detail node-secret")
        return httpx.Response(status, headers={"location": "https://not-allowed.invalid"}, text="private-detail node-secret")

    install(monkeypatch, supplier)
    result = await node.invoke_async(query="a")
    assert node.error() and node.output("json") == {} and calls == ["POST"] * attempts
    assert all(secret not in result + caplog.text + node.error() for secret in ("node-secret", "private-detail"))


async def test_cancel_during_retry(node: QueritSearch, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def supplier(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return httpx.Response(429)

    install(monkeypatch, supplier)
    monkeypatch.setattr(Canvas, "is_canceled", lambda _: bool(calls))
    assert await node.invoke_async(query="a") is None
    assert calls == ["POST"] and "canceled" in node.error() and node.output("json") == {}


async def test_retry_then_success_and_interruptible_delay(node: QueritSearch, monkeypatch: pytest.MonkeyPatch) -> None:
    waits = []
    calls = []

    async def sleep(delay: float) -> None:
        waits.append(delay)

    def supplier(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"metadata": "ok"})

    node._param.delay_after_error = 0.25
    monkeypatch.setattr(asyncio, "sleep", sleep)
    install(monkeypatch, supplier)
    assert await node.invoke_async(query="a") == ""
    assert calls == ["POST", "POST"] and waits == [0.25] and node.output("json") == {"metadata": "ok"}


async def test_model_arguments_do_not_echo_forged_credentials_to_stream_or_history(node: QueritSearch, monkeypatch: pytest.MonkeyPatch) -> None:
    from functools import partial

    from agent.tools.base import LLMToolPluginCallSession

    events: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []

    def record(name: str, arguments: dict[str, Any], result: str, elapsed_time: float) -> None:
        history.append(arguments)

    def reply(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer node-secret"
        return httpx.Response(200, json={"results": {"result": [{"snippet": "news"}]}, "metadata": "not public"})

    install(monkeypatch, reply)
    session = LLMToolPluginCallSession({"querit_search_0": node}, partial(record), emit=lambda _, data: events.append(data))
    args = {"query": "find", "api_key": "forged", "private_extra": "private"}
    text = await session.tool_call_async("querit_search_0", args)
    assert "news" in text and "not public" not in text
    assert args["api_key"] == "forged"
    assert history == [{"query": "find"}]
    assert events[0]["args"] == history[0] and events[0]["tool_type"] == "QueritSearch"
    assert "node-secret" not in json.dumps(events)
