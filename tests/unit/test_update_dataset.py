"""
Dataset RESTful service 层单元测试 —— update_dataset
对齐 ragflow test_dataset_mangement/test_update_dataset.py 场景，
覆盖 connectors / pipeline 切换 / folder 重命名 / embedding 约束 / tag 守卫。
共享 fixtures（db / fake_kb）见 tests/unit/conftest.py。
"""

from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import Update
from sqlalchemy.orm import Session

import api.apps.services.dataset_api_service as svc


def _patch_update_common(monkeypatch: pytest.MonkeyPatch, kb: Any, captured_update: dict[str, Any]) -> None:
    def execute(_db: Session, statement: Any) -> Mock:
        if isinstance(statement, Update) and statement.table.name == svc.Knowledgebase.__tablename__:
            captured_update.update(statement.compile().params)
        return Mock(mappings=lambda: [])

    def refresh(_db: Session, instance: Any) -> None:
        assert instance is kb
        for key, value in captured_update.items():
            if hasattr(kb, key):
                setattr(kb, key, value)

    monkeypatch.setattr(Session, "execute", execute)
    monkeypatch.setattr(Session, "refresh", refresh)

    def fetch_for_settings(db: Session, dataset_id: str, user_id: str, *, lock: bool) -> tuple[Any, bool]:
        assert dataset_id == "kb1" and user_id == kb.tenant_id and lock
        return kb, True

    monkeypatch.setattr(svc.KnowledgebaseService, "get_for_settings", fetch_for_settings)
    monkeypatch.setattr(svc.KnowledgebaseService, "name_exists", lambda d, **kw: None)
    monkeypatch.setattr(svc, "ensure_tenant_model_id_for_params", lambda d, tid, p: p)
    monkeypatch.setattr(svc, "remap_dictionary_keys", lambda d: d)
    monkeypatch.setattr(svc, "deep_merge", lambda a, b: {**(a or {}), **(b or {})})
    monkeypatch.setattr(svc, "get_parser_config", lambda pid, pc: {"x": 1})


def test_update_no_props(db):
    ok, msg = svc.update_dataset(db, "t1", "kb1", {})
    assert ok is False
    assert msg == "no properties were modified"


def test_update_permission_error(monkeypatch, db):
    monkeypatch.setattr(svc.KnowledgebaseService, "get_for_settings", lambda db, dataset_id, user_id, *, lock: None)
    ok, msg = svc.update_dataset(db, "t1", "kb1", {"description": "x"})
    assert ok is False
    assert "lacks permission" in msg


def test_update_success_and_name_rename_folder(monkeypatch, db, fake_kb):
    kb = fake_kb(name="old")
    cap = {}
    _patch_update_common(monkeypatch, kb, cap)
    flushed = Mock()
    monkeypatch.setattr(db, "flush", flushed)
    executed = Mock(return_value=Mock(mappings=lambda: []))
    monkeypatch.setattr(db, "execute", executed)

    ok, data = svc.update_dataset(db, "t1", "kb1", {"name": "new"})
    assert ok is True
    assert kb.name == "new"
    flushed.assert_called_once_with([kb])
    folder = executed.call_args_list[0].args[0]
    assert folder.table.name == svc.File.__tablename__
    assert folder.compile().params["name"] == "new"


def test_update_duplicate_name(monkeypatch, db, fake_kb):
    kb = fake_kb(name="old")
    cap = {}
    _patch_update_common(monkeypatch, kb, cap)
    monkeypatch.setattr(svc.KnowledgebaseService, "name_exists", lambda d, **kw: fake_kb(name="new"))
    ok, msg = svc.update_dataset(db, "t1", "kb1", {"name": "new"})
    assert ok is False
    assert "already exists" in msg


def test_update_embedding_can_switch_when_chunks_exist(monkeypatch: pytest.MonkeyPatch, db: Session, fake_kb: Callable[..., Any]) -> None:
    kb = fake_kb(embd_id="old@f", chunk_num=5)
    cap = {}
    _patch_update_common(monkeypatch, kb, cap)
    monkeypatch.setattr(svc, "verify_embedding_availability", lambda *_: (True, ""))
    ok, _ = svc.update_dataset(db, "t1", "kb1", {"embedding_model": "new@f"})
    assert ok is True
    assert cap["embd_id"] == "new@f"


def test_update_pipeline_shift_clears_pipeline_id(monkeypatch, db, fake_kb):
    """从 pipeline dataset 切回普通 parser 时清空 pipeline_id（对标 8d4a3d0d）。"""
    kb = fake_kb(pipeline_id="p" * 32, parser_id="naive")
    cap = {}
    _patch_update_common(monkeypatch, kb, cap)
    ok, _ = svc.update_dataset(db, "t1", "kb1", {"chunk_method": "qa"})
    assert ok is True
    assert cap.get("pipeline_id") == ""


def test_update_links_connectors_only_when_provided(monkeypatch: pytest.MonkeyPatch, db: Session, fake_kb: Callable[..., Any]) -> None:
    kb = fake_kb()
    cap = {}
    _patch_update_common(monkeypatch, kb, cap)
    linked = []
    monkeypatch.setattr(svc.Connector2KbService, "link_connectors", lambda d, kb_id, conns, tid: linked.append(conns) or "")

    monkeypatch.setattr(db, "scalars", lambda stmt: ["c1"])
    monkeypatch.setattr(db, "execute", Mock(return_value=Mock(mappings=lambda: [{"id": "c1", "auto_parse": "1"}])))
    ok, data = svc.update_dataset(db, "t1", "kb1", {"description": "x", "connectors": [{"id": "c1"}]})
    assert ok is True
    assert linked == [[{"id": "c1"}]]
    assert data["connectors"] == [{"id": "c1", "auto_parse": "1"}]


def test_update_no_connector_link_when_absent(monkeypatch, db, fake_kb):
    kb = fake_kb()
    cap = {}
    _patch_update_common(monkeypatch, kb, cap)
    linked = []
    monkeypatch.setattr(svc.Connector2KbService, "link_connectors", lambda d, kb_id, conns, tid: linked.append(conns) or "")

    ok, _ = svc.update_dataset(db, "t1", "kb1", {"description": "x"})
    assert ok is True
    # 未显式传 connectors → 不调用 link，避免误清空已有关联
    assert linked == []


@pytest.mark.parametrize("infinity", [False, True])
def test_update_rejects_retired_tag(monkeypatch: pytest.MonkeyPatch, db: Session, fake_kb: Callable[..., Any], infinity: bool) -> None:
    kb = fake_kb()
    cap = {}
    _patch_update_common(monkeypatch, kb, cap)
    monkeypatch.setattr(svc.settings, "DOC_ENGINE_INFINITY", infinity)
    ok, msg = svc.update_dataset(db, "t1", "kb1", {"chunk_method": "tag"})
    assert ok is False
    assert msg == svc.builtin_parser_error() and "tag" not in msg


def test_clearing_pipeline_does_not_reactivate_legacy_tag(monkeypatch: pytest.MonkeyPatch, db: Session, fake_kb: Callable[..., Any]) -> None:
    kb = fake_kb(parser_id="tag", pipeline_id="b" * 32)
    captured: dict[str, Any] = {}
    _patch_update_common(monkeypatch, kb, captured)
    ok, msg = svc.update_dataset(db, "t1", "kb1", {"ext": {"pipeline_id": ""}})
    assert ok is False and "supported builtin parser" in msg
    assert captured == {}
