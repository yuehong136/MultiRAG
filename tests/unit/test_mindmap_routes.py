"""gen_mindmap 服务与两条 mindmap 路由及退役入口契约（§11 Phase 2 任务 5）。

服务层：AsyncSession 化后全部 LLMBundle 经 run_sync 构造并剥离 facade（db is None）；
路由层：REST 的 code/data 与 legacy retcode/retmsg 两套形状分别钉住。
"""

import sys
import types

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.joint_services import tenant_model_service
from api.db.services import dialog_service
from api.db.services.dialog_service import gen_mindmap
from api.db.services.knowledgebase_service import KnowledgebaseService
from common import settings


def _route_module(name: str):
    return sys.modules[name]


class _FakeBundle(dialog_service.LLMBundle):
    instances: list["_FakeBundle"] = []

    def __init__(self, db, tenant_id, model_config, **kwargs):
        self.db = db
        self.tenant_id = tenant_id
        type(self).instances.append(self)


class _FakeMindMapExtractor:
    def __init__(self, chat_mdl):
        self.chat_mdl = chat_mdl

    async def __call__(self, contents):
        return types.SimpleNamespace(output={"id": "root", "children": contents})


def _fake_kb():
    return types.SimpleNamespace(
        id="kb1",
        tenant_id="tenant-unit",
        name="kb",
        tenant_embd_id="emb@F",
        embd_id="emb",
        parser_id="naive",
    )


@pytest.fixture
def mindmap_service_stubs(monkeypatch: pytest.MonkeyPatch) -> type[_FakeBundle]:
    _FakeBundle.instances = []
    kb = _fake_kb()

    async def _fake_retrieval(**kwargs):
        return {"chunks": [{"content_with_weight": "c1"}]}

    monkeypatch.setattr(KnowledgebaseService, "get_by_ids", classmethod(lambda cls, s, ids, cols=None: [kb]))
    monkeypatch.setattr(KnowledgebaseService, "ensure_same_embedding_model", classmethod(lambda cls, kbs, **kwargs: None))
    monkeypatch.setattr(dialog_service, "_resolve_model_config", lambda s, tid, inst, t, name: {"llm_name": "emb-m"})
    monkeypatch.setattr(dialog_service, "get_model_config_by_type_and_name", lambda s, tid, t, name: {"llm_name": name})
    monkeypatch.setattr(dialog_service, "get_tenant_default_model_by_type", lambda s, tid, t: {"llm_name": "chat-m"})
    monkeypatch.setattr(tenant_model_service, "LLMBundle", _FakeBundle)
    monkeypatch.setattr(dialog_service, "label_question", lambda s, q, kbs: [])
    monkeypatch.setattr(dialog_service, "MindMapExtractor", _FakeMindMapExtractor)
    monkeypatch.setattr(settings, "retriever", types.SimpleNamespace(retrieval=_fake_retrieval))
    return _FakeBundle


async def test_gen_mindmap_strips_all_bundles(async_db, mindmap_service_stubs):
    result = await gen_mindmap(async_db, "q", ["kb1"], "tenant-unit", {"rerank_id": "rk"})

    assert result == {"id": "root", "children": ["c1"]}
    assert len(mindmap_service_stubs.instances) == 3  # embd + chat + rerank
    assert all(bundle.db is None for bundle in mindmap_service_stubs.instances)


async def test_gen_mindmap_without_kb_returns_error(async_db, monkeypatch):
    monkeypatch.setattr(KnowledgebaseService, "get_by_ids", classmethod(lambda cls, s, ids, cols=None: []))

    assert await gen_mindmap(async_db, "q", [], "tenant-unit", {}) == {"error": "No KB selected"}


# ---------------------------------------------------------------------------
# 路由层（gen_mindmap 打桩，锁响应形状）
# ---------------------------------------------------------------------------


@pytest.fixture
def mindmap_route_stubs(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    async def _fake_gen_mindmap(db, question, kb_ids, tenant_id, search_config=None):
        return {"id": "root"}

    for mod_name in ("api.apps.restful_apis.bot", "api.apps.restful_apis.chat"):
        monkeypatch.setattr(_route_module(mod_name), "gen_mindmap", _fake_gen_mindmap)
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, s, kb_id, user_id: True))


