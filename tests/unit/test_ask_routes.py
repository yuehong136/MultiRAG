"""async_ask 服务与 ask 类路由契约（§11 Phase 2 任务 7）。

服务层：AsyncSession 化后 bundles 剥离 facade；citation finalize（decorate_answer）
经 asyncio.to_thread 在工作线程执行（非事件循环线程）；非空 retrieval 桩覆盖
citation 真分支（空 Milvus 冒烟只走空分支，不足以验收）。
路由层：REST（/searches/{id}/completions，上游 6baf74af 由 /chats/ask 迁入）/SDK
的 code/message 帧与 conversation 的 legacy retcode/retmsg 帧两套 SSE 契约分别钉住；
search completions 另钉 kb_ids 兜底、归属校验与鉴权分支。
"""

import json
import sys
import threading
import types
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.joint_services import tenant_model_service
from api.db.services import dialog_service
from api.db.services.dialog_service import async_ask
from api.db.services.knowledgebase_service import KnowledgebaseService
from common import settings


def _route_module(name: str):
    return sys.modules[name]


def _sse_frames(text: str):
    frames = []
    for chunk in text.split("\n\n"):
        chunk = chunk.strip()
        if chunk.startswith("data:"):
            frames.append(json.loads(chunk[len("data:") :]))
    return frames


class _FakeBundle(dialog_service.LLMBundle):
    instances: list["_FakeBundle"] = []

    def __init__(self, db, tenant_id, model_config, **kwargs):
        self.db = db
        self.max_length = 512
        type(self).instances.append(self)

    def async_chat_streamly_delta(self, prompt, msg, conf):
        self.generation_config = conf
        self.request = (prompt, msg)

        async def _gen():
            yield "你"
            yield "你好"

        return _gen()


def _fake_kb():
    return types.SimpleNamespace(
        id="kb1",
        tenant_id="t1",
        name="kb",
        tenant_embd_id="emb@F",
        embd_id="emb",
        parser_id="naive",
        chunk_num=3,
    )


@pytest.mark.parametrize("weight", [0, 0.4, 1])
async def test_async_ask_strips_bundles_and_finalizes_citation_off_loop(monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession, weight: float) -> None:
    _FakeBundle.instances = []
    kb = _fake_kb()
    captured = {}

    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda *_a, **_k: True))
    monkeypatch.setattr(KnowledgebaseService, "get_by_ids", classmethod(lambda cls, s, ids, cols=None: [kb]))
    monkeypatch.setattr(KnowledgebaseService, "ensure_same_embedding_model", classmethod(lambda cls, kbs, **kwargs: None))
    monkeypatch.setattr(dialog_service, "_resolve_model_config", lambda s, tid, inst, t, name: {"llm_name": "emb-m"})
    monkeypatch.setattr(dialog_service, "get_model_config_by_type_and_name", lambda s, tid, t, name: {"llm_name": "chat-m"})
    monkeypatch.setattr(dialog_service, "get_tenant_default_model_by_type", lambda s, tid, t: {"llm_name": "chat-m"})
    monkeypatch.setattr(tenant_model_service, "LLMBundle", _FakeBundle)
    monkeypatch.setattr(dialog_service, "label_question", lambda s, q, kbs: [])
    monkeypatch.setattr(dialog_service, "chunks_format", lambda refs: refs["chunks"])

    async def _retrieval(**kwargs):
        captured["retrieval"] = kwargs
        return {
            "chunks": [{"content_ltks": "tok", "vector": [0.1], "doc_id": "d1"}],
            "doc_aggs": [{"doc_id": "d1", "doc_name": "doc"}],
        }

    def _insert_citations(answer, chunks, vectors, emb_mdl, tkweight=0.7, vtweight=0.3):
        captured["thread"] = threading.current_thread()
        captured["citation_weights"] = (tkweight, vtweight)
        return answer, {0}

    monkeypatch.setattr(settings, "retriever", types.SimpleNamespace(retrieval=_retrieval, insert_citations=_insert_citations))

    search_config: dict[str, Any] = {"vector_similarity_weight": weight}
    if weight == 0:
        search_config["llm_setting"] = {"temperature": 0, "top_p": 0, "presence_penalty": 0, "frequency_penalty": 0, "frequency_penalty_enabled": False, "parameter": "custom", "thinking": "enabled"}
    elif weight == 1:
        search_config["llm_setting"] = {}
    frames = []
    async for frame in async_ask(async_db, "q", ["kb1"], "t1", search_config=search_config):
        frames.append(frame)

    assert captured["retrieval"]["doc_ids"] is None
    assert captured["retrieval"]["vector_similarity_weight"] == weight
    assert captured["retrieval"]["search_mode"] == {"hybrid": {"weight_sparse": 1 - weight, "weight_dense": weight}}
    assert captured["citation_weights"] == (1 - weight, weight)
    assert frames[-1]["final"] is True
    assert frames[-1]["reference"]["doc_aggs"] == [{"doc_id": "d1", "doc_name": "doc"}]
    assert "".join(f["answer"] for f in frames[:-1]) == "你好"
    # citation finalize 经 to_thread：insert_citations 必须在工作线程执行
    assert captured["thread"] is not threading.main_thread()
    # 全部 bundle 剥离 facade（AGENTS.md 规约）
    assert _FakeBundle.instances
    expected = {"temperature": 0, "top_p": 0, "presence_penalty": 0, "frequency_penalty": 0.7} if weight == 0 else {"temperature": 0.1, "top_p": 0.3, "frequency_penalty": 0.7, "presence_penalty": 0.4}
    assert _FakeBundle.instances[-1].generation_config == {**expected, "thinking": "disabled"}
    if weight == 0:
        assert search_config["llm_setting"]["thinking"] == "enabled"
    prompt, messages = _FakeBundle.instances[-1].request
    assert "closest relevant content" in prompt and "language of user's question" in prompt and "{{ knowledge }}" not in prompt
    assert messages == [{"role": "user", "content": "q"}]
    assert all(bundle.db is None for bundle in _FakeBundle.instances)


