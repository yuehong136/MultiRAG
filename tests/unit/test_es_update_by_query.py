"""Exercise the real Elasticsearch DSL with only the HTTP transport replaced."""

import inspect
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core.utils.es_conn import ESConnection


@pytest.fixture
def query_store() -> tuple[Any, Mock]:
    store = object.__new__(inspect.getclosurevars(ESConnection).nonlocals["cls"])
    store.logger = logging.getLogger(__name__)
    send = Mock(return_value={"updated": 1, "total": 1, "timed_out": False, "failures": [], "noops": 0, "version_conflicts": 0})
    store.es = SimpleNamespace(update_by_query=send)
    return store, send


@pytest.mark.parametrize("number", [0, 0.0, 9007199254740993, -23, 0.125])
def test_numeric_assignment_does_not_drop_zero_or_its_filter(query_store: tuple[Any, Mock], number: int | float) -> None:
    store, send = query_store
    assert store.update({"status_int": 0}, {"value": number}, "index", "kb")
    send.assert_called_once()
    body = send.call_args.kwargs["body"]
    assert {"term": {"status_int": 0}} in body["query"]["bool"]["filter"]
    assert {"term": {"kb_id": "kb"}} in body["query"]["bool"]["filter"]
    assert body["script"]["params"]["pp_value"] == number
    assert type(body["script"]["params"]["pp_value"]) is type(number)
    assert "params.pp_value" in body["script"]["source"]


@pytest.mark.parametrize("fields", [{}, {"remove": {}}, {"add": {}}, {"ignored": ""}, {"ignored": None}, {"value": float("inf")}])
def test_unsupported_update_does_not_reach_transport(query_store: tuple[Any, Mock], fields: dict[str, Any]) -> None:
    store, send = query_store
    with pytest.raises(ValueError):
        store.update({"doc_id": "doc"}, fields, "index", "kb")
    send.assert_not_called()


def test_zero_rank_removal_and_rename_are_not_empty(query_store: tuple[Any, Mock]) -> None:
    store, send = query_store
    assert store.update({"exists": "pagerank_fea"}, {"remove": "pagerank_fea"}, "index", "kb")
    assert "remove" in send.call_args.kwargs["body"]["script"]["source"]
    assert store.update({"tag_kwd": "old"}, {"remove": {"tag_kwd": "old"}, "add": {"tag_kwd": "new"}}, "index", "kb")
    assert send.call_args.kwargs["body"]["script"]["params"] == {"source": "old", "target": "new"}
