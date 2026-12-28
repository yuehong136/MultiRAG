"""Engine metadata whole-map replacement through the real ES/OS connectors."""

import inspect
import logging
from typing import Any
from unittest.mock import Mock

import pytest

from api.db.services.metadata_store_engine import EngineMetadataStore
from common import settings
from core.utils.es_conn import ESConnection
from core.utils.opensearch_conn import OSConnection


@pytest.fixture(params=[ESConnection, OSConnection])
def es_store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> tuple[EngineMetadataStore, Any, Mock]:
    cls = inspect.getclosurevars(request.param).nonlocals["cls"]
    connector = object.__new__(cls)
    client = Mock()
    connector.es = connector.os = client
    connector.logger = logging.getLogger(__name__)
    client.get.return_value = {"_source": {"id": "d1", "kb_id": "kb1"}}
    client.update.return_value = {"result": "updated", "_shards": {"total": 1, "successful": 1, "failed": 0}}
    client.bulk.return_value = {"errors": False, "items": [{"index": {"_id": "d1", "status": 201}}]}
    client.indices.refresh.return_value = {"_shards": {"total": 1, "successful": 1, "failed": 0}}
    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", False)
    monkeypatch.setattr(settings, "DOC_ENGINE_OCEANBASE", False)
    monkeypatch.setattr(settings, "docStoreConn", connector)
    return EngineMetadataStore(), connector, client


@pytest.mark.parametrize("metadata", [{"author": "ada"}, {}])
def test_upsert_replaces_whole_map(db: Any, es_store: tuple[EngineMetadataStore, Any, Mock], metadata: dict[str, Any]) -> None:
    store, _, client = es_store
    assert store.upsert(db, "d1", "t1", "kb1", metadata) is True
    call = client.update.call_args.kwargs
    assert call["index"] == "multirag_doc_meta_t1" and call["id"] == "d1"
    assert call["refresh"] is True
    assert call["body"] == {"script": {"source": "ctx._source.meta_fields = params.meta_fields", "params": {"meta_fields": metadata}}}
    client.bulk.assert_not_called()


def test_upsert_inserts_absent_document(db: Any, es_store: tuple[EngineMetadataStore, Any, Mock], monkeypatch: pytest.MonkeyPatch) -> None:
    store, connector, client = es_store
    monkeypatch.setattr(connector, "get", lambda *args: None)
    assert store.upsert(db, "d1", "t1", "kb1", {"author": "ada"}) is True
    client.update.assert_not_called()
    call = client.bulk.call_args.kwargs
    assert call["refresh"] == "wait_for"
    assert call.get("operations", call.get("body"))[1] == {"id": "d1", "kb_id": "kb1", "meta_fields": {"author": "ada"}}


@pytest.mark.parametrize("fault", ["replace", "get", "scope"])
def test_upsert_failure_never_falls_back_to_destructive_write(db: Any, es_store: tuple[EngineMetadataStore, Any, Mock], fault: str) -> None:
    store, _, client = es_store
    if fault == "replace":
        client.update.side_effect = RuntimeError("script rejected")
    elif fault == "get":
        client.get.side_effect = RuntimeError("read failed")
    else:
        client.get.return_value = {"_source": {"id": "d1", "kb_id": "foreign"}}
    assert store.upsert(db, "d1", "t1", "kb1", {"author": "ada"}) is False
    client.bulk.assert_not_called()
    client.delete_by_query.assert_not_called()


def test_insert_uses_bulk_visibility_without_another_refresh(db: Any, es_store: tuple[EngineMetadataStore, Any, Mock], monkeypatch: pytest.MonkeyPatch) -> None:
    store, connector, client = es_store
    monkeypatch.setattr(connector, "get", lambda *args: None)
    client.indices.refresh.side_effect = RuntimeError("refresh failed")
    assert store.upsert(db, "d1", "t1", "kb1", {"author": "ada"}) is True
    client.indices.refresh.assert_not_called()


@pytest.mark.parametrize("result", ["updated", "created", "deleted", "rejected", "failed-shard", "malformed"])
def test_scoped_patch_only_sets_requested_fields(db: Any, es_store: tuple[EngineMetadataStore, Any, Mock], result: str) -> None:
    store, _, client = es_store
    changes = {} if result == "deleted" else {"tag": False}
    response = client.update.return_value
    if result == "failed-shard":
        response["_shards"]["failed"] = 1
    elif result == "malformed":
        response.pop("_shards")
    else:
        response["result"] = result
    assert store.patch(db, "d1", "t1", "kb1", changes, ["old"]) is (result in {"updated", "created", "deleted"})
    params = client.update.call_args.kwargs
    assert (params["index"], params["id"], params["refresh"]) == ("multirag_doc_meta_t1", "d1", "wait_for")
    assert params["body"]["script"]["params"] == {"id": "d1", "kb": "kb1", "removed": ["old"], "changes": changes}
    if changes:
        assert params["body"]["upsert"] == {"id": "d1", "kb_id": "kb1", "meta_fields": changes}
    else:
        assert "upsert" not in params["body"]
    client.bulk.assert_not_called()
    client.delete_by_query.assert_not_called()


@pytest.mark.parametrize("infinity", [False, True])
@pytest.mark.parametrize("case", ["existing", "insert", "delete", "foreign", "failed"])
def test_json_cell_patch_locks_owner_and_reads_fresh_row(db: Any, monkeypatch: pytest.MonkeyPatch, infinity: bool, case: str) -> None:
    connector = Mock()
    monkeypatch.setattr(db, "scalar", Mock(return_value="d"))
    monkeypatch.setattr(db, "commit", Mock())
    monkeypatch.setattr(db, "rollback", Mock())
    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", infinity)
    monkeypatch.setattr(settings, "DOC_ENGINE_OCEANBASE", not infinity)
    monkeypatch.setattr(settings, "docStoreConn", connector)
    connector.get.return_value = None if case == "insert" else {"id": "d", "kb_id": "other" if case == "foreign" else "kb", "meta_fields": '{"old": 1}' if case == "delete" else '{"old":1,"fresh":2}'}
    connector.insert.return_value = []
    connector.delete.return_value = 1
    connector.update.return_value = case != "failed"
    changes = {} if case == "delete" else {"tag": False}
    assert EngineMetadataStore().patch(db, "d", "tenant", "kb", changes, ["old"]) is (case not in {"foreign", "failed"})
    assert "FOR UPDATE" in str(db.scalar.call_args.args[0])
    index = "multirag_doc_meta_tenant"
    connector.get.assert_called_once_with("d", index, ["kb"])
    if case == "existing":
        connector.update.assert_called_once_with({"id": "d", "kb_id": "kb"}, {"meta_fields": {"fresh": 2, "tag": False}}, index, "")
        connector.delete.assert_not_called()
    elif case == "insert":
        connector.insert.assert_called_once_with([{"id": "d", "kb_id": "kb", "meta_fields": changes}], index, "" if infinity else "kb")
    elif case == "delete":
        connector.delete.assert_called_once_with({"id": "d", "kb_id": "kb"}, index, "")
    else:
        db.rollback.assert_called_once()
        db.commit.assert_not_called()
        connector.insert.assert_not_called()
        connector.delete.assert_not_called()