# ---------------------------------------------------------------------------
# 路由层（async_ask 打桩，两套 SSE 契约分别钉板）
# ---------------------------------------------------------------------------


def _fake_async_ask(answers):
    async def _gen(db, question, kb_ids, tenant_id, chat_llm_name=None, search_config=None):
        for answer in answers:
            yield answer

    return _gen


@pytest.fixture
def ask_route_stubs(monkeypatch, client):
    answers = [{"answer": "你好", "reference": {}, "final": False}]
    for mod_name in ("api.apps.restful_apis.bot", "api.apps.restful_apis.search", "api.apps.conversation"):
        monkeypatch.setattr(_route_module(mod_name), "async_ask", _fake_async_ask(answers))
    kb = _fake_kb()
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, s, *args, **kwargs: True))
    monkeypatch.setattr(KnowledgebaseService, "query", classmethod(lambda cls, s, **kw: [kb]))


@pytest.fixture
def search_app_stubs(monkeypatch):
    from api.db.services.search_service import SearchService

    detail = {"id": "s1", "search_config": {"kb_ids": ["kb1"]}}
    monkeypatch.setattr(SearchService, "accessible4deletion", classmethod(lambda cls, s, sid, uid: True))
    monkeypatch.setattr(SearchService, "get_detail", classmethod(lambda cls, s, sid: dict(detail)))
    return detail


