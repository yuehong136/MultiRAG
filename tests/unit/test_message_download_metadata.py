import copy
import json
import logging
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent.component.docs_generator import DocGeneratorParam
from agent.component.message import Message, MessageParam


def _download(include: bool) -> dict[str, Any]:
    return {
        "doc_id": "document-1",
        "filename": r"中文 C:\1\new\report.pdf",
        "mime_type": "application/pdf",
        "size": 3,
        "base64": "AP/+",
        "preview_url": "/protected/preview/document-1",
        "extra": {"provider": "custom", "count": 0},
        "include_download_info_in_content": include,
    }


@pytest.mark.parametrize("include", [False, True])
@pytest.mark.parametrize("shape", ["dict", "json", "list", "json-list"])
def test_download_metadata_survives_stringify_without_mutating_input(include: bool, shape: str) -> None:
    item = _download(include)
    value: Any = [item] if "list" in shape else item
    if "json" in shape:
        value = json.dumps(value)
    before = copy.deepcopy(value)
    downloads: list[dict[str, Any]] = []
    message = object.__new__(Message)
    result = message._stringify_message_value(value, downloads=downloads)
    expected = {k: v for k, v in item.items() if k != "include_download_info_in_content"}
    assert downloads == [expected] and value == before
    assert json.loads(result) == ([expected] if "list" in shape else expected) if include else result == ""


@pytest.mark.parametrize("include", [False, True])
@pytest.mark.parametrize("mode", ["stream", "plain", "jinja"])
async def test_selected_message_template_preserves_structured_downloads(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, include: bool, mode: str) -> None:
    from agent.component import message as module

    item = _download(include)
    message = object.__new__(Message)
    message._param = MessageParam()
    message._param.stream = mode != "plain"
    selected = "{% if 1 %}{DocGenerator:one@download}{% endif %}" if mode == "jinja" else "{DocGenerator:one@download}"
    message._param.content = ["UNSELECTED {DocGenerator:other@download}", selected]
    reads: list[str] = []

    def variable(name: str) -> Any:
        reads.append(name)
        assert "other" not in name
        return json.dumps(item) if name == "DocGenerator:one@download" else None

    message._canvas = SimpleNamespace(get_variable_value=variable, get_component_name=lambda name: "Report")
    monkeypatch.setattr(module.random, "choice", lambda choices: choices[1])
    monkeypatch.setattr(message, "check_if_canceled", lambda context: False)
    monkeypatch.setattr(message, "_convert_content", lambda content: None)
    monkeypatch.setattr(message, "_save_to_memory", AsyncMock())
    with caplog.at_level(logging.DEBUG):
        await message._invoke_async()
        content = message.output("content")
        if mode == "stream":
            assert isinstance(content, partial)
            content = "".join([part async for part in content()])
    expected = {k: v for k, v in item.items() if k != "include_download_info_in_content"}
    assert message.output("downloads") == [expected]
    assert json.loads(content) == expected if include else content == ""
    assert item["base64"] not in caplog.text and item["filename"] not in caplog.text
    assert "DocGenerator:one@download" in reads


def test_missing_flag_remains_attachment_only() -> None:
    item = _download(False)
    del item["include_download_info_in_content"]
    message = object.__new__(Message)
    downloads: list[dict[str, Any]] = []
    assert message._stringify_message_value(item, downloads=downloads) == ""
    assert downloads == [item]
    assert DocGeneratorParam().include_download_info_in_content is False


def test_xlsx_conversion_does_not_log_download_payload(caplog: pytest.LogCaptureFixture) -> None:
    message = object.__new__(Message)
    message._param = MessageParam()
    message._param.output_format = "xlsx"
    with caplog.at_level(logging.INFO):
        message._convert_content(json.dumps(_download(True)))
    assert "AP/+" not in caplog.text and "document-1" not in caplog.text


@pytest.mark.parametrize("stream", [False, True])
async def test_runtime_content_and_attachment_only_message(stream: bool) -> None:
    from api.utils.agent_completion import normalize_agent_event

    message = object.__new__(Message)
    message._param = MessageParam()
    message._param.stream = stream
    message._param.check()
    message._canvas = SimpleNamespace(is_canceled=lambda: False)
    await message.invoke_async(content="from upstream")
    value = message.output("content")
    if stream:
        value = "".join([part async for part in value()])
    assert value == "from upstream"
    message._param.content = ["saved"]
    await message.invoke_async(content=[json.dumps([_download(True), _download(True)])])
    assert not message.error() and message.output("content") == ""
    end = normalize_agent_event({"event": "message_end", "data": {"downloads": message.output("downloads")}})
    assert len(end["data"]["downloads"]) == 1 and "base64" not in end["data"]["downloads"][0]
    assert message._param.content == ["saved"]


