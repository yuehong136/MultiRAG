"""AsyncSession 化后的 chat 热路径契约测试(§11 Phase 1)。

覆盖三条经 async_chat 的路由:conversation completion、restful session_completion、
sdk OpenAI 兼容 completion。断言只锁 HTTP 契约(状态码/SSE 帧结构),
service 层 monkeypatch 真实类,async_chat 打桩为假异步生成器。
"""

import json
import sys
import types
from collections.abc import AsyncIterator
from copy import deepcopy
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Conversation, Dialog
from api.db.services.conversation_service import ConversationService
from api.db.services.dialog_service import DialogService


def _route_module(name: str):
    """register_page 动态加载的真实路由模块(client fixture 保证已导入)。"""
    return sys.modules[name]


def _fake_conv(dialog_id: str = "dlg-1"):
    return types.SimpleNamespace(
        id="conv-1",
        dialog_id=dialog_id,
        message=[{"role": "user", "content": "hi", "id": "m1"}],
        reference=[],
        to_dict=lambda: {"id": "conv-1", "dialog_id": dialog_id, "message": [{"role": "user", "content": "hi", "id": "m1"}], "reference": []},
    )


def _fake_dialog(dialog_id: str = "dlg-1"):
    return types.SimpleNamespace(
        id=dialog_id,
        tenant_id="tenant-unit",
        llm_id="fake-llm",
        kb_ids=[],
        llm_setting={},
        prompt_config={},
    )


def _fake_async_chat(answers: list[dict], calls: list[dict] | None = None):
    async def fake(dialog, messages, db, stream=True, **kwargs):
        if calls is not None:
            calls.append({"stream": stream, **kwargs})
        for ans in answers:
            yield ans

    return fake


def _sse_frames(text: str) -> list:
    frames = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:") :].strip()
        if payload == "[DONE]":
            frames.append("[DONE]")
        else:
            frames.append(json.loads(payload))
    return frames


@pytest.fixture
def chat_route_stubs(monkeypatch):
    """三条路由共用的 service 层桩。"""
    conv = _fake_conv()
    dialog = _fake_dialog()
    updates: list = []

    monkeypatch.setattr(ConversationService, "get_by_id", classmethod(lambda cls, s, cid: conv))
    monkeypatch.setattr(DialogService, "get_by_id", classmethod(lambda cls, s, did: dialog))
    monkeypatch.setattr(DialogService, "query", classmethod(lambda cls, s, **kw: [dialog]))
    monkeypatch.setattr(ConversationService, "update_by_id", classmethod(lambda cls, s, cid, data: updates.append(cid) or True))
    monkeypatch.setattr(ConversationService, "save", classmethod(lambda cls, s, **data: updates.append(data["id"]) or True))
    return types.SimpleNamespace(conv=conv, dialog=dialog, updates=updates)


