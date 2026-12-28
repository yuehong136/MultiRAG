import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.flow.extractor import extractor
from core.flow.pipeline import Pipeline, document_pipeline_dsl


def node(**params: Any) -> extractor.Extractor:
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    graph.callback = lambda *args, **kwargs: None
    config = extractor.ExtractorParam()
    config.update(params)
    config.check()
    return extractor.Extractor(graph, "Extractor:test", config)


@pytest.mark.parametrize("params", [{}, {"auto_keywords": 0, "auto_questions": 0, "llm_id": "saved"}])
async def test_disabled_extractor_passes_through_without_model_lookup(monkeypatch: pytest.MonkeyPatch, params: dict[str, Any]) -> None:
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda _: pytest.fail("disabled model lookup"))
    source = [{"content_with_weight": "body", "metadata": {"color": "blue"}}]
    component = node(**params)
    result = await component.invoke(chunks=source)
    assert result["chunks"] == source and result["chunks"][0] is not source[0]
    assert result["chunks"][0]["metadata"] is not source[0]["metadata"]
    assert (await node(**params).invoke(chunks=[]))["chunks"] == []


async def test_auto_extractions_use_weighted_text_preserve_values_and_limit_terms(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = AsyncMock(side_effect=["<think>discard</think>word、topic; word, extra", "One, two?\n \nSecond?\nThird?"])
    model = SimpleNamespace(max_length=2048, async_chat=calls)
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda _: (model, None))
    source = [{"text": " ", "content_with_weight": "body"}, {"text": "kept", "important_kwd": [], "question_kwd": ["saved"]}, {"text": ""}]
    initial = deepcopy(source)
    result = await node(auto_keywords=2, auto_questions=2).invoke(chunks=source)
    assert result.get("_ERROR") is None
    first, kept, empty = result["chunks"]
    assert source == initial and kept == source[1] and empty == source[2]
    assert first["important_kwd"] == ["word", "topic"] and first["question_kwd"] == ["One, two?", "Second?"]
    assert first["important_tks"] and first["question_tks"]
    assert calls.await_count == 2 and all("body" in call.args[0] and call.args[-1] == {"temperature": 0.2} for call in calls.await_args_list)


async def test_extractor_existing_fields_and_empty_text_never_resolve_a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda _: pytest.fail("unneeded model lookup"))
    source = [{"text": "body", "important_kwd": ["existing"]}, {"text": " "}]
    result = await node(auto_keywords=3, llm_id="unused").invoke(chunks=source)
    assert result["chunks"] == source and "_ERROR" not in result


async def test_failed_generation_does_not_mutate_upstream_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    model = SimpleNamespace(max_length=2048, async_chat=AsyncMock(side_effect=["first", RuntimeError("offline")]))
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda _: (model, None))
    source = [{"text": "content"}]
    result = await node(auto_keywords=1, auto_questions=1).invoke(chunks=source)
    assert "offline" in result["_ERROR"] and source == [{"text": "content"}]


@pytest.mark.parametrize("value", [-1, 0.5, "1", True, None])
def test_auto_counts_are_nonnegative_integers(value: Any) -> None:
    with pytest.raises(ValueError, match="auto_questions"):
        node(auto_questions=value)


async def test_weighted_text_is_used_before_text_by_both_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = AsyncMock(side_effect=["topic", "summary"])
    model = SimpleNamespace(max_length=2048, async_chat=calls)
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda *_: (model, None))
    original = [{"content_with_weight": "canonical $1", "text": "wrong"}]
    component = node(auto_keywords=1, field_name="summary")
    component._canvas.globals["sys.query"] = original
    result = await component.invoke(chunks=original)
    assert result["chunks"][0]["summary"] == "summary"
    assert len(original[0]) == 2 and len(calls.await_args_list) == 2
    for call in calls.await_args_list:
        assert "canonical $1" in str(call.args[:2]) and "wrong" not in str(call.args[:2])