async def test_missing_runtime_content_is_retryable_with_structured_download() -> None:
    message = object.__new__(Message)
    message._param = MessageParam()
    message._canvas = SimpleNamespace(is_canceled=lambda: False)
    await message.invoke_async()
    assert "empty" in message.error() and message.output("downloads") == []
    await message.invoke_async(content=_download(False))
    assert not message.error() and message.output("content") == ""
    assert message.output("downloads") == [Message._normalize_download_info(_download(False))]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("field", ["formalized_content", "report"])
async def test_message_fallback_text_is_literal(stream: bool, field: str) -> None:
    message = object.__new__(Message)
    message._param = MessageParam()
    message._param.stream = stream
    message._canvas = SimpleNamespace(is_canceled=lambda: False)
    excerpt = "source {sys.query} {{ 2 + 3 }} {other@hidden}"
    values = {field: excerpt, "voice": "ignore", "_created_time": "ignore", "_elapsed_time": 0.1}
    if field == "formalized_content":
        values["other"] = "ambiguous extra"
    await message.invoke_async(**values)
    value = message.output("content")
    if stream:
        value = "".join([part async for part in value()])
    assert value == excerpt and not message.error()
    message._param.content = ["saved"]
    await message.invoke_async(**values)
    value = message.output("content")
    if stream:
        value = "".join([part async for part in value()])
    assert value == "saved"


@pytest.mark.parametrize("values", [{"state": "ignored"}, {"a": "one", "b": "two"}, {"api_key": "ignored"}, {"formalized_content": "  "}])
async def test_message_fallback_rejects_ambiguous_or_private_data(values: dict[str, str]) -> None:
    message = object.__new__(Message)
    message._param = MessageParam()
    message._canvas = SimpleNamespace(is_canceled=lambda: False)
    await message.invoke_async(**values)
    assert "empty" in message.error() and message.output("content") == ""


@pytest.mark.parametrize("stream", [True, False])
async def test_canvas_message_consumes_one_live_search_predecessor(monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    from unittest.mock import Mock

    from agent.canvas import Canvas
    from agent.tools import wikipedia
    from core.utils.redis_conn import REDIS_CONN

    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    wiki = wikipedia.wikipedia
    monkeypatch.setattr(wiki, "set_lang", Mock())
    monkeypatch.setattr(wiki, "search", Mock(return_value=["record"]))
    monkeypatch.setattr(wiki, "page", Mock(return_value=SimpleNamespace(title="record", url="https://example.org/", summary="excerpt {sys.query} {{ 2 + 3 }}")))
    nodes = {
        "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["Wikipedia:search"]},
        "Wikipedia:search": {"obj": {"component_name": "Wikipedia", "params": {"language": "en", "top_n": 1}}, "upstream": ["begin"], "downstream": ["Message:answer"]},
        "Message:answer": {"obj": {"component_name": "Message", "params": {"content": [], "stream": stream}}, "upstream": ["Wikipedia:search"], "downstream": []},
    }
    canvas = Canvas(json.dumps({"components": nodes, "history": [], "path": [], "retrieval": []}), tenant_id="owner")
    try:
        events = [event async for event in canvas.run(query="question")]
        assert not canvas.error and events[-1]["event"] == "workflow_finished"
        excerpt = canvas.get_variable_value("Wikipedia:search@formalized_content")
        assert "excerpt {sys.query} {{ 2 + 3 }}" in excerpt
        assert events[-1]["data"]["outputs"]["content"] == excerpt
        message = canvas.get_component_obj("Message:answer")
        canvas._completed_in_route = {"begin"}
        assert message.get_input() == {}
        canvas._completed_in_route = {"begin", "Wikipedia:search"}
        canvas.components["Message:answer"]["upstream"].append("begin")
        assert message.get_input() == {}
    finally:
        canvas._thread_pool.shutdown(wait=True)