def test_conversation_completion_streams_and_persists(client, monkeypatch, chat_route_stubs):
    conversation_app = _route_module("api.apps.conversation")
    calls = []

    monkeypatch.setattr(conversation_app, "async_chat", _fake_async_chat([{"answer": "你好", "reference": {}, "final": True}], calls))

    resp = client.post(
        "/v1/conversation/completion",
        json={"conversation_id": "conv-1", "messages": [{"role": "user", "content": "hi", "id": "m1"}], "stream": True, "stream_output": "delta", "internet": True},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = _sse_frames(resp.text)
    assert frames[-1]["data"] is True
    answer_frames = [f for f in frames if isinstance(f.get("data"), dict)]
    assert answer_frames and answer_frames[0]["data"]["answer"] == "你好"
    assert answer_frames[0]["retcode"] == 0
    assert calls[0]["internet"] is True
    assert chat_route_stubs.updates == ["conv-1"]


def test_conversation_completion_rejects_missing_conversation_id(client):
    resp = client.post("/v1/conversation/completion", json={"conversation_id": "", "messages": []})
    assert resp.status_code == 200
    assert resp.json()["retcode"] != 0


@pytest.mark.parametrize("audio_output", [None, "configured", "none"])
@pytest.mark.parametrize("mode", ["delta", "full", "json"])
@pytest.mark.parametrize("tts_enabled", [True, False])
def test_conversation_audio_preference_is_request_local(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    audio_output: str | None,
    mode: str,
    tts_enabled: bool,
) -> None:
    conversation_app = _route_module("api.apps.conversation")
    dialog = Dialog(
        id="dlg-1",
        tenant_id="tenant-unit",
        llm_id="fake-llm",
        kb_ids=["kb-1"],
        llm_setting={"temperature": 0.5},
        prompt_config={"tts": tts_enabled, "parameters": [{"key": "knowledge", "optional": True}]},
    )
    saved_config = deepcopy(dialog.prompt_config)
    conv = Conversation(id="conv-1", dialog_id=dialog.id, message=[], reference=[])
    persisted: list[dict[str, Any]] = []
    monkeypatch.setattr(ConversationService, "get_by_id", classmethod(lambda cls, db, cid: conv))
    monkeypatch.setattr(ConversationService, "update_by_id", classmethod(lambda cls, db, cid, data: persisted.append(deepcopy(data)) or True))
    monkeypatch.setattr(DialogService, "get_by_id", classmethod(lambda cls, db, did: dialog))
    synthesized: list[str] = []

    async def generate(request_dialog: Dialog, messages: list[dict[str, Any]], db: AsyncSession, stream: bool = True, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        assert "audio_output" not in kwargs
        assert request_dialog.kb_ids == ["kb-1"]
        audio = None
        if request_dialog.prompt_config["tts"]:
            synthesized.append("answer")
            audio = "synthetic-audio"
        if audio_output == "none":
            assert request_dialog is not dialog
            # Upstream may normalize nested JSON while generating. It must not
            # dirty the saved application or another request's configuration.
            request_dialog.prompt_config["parameters"][0]["optional"] = False
            request_dialog.llm_setting["temperature"] = 0.9
        yield {"answer": "answer [ID:0]", "reference": {"chunks": []}, "audio_binary": audio, "final": True}

    monkeypatch.setattr(conversation_app, "async_chat", generate)
    body: dict[str, Any] = {
        "conversation_id": "conv-1",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": mode != "json",
        "stream_output": "full" if mode == "full" else "delta",
    }
    if audio_output is not None:
        body["audio_output"] = audio_output
    response = client.post("/v1/conversation/completion", json=body)
    assert response.status_code == 200
    if mode == "json":
        result = response.json()
    else:
        frames = _sse_frames(response.text)
        assert frames[-1]["data"] is True
        result = frames[0]
    assert result["retcode"] == 0, result
    assert result["data"]["answer"] == "answer [ID:0]"
    assert synthesized == (["answer"] if tts_enabled and audio_output != "none" else [])
    assert result["data"]["audio_binary"] == ("synthetic-audio" if synthesized else None)
    assert dialog.prompt_config == saved_config
    assert dialog.llm_setting == {"temperature": 0.5}
    assert len(persisted) == 1
    assert persisted[0]["id"] == "conv-1"
    assert persisted[0]["message"][-1]["content"] == "answer [ID:0]"


def test_conversation_audio_preference_rejects_unknown_mode(client: TestClient) -> None:
    response = client.post(
        "/v1/conversation/completion",
        json={"conversation_id": "conv-1", "messages": [{"role": "user", "content": "hi"}], "audio_output": "typo"},
    )
    assert response.status_code == 422


def test_session_completion_streams(client, monkeypatch, chat_route_stubs):
    chat_api = _route_module("api.apps.restful_apis.chat")
    calls = []

    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda s, tenant_id, chat_id: True)
    monkeypatch.setattr(chat_api, "async_chat", _fake_async_chat([{"answer": "answer", "reference": {}, "final": True}], calls))

    resp = client.post(
        "/api/v1/chat/completions",
        json={"chat_id": "dlg-1", "session_id": "conv-1", "messages": [{"role": "user", "content": "hi"}], "stream": True, "internet": True},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = _sse_frames(resp.text)
    assert frames[-1]["data"] is True
    answer_frames = [f for f in frames if isinstance(f.get("data"), dict)]
    assert answer_frames and answer_frames[0]["code"] == 0
    assert answer_frames[0]["data"]["chat_id"] == "dlg-1"
    assert calls[0]["internet"] is True
    assert chat_route_stubs.updates == ["conv-1"]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("audio_output", [None, "configured", "none"])
def test_session_completion_with_text_only_makes_no_sound(client: TestClient, monkeypatch: pytest.MonkeyPatch, chat_route_stubs: Any, audio_output: str | None, stream: bool) -> None:
    chat_api = _route_module("api.apps.restful_apis.chat")
    dialog = Dialog(id="dlg-1", tenant_id="tenant-unit", llm_id="fake-llm", kb_ids=[], llm_setting={}, prompt_config={"tts": True, "quote": True})
    given: list[dict[str, Any]] = []

    async def generate(request_dialog: Dialog, messages: list[dict[str, Any]], db: AsyncSession, stream: bool = True, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        assert "audio_output" not in kwargs
        given.append(request_dialog.prompt_config)
        yield {"answer": "answer", "reference": {}, "final": True}

    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda *_args: True)
    monkeypatch.setattr(DialogService, "get_by_id", classmethod(lambda cls, db, did: dialog))
    monkeypatch.setattr(chat_api, "async_chat", generate)
    request: dict[str, Any] = {"chat_id": "dlg-1", "session_id": "conv-1", "question": "hi", "stream": stream}
    if audio_output is not None:
        request["audio_output"] = audio_output
    response = client.post("/api/v1/chat/completions", json=request)

    assert response.status_code == 200 and "answer" in response.text
    assert given == [{"tts": audio_output != "none", "quote": True}]
    # The preference is this request's, not the chat's.
    assert dialog.prompt_config == {"tts": True, "quote": True}


def test_session_completion_rejects_an_unknown_audio_output(client: TestClient, chat_route_stubs: Any) -> None:
    assert client.post("/api/v1/chat/completions", json={"question": "hi", "audio_output": "typo"}).status_code == 422


@pytest.mark.parametrize("legacy_flag, legacy", [(None, False), (False, False), (True, True), (" YES ", True), ("false", False)])
@pytest.mark.parametrize("final_text", ["", "<think>reason</think>answer", "<think>reason</think>answer ##0$$"])
def test_session_completion_stream_wire_mode_and_persisted_answer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, chat_route_stubs: Any, legacy_flag: bool | str | None, legacy: bool, final_text: str
) -> None:
    chat_api = _route_module("api.apps.restful_apis.chat")
    calls: list[dict[str, Any]] = []
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda *_args: True)
    monkeypatch.setattr(ConversationService, "update_by_id", classmethod(lambda cls, db, cid, payload: saved.append(payload) or True))
    events = [
        {"answer": "", "reference": {}, "final": False, "start_to_think": True},
        {"answer": "reason", "reference": {}, "final": False},
        {"answer": "", "reference": {}, "final": False, "end_to_think": True},
        {"answer": "an", "reference": {}, "final": False},
        {"answer": "", "reference": {}, "final": False},
        {"answer": "swer", "reference": {}, "final": False},
        {"answer": final_text, "reference": {"doc_aggs": [{"doc_id": "d"}]}, "final": True},
    ]
    monkeypatch.setattr(chat_api, "async_chat", _fake_async_chat(events, calls))
    request = {"chat_id": "dlg-1", "session_id": "conv-1", "question": "hi"}
    if legacy_flag is not None:
        request["legacy"] = legacy_flag
    response = client.post("/api/v1/chat/completions", json=request)

    assert response.status_code == 200
    frames = _sse_frames(response.text)
    assert all(frame["code"] == 0 for frame in frames) and frames[-1]["data"] is True
    chunks = [frame["data"] for frame in frames[:-1]]
    original = "<think>reason</think>answer"
    expected_answer = final_text or original
    if legacy:
        assert [chunk["answer"] for chunk in chunks] == ["<think>", "<think>reason", "<think>reason</think>", "<think>reason</think>an", original, expected_answer]
        assert all("start_to_think" not in chunk and "end_to_think" not in chunk for chunk in chunks)
    else:
        assert [chunk["answer"] for chunk in chunks] == ["", "reason", "", "an", "", "swer", final_text if final_text != original else ""]
        assert chunks[0]["start_to_think"] is True and chunks[2]["end_to_think"] is True
    assert [chunk for chunk in chunks if chunk["final"]] == [chunks[-1]]
    assert chunks[-1]["reference"]["doc_aggs"] == [{"doc_id": "d"}]
    assert len(calls) == 1 and calls[0]["stream"] is True and "legacy" not in calls[0]
    assert len(saved) == 1 and saved[0]["message"][-1]["content"] == expected_answer
    assert saved[0]["reference"][-1] == chunks[-1]["reference"]


