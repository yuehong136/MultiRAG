import asyncio
import importlib.util
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import Knowledgebase
from common.constants import StatusEnum

_CHAT_API_PATH = Path(__file__).resolve().parents[2] / "api/apps/restful_apis/chat_api.py"
_LEGACY_CONVERSATION_APP_PATH = Path(__file__).resolve().parents[2] / "api/apps/conversation_app.py"
_SPEC = importlib.util.spec_from_file_location("chat_api_under_test", _CHAT_API_PATH)
chat_api = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(chat_api)


class Obj(SimpleNamespace):
    def to_dict(self):
        return dict(self.__dict__)


def _install_common_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_api.DialogService, "name_conflicts", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(chat_api, "get_uuid", lambda: "chat-new")
    monkeypatch.setattr(chat_api.KnowledgebaseService, "ensure_same_embedding_model", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_api.TenantService, "get_by_id", lambda _db, _tenant_id: Obj(llm_id="old-name", tenant_llm_id="chat-model"))
    monkeypatch.setattr(chat_api.TenantLLMService, "get_api_key", lambda *_args, **_kwargs: Obj(id=7))
    monkeypatch.setattr(chat_api.KnowledgebaseService, "accessible", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        chat_api.KnowledgebaseService,
        "query",
        # 真实模型实例（不落库）：ensure_same_embedding_model 的 Sequence[Knowledgebase]
        # 注解受 beartype 运行时校验，SimpleNamespace 过不了。
        lambda *_args, **_kwargs: [Knowledgebase(id="kb-1", chunk_num=1, embd_id="embed-model", tenant_embd_id=None)],
    )
    monkeypatch.setattr(
        chat_api.KnowledgebaseService,
        "get_by_id",
        lambda _db, kb_id: Obj(id=kb_id, name="Dataset One", status=StatusEnum.VALID.value),
    )


def test_create_without_registered_default_does_not_store_a_display_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_common_fakes(monkeypatch)
    monkeypatch.setattr(chat_api.TenantService, "get_by_id", lambda *_: Obj(llm_id="stale", tenant_llm_id=None))
    ok, payload = chat_api._prepare_create_payload(object(), "owner", {"name": "Empty"})
    assert ok and payload["llm_id"] == ""


@pytest.mark.parametrize("capabilities", ["vision", "image2text", ["chat", "vision"], ["image2text"]])
def test_vision_capability_matches_for_validation_and_binding(monkeypatch: pytest.MonkeyPatch, capabilities: str | list[str]) -> None:
    model_id = "1" * 32
    monkeypatch.setattr(chat_api.TenantLLMService, "get_api_key", lambda _db, owner, identifier, kind: Obj(id=model_id) if (owner, identifier, kind) == ("owner", model_id, "image2text") else None)
    params = {"llm_id": model_id, "llm_setting": {"model_type": capabilities}}
    with Session() as db:
        assert chat_api._bind_chat_models(db, "owner", params) is None
        assert params["tenant_llm_id"] == model_id


def test_prepare_create_payload_accepts_restful_shape(monkeypatch):
    _install_common_fakes(monkeypatch)

    ok, payload = chat_api._prepare_create_payload(
        object(),
        "tenant-1",
        {
            "id": "client-supplied",
            "created_by": "client-supplied",
            "create_time": 123,
            "name": "  Support Bot  ",
            "icon": "avatar-data",
            "dataset_ids": ["kb-1"],
            "llm_id": "chat-model",
            "llm_setting": {"temperature": 0.2},
            "prompt_config": {
                "system": "Answer from {knowledge}",
                "parameters": [{"key": "knowledge", "optional": False}],
                "prologue": "Hi",
                "quote": False,
            },
            "vector_similarity_weight": 0.4,
        },
    )

    assert ok is True
    assert payload["id"] == "chat-new"
    assert payload["tenant_id"] == "tenant-1"
    assert payload["name"] == "Support Bot"
    assert payload["icon"] == "avatar-data"
    assert payload["kb_ids"] == ["kb-1"]
    assert payload["llm_id"] == "chat-model"
    assert payload["llm_setting"] == {"temperature": 0.2}
    assert payload["prompt_config"]["system"] == "Answer from {knowledge}"
    assert payload["prompt_config"]["parameters"] == [{"key": "knowledge", "optional": False}, {"key": "date", "optional": True}]
    assert payload["prompt_config"]["prologue"] == "Hi"
    assert payload["prompt_config"]["quote"] is False
    assert payload["vector_similarity_weight"] == 0.4
    assert "created_by" not in payload
    assert "create_time" not in payload


