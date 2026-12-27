"""Typed compilation metadata through one writer slot and an independent SDK reader."""

import json
import logging
import os
from collections.abc import Iterator
from functools import partial
from typing import Any
from uuid import uuid4

import infinity
import pytest
from infinity.common import ConflictType, NetworkAddress

from common.config_utils import CONFIGS
from common.doc_store.doc_store_base import MatchDenseExpr, OrderByExpr
from common.doc_store.infinity_conn_base import COMPILATION_LIST_FIELDS
from common.doc_store.infinity_pool import BoundedInfinityPool
from core.utils.infinity_conn import InfinityConnection
from tests.support.resource_journal import ResourceJournal

BASE = "multirag_compile"
VECTOR = [1.0] + [0.0] * 7


@pytest.fixture
def compilation_store() -> Iterator[tuple[Any, Any]]:
    host, port = os.environ.get("INFINITY_TEST_URI", CONFIGS["infinity"]["uri"]).rsplit(":", 1)
    addr = NetworkAddress(host, int(port))
    journal = ResourceJournal("Infinity compilation list storage")
    name = "compile_" + uuid4().hex
    reader = infinity.connect(addr)
    pool = BoundedInfinityPool(partial(infinity.connect, addr), 1)
    try:
        journal.event("reserve-database", name=name, host=host, port=port)
        db = reader.create_database(name, ConflictType.Error)
        try:
            cls = next(cell.cell_contents for cell in InfinityConnection.__closure__ if isinstance(cell.cell_contents, type))
            store = object.__new__(cls)
            store.dbName, store.connPool = name, pool
            store.mapping_file_name, store.table_name_prefix = "infinity_mapping.json", "multirag_"
            store.logger = logging.getLogger(__name__)
            yield store, db
            lease = pool.get_conn(timeout=0)
            pool.release_conn(lease)
        finally:
            pool.destroy()
            reader.get_database("default_db")
            reader.drop_database(name, ConflictType.Ignore)
            assert name not in reader.list_databases().db_names
            journal.event("database-absent", name=name)
    finally:
        reader.disconnect()


def _search(store: Any, scope: list[str], value: Any, matches: list[Any] | None = None) -> dict[str, Any]:
    fields = ["id", "source_doc_ids", "parent_kwd"]
    result = store.search(fields, [], {"source_doc_ids": value}, matches or [], OrderByExpr(), 0, 10, BASE, scope)
    rows = store.get_fields(result, fields)
    assert store.get_total(result) == len(rows)
    return rows


def _row(key: str, dataset: str, values: list[str]) -> dict[str, Any]:
    return {"id": key, "doc_id": "doc", "kb_id": [dataset], "source_doc_ids": values, "parent_kwd": "root", "q_8_vec": VECTOR}


