"""chat RESTful CRUD/tts 路由契约测试（Phase 2.5 批次 5：AsyncSession 收口）。

14 条 CRUD 路由整函数体收进单一 run_sync 回调（envelope 在回调内产生，ORM 不逸出）；
tts 按同文件 transcriptions 判例：配置与 LLMBundle 构造 run_sync + facade 剥离，
同步流式产物经 iterate_in_threadpool 逐项在线程池拉取。
list_chats/list_sessions/update_session 的 HTTP 契约测试在 test_chat_restful_api.py
（由直调形态迁移）；依赖树测试全量扫 /api/v1/chats* 前缀，覆盖现在与未来的全部路由。
"""

import sys
import threading
from types import SimpleNamespace
from typing import Any

from sqlalchemy.orm import Session

from api.db.db_models import get_db
from api.db.services.dialog_service import DialogService
from api.db.services.llm_service import LLMBundle
from api.utils.api_utils import current_tenant_id
from common.constants import RetCode
from tests.unit.conftest import iter_api_routes


class Obj(SimpleNamespace):
    def to_dict(self):
        return dict(self.__dict__)


def _record(records, s):
    records.append({"session": s, "off_loop": threading.current_thread() is not threading.main_thread()})


def _assert_sync_facade(records):
    assert records
    for r in records:
        assert isinstance(r["session"], Session), f"同步 service 收到 {type(r['session']).__name__}，应为 sqlalchemy.orm.Session"


def _route_module():
    return sys.modules["api.apps.restful_apis.chat"]


def test_chat_create_uses_sync_facade(client, monkeypatch):
    records: list[dict] = []

    def _prepare(s, tenant_id, req):
        _record(records, s)
        assert tenant_id == "tenant-unit"
        return True, {"id": "chat-new", "name": req["name"], "tenant_id": tenant_id}

    monkeypatch.setattr(_route_module(), "_prepare_create_payload", _prepare)
    monkeypatch.setattr(_route_module(), "build_chat_response", lambda s, chat: _record(records, s) or {"id": chat.id, "name": chat.name})
    monkeypatch.setattr(DialogService, "save", classmethod(lambda cls, s, **kw: _record(records, s) or Obj(**kw)))
    monkeypatch.setattr(DialogService, "get_by_id", classmethod(lambda cls, s, cid: _record(records, s) or Obj(id=cid, name="Support Bot")))

    resp = client.post("/api/v1/chats", json={"name": "Support Bot"})

    body = resp.json()
    assert body["code"] == 0
    assert body["data"] == {"id": "chat-new", "name": "Support Bot"}
    _assert_sync_facade(records)


def test_chat_get_denies_non_member(client: Any, monkeypatch: Any) -> None:
    records: list[dict] = []
    monkeypatch.setattr(DialogService, "get_visible_by_id", classmethod(lambda cls, s, user_id, chat_id: _record(records, s)))

    body = client.get("/api/v1/chats/chat-1").json()

    assert body["code"] == int(RetCode.AUTHENTICATION_ERROR)
    assert body["message"] == "No authorization."
    assert body["data"] is False
    _assert_sync_facade(records)


def test_chat_delete_soft_deletes(client: Any, monkeypatch: Any) -> None:
    records: list[dict] = []
    updates: list[tuple] = []
    monkeypatch.setattr(DialogService, "filter_update", classmethod(lambda cls, s, filters, values: _record(records, s) or updates.append(([f.right.value for f in filters], values)) or True))

    body = client.delete("/api/v1/chats/chat-1").json()

    assert body["code"] == 0
    assert body["data"] is True
    assert updates == [(["chat-1", "tenant-unit", "1"], {"status": "0"})]  # 软删除置 INVALID
    _assert_sync_facade(records)


def test_chat_session_create_uses_prologue(client, monkeypatch):
    from api.db.services.conversation_service import ConversationService

    records: list[dict] = []
    monkeypatch.setattr(DialogService, "query", classmethod(lambda cls, s, **kw: _record(records, s) or [Obj(id="chat-1")]))
    monkeypatch.setattr(DialogService, "get_by_id", classmethod(lambda cls, s, cid: _record(records, s) or Obj(id=cid, prompt_config={"prologue": "Hi!"})))
    saved: list[dict] = []

    def _save(cls, s, **conv):
        _record(records, s)
        saved.append(conv)
        return Obj(**conv)

    monkeypatch.setattr(ConversationService, "save", classmethod(_save))
    monkeypatch.setattr(ConversationService, "get_by_id", classmethod(lambda cls, s, cid: _record(records, s) or Obj(**saved[0])))

    body = client.post("/api/v1/chats/chat-1/sessions", json={"name": " Demo ", "user_id": "spoofed"}).json()

    assert body["code"] == 0
    assert saved[0]["name"] == "Demo"
    assert saved[0]["message"] == [{"role": "assistant", "content": "Hi!"}]
    assert saved[0]["user_id"] != "spoofed"  # 会话归属取认证身份,body 不可伪造
    assert body["data"]["chat_id"] == "chat-1"
    _assert_sync_facade(records)