def test_pipeline_globals_are_per_run_and_not_supplied_by_dsl() -> None:
    source = {"globals": {"sys.chat_template_kwargs": {"ignored": True}}, "components": {}}
    first = Pipeline(source, tenant_id="owner")
    second = Pipeline(source, tenant_id="other")
    try:
        assert first.globals == second.globals == {}
        first.globals["sys.chat_template_kwargs"] = {"custom": True}
        assert not second.globals and "ignored" in source["globals"]["sys.chat_template_kwargs"]
    finally:
        first._thread_pool.shutdown(wait=True)
        second._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize(
    ("settings", "system", "messages"),
    [
        ({"system_prompt": "long", "sys_prompt": "short", "prompts": [{"content": "first"}]}, "long", [{"role": "user", "content": "first"}]),
        ({"sys_prompt": "short", "prompts": "plain"}, "short", [{"role": "user", "content": "plain"}]),
        ({"system_prompt": "", "sys_prompt": "stale", "prompt": "only", "prompts": "ignored"}, "", [{"role": "user", "content": "only"}]),
        ({"prompts": [{"role": "assistant", "content": "hello"}, {"role": "user", "content": "help"}]}, "", [{"role": "assistant", "content": "hello"}, {"role": "user", "content": "help"}]),
    ],
)
async def test_extractor_saved_and_runtime_prompt_aliases(monkeypatch: pytest.MonkeyPatch, settings: dict[str, Any], system: str, messages: list[dict[str, str]]) -> None:
    calls = AsyncMock(return_value="result")
    model = SimpleNamespace(max_length=2048, async_chat=calls)
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda _: (model, None))
    original = deepcopy(settings)
    component = node(field_name="summary", **settings)
    try:
        await component._invoke(chunks=[], prompt="dynamic", sys_prompt="dynamic system")
        assert calls.await_args.args[:2] == ("dynamic system", [{"role": "user", "content": "dynamic"}])
        await component._invoke(chunks=[{"text": "body {Other:input@chunks}"}], prompt="read {chunks}", system_prompt="preferred", sys_prompt="ignored")
        assert calls.await_args.args[:2] == ("preferred", [{"role": "user", "content": "read body {Other:input@chunks}"}])
        await component._invoke(chunks=[])
        assert calls.await_args.args[:2] == (system, messages)
        assert settings == original
    finally:
        component._canvas._thread_pool.shutdown(wait=True)


async def test_parallel_enrichment_waits_for_both_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    ready = asyncio.Event()
    seen: list[str] = []

    async def respond(prompt: str, _: Any, config: dict[str, Any], **kwargs: Any) -> str:
        assert config == {"temperature": 0.2}
        seen.append(prompt)
        if len(seen) == 2:
            ready.set()
        await asyncio.wait_for(ready.wait(), 2)
        return "topic" if "keywords" in prompt else "Question?"

    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda _: (SimpleNamespace(max_length=2048, async_chat=respond), None))
    c = node(auto_keywords=1, auto_questions=1)
    try:
        out = await c.invoke(chunks=[{"text": "test"}])
        assert "_ERROR" not in out and len(seen) == 2
        assert out["chunks"][0]["important_kwd"] == ["topic"]
        assert out["chunks"][0]["question_kwd"] == ["Question?"]
    finally:
        c._canvas._thread_pool.shutdown(wait=True)


async def test_each_extractor_prompt_renders_once_and_preserves_literal_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = AsyncMock(side_effect=['<think>a</think>hidden\n<think>b</think>{"keep":"</think>"}', "value<think>private</think> suffix", "<think>unclosed"])
    model = SimpleNamespace(max_length=2048, async_chat=calls)
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda _: (model, None))
    c = node(field_name="answer", system_prompt="read {text}/{rank}", prompt="topic {title} {extra} {unknown}")
    original = [{"content_with_weight": "hello {title}", "title": "{rank}", "rank": 3, "extra": {"b": True}}, {"text": "two", "rank": 0, "title": "second"}]
    try:
        out = await c.invoke(chunks=original)
        assert calls.await_args_list[0].args[:2] == ("read hello {title}/3", [{"role": "user", "content": 'topic {rank} {"b":true} {unknown}'}])
        assert calls.await_args_list[1].args[:2] == ("read two/0", [{"role": "user", "content": "topic second {extra} {unknown}"}])
        assert [x["answer"] for x in out["chunks"]] == ['{"keep":"</think>"}', "value suffix"]
        assert all("answer" not in row for row in original)
        await c._invoke(chunks=[], prompt="empty {text} {chunks}")
        assert calls.await_args.args[1] == [{"role": "user", "content": "empty  "}]
    finally:
        c._canvas._thread_pool.shutdown(wait=True)


def test_document_automatic_metadata_uses_dataset_defaults_and_preserves_own_fields() -> None:
    graph = {
        "components": {
            "a": {"obj": {"component_name": "Extractor", "params": {"enable_metadata": 0}}},
            "b": {"obj": {"component_name": "Extractor", "params": {"enable_metadata": 1, "metadata": [{"key": "kept"}]}}},
            "Extractor:other": {"obj": {"component_name": "Parser", "params": {}}},
        }
    }
    config = {"enable_metadata": True, "metadata": [{"key": "author", "type": "string"}], "built_in_metadata": [{"key": "file_name"}, {"key": "update_time"}, {"key": "source"}]}
    original = deepcopy((graph, config))
    result = document_pipeline_dsl(graph, config, "registered")["components"]
    a = result["a"]["obj"]["params"]
    assert a["enable_metadata"] == 1 and a["llm_id"] == "registered"
    assert [field["key"] for field in a["metadata"]] == ["author", "source"]
    assert result["b"]["obj"]["params"]["metadata"] == [{"key": "kept"}]
    assert result["Extractor:other"]["obj"]["params"] == {}
    a["metadata"][0]["key"] = "edited"
    assert original == (graph, config)
    for patch in ({"enable_metadata": False}, {"metadata": [], "built_in_metadata": [{"key": "file_name"}]}):
        assert document_pipeline_dsl(graph, config | patch, None)["components"]["a"] == graph["components"]["a"]


