"""Manual metadata filters must consume the entire authorized snapshot."""

from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from api.db.services.doc_metadata_service import DocMetadataService
from common import settings
from common.doc_store.search_metadata import SearchMetadata
from common.metadata_utils import meta_filter


def _page(offset: int, total: int) -> dict[str, Any]:
    hits = [
        {"_id": f"doc-{i:05}", "_source": {"kb_id": "one" if i % 2 else "two", "meta_fields": {"canon": "0" if i < 30 else "1", "tail": i == total - 1}}}
        for i in range(offset, min(total, offset + 1000))
    ]
    return {"_scroll_id": f"cursor-{offset}", "timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": hits}}


@pytest.mark.parametrize("engine", ["elasticsearch", "opensearch"])
@pytest.mark.parametrize("total", [0, 12000, 12007])
def test_manual_negative_filter_reads_past_pushdown_cap(db: Session, monkeypatch: pytest.MonkeyPatch, engine: str, total: int) -> None:
    adapter = SearchMetadata()
    client = Mock()
    client.indices.exists.return_value = True
    client.search.return_value = _page(0, total)
    end = ((total + 999) // 1000) * 1000
    client.scroll.side_effect = [_page(offset, total) for offset in range(1000, end + 1, 1000)]
    monkeypatch.setattr(adapter, "_doc_meta_client", lambda: client)
    monkeypatch.setattr(settings, "DOC_ENGINE", engine)
    monkeypatch.setitem(settings.__dict__, "docStoreConn", adapter)
    monkeypatch.setattr(DocMetadataService, "_metadata_groups", staticmethod(lambda *_: {"tenant": ["one", "two"]}))

    directory = DocMetadataService.get_flatted_meta_by_kbs(db, ["one", "two"])
    params = client.search.call_args.kwargs
    assert params["index"] == "multirag_doc_meta_tenant"
    assert params["size"] == 1000 and params["allow_partial_search_results"] is False
    assert params["body"]["query"] == {"bool": {"filter": [{"terms": {"kb_id": ["one", "two"]}}]}}
    assert client.scroll.call_count == end // 1000
    client.clear_scroll.assert_called_once_with(scroll_id=f"cursor-{end}")
    if not total:
        assert directory == {}
        return
    assert len(directory["canon"]["0"]) == 30 and len(directory["canon"]["1"]) == total - 30
    ids = meta_filter(directory, [{"key": "canon", "op": "not in", "value": ["0"]}])
    assert len(ids) == total - 30 and set(ids) == {f"doc-{i:05}" for i in range(30, total)}
    assert meta_filter(directory, [{"key": "tail", "op": "=", "value": True}]) == [f"doc-{total - 1:05}"]


@pytest.mark.parametrize("fault", ["timeout", "foreign"])
def test_failed_last_page_releases_cursor_without_partial_results(db: Session, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    adapter = SearchMetadata()
    client = Mock()
    client.indices.exists.return_value = True
    client.search.return_value = _page(0, 10001)
    pages = [_page(offset, 10001) for offset in range(1000, 10001, 1000)]
    if fault == "timeout":
        pages[-1]["timed_out"] = True
    else:
        pages[-1]["hits"]["hits"][0]["_source"]["kb_id"] = "foreign"
    client.scroll.side_effect = pages
    monkeypatch.setattr(adapter, "_doc_meta_client", lambda: client)
    monkeypatch.setattr(settings, "DOC_ENGINE", "elasticsearch")
    monkeypatch.setitem(settings.__dict__, "docStoreConn", adapter)
    monkeypatch.setattr(DocMetadataService, "_metadata_groups", staticmethod(lambda *_: {"tenant": ["one", "two"]}))
    with pytest.raises(RuntimeError, match=r"Incomplete metadata search|escaped the requested scope"):
        DocMetadataService.get_flatted_meta_by_kbs(db, ["one", "two"])
    client.clear_scroll.assert_called_once_with(scroll_id="cursor-10000")