@pytest.fixture
def auth_client(client):
    from api.utils.api_utils import async_beta_token_required, async_token_required, beta_token_required, token_required

    client.app.dependency_overrides[token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[async_token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[beta_token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[async_beta_token_required] = lambda: "tenant-unit"
    return client


def test_search_completions_sse_code_frames(auth_client, ask_route_stubs, search_app_stubs):
    """REST 检索问答已随上游 6baf74af 从 /chats/ask 迁至 /searches/{id}/completions。"""
    resp = auth_client.post("/api/v1/searches/s1/completions", json={"question": "q"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = _sse_frames(resp.text)
    assert frames[0] == {"code": 0, "message": "", "data": {"answer": "你好", "reference": {}, "final": False}}
    assert frames[-1] == {"code": 0, "message": "", "data": True}


def test_search_completions_falls_back_to_body_kb_ids(auth_client, ask_route_stubs, search_app_stubs):
    search_app_stubs["search_config"] = {}

    resp = auth_client.post("/api/v1/searches/s1/completions", json={"question": "q", "kb_ids": ["kb1"]})

    frames = _sse_frames(resp.text)
    assert frames[-1] == {"code": 0, "message": "", "data": True}


def test_search_completions_requires_kb_ids(auth_client, ask_route_stubs, search_app_stubs):
    search_app_stubs["search_config"] = {}

    body = auth_client.post("/api/v1/searches/s1/completions", json={"question": "q"}).json()

    assert body["code"] != 0
    assert body["message"] == "`kb_ids` is required."


def test_search_completions_rejects_foreign_kb(auth_client, ask_route_stubs, search_app_stubs, monkeypatch):
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, s, *args, **kwargs: False))

    body = auth_client.post("/api/v1/searches/s1/completions", json={"question": "q"}).json()

    assert body["code"] != 0
    assert body["message"] == "You don't own the dataset kb1"


@pytest.mark.parametrize("use_saved", [True, False])
def test_search_completions_authorizes_every_dataset_before_stream(
    auth_client: TestClient, ask_route_stubs: Any, search_app_stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, use_saved: bool
) -> None:
    ids = ["kb1", "foreign"]
    search_app_stubs["search_config"] = {"kb_ids": ids} if use_saved else {}
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, db, kb_id, user_id: kb_id == "kb1"))
    resp = auth_client.post("/api/v1/searches/s1/completions", json={"question": "q", "kb_ids": ["kb1"] if use_saved else ids})
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json()["message"] == "You don't own the dataset foreign"


def test_search_completions_requires_search_ownership(auth_client, ask_route_stubs, search_app_stubs, monkeypatch):
    from api.db.services.search_service import SearchService
    from common.constants import RetCode

    monkeypatch.setattr(SearchService, "accessible4deletion", classmethod(lambda cls, s, sid, uid: False))

    body = auth_client.post("/api/v1/searches/s1/completions", json={"question": "q"}).json()

    assert body["code"] == int(RetCode.AUTHENTICATION_ERROR)
    assert body["message"] == "no authorization"


def test_sdk_ask_about_sse_code_frames(auth_client, ask_route_stubs):
    resp = auth_client.post("/api/v1/sessions/ask", json={"question": "q", "dataset_ids": ["kb1"]})

    assert resp.status_code == 200
    frames = _sse_frames(resp.text)
    assert frames[0] == {"code": 0, "message": "", "data": {"answer": "你好", "reference": {}, "final": False}}
    assert frames[-1] == {"code": 0, "message": "", "data": True}


def test_searchbot_ask_embedded_sse_code_frames(auth_client, ask_route_stubs):
    resp = auth_client.post("/api/v1/searchbots/ask", json={"question": "q", "kb_ids": ["kb1"]})

    assert resp.status_code == 200
    frames = _sse_frames(resp.text)
    assert frames[0] == {"code": 0, "message": "", "data": {"answer": "你好", "reference": {}, "final": False}}
    assert frames[-1] == {"code": 0, "message": "", "data": True}


def test_conversation_ask_legacy_retcode_frames(auth_client, ask_route_stubs):
    """conversation_app 是 legacy retcode/retmsg 契约（与 REST/SDK 的 code/message 不同，钉住差异）。"""
    resp = auth_client.post("/v1/conversation/ask", json={"question": "q", "kb_ids": ["kb1"]})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = _sse_frames(resp.text)
    assert frames[0] == {"retcode": 0, "retmsg": "", "data": {"answer": "你好", "reference": {}, "final": False}}
    assert frames[-1] == {"retcode": 0, "retmsg": "", "data": True}


async def test_async_ask_denies_selected_dataset_before_model_or_retrieval(async_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda *_a, **_k: False))
    resolve = Mock()
    monkeypatch.setattr(dialog_service, "_resolve_model_config", resolve)
    with pytest.raises(PermissionError, match="No authorization"):
        _ = [event async for event in async_ask(async_db, "q", ["foreign"], "user")]
    resolve.assert_not_called()


def test_search_stream_failure_is_terminal_and_sanitized(auth_client: TestClient, search_app_stubs: dict[str, object], monkeypatch: pytest.MonkeyPatch) -> None:
    from collections.abc import AsyncIterator

    async def interrupted(*args: object, **kwargs: object) -> AsyncIterator[dict[str, object]]:
        yield {"answer": "partial"}
        raise RuntimeError("private-provider-details")

    monkeypatch.setattr(_route_module("api.apps.restful_apis.search"), "async_ask", interrupted)
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda *args, **kwargs: True))
    path = "/api/v1/searches/s1/completions"
    assert auth_client.post(path, json={"question": "  "}).json()["code"] != 0
    result = auth_client.post(path, json={"question": "q"})
    assert "private-provider-details" not in result.text
    frames = [json.loads(line[5:]) for line in result.text.splitlines() if line.startswith("data:")]
    assert [frame["code"] for frame in frames] == [0, 500]