def test_chat_tts_streams_off_loop_with_stripped_bundle(client, monkeypatch):
    records: list[dict] = []
    monkeypatch.setattr(_route_module(), "get_tenant_default_model_by_type", lambda s, tid, t: _record(records, s) or {"llm_name": "tts-1"})

    stream_calls: list[dict] = []

    class _FakeBundle:
        def __init__(self, s, tenant_id, config):
            _record(records, s)
            self.db = s
            self.tenant_id = tenant_id
            self.config = config

        def speech_parts(self, text):
            return LLMBundle.speech_parts(SimpleNamespace(mdl=self), text)

        def tts(self, text):
            stream_calls.append({"text": text, "db": self.db, "off_loop": threading.current_thread() is not threading.main_thread()})
            yield b"chunk-" + text.encode()

    monkeypatch.setattr(_route_module(), "LLMBundle", _FakeBundle)

    resp = client.post("/api/v1/chat/audio/speech", json={"text": "你好。世界"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("audio/mpeg")
    assert resp.content == b"chunk-\xe4\xbd\xa0\xe5\xa5\xbdchunk-\xe4\xb8\x96\xe7\x95\x8c"
    assert [c["text"] for c in stream_calls] == ["你好", "世界"]
    for call in stream_calls:
        assert call["db"] is None  # facade 已剥离，不随 bundle 逸出 greenlet
        assert call["off_loop"] is True  # 同步 TTS 流在线程池拉取
    _assert_sync_facade(records)


def test_all_chat_routes_have_pure_async_dependency_tree(client: Any, route_dependency_calls: Any) -> None:
    """全量扫 /api/v1/chat* 前缀（含 6baf74af 改名后的 /chat/* 静态路由）：现在与未来的路由都不得回到同步轨。"""
    import api.apps as api_apps

    chat_routes = [(sorted(r.methods)[0], r.path) for r in iter_api_routes(client.app) if r.path.startswith(("/api/v1/chats", "/api/v1/chat/", "/api/v1/openai/"))]
    assert ("POST", "/api/v1/openai/{chat_id}/chat/completions") in chat_routes
    assert len(chat_routes) >= 21  # chat 面路由全部在册

    for method, path in chat_routes:
        calls = route_dependency_calls(client.app, method, path)
        assert get_db not in calls, f"{method} {path} 依赖树含同步 get_db"
        assert current_tenant_id not in calls, f"{method} {path} 依赖树含同步 current_tenant_id"
        assert api_apps.manager not in calls, f"{method} {path} 依赖树含同步 manager"


def test_chat_name_errors_and_byte_limit(client: Any) -> None:
    normalize = _route_module()._normalize_name
    assert normalize(None, required=False) == (None, None)
    assert normalize(None, required=True) == (None, "`name` is required.")
    assert normalize("  ", required=True) == (None, "`name` is required.")
    assert normalize("  ", required=False) == (None, "`name` cannot be empty.")
    assert normalize(3, required=False) == (None, "Chat name must be a string.")
    assert normalize(" 名" + "名" * 84 + " ", required=True) == ("名" * 85, None)
    assert normalize("名" * 86, required=True) == (None, "Chat name length is 258 which is larger than 255.")


def test_chat_retrieval_settings_keep_zero_and_reject_ambiguous_types(client: Any) -> None:
    validate = _route_module()._normalize_chat_retrieval_fields
    for value in (0, 0.0, False, "0"):
        fields = {"do_refer": value, "top_n": 0, "similarity_threshold": 0, "vector_similarity_weight": 0.0}
        assert validate(fields) is None
        assert fields == {"do_refer": "0", "top_n": 0, "similarity_threshold": 0, "vector_similarity_weight": 0}
    assert validate({"top_n": 1.0}) is None
    for name, values in {
        "top_n": [-1, 1.2, True, "1", None, float("nan"), float("inf"), 1 << 31],
        "similarity_threshold": [-1, 2, True, "0", None, float("nan")],
        "vector_similarity_weight": [-1, 2, True, "0", None, float("inf")],
        "do_refer": [2, "yes", [], {}, None],
    }.items():
        for value in values:
            assert validate({name: value}) == f"Invalid {name}"