def test_prepare_create_payload_rejects_legacy_sdk_shape(monkeypatch):
    _install_common_fakes(monkeypatch)

    ok, message = chat_api._prepare_create_payload(
        object(),
        "tenant-1",
        {
            "name": "Support Bot",
            "avatar": "avatar-data",
            "llm": {"model_name": "chat-model"},
            "prompt": {"prompt": "Answer from {knowledge}"},
        },
    )

    assert ok is False
    assert "Unsupported legacy chat payload fields" in message
    assert "avatar" in message
    assert "llm" in message
    assert "prompt" in message


def test_prepare_create_payload_treats_blank_name_as_required(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_common_fakes(monkeypatch)

    ok, message = chat_api._prepare_create_payload(
        object(),
        "tenant-1",
        {
            "name": "   ",
            "dataset_ids": [],
        },
    )

    assert ok is False
    assert message == "`name` is required"


@pytest.mark.parametrize(("body", "message"), [({"name": "   "}, "`name` is required"), ({"name": "星" * 86}, "chat name length is 258 which is larger than 255")])
def test_chat_creation_returns_a_single_validation_response(client: Any, monkeypatch: pytest.MonkeyPatch, body: dict[str, str], message: str) -> None:
    monkeypatch.setattr(chat_api.DialogService, "save", lambda *_a, **_kw: pytest.fail("invalid chat persisted"))
    response = client.post("/api/v1/chats", json=body)
    assert response.status_code == 200
    result = response.json()
    assert result["code"] == 102 and result["message"] == message


def test_prepare_create_payload_allows_prompt_parameter_not_in_system(monkeypatch):
    _install_common_fakes(monkeypatch)

    ok, payload = chat_api._prepare_create_payload(
        object(),
        "tenant-1",
        {
            "name": "Support Bot",
            "dataset_ids": [],
            "prompt_config": {
                "system": "No placeholder here",
                "parameters": [{"key": "knowledge", "optional": False}],
            },
        },
    )

    assert ok is True
    assert payload["prompt_config"]["system"] == "No placeholder here"
    assert payload["prompt_config"]["parameters"] == [{"key": "knowledge", "optional": False}, {"key": "date", "optional": True}]


def test_patch_payload_merges_nested_settings(monkeypatch):
    _install_common_fakes(monkeypatch)
    current = Obj(
        id="chat-1",
        name="Old Bot",
        kb_ids=["kb-1"],
        prompt_config={
            "system": "Answer from {knowledge}",
            "parameters": [{"key": "knowledge", "optional": False}],
            "prologue": "Old",
        },
        llm_setting={"temperature": 0.1, "top_p": 0.3},
    )
    monkeypatch.setattr(chat_api.DialogService, "get_by_id", lambda _db, _chat_id: current)

    ok, payload = chat_api._prepare_update_payload(
        object(),
        "tenant-1",
        "chat-1",
        {
            "prompt_config": {"prologue": "New"},
            "llm_setting": {"temperature": 0.6},
        },
        merge_nested=True,
    )

    assert ok is True
    assert payload["prompt_config"] == {
        "system": "Answer from {knowledge}",
        "parameters": [{"key": "knowledge", "optional": False}],
        "prologue": "New",
    }
    assert payload["llm_setting"] == {"temperature": 0.6, "top_p": 0.3}


def test_patch_payload_accepts_but_does_not_persist_tenant_id(monkeypatch):
    _install_common_fakes(monkeypatch)
    current = Obj(
        id="chat-1",
        name="Old Bot",
        kb_ids=[],
        prompt_config={"system": "Old system", "parameters": []},
        llm_setting={},
    )
    monkeypatch.setattr(chat_api.DialogService, "get_by_id", lambda _db, _chat_id: current)

    ok, payload = chat_api._prepare_update_payload(
        object(),
        "tenant-1",
        "chat-1",
        {"name": "New Bot", "tenant_id": "tenant-2"},
        merge_nested=True,
    )

    assert ok is True
    assert payload["name"] == "New Bot"
    assert "tenant_id" not in payload


def test_patch_chat_accepts_but_does_not_persist_tenant_id(client, monkeypatch):
    _install_common_fakes(monkeypatch)
    current = Obj(
        id="chat-1",
        tenant_id="tenant-unit",
        name="Old Bot",
        kb_ids=[],
        prompt_config={"system": "Old system", "parameters": []},
        llm_setting={},
    )
    captured = {}

    def fake_query(_db, **kwargs):
        return [current] if kwargs.get("id") == "chat-1" else []

    def fake_update_by_id(_db, _chat_id, payload):
        captured.update(payload)
        return True

    monkeypatch.setattr(chat_api.DialogService, "query", fake_query)
    monkeypatch.setattr(chat_api.DialogService, "get_by_id", lambda _db, _chat_id: current)
    monkeypatch.setattr(chat_api.DialogService, "update_by_id", fake_update_by_id)

    response = client.patch(
        "/api/v1/chats/chat-1",
        json={"name": "New Bot", "tenant_id": "tenant-2"},
    )

    assert response.status_code == 200
    assert response.json()["code"] == 0
    assert captured["name"] == "New Bot"
    assert "tenant_id" not in captured


def test_update_payload_allows_knowledge_placeholder_without_sources(monkeypatch):
    _install_common_fakes(monkeypatch)
    current = Obj(
        id="chat-1",
        name="Old Bot",
        kb_ids=[],
        prompt_config={"system": "Old system", "parameters": []},
        llm_setting={},
    )
    monkeypatch.setattr(chat_api.DialogService, "get_by_id", lambda _db, _chat_id: current)

    ok, payload = chat_api._prepare_update_payload(
        object(),
        "tenant-1",
        "chat-1",
        {
            "prompt_config": {
                "system": "Answer with {knowledge}",
                "parameters": [{"key": "knowledge", "optional": False}],
            },
        },
        merge_nested=False,
    )

    assert ok is True
    assert payload["prompt_config"]["system"] == "Answer with {knowledge}"


def test_create_payload_stores_documented_search_mode_in_retrieval_shape(monkeypatch):
    _install_common_fakes(monkeypatch)

    ok, payload = chat_api._prepare_create_payload(
        object(),
        "tenant-1",
        {"name": "Support Bot", "dataset_ids": ["kb-1"], "search_mode": {"type": "dense"}},
    )

    assert ok is True
    assert payload["search_mode"] == {"dense": {}}


@pytest.mark.parametrize("merge_nested", [False, True], ids=["put", "patch"])
def test_update_payload_stores_documented_search_mode_in_retrieval_shape(monkeypatch, merge_nested):
    _install_common_fakes(monkeypatch)
    current = Obj(id="chat-1", name="Old Bot", kb_ids=["kb-1"], prompt_config={"system": "Old"}, llm_setting={})
    monkeypatch.setattr(chat_api.DialogService, "get_by_id", lambda _db, _chat_id: current)

    ok, payload = chat_api._prepare_update_payload(
        object(),
        "tenant-1",
        "chat-1",
        {"search_mode": {"type": "hybrid", "weight_dense": 0.6, "weight_sparse": 0.4}},
        merge_nested=merge_nested,
    )

    assert ok is True
    assert payload["search_mode"] == {"hybrid": {"weight_dense": 0.6, "weight_sparse": 0.4}}


@pytest.mark.parametrize(("merge_nested", "expected"), [(False, {}), (True, {"temperature": 0.1})], ids=["put", "patch"])
def test_update_payload_treats_null_llm_setting_as_no_overrides(monkeypatch, merge_nested, expected):
    _install_common_fakes(monkeypatch)
    current = Obj(id="chat-1", name="Old Bot", kb_ids=[], prompt_config={"system": "Old"}, llm_setting={"temperature": 0.1})
    monkeypatch.setattr(chat_api.DialogService, "get_by_id", lambda _db, _chat_id: current)

    ok, payload = chat_api._prepare_update_payload(object(), "tenant-1", "chat-1", {"llm_setting": None}, merge_nested=merge_nested)

    assert ok is True
    assert payload["llm_setting"] == expected


@pytest.mark.parametrize(
    "search_mode",
    [
        pytest.param("dense", id="string"),
        pytest.param({"type": "keyword"}, id="unknown-type"),
        pytest.param({"type": "hybrid", "weight_dense": 0, "weight_sparse": 0}, id="zero-weights"),
        pytest.param({"dense": {}, "sparse": {}}, id="two-modes"),
    ],
)
def test_create_payload_rejects_unusable_search_mode(monkeypatch, search_mode):
    _install_common_fakes(monkeypatch)

    ok, message = chat_api._prepare_create_payload(
        object(),
        "tenant-1",
        {"name": "Support Bot", "dataset_ids": ["kb-1"], "search_mode": search_mode},
    )

    assert ok is False
    assert message.startswith("`search_mode` must be an object")


def test_put_chat_round_trips_documented_search_mode(client, monkeypatch):
    """Studio PUTs ``{"type": ...}``; storage gets the keyed form, the response the documented one."""
    _install_common_fakes(monkeypatch)
    current = Obj(
        id="chat-1",
        tenant_id="tenant-unit",
        name="Support Bot",
        kb_ids=["kb-1"],
        prompt_config={"system": "Answer from {knowledge}", "parameters": [{"key": "knowledge", "optional": False}]},
        llm_setting={},
        search_mode={"type": "dense"},
    )
    captured = {}

    def fake_query(_db, **kwargs):
        return [current] if kwargs.get("id") == "chat-1" else []

    def fake_update_by_id(_db, _chat_id, payload):
        captured.update(payload)
        current.search_mode = payload["search_mode"]
        return True

    monkeypatch.setattr(chat_api.DialogService, "query", fake_query)
    monkeypatch.setattr(chat_api.DialogService, "get_by_id", lambda _db, _chat_id: current)
    monkeypatch.setattr(chat_api.DialogService, "update_by_id", fake_update_by_id)

    response = client.put(
        "/api/v1/chats/chat-1",
        json={"name": "Support Bot", "search_mode": {"type": "hybrid", "weight_dense": 0.6, "weight_sparse": 0.4}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert captured["search_mode"] == {"hybrid": {"weight_dense": 0.6, "weight_sparse": 0.4}}
    assert body["data"]["search_mode"] == {"type": "hybrid", "weight_dense": 0.6, "weight_sparse": 0.4}


def test_build_chat_response_presents_stored_search_modes_in_documented_shape(db):
    def present(search_mode):
        return chat_api.build_chat_response(db, Obj(id="chat-1", kb_ids=[], search_mode=search_mode))["search_mode"]

    assert present({"sparse": {}}) == {"type": "sparse"}
    assert present({"type": "dense"}) == {"type": "dense"}
    assert present(None) is None
    assert present({"type": "keyword"}) == {"type": "keyword"}


def test_list_chats_returns_restful_shape(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 契约式（路由切 AsyncSession 后直调形态失效）：桩保留类型契约。"""
    from sqlalchemy.orm import Session as _SyncSession

    _install_common_fakes(monkeypatch)
    sessions: list[object] = []

    async def scope(db: AsyncSession, actor_id: str, requested: list[str] | None) -> list[str]:
        assert actor_id == "user-unit"
        return ["tenant-unit"]

    import importlib

    monkeypatch.setattr(importlib.import_module("api.apps.restful_apis.chat"), "resolve_list_owner_ids", scope)

    def fake_get_by_tenant_ids(
        _db: _SyncSession,
        joined: list[str],
        user_id: str,
        page: int,
        page_size: int,
        orderby: str,
        desc: bool,
        keywords: str,
        *,
        id: str | None = None,
        name: str | None = None,
        owner_ids_only: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        sessions.append(_db)
        assert joined == ["tenant-unit"]
        assert user_id == "user-unit"
        assert owner_ids_only is True
        assert page == 1
        assert page_size == 30
        assert orderby == "create_time"
        assert desc is True
        assert keywords == ""
        assert id == "chat-1"
        assert name is None
        return [
            {
                "id": "chat-1",
                "tenant_id": "tenant-unit",
                "name": "Support Bot",
                "kb_ids": ["kb-1"],
            }
        ], 1

    monkeypatch.setattr(chat_api.DialogService, "get_by_tenant_ids", fake_get_by_tenant_ids)

    assert client.get("/api/v1/chats?id=chat-1&page=0&page_size=0").status_code == 422
    resp = client.get("/api/v1/chats?id=chat-1")

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["total"] == 1
    chat = body["data"]["chats"][0]
    assert chat["dataset_ids"] == ["kb-1"]
    assert chat["kb_names"] == ["Dataset One"]
    assert sessions and all(isinstance(s, _SyncSession) for s in sessions)  # run_sync 同步 facade


def test_build_session_response_renames_chat_fields():
    result = chat_api.build_session_response(
        {
            "id": "session-1",
            "dialog_id": "chat-1",
            "message": [{"role": "assistant", "content": "hello"}],
            "_sa_instance_state": object(),
        }
    )

    assert result["chat_id"] == "chat-1"
    assert result["messages"] == [{"role": "assistant", "content": "hello"}]
    assert "dialog_id" not in result
    assert "message" not in result
    assert "_sa_instance_state" not in result


def test_list_sessions_uses_restful_shape_and_bounded_window(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 契约式：所有权校验经真实 _owned_chat_exists 走 DialogService 桩。"""
    captured = {}
    monkeypatch.setattr(chat_api.DialogService, "query", lambda _db, **_kw: [Obj(id="chat-1")])

    def fake_get_list(_db, chat_id, page, page_size, orderby, desc, session_id, name, user_id):
        captured.update(
            {
                "chat_id": chat_id,
                "page": page,
                "page_size": page_size,
                "orderby": orderby,
                "desc": desc,
                "session_id": session_id,
                "name": name,
                "user_id": user_id,
            }
        )
        return [
            {
                "id": "session-1",
                "dialog_id": "chat-1",
                "message": [{"role": "assistant", "content": "hello"}],
                "reference": [],
            }
        ]

    monkeypatch.setattr(chat_api.ConversationService, "get_list", fake_get_list)

    resp = client.get("/api/v1/chats/chat-1/sessions?id=session-1&name=Demo&page=1&page_size=100&user_id=user-1")

    body = resp.json()
    assert captured == {
        "chat_id": "chat-1",
        "page": 1,
        "page_size": 100,
        "orderby": "create_time",
        "desc": True,
        "session_id": "session-1",
        "name": "Demo",
        "user_id": "user-1",
    }
    assert body["data"][0]["chat_id"] == "chat-1"
    assert body["data"][0]["messages"][0]["content"] == "hello"


def test_update_session_rejects_message_and_reference_changes(client, monkeypatch):
    """HTTP 契约式：所有权校验经真实 _owned_chat_exists 走 DialogService 桩。"""
    monkeypatch.setattr(chat_api.DialogService, "query", lambda _db, **_kw: [Obj(id="chat-1")])
    monkeypatch.setattr(chat_api.ConversationService, "query", lambda *_args, **_kwargs: [Obj(id="session-1")])

    messages = client.patch("/api/v1/chats/chat-1/sessions/session-1", json={"messages": []}).json()
    assert messages["message"] == "`messages` cannot be changed"

    reference = client.patch("/api/v1/chats/chat-1/sessions/session-1", json={"reference": []}).json()
    assert reference["message"] == "`reference` cannot be changed"


def test_session_completion_non_stream_reads_ids_from_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_api, "_owned_chat_exists", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_api, "get_uuid", lambda: "msg-1")
    conv = Obj(id="session-1", dialog_id="chat-1", message=[], reference=[])
    dialog = Obj(
        id="chat-1",
        tenant_id="tenant-1",
        llm_id="chat-model",
        tenant_llm_id=1,
        llm_setting={},
        kb_ids=[],
        prompt_config={},
    )
    updates = []
    monkeypatch.setattr(chat_api.ConversationService, "get_by_id", lambda _db, _session_id: conv)
    monkeypatch.setattr(chat_api.DialogService, "get_by_id", lambda _db, _chat_id: dialog)
    monkeypatch.setattr(
        chat_api.ConversationService,
        "update_by_id",
        lambda _db, _session_id, payload: updates.append(payload) or 1,
    )

    db_stub = AsyncSession()

    async def fake_async_chat(dialog_arg: Any, messages_arg: list[dict[str, Any]], db_arg: AsyncSession, stream: bool = True, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        assert dialog_arg is not dialog
        expected = {**dialog.to_dict(), "llm_setting": {"thinking": "disabled"}}
        assert {key: getattr(dialog_arg, key) for key in expected} == expected
        assert dialog_arg.llm_setting is not dialog.llm_setting
        dialog_arg.llm_setting["max_tokens"] = 0
        assert db_arg is db_stub
        assert stream is False
        assert messages_arg == [{"role": "user", "content": "hi", "id": "msg-1"}]
        assert kwargs == {"session_id": "session-1", "trace_user_id": "tenant-1"}
        yield {"answer": "ok", "reference": {}, "audio_binary": None, "final": True}

    monkeypatch.setattr(chat_api, "async_chat", fake_async_chat)

    class RequestStub:
        @staticmethod
        def model_dump(exclude_unset=True):
            return {
                "chat_id": "chat-1",
                "session_id": "session-1",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
            }

    response = asyncio.run(
        chat_api.session_completion(
            RequestStub(),
            db=db_stub,
            tenant_id="tenant-1",
        )
    )
    body = json.loads(response.body)

    assert body["data"]["answer"] == "ok"
    assert body["data"]["session_id"] == "session-1"
    assert body["data"]["chat_id"] == "chat-1"
    assert body["data"]["id"] == "msg-1"
    assert updates
    assert dialog.llm_setting == {}
    assert updates[0]["message"][-1]["content"] == "ok"


def test_direct_completion_uses_registered_default_model_id(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    model_id = "b" * 32

    def get_default(session: Session, tenant_id: str, capability: str) -> dict[str, str]:
        assert (session, tenant_id, capability) == (db, "tenant-1", "chat")
        return {"id": model_id, "llm_name": "display-name", "llm_factory": "OpenAI"}

    monkeypatch.setattr(chat_api, "get_tenant_default_model_by_type", get_default)
    dialog = chat_api._build_default_completion_dialog(db, "tenant-1", "")
    assert dialog.llm_id == dialog.tenant_llm_id == model_id


def test_related_questions_uses_search_chat_config(monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession) -> None:
    monkeypatch.setattr(chat_api.UserTenantService, "get_membership", lambda *_a, **_kw: Obj(role="owner"))
    monkeypatch.setattr(chat_api.TenantService, "get_or_none", lambda *_a, **_kw: Obj(id="tenant-1", status="1"))
    captured: dict[str, Any] = {}
    model_id = "5" * 32
    monkeypatch.setattr(
        chat_api.SearchService,
        "get_detail",
        lambda _db, _search_id: {
            "tenant_id": "tenant-1",
            "search_config": {
                "chat_id": model_id,
                "llm_setting": {"temperature": 0.4, "parameter": {"ignored": True}},
            },
        },
    )

    def fake_get_model_config(db: Session, tenant_id: str, model_type: str, model_name: str) -> dict[str, str]:
        captured["model_lookup"] = (db, tenant_id, model_type, model_name)
        return {"id": model_id}

    monkeypatch.setattr(chat_api, "get_model_config_by_type_and_name", fake_get_model_config)
    monkeypatch.setattr(chat_api, "get_tenant_default_model_by_type", lambda *_args: {"id": "default"})
    monkeypatch.setattr(chat_api, "load_prompt", lambda name: f"prompt:{name}")

    class FakeLLMBundle:
        def __init__(self, db: Session, tenant_id: str, config: dict[str, Any]) -> None:
            self.db = db
            captured["bundle"] = (db, tenant_id, config)

        async def async_chat(self, prompt: str, messages: list[dict[str, Any]], gen_conf: dict[str, Any]) -> str:
            captured["chat"] = (prompt, messages, gen_conf)
            return "1. first term\n2. second term\nnot numbered"

    monkeypatch.setattr(chat_api, "LLMBundle", FakeLLMBundle)

    response = asyncio.run(
        chat_api.recommendation(
            chat_api.RelatedQuestionsRequest(question="hybrid search", search_id="search-1"),
            db=async_db,
            tenant_id="tenant-1",
        )
    )
    body = json.loads(response.body)

    assert captured["model_lookup"][1:] == ("tenant-1", "chat", model_id)
    assert captured["bundle"][1:] == ("tenant-1", {"id": model_id})
    assert captured["chat"][0] == "prompt:related_question"
    assert captured["chat"][1][0]["content"] == "\nKeywords: hybrid search\nRelated search terms:\n    "
    assert captured["chat"][2] == {"temperature": 0.4, "top_p": 0.3, "frequency_penalty": 0.7, "presence_penalty": 0.4}
    assert body["data"] == ["first term", "second term"]


def test_chat_restful_routes_cover_ragflow_6baf74af_endpoints() -> None:
    routes = {(route.path, method) for route in chat_api.router.routes for method in getattr(route, "methods", set())}

    assert ("/chat/audio/speech", "POST") in routes
    assert ("/chat/audio/transcription", "POST") in routes
    assert ("/chat/mindmap", "POST") in routes
    assert ("/chat/recommendation", "POST") in routes
    assert ("/chat/completions", "POST") in routes
    assert ("/chats/{chat_id}/sessions/{session_id}", "PATCH") in routes

    # 无消费者的旧路由（含会话 PUT）保持退出；滞后文档不构成恢复依据。
    assert ("/chats/tts", "POST") not in routes
    assert ("/chats/transcriptions", "POST") not in routes
    assert ("/chats/mindmap", "POST") not in routes
    assert ("/chats/related_questions", "POST") not in routes
    assert ("/chats/ask", "POST") not in routes
    assert ("/chats/{chat_id}/sessions/{session_id}", "PUT") not in routes
    assert ("/chats/{chat_id}/sessions/{session_id}/completions", "POST") not in routes


def test_legacy_conversation_app_remains_deprecated_for_compatibility():
    assert _LEGACY_CONVERSATION_APP_PATH.exists()
    source = _LEGACY_CONVERSATION_APP_PATH.read_text(encoding="utf-8")
    assert "/v1/conversation/*" in source
    assert "deprecated=True" in source


@pytest.mark.parametrize("page", ["-1", "1.5", "1.0", "NaN", "inf", "true", ""])
def test_session_invalid_page_stops_before_session_lookup(client: Any, monkeypatch: pytest.MonkeyPatch, page: str) -> None:
    import sys

    route = sys.modules["api.apps.restful_apis.chat"]
    calls: list[tuple[Any, ...]] = []

    def allowed(db: Any, tenant_id: str, chat_id: str) -> bool:
        calls.append(("owner", chat_id))
        return chat_id == "chat-1"

    def sessions(db: Any, chat_id: str, number: int, size: int, *rest: Any) -> list[dict[str, Any]]:
        calls.append(("list", chat_id, number, size))
        return []

    monkeypatch.setattr(route, "_owned_chat_exists", allowed)
    monkeypatch.setattr(route.ConversationService, "get_list", sessions)
    response = client.get("/api/v1/chats/chat-1/sessions", params={"page": page})
    assert response.status_code == 422 and response.json()["detail"][0]["loc"] == ["query", "page"]
    assert client.get("/api/v1/chats/other/sessions", params={"page": page}).status_code == 422
    assert calls == []
    assert client.get("/api/v1/chats/chat-1/sessions").json()["data"] == []
    assert client.get("/api/v1/chats/other/sessions").json()["code"] == 109
    assert calls == [("owner", "chat-1"), ("list", "chat-1", 1, 30), ("owner", "other")]


def test_comparison_requires_own_history_and_no_saved_session() -> None:
    from pydantic import ValidationError

    data = {"question": "Compare", "chat_id": "app"}
    request = chat_api.SessionCompletionRequest
    request.model_rebuild(_types_namespace=vars(chat_api))
    assert request(**data).store_history_messages is True
    ephemeral = {"chat_id": "app", "messages": [{"role": "user", "content": "Compare"}], "store_history_messages": False}
    assert request(**ephemeral).store_history_messages is False
    with pytest.raises(ValidationError):
        request(**data, store_history_messages=False)
    for updates in (
        {"session_id": "stored"},
        {"conversation_id": "stored"},
        {"pass_all_history_messages": False},
        {"pass_all_history_messages": True},
        {"store_history_messages": True},
        {"pass_all_history": True},
        {"store_history": False},
        {"store_history_messages": "false"},
        {"store_history_messages": None},
    ):
        with pytest.raises(ValidationError):
            request(**{**ephemeral, **updates})


@pytest.mark.parametrize(
    ("sources", "params", "expected"),
    [
        ([], [], [{"key": "date", "optional": True}]),
        (["dataset"], [], [{"key": "knowledge", "optional": False}, {"key": "date", "optional": True}]),
        ([], [{"key": "topic", "optional": False}], [{"key": "topic", "optional": False}, {"key": "date", "optional": True}]),
        ([], [{"key": "date", "optional": False, "label": "Saved"}], [{"key": "date", "optional": False, "label": "Saved"}]),
    ],
)
def test_create_date_parameter_is_reserved_once(sources: list[str], params: list[dict[str, Any]], expected: list[dict[str, Any]]) -> None:
    req = {"kb_ids": sources, "prompt_config": {"system": "Use {knowledge} on {date}", "parameters": params}}
    chat_api._apply_prompt_defaults(req)
    chat_api._apply_prompt_defaults(req)
    assert req["prompt_config"]["parameters"] == expected