def test_compilation_columns_roundtrip_with_empty_updates(compilation_store: tuple[Any, Any]) -> None:
    store, db = compilation_store
    values = ["A", "文 件", "O'Reilly", 'he said "yes"', "A", "literal###value", "x%_!"]
    row = {
        **_row("a", "new", values),
        **dict.fromkeys(COMPILATION_LIST_FIELDS, values),
        "name": "源标题",
        "name_kwd": ["display"],
        "tag_kwd": ["one", "two"],
        "source_id": ["old", "id"],
        "chunk_data": {"missing": None, "enabled": False},
        "weight_int": 0,
        "img_id": None,
        "question_kwd": None,
    }
    assert store.insert([row], BASE, "new") == []
    assert row["source_doc_ids"] == values and row["img_id"] is None
    assert store.insert([_row("aa", "new", ["AA"])], BASE, "new") == []
    table = db.get_table(BASE + "_new")
    types = {field: kind for field, kind, *_ in table.show_columns().rows()}
    assert all(types[field].lower() == "json" for field in COMPILATION_LIST_FIELDS)
    assert {"sec_" + key for key in COMPILATION_LIST_FIELDS} <= set(table.list_indexes().index_names)
    raw, _ = table.output(["source_doc_ids", "tag_kwd", "weight_int", "img_id", "chunk_data"]).filter("id='a'").to_df()
    assert json.loads(raw.at[0, "source_doc_ids"]) == values
    assert json.loads(raw.at[0, "chunk_data"]) == {"missing": None, "enabled": False}
    assert (raw.at[0, "tag_kwd"], raw.at[0, "weight_int"], raw.at[0, "img_id"]) == ("one###two", 0, "")
    data = store.get("a", BASE, ["new"])
    assert all(data[key] == values for key in COMPILATION_LIST_FIELDS)
    assert (data["parent_kwd"], data["source_id"], data["tag_kwd"], data["name"]) == ("root", ["old", "id"], ["one", "two"], "源标题")
    for token in values:
        assert set(_search(store, ["new"], token)) == {"a"}
    assert set(_search(store, ["new"], ["A", "AA"])) == {"a", "aa"}
    assert _search(store, ["new"], []) == {}
    assert store.update({"source_doc_ids": []}, {"source_doc_ids": ["bad"]}, BASE, "new")
    assert store.delete({"source_doc_ids": []}, BASE, "new") == 0
    assert store.update({"source_doc_ids": "O'Reilly"}, {"source_doc_ids": [], "tag_kwd": [], "q_8_vec": [], "img_id": None}, BASE, "new")
    data = store.get("a", BASE, ["new"])
    assert data["source_doc_ids"] == data["tag_kwd"] == []
    assert list(data["q_8_vec"]) == VECTOR and data["source_chunk_ids"] == values
    assert store.delete({"source_doc_ids": "AA", "doc_id": "other"}, BASE, "new") == 0
    assert store.delete({"source_doc_ids": "AA"}, BASE, "new") == 1
    for bad in ({"kb_id": "other"}, {"q_8_vec": [1.0]}, {"id": None}, {"source_doc_ids": [1]}):
        with pytest.raises(ValueError):
            store.insert([{**row, **bad}], BASE, "new")
    raw, _ = table.output(["id", "source_doc_ids"]).to_df()
    assert raw.to_dict("records") == [{"id": "a", "source_doc_ids": "[]"}]


def test_mixed_schema_does_not_drop_a_compilation_predicate(compilation_store: tuple[Any, Any]) -> None:
    store, db = compilation_store
    common = {k: {"type": "varchar", "default": ""} for k in ("id", "kb_id", "doc_id", "parent_kwd")}
    legacy = db.create_table(BASE + "_old", {**common, "source_doc_ids": {"type": "varchar", "default": ""}, "q_8_vec": {"type": "vector,8,float"}, "pagerank_fea": {"type": "integer", "default": 0}})
    db.create_table(BASE + "_ordinary", common)
    assert store.insert([{"id": "ordinary", "kb_id": "ordinary"}], BASE, "ordinary") == []
    for operation in ("read", "delete", "update"):
        with pytest.raises(ValueError, match="column"):
            if operation == "read":
                _search(store, ["ordinary"], "A")
            elif operation == "delete":
                store.delete({"source_doc_ids": "A"}, BASE, "ordinary")
            else:
                store.update({"source_doc_ids": "A"}, {"doc_id": "changed"}, BASE, "ordinary")
    assert store.get("ordinary", BASE, ["ordinary"])["doc_id"] == ""
    values = ["A", "旧 数据", "O'Reilly", "x%_!"]
    assert store.insert([_row("old", "old", values), _row("prefix", "old", ["AA", "xYZ!"])], BASE, "old") == []
    assert store.insert([_row("new", "new", ["A"])], BASE, "new") == []
    assert store.get("old", BASE, ["old"])["source_doc_ids"] == values
    for token in values:
        assert set(_search(store, ["old"], token)) == {"old"}
    for scope in (["old", "new"], ["new", "old"]):
        assert set(_search(store, scope, "A")) == {"old", "new"}
        dense = MatchDenseExpr("q_8_vec", VECTOR, "float", "cosine", 10)
        assert set(_search(store, scope, "A", [dense])) == {"old", "new"}
        assert not dense.extra_options
    assert store.update({"source_doc_ids": "旧 数据"}, {"source_doc_ids": ["B", "C"]}, BASE, "old")
    assert legacy.output(["source_doc_ids"]).filter("id='old'").to_df()[0].at[0, "source_doc_ids"] == "B###C"
    assert store.delete({"source_doc_ids": "C"}, BASE, "old") == 1
    assert set(_search(store, ["new", "old"], ["A", "AA"])) == {"new", "prefix"}