@pytest.mark.parametrize("legacy", [False, True])
def test_session_completion_passes_on_sound_that_comes_without_text(client: TestClient, monkeypatch: pytest.MonkeyPatch, chat_route_stubs: Any, legacy: bool) -> None:
    chat_api = _route_module("api.apps.restful_apis.chat")
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda *_args: True)
    monkeypatch.setattr(ConversationService, "update_by_id", classmethod(lambda cls, db, cid, payload: saved.append(payload) or True))
    events = [
        {"answer": "an", "reference": {}, "audio_binary": None, "final": False},
        {"answer": "swer", "reference": {}, "audio_binary": None, "final": False},
        {"answer": "", "reference": {}, "audio_binary": "00ff", "final": False},
        {"answer": "answer", "reference": {}, "audio_binary": None, "final": True},
    ]
    monkeypatch.setattr(chat_api, "async_chat", _fake_async_chat(events, []))
    response = client.post("/api/v1/chat/completions", json={"chat_id": "dlg-1", "session_id": "conv-1", "question": "hi", "legacy": legacy})

    chunks = [frame["data"] for frame in _sse_frames(response.text)[:-1]]
    assert [chunk["audio_binary"] for chunk in chunks] == [None, None, "00ff", None]
    assert [chunk["answer"] for chunk in chunks] == (["an", "answer", "answer", "answer"] if legacy else ["an", "swer", "", ""])
    assert saved[0]["message"][-1]["content"] == "answer"


