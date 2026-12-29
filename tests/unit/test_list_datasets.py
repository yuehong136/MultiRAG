"""
Dataset RESTful service 层单元测试 —— list_datasets
对齐 ragflow test_dataset_mangement/test_list_datasets.py 场景，
覆盖 ids / owner_ids / keywords / parser_id 承接与 nickname/tenant_avatar 补全。
共享 fixtures（db）见 tests/unit/conftest.py。
"""

import types
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

import api.apps.services.dataset_api_service as svc


def _patch_list(monkeypatch: pytest.MonkeyPatch, kbs: list[dict[str, Any]], capture: dict[str, Any]) -> None:
    monkeypatch.setattr(svc.KnowledgebaseService, "get_kb_by_id", lambda d, kb_id, tid: True)
    monkeypatch.setattr(svc.KnowledgebaseService, "get_kb_by_name", lambda d, name, tid: True)
    monkeypatch.setattr(svc.TenantService, "get_joined_tenants_by_user_id", lambda d, tid: [types.SimpleNamespace(tenant_id=tid)])

    def fake_get_list(
        d: Session,
        joined_tenant_ids: list[str],
        user_id: str,
        page: int,
        page_size: int,
        orderby: str,
        desc: bool,
        _id: str | None,
        name: str | None,
        keywords: str | None = None,
        parser_id: str | None = None,
        owner_ids: list[str] | None = None,
        ids: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        capture.update(joined_tenant_ids=joined_tenant_ids, owner_ids=owner_ids, ids=ids, user_id=user_id, keywords=keywords, parser_id=parser_id)
        return kbs, len(kbs)

    monkeypatch.setattr(svc.KnowledgebaseService, "get_list", fake_get_list)
    monkeypatch.setattr(svc, "remap_dictionary_keys", lambda d: d)


def test_list_basic_with_nickname(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    cap = {}
    kbs = [{"id": "k1", "tenant_id": "t1"}]
    _patch_list(monkeypatch, kbs, cap)
    user = types.SimpleNamespace(id="t1", to_dict=lambda: {"nickname": "alice", "avatar": "av"})
    monkeypatch.setattr(svc.UserService, "get_by_ids", lambda d, ids: [user])

    ok, res = svc.list_datasets(db, "t1", {"page": 1, "page_size": 30})
    assert ok is True
    assert cap["ids"] is None
    assert res["total"] == 1
    row = res["data"][0]
    assert row["nickname"] == "alice"
    assert row["tenant_avatar"] == "av"


def test_list_forwards_keywords_and_parser_id(monkeypatch, db):
    cap = {}
    _patch_list(monkeypatch, [], cap)
    monkeypatch.setattr(svc.UserService, "get_by_ids", lambda d, ids: [])

    ok, res = svc.list_datasets(db, "t1", {"keywords": "foo", "parser_id": "qa"})
    assert ok is True
    assert cap["keywords"] == "foo"
    assert cap["parser_id"] == "qa"


def test_list_owner_ids_narrow_the_authenticated_scope(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    cap = {}
    _patch_list(monkeypatch, [], cap)
    monkeypatch.setattr(svc.UserService, "get_by_ids", lambda d, ids: [])

    ok, _ = svc.list_datasets(db, "t1", {"owner_ids": ["tA", "tB"]})
    assert ok is True
    assert cap["user_id"] == "t1"
    assert cap["joined_tenant_ids"] == ["t1"]
    assert cap["owner_ids"] == ["tA", "tB"]
    ok, _ = svc.list_datasets(db, "t1", {"owner_ids": [" tA ", "\t", None, 0, "unknown"]})
    assert ok is True
    assert cap["owner_ids"] == ["tA", "unknown"]
    assert cap["user_id"] == "t1" and cap["joined_tenant_ids"] == ["t1"]


def test_list_checks_selected_ids_before_filters(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    captured: dict[str, Any] = {}
    _patch_list(monkeypatch, [], captured)
    allowed = Mock(return_value=False)
    monkeypatch.setattr(svc.KnowledgebaseService, "can_list_all", allowed)
    ids = ["first", "second"]
    request = {"ids": ids, "owner_ids": ["other"], "keywords": "Atlas", "parser_id": "qa", "page": 2, "page_size": 1}

    ok, _ = svc.list_datasets(db, "t1", request)
    assert not ok and not captured
    allowed.assert_called_once_with(db, ["t1"], "t1", ids)

    allowed.return_value = True
    assert svc.list_datasets(db, "t1", request) == (True, {"total": 0, "data": []})
    assert captured == {"joined_tenant_ids": ["t1"], "owner_ids": ["other"], "ids": ids, "user_id": "t1", "keywords": "Atlas", "parser_id": "qa"}


@pytest.mark.parametrize("args", [{"ids": []}, {"id": "a", "ids": ["b"]}])
def test_list_rejects_empty_or_conflicting_selection(monkeypatch: pytest.MonkeyPatch, db: Session, args: dict[str, Any]) -> None:
    captured: dict[str, Any] = {}
    _patch_list(monkeypatch, [], captured)
    ok, _ = svc.list_datasets(db, "t1", args)
    assert not ok and not captured


def test_list_permission_error_on_unknown_id(monkeypatch, db):
    monkeypatch.setattr(svc.KnowledgebaseService, "get_kb_by_id", lambda d, kb_id, tid: None)
    ok, msg = svc.list_datasets(db, "t1", {"id": "nope"})
    assert ok is False
    assert "lacks permission" in msg


@pytest.mark.parametrize("flag", [False, "false", "False", "0", "", 0, None, True, "true", 1, "1"])
def test_list_parsing_status_only_for_requested_page(monkeypatch: pytest.MonkeyPatch, db: Session, flag: Any) -> None:
    rows = [{"id": key, "tenant_id": "t1"} for key in ("a", "b")]
    _patch_list(monkeypatch, rows, {})
    monkeypatch.setattr(svc.UserService, "get_by_ids", lambda *_: [])
    counts = {"unstart_count": 2, "running_count": 1, "cancel_count": 3, "done_count": 0, "fail_count": 1}
    load = Mock(return_value={"a": counts})
    monkeypatch.setattr(svc.DocumentService, "get_parsing_status_by_kb_ids", load)
    ok, result = svc.list_datasets(db, "t1", {} if flag is None else {"include_parsing_status": flag})
    assert ok and result["total"] == 2
    first, second = result["data"]
    if flag in (True, "true", "1"):
        load.assert_called_once_with(db, ["a", "b"])
        assert {key: first[key] for key in counts} == counts
    else:
        load.assert_not_called()
        assert counts.keys().isdisjoint(first)
    assert counts.keys().isdisjoint(second)
    assert "parsing_status" not in first and "parsing_status" not in second


def test_list_empty_page_does_not_query_document_status(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    _patch_list(monkeypatch, [], {})
    load = Mock()
    monkeypatch.setattr(svc.DocumentService, "get_parsing_status_by_kb_ids", load)
    assert svc.list_datasets(db, "t1", {"include_parsing_status": True}) == (True, {"total": 0, "data": []})
    load.assert_not_called()