@pytest.fixture
def auth_client(client):
    from api.utils.api_utils import async_beta_token_required, async_token_required, beta_token_required, token_required

    client.app.dependency_overrides[token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[async_token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[beta_token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[async_beta_token_required] = lambda: "tenant-unit"
    return client


def test_chat_api_mindmap_shape(auth_client, mindmap_route_stubs):
    resp = auth_client.post("/api/v1/chat/mindmap", json={"question": "q", "kb_ids": ["k"]})

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"] == {"id": "root"}


def test_sdk_searchbot_mindmap_legacy_shape(auth_client, mindmap_route_stubs):
    resp = auth_client.post("/api/v1/searchbots/mindmap", json={"question": "q", "kb_ids": ["k"]})

    assert resp.status_code == 200
    body = resp.json()
    assert body["retcode"] == 0
    assert body["data"] == {"id": "root"}


def test_conversation_mindmap_retired(auth_client: TestClient) -> None:
    assert auth_client.post("/v1/conversation/mindmap", json={"question": "q", "kb_ids": ["k"]}).status_code == 404
    assert "/v1/conversation/mindmap" not in auth_client.get("/openapi.json").json()["paths"]


def test_chat_mindmap_checks_search_and_all_merged_datasets(auth_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from common.constants import RetCode

    module = _route_module("api.apps.restful_apis.chat")
    generate = AsyncMock(return_value={"id": "root"})
    monkeypatch.setattr(module, "gen_mindmap", generate)
    payload = {"question": "q", "kb_ids": ["k", "added"], "search_id": "saved"}
    monkeypatch.setattr(module.SearchService, "get_detail", classmethod(lambda cls, s, key: {}))
    assert auth_client.post("/api/v1/chat/mindmap", json=payload).json()["code"] == RetCode.AUTHENTICATION_ERROR
    config = {"kb_ids": ["saved", "k"]}
    monkeypatch.setattr(module, "_search_configuration", lambda *_: ("owner", config))
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, s, key, actor: key != "saved"))
    assert auth_client.post("/api/v1/chat/mindmap", json=payload).json()["code"] == RetCode.AUTHENTICATION_ERROR
    generate.assert_not_awaited()
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, s, key, actor: True))
    assert auth_client.post("/api/v1/chat/mindmap", json=payload).json()["code"] == 0
    assert generate.await_args.args[2:4] == (["saved", "k", "added"], "owner")
    assert config == {"kb_ids": ["saved", "k"]}


async def test_mindmap_preserves_loaded_dataset_tenant_name_id_bindings(async_db: AsyncSession, mindmap_service_stubs: type[_FakeBundle], monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    rows = [types.SimpleNamespace(**{**vars(_fake_kb()), "id": identifier, "tenant_id": owner, "name": "name-" + identifier}) for identifier, owner in (("c", "other"), ("b", "owner"), ("a", "owner"))]
    monkeypatch.setattr(KnowledgebaseService, "get_by_ids", classmethod(lambda cls, s, ids, cols=None: rows))
    fetch = AsyncMock(return_value={"chunks": [{"content_with_weight": "c1"}]})
    monkeypatch.setattr(settings, "retriever", types.SimpleNamespace(retrieval=fetch))
    await gen_mindmap(async_db, "q", ["a", "b", "c"], "owner")
    assert fetch.call_args.kwargs["tenant_id"] == ["other", "owner", "owner"]
    assert fetch.call_args.kwargs["kb_names"] == ["name-c", "name-b", "name-a"]
    assert fetch.call_args.kwargs["kb_ids"] == ["c", "b", "a"]


@pytest.mark.parametrize("selector", [None, 0, False, " ", "unregistered"])
async def test_mindmap_invalid_selector_cannot_select_default(async_db: AsyncSession, mindmap_service_stubs: type[_FakeBundle], monkeypatch: pytest.MonkeyPatch, selector: object) -> None:
    from unittest.mock import Mock

    defaults = Mock(side_effect=AssertionError("Unexpected default"))
    monkeypatch.setattr(dialog_service, "get_tenant_default_model_by_type", defaults)
    with pytest.raises(ValueError, match="Invalid search model reference"):
        await gen_mindmap(async_db, "q", ["kb1"], "tenant-unit", {"chat_id": selector})
    defaults.assert_not_called()


@pytest.mark.parametrize("error", [LookupError("unavailable or foreign registration"), RuntimeError("provider unavailable"), PermissionError("denied")])
async def test_mindmap_existing_model_failure_never_selects_default(async_db: AsyncSession, mindmap_service_stubs: type[_FakeBundle], monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    from unittest.mock import AsyncMock, Mock

    selector = "a" * 32
    monkeypatch.setattr(async_db, "scalar", AsyncMock(return_value=selector))
    lookup = Mock(side_effect=error)
    defaults = Mock(side_effect=AssertionError("Unexpected default"))
    monkeypatch.setattr(dialog_service, "get_model_config_by_type_and_name", lookup)
    monkeypatch.setattr(dialog_service, "get_tenant_default_model_by_type", defaults)
    with pytest.raises(type(error)):
        await gen_mindmap(async_db, "q", ["kb1"], "tenant-unit", {"chat_id": selector})
    assert lookup.call_count == 1 and lookup.call_args.args[1:] == ("tenant-unit", "chat", selector)
    defaults.assert_not_called()