def test_chat_completion_autocreates_session_when_missing(client, monkeypatch, chat_route_stubs):
    chat_api = _route_module("api.apps.restful_apis.chat")
    created = {}

    def fake_create(s, chat_id, dialog, user_id):
        created["args"] = (chat_id, user_id)
        return _fake_conv(dialog_id=chat_id)

    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda s, tenant_id, chat_id: True)
    monkeypatch.setattr(chat_api, "_create_session_for_completion", fake_create)
    monkeypatch.setattr(chat_api, "async_chat", _fake_async_chat([{"answer": "ok", "reference": {}, "final": True}]))

    resp = client.post(
        "/api/v1/chat/completions",
        json={"chat_id": "dlg-1", "messages": [{"role": "user", "content": "hi"}], "stream": False},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["chat_id"] == "dlg-1"
    assert body["data"]["session_id"] == "conv-1"
    assert created["args"] == ("dlg-1", "tenant-unit")
    assert chat_route_stubs.updates == ["conv-1"]


def test_chat_completion_direct_mode_without_chat_id(client: TestClient, monkeypatch: pytest.MonkeyPatch, chat_route_stubs: Any) -> None:
    """无 chat_id 直连聊天:临时默认 dialog(租户默认模型),不落库。"""
    chat_api = _route_module("api.apps.restful_apis.chat")
    seen = {}

    async def fake_async_chat(dialog: Any, messages: list[dict[str, Any]], db: AsyncSession, stream: bool = True, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        seen["dialog"] = dialog
        yield {"answer": "直答", "reference": {}, "final": True}

    monkeypatch.setattr(chat_api, "async_chat", fake_async_chat)
    monkeypatch.setattr(
        chat_api,
        "get_tenant_default_model_by_type",
        lambda db, tenant_id, model_type: {"llm_name": "default-llm", "llm_factory": "OpenAI", "id": "a" * 32},
    )

    resp = client.post(
        "/api/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hi"}], "stream": False},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["answer"] == "直答"
    assert "chat_id" not in body["data"]
    assert seen["dialog"].llm_id == "a" * 32
    assert seen["dialog"].tenant_llm_id == "a" * 32
    assert seen["dialog"].kb_ids == []
    assert chat_route_stubs.updates == []