async def test_metadata_batch_is_scoped_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    cache: dict[str, str] = {}
    calls = 0
    pending = 0
    peak = 0

    async def chat(system: str, messages: Any) -> str:
        nonlocal calls, pending, peak
        calls += 1
        pending += 1
        peak = max(peak, pending)
        assert "private phrase" in system and "approved" in system
        await asyncio.sleep(0.01)
        pending -= 1
        return "<think>hidden</think>" + chr(96) * 3 + "json" + chr(10) + json.dumps({"author": "Ada", "approved": False, "count": 0, "bad": "unexpected"}) + chr(10) + chr(96) * 3

    model = SimpleNamespace(max_length=4096, async_chat=chat)
    registration = {"id": "registered"}
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda *_: (model, ("owner", "ref", "chat", {"config": registration})))

    def save(key: str, value: str, ttl: int) -> None:
        assert ttl == 86400
        cache[key] = value

    monkeypatch.setattr(extractor, "REDIS_CONN", SimpleNamespace(get=cache.get, set=save), raising=False)
    fields = [{"key": "author", "type": "string"}, {"key": "approved", "type": "boolean"}, {"key": "count", "type": "number"}]
    comp = node(enable_metadata=1, metadata=fields)
    source = [{"text": f"private phrase {i}"} for i in range(10)] + [{"text": "private phrase 0", "metadata": {"source": "saved"}}, {"text": ""}]
    original = deepcopy(source)
    result = await comp.invoke(chunks=source)
    assert "_ERROR" not in result
    rows = result["chunks"]
    assert source == original and calls == 10 and 1 < peak <= 4 and len(cache) == 10
    assert all("private" not in key and "owner" not in key for key in cache)
    assert rows[0]["metadata"] == {"author": "Ada", "approved": False, "count": 0}
    assert rows[10]["metadata"] == rows[0]["metadata"] | {"source": "saved"}
    assert rows[11] == {"text": ""}
    await comp._invoke(chunks=source[:1])
    assert calls == 10
    other = node(enable_metadata=1, metadata=fields)
    monkeypatch.setattr(other._canvas, "get_tenant_id", lambda: "other")
    await other._invoke(chunks=source[:1])
    assert calls == 11
    registration["id"] = "another"
    await comp._invoke(chunks=source[:1])
    assert calls == 12
    comp._param.metadata = [*fields, {"key": "added"}]
    await comp._invoke(chunks=source[:1])
    assert calls == 13


async def test_metadata_invalid_or_unavailable_never_enters_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = AsyncMock(side_effect=["not valid", RuntimeError("private provider particulars")])
    model = SimpleNamespace(max_length=2048, async_chat=broken)
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda *_: (model, ("owner", "one", "chat", {"config": {"id": "reg"}})))
    monkeypatch.setattr(extractor, "REDIS_CONN", SimpleNamespace(get=lambda key: b"bad", set=lambda *_: pytest.fail("bad cache")), raising=False)
    comp = node(enable_metadata=True, metadata=[{"key": "owner"}])
    source = [{"text": "secret", "metadata": {"saved": 1}}]
    assert (await comp.invoke(chunks=source))["chunks"] == source
    result = await comp.invoke(chunks=source)
    assert "metadata" in result["_ERROR"] and "private" not in result["_ERROR"]
    assert broken.await_count == 2


@pytest.mark.parametrize("option", ["metadata", "keywords"])
async def test_extraction_propagates_cancelled_provider(monkeypatch: pytest.MonkeyPatch, option: str) -> None:
    chat = AsyncMock(side_effect=asyncio.CancelledError())
    model = SimpleNamespace(max_length=2048, async_chat=chat)
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda *_: (model, ("owner", "one", "chat", {"config": {"id": "reg"}})))
    monkeypatch.setattr(extractor, "REDIS_CONN", SimpleNamespace(get=lambda _: None, set=lambda *_: pytest.fail("cancelled work was cached")))
    comp = node(enable_metadata=1, metadata=[{"key": "author"}]) if option == "metadata" else node(auto_keywords=2)
    source = [{"text": "document"}]
    with pytest.raises(asyncio.CancelledError):
        await comp._invoke(chunks=source)
    assert source == [{"text": "document"}]
    chat.assert_awaited_once()


async def test_metadata_cache_outage_preserves_valid_model_result(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    calls: list[int] = []

    def unavailable(*args: Any) -> None:
        calls.append(len(args))
        raise ConnectionError("private redis address")

    chat = AsyncMock(return_value='{"approved": false}')
    model = SimpleNamespace(max_length=2048, async_chat=chat)
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda *_: (model, ("owner", "one", "chat", {"config": {"id": "reg"}})))
    monkeypatch.setattr(extractor, "REDIS_CONN", SimpleNamespace(get=unavailable, set=unavailable))
    comp = node(enable_metadata=1, metadata=[{"key": "approved", "type": "boolean"}])
    assert (await comp.invoke(chunks=[{"text": "draft"}]))["chunks"][0]["metadata"] == {"approved": False}
    assert calls == [1, 3]
    assert "private redis address" not in caplog.text
    chat.assert_awaited_once()
