"""related_questions 四路由契约（§11 Phase 2 任务 4）。

REST/SDK 的 code/data 与 legacy retcode/retmsg/data 两套响应形状分别钉住；
LLMBundle 打桩带 instances 追踪，AsyncSession 化后断言 facade 剥离（db is None）。
"""

import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api.db.services.search_service import SearchService
from api.db.services.user_service import UserTenantService


def _route_module(name: str):
    return sys.modules[name]


class _FakeBundle:
    instances: list["_FakeBundle"] = []

    def __init__(self, db, tenant_id, model_config, **kwargs):
        self.db = db
        self.tenant_id = tenant_id
        type(self).instances.append(self)

    async def async_chat(self, prompt, messages, gen_conf):
        return "1. 相关词一\n2. 相关词二\n非编号行忽略"


@pytest.fixture
def rq_stubs(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> type[_FakeBundle]:
    _FakeBundle.instances = []
    for mod_name in ("api.apps.restful_apis.bot", "api.apps.restful_apis.chat", "api.apps.conversation"):
        mod = _route_module(mod_name)
        monkeypatch.setattr(mod, "LLMBundle", _FakeBundle)
        monkeypatch.setattr(mod, "get_tenant_default_model_by_type", lambda s, tid, t: {"llm_name": "default-m"})
        monkeypatch.setattr(mod, "get_model_config_by_type_and_name", lambda s, tid, t, name: {"llm_name": name})
        if mod_name == "api.apps.restful_apis.chat":
            monkeypatch.setattr(mod.TenantService, "get_or_none", lambda *_a, **_kw: SimpleNamespace(id="tenant-unit", status="1"))
    monkeypatch.setattr(SearchService, "get_detail", classmethod(lambda cls, s, sid: {"tenant_id": "tenant-unit", "search_config": {}}))
    monkeypatch.setattr(UserTenantService, "get_membership", classmethod(lambda cls, s, **kwargs: SimpleNamespace(role="owner")))
    return _FakeBundle


@pytest.fixture
def auth_client(client):
    from api.utils.api_utils import async_beta_token_required, async_token_required, beta_token_required, token_required

    client.app.dependency_overrides[token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[async_token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[beta_token_required] = lambda: "tenant-unit"
    client.app.dependency_overrides[async_beta_token_required] = lambda: "tenant-unit"
    return client


def test_sdk_related_questions_shape(auth_client, rq_stubs):
    resp = auth_client.post("/api/v1/sessions/related_questions", json={"question": "kw"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"] == ["相关词一", "相关词二"]


def test_chat_api_related_questions_shape(auth_client, rq_stubs):
    resp = auth_client.post("/api/v1/chat/recommendation", json={"question": "kw", "search_id": "s1"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"] == ["相关词一", "相关词二"]


def test_searchbot_related_questions_embedded_legacy_shape(auth_client, rq_stubs):
    resp = auth_client.post("/api/v1/searchbots/related_questions", json={"question": "kw", "search_id": "s1"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["retcode"] == 0
    assert body["retmsg"] == "success"
    assert body["data"] == ["相关词一", "相关词二"]


def test_conversation_related_questions_legacy_shape(auth_client, rq_stubs):
    resp = auth_client.post("/v1/conversation/related_questions", json={"question": "kw", "search_id": "s1"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["retcode"] == 0
    assert body["retmsg"] == "success"
    assert body["data"] == ["相关词一", "相关词二"]


def test_related_questions_bundles_strip_facade(auth_client, rq_stubs):
    """四路由的 LLMBundle 全部经 run_sync 构造后剥离 facade（db is None，AGENTS.md 规约）。"""
    for path, payload in [
        ("/api/v1/sessions/related_questions", {"question": "kw"}),
        ("/api/v1/chat/recommendation", {"question": "kw", "search_id": "s1"}),
        ("/api/v1/searchbots/related_questions", {"question": "kw", "search_id": "s1"}),
        ("/v1/conversation/related_questions", {"question": "kw", "search_id": "s1"}),
    ]:
        assert auth_client.post(path, json=payload).status_code == 200

    assert len(rq_stubs.instances) == 4
    assert all(bundle.db is None for bundle in rq_stubs.instances)


@pytest.mark.parametrize(("path", "code"), [("chat/recommendation", "code"), ("searchbots/related_questions", "retcode")])
def test_recommendations_share_generation_without_private_thoughts(auth_client: TestClient, rq_stubs: type[_FakeBundle], monkeypatch: pytest.MonkeyPatch, path: str, code: str) -> None:
    settings = {"temperature": 0, "parameter": {"ignored": True}}
    monkeypatch.setattr(SearchService, "get_detail", classmethod(lambda *_: {"tenant_id": "tenant-unit", "search_config": {"llm_setting": settings}}))

    async def generate(self: _FakeBundle, prompt: str, messages: list[dict[str, str]], gen_conf: dict[str, object]) -> str:
        assert self.db is None
        assert gen_conf == {"temperature": 0, "top_p": 0.3, "frequency_penalty": 0.7, "presence_penalty": 0.4}
        assert messages == [{"role": "user", "content": "\nKeywords: trees\nRelated search terms:\n    "}]
        gen_conf.clear()
        return "<think>\n1. hidden\n<think>nested</think>\n2. still hidden\n</think>\n 10. first\n12. next\n13.   \n<think>\n14. secret"

    monkeypatch.setattr(rq_stubs, "async_chat", generate)
    for question in ["", "  "]:
        response = auth_client.post("/api/v1/" + path, json={"question": question})
        assert response.json()[code] != 0
    assert not rq_stubs.instances
    response = auth_client.post("/api/v1/" + path, json={"question": "trees", "search_id": "s1"})
    assert response.json()[code] == 0
    assert response.json()["data"] == ["first", "next"]
    assert settings == {"temperature": 0, "parameter": {"ignored": True}}