def test_chat_completion_rejects_session_without_chat(client):
    resp = client.post(
        "/api/v1/chat/completions",
        json={"session_id": "conv-1", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] != 0
    assert body["message"] == "`chat_id` is required when `session_id` is provided"


def test_chat_completion_openai_like_streams(client: TestClient, monkeypatch: pytest.MonkeyPatch, chat_route_stubs: Any) -> None:
    from api.utils.api_utils import async_token_required

    openai_api = _route_module("api.apps.restful_apis.openai")
    calls = []

    client.app.dependency_overrides[async_token_required] = lambda: "tenant-unit"
    monkeypatch.setattr(
        openai_api,
        "async_chat",
        _fake_async_chat(
            [
                {"answer": "part", "reference": {}, "final": False},
                {"answer": "part done", "reference": {}, "final": True},
            ],
            calls,
        ),
    )

    resp = client.post(
        "/api/v1/openai/dlg-1/chat/completions",
        json={"model": "model", "messages": [{"role": "user", "content": "hi"}], "stream": True, "internet": True},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = _sse_frames(resp.text)
    assert frames[-1] == "[DONE]"
    chunk_frames = [f for f in frames if isinstance(f, dict)]
    assert chunk_frames and all(f["object"] == "chat.completion.chunk" for f in chunk_frames)
    assert chunk_frames[-1]["choices"][0]["finish_reason"] == "stop"
    assert calls[0]["internet"] is True


def test_sdk_completion_request_models_expose_internet(client):
    sdk_session = _route_module("api.apps.restful_apis.bot")

    chat_request = sdk_session.ChatCompletionRequest(question="hi", internet=True)
    openai_request = sdk_session.ChatCompletionOpenAIRequest(
        model="m",
        messages=[{"role": "user", "content": "hi"}],
        internet=True,
    )
    chatbot_request = sdk_session.ChatbotCompletionRequest(question="hi", internet=True)

    assert chat_request.internet is True
    assert openai_request.internet is True
    assert chatbot_request.internet is True


@pytest.mark.parametrize("level", [0, 1, 2, 3, 4, None, True, False])
def test_session_completion_delivers_exact_research_level(client: TestClient, monkeypatch: pytest.MonkeyPatch, chat_route_stubs: Any, level: int | bool | None) -> None:
    chat_api = _route_module("api.apps.restful_apis.chat")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda *_args: True)
    monkeypatch.setattr(chat_api, "async_chat", _fake_async_chat([{"answer": "answer", "reference": {}, "final": True}], calls))
    request = {"chat_id": "dlg-1", "session_id": "conv-1", "question": "hi", "reasoning": level, "quote": False, "audio_output": "none", "filter_condition": ""}
    response = client.post("/api/v1/chat/completions", json=request)
    assert response.status_code == 200 and "answer" in response.text
    assert calls[0]["reasoning"] == level and type(calls[0]["reasoning"]) is type(level)


@pytest.mark.parametrize("invalid", [-1, 5, 2.0, 2.5, "1", "false", [], {}])
def test_session_completion_rejects_invalid_research_before_writes(client: TestClient, chat_route_stubs: Any, invalid: Any) -> None:
    response = client.post("/api/v1/chat/completions", json={"chat_id": "dlg-1", "question": "hi", "reasoning": invalid})
    assert response.status_code == 422
    assert chat_route_stubs.updates == []


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"question": "hi", "doc_ids": " d1,d1, d2 "}, ["d1", "d2"]),
        ({"messages": [{"role": "user", "content": "hi", "doc_ids": ["d1", " d2 ", "d1"]}]}, ["d1", "d2"]),
        ({"messages": [{"role": "user", "content": "hi", "doc_ids": ["d1", "d2"]}], "doc_ids": "d1,d2"}, ["d1", "d2"]),
        ({"question": "hi", "doc_ids": None}, None),
        ({"question": "hi"}, None),
    ],
)
def test_session_completion_limits_one_question_to_documents(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, chat_route_stubs: Any, body: dict[str, Any], expected: list[str] | None, stream: bool
) -> None:
    chat_api = _route_module("api.apps.restful_apis.chat")
    chat_route_stubs.dialog.kb_ids = ["kb-1"]
    asked: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []
    saved: list[dict[str, Any]] = []

    async def generate(dialog: Dialog, messages: list[dict[str, Any]], db: AsyncSession, stream: bool = True, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        asked.append((deepcopy(messages), kwargs))
        yield {"answer": "answer", "reference": {}, "final": True}

    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda *_args: True)
    monkeypatch.setattr(ConversationService, "update_by_id", classmethod(lambda cls, db, cid, payload: saved.append(deepcopy(payload)) or True))
    monkeypatch.setattr(chat_api, "async_chat", generate)

    response = client.post("/api/v1/chat/completions", json={"chat_id": "dlg-1", "session_id": "conv-1", "stream": stream, **body})

    assert response.status_code == 200 and "answer" in response.text
    [(messages, kwargs)] = asked
    # One place says what is searched, so the question and the request cannot disagree.
    assert "doc_ids" not in kwargs
    assert messages[-1].get("doc_ids") == expected
    # The saved question keeps its documents; the earlier one had none.
    question = saved[0]["message"][-2]
    assert question["content"] == "hi" and question.get("doc_ids") == expected
    assert "doc_ids" not in saved[0]["message"][0]


