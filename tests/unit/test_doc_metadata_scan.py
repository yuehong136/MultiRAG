"""Aggregate across the exact authorized KB set, including secondary owners."""

import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.metadata_store_sql import SqlMetadataStore


@pytest.mark.parametrize("kb_ids", [["one", "two", "one"], ["two", "one"]])
def test_scope_per_owner_and_propagate_late_failure(db: Session, monkeypatch: pytest.MonkeyPatch, kb_ids: list[str]) -> None:
    execute = Mock()
    monkeypatch.setattr(db, "execute", execute)
    execute.return_value.all.return_value = [SimpleNamespace(id=kb, tenant_id=kb + "-owner") for kb in ("one", "two")]
    rows = Mock()
    rows.list_by_kb_ids.side_effect = [[("a", {"name": ["same"]})], [("b", {"name": "same"})]]
    monkeypatch.setattr(DocMetadataService, "_store", staticmethod(lambda: rows))

    assert DocMetadataService.get_flatted_meta_by_kbs(db, kb_ids) == {"name": {"same": ["a", "b"]}}
    assert [call.args[1:] for call in rows.list_by_kb_ids.call_args_list] == [("one-owner", ["one"]), ("two-owner", ["two"])]
    rows.list_by_kb_ids.side_effect = [[("a", {"name": "same"})], RuntimeError("backend unavailable")]
    with pytest.raises(RuntimeError, match="backend unavailable"):
        DocMetadataService.get_flatted_meta_by_kbs(db, kb_ids)
    rows.list_by_kb_ids.reset_mock()
    assert DocMetadataService.get_flatted_meta_by_kbs(db, [*kb_ids, "missing"]) == {}
    rows.list_by_kb_ids.assert_not_called()


@pytest.mark.parametrize("size", [99999, 100000, 100001])
def test_sql_warning_counts_rows_across_owners_without_payloads(db: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, size: int) -> None:
    store = SqlMetadataStore()
    monkeypatch.setattr(DocMetadataService, "_metadata_groups", staticmethod(lambda *_: {"first": ["one"], "second": ["two"]}))
    monkeypatch.setattr(DocMetadataService, "_store", staticmethod(lambda: store))
    stream = Mock(side_effect=[(("first", {"private-field": "private-value"}) for _ in range(1)), ((str(i), {}) for i in range(size - 1))])
    monkeypatch.setattr(store, "iter_by_kb_ids", stream)

    with caplog.at_level(logging.DEBUG, logger=DocMetadataService.__module__):
        assert DocMetadataService.get_flatted_meta_by_kbs(db, ["one", "two"]) == {"private-field": {"private-value": ["first"]}}
    assert [call.args[1:] for call in stream.call_args_list] == [("first", ["one"]), ("second", ["two"])]
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING and record.name == DocMetadataService.__module__]
    assert len(warnings) == int(size >= 100000)
    assert all(str(size) in record.getMessage() for record in warnings)
    assert "private-field" not in caplog.text and "private-value" not in caplog.text


@pytest.mark.parametrize("last_page", [None, {}, ([], 1005), ([{"id": "truncated"}], 1005)])
def test_offset_scan_rejects_missing_or_short_final_page(monkeypatch: pytest.MonkeyPatch, last_page: object) -> None:
    from api.db.services.metadata_store_engine import EngineMetadataStore
    from common import settings

    connector = Mock()
    connector.index_exist.return_value = True
    connector.search.side_effect = [SimpleNamespace(total=1005, chunks=[{"id": str(i)} for i in range(1000)]), last_page]
    monkeypatch.setattr(settings, "DOC_ENGINE", "oceanbase")
    monkeypatch.setitem(settings.__dict__, "docStoreConn", connector)
    with pytest.raises(RuntimeError, match="metadata search"):
        EngineMetadataStore._search_all("index", {"kb_id": ["one"]}, ["one"])
    assert [call.kwargs["offset"] for call in connector.search.call_args_list] == [0, 1000]
    assert all(call.kwargs["order_by"].fields == [("id", 0)] for call in connector.search.call_args_list)