@pytest.mark.parametrize("invalid", ["", " ", "d1,,d2", ["d1"], 1])
def test_session_completion_rejects_an_unusable_document_selection(client: TestClient, chat_route_stubs: Any, invalid: Any) -> None:
    response = client.post("/api/v1/chat/completions", json={"chat_id": "dlg-1", "question": "hi", "doc_ids": invalid})
    assert response.status_code == 422
    assert chat_route_stubs.updates == []


@pytest.mark.parametrize("invalid", [[], [""], ["d1", 2], "d1", None])
def test_session_completion_rejects_an_unusable_selection_on_a_message(client: TestClient, chat_route_stubs: Any, invalid: Any) -> None:
    message = {"role": "user", "content": "hi", "doc_ids": invalid}
    response = client.post("/api/v1/chat/completions", json={"chat_id": "dlg-1", "messages": [message]})
    assert response.status_code == 422
    assert chat_route_stubs.updates == []


def test_session_completion_never_drops_a_document_selection_silently(client: TestClient, monkeypatch: pytest.MonkeyPatch, chat_route_stubs: Any) -> None:
    chat_api = _route_module("api.apps.restful_apis.chat")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda *_args: True)
    monkeypatch.setattr(chat_api, "async_chat", _fake_async_chat([{"answer": "answer", "reference": {}, "final": True}], calls))
    # Two different selections, a model without a chat, a chat without datasets.
    conflict = {"chat_id": "dlg-1", "messages": [{"role": "user", "content": "hi", "doc_ids": ["d1"]}], "doc_ids": "d2"}
    assert client.post("/api/v1/chat/completions", json=conflict).status_code == 422
    assert client.post("/api/v1/chat/completions", json={"question": "hi", "doc_ids": "d1"}).status_code == 422
    chat_route_stubs.dialog.kb_ids = []
    body = client.post("/api/v1/chat/completions", json={"chat_id": "dlg-1", "session_id": "conv-1", "question": "hi", "doc_ids": "d1"}).json()
    assert body["code"] != 0 and "no datasets" in body["message"]
    assert calls == [] and chat_route_stubs.updates == []


@pytest.mark.parametrize("level", [None, False, True, 0, 1, 2, 3, 4])
def test_shared_chatbot_preserves_depth_and_normalizes_selected_documents(client: TestClient, level: int | bool | None) -> None:
    request = _route_module("api.apps.restful_apis.bot").ChatbotCompletionRequest
    parsed = request(question="q", reasoning=level, internet=1, doc_ids=" d1,d1, d2 ")
    assert parsed.reasoning == level and type(parsed.reasoning) is type(level)
    assert parsed.doc_ids == "d1,d2" and parsed.internet == 1
    assert request(question="q").doc_ids is None
    assert request(question="q").reasoning is None
    assert request(question="q").quote is False
