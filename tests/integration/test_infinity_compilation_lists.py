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
        "mention_count_int": 17,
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
    counts, _ = table.output(["mention_count_int"]).filter("name_kwd='display'").to_df()
    assert list(counts["mention_count_int"]) == [17]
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


def test_exact_navigation_scope_and_legacy_document_lists(compilation_store: tuple[Any, Any]) -> None:
    from common.doc_store.availability import chunk_in_scope

    store, db = compilation_store
    common = {k: {"type": "varchar", "default": ""} for k in ("id", "kb_id", "doc_id", "parent_kwd")}
    legacy = db.create_table(BASE + "_legacy", common)
    legacy.insert([{"id": "old", "doc_id": "doc", "kb_id": "legacy"}, {"id": "elsewhere", "doc_id": "other", "kb_id": "legacy"}])
    rows = [
        {**_row("source", "nav", []), "available_int": 0},
        {**_row("foreign", "nav", []), "doc_id": "other"},
    ]
    for key, kind, group, parent in [
        ("cluster", "nav_cluster", "dataset_nav", "root"),
        ("sibling", "nav_cluster", "dataset_nav", "root-1"),
        ("child", "nav_doc", "dataset_nav", "O'Reilly"),
        ("other", "nav_cluster", "dataset_nav-extra", "root"),
    ]:
        rows.append({**_row(key, "nav", ["source"]), "type_kwd": kind, "compile_kwd": group, "parent_kwd": parent, "tag_kwd": ["test"]})
    assert store.insert(rows, BASE, "nav") == []

    def keys(scope: list[str], condition: dict[str, Any]) -> set[str]:
        result = store.search(["id"], [], condition, [], OrderByExpr(), 0, 20, BASE, scope)
        ids = store.get_doc_ids(result)
        assert len(ids) == store.get_total(result)
        return set(ids)

    listing = {"doc_id": ["doc"], "must_not": {"exists": "compile_kwd"}}
    assert keys(["legacy", "nav"], listing) == keys(["nav", "legacy"], listing) == {"old", "source"}
    assert listing["must_not"] == {"exists": "compile_kwd"}
    # A whole-dataset search has no explicit document predicate.
    ordinary = {"must_not": {"exists": "compile_kwd"}}
    assert keys(["legacy", "nav"], ordinary) == keys(["nav", "legacy"], ordinary) == {"old", "elsewhere", "source", "foreign"}
    dense = MatchDenseExpr("q_8_vec", VECTOR, "float", "cosine", 10)
    matched = store.search(["id"], [], {**ordinary, "available_int": 1}, [dense], OrderByExpr(), 0, 10, BASE, ["nav"])
    assert set(store.get_doc_ids(matched)) == {"foreign"}
    assert chunk_in_scope(store.get("source", BASE, ["nav"]), "nav", "doc", "source")
    assert not chunk_in_scope(store.get("cluster", BASE, ["nav"]), "nav", "doc", "cluster")
    assert chunk_in_scope(store.get("old", BASE, ["legacy"]), "legacy", "doc", "old")
    scope: dict[str, Any] = {"compile_kwd": "dataset_nav", "type_kwd": ["nav_cluster"], "parent_kwd": "root"}
    assert keys(["nav"], scope) == {"cluster"}
    assert keys(["nav"], {**scope, "type_kwd": "nav_doc", "parent_kwd": ["O'Reilly"]}) == {"child"}
    assert keys(["nav"], {**scope, "parent_kwd": []}) == set()
    patch = {"source_doc_ids": [], "tag_kwd": [], "q_8_vec": []}
    assert store.update(scope, patch, BASE, "nav")
    assert patch == {"source_doc_ids": [], "tag_kwd": [], "q_8_vec": []}
    check = store.get("cluster", BASE, ["nav"])
    assert check["source_doc_ids"] == check["tag_kwd"] == [] and list(check["q_8_vec"]) == VECTOR
    assert store.get("sibling", BASE, ["nav"])["source_doc_ids"] == ["source"]
    assert store.delete(scope, BASE, "nav") == 1
    assert keys(["nav"], {"compile_kwd": "dataset_nav"}) == {"child", "sibling"}


def test_navigation_parent_values_are_scalar_on_every_read_path(compilation_store: tuple[Any, Any]) -> None:
    store, db = compilation_store
    # A source containing the legacy list delimiter is still one node ID.
    parents = {"root": "", "O'Reilly###中文": "root", "leaf": "O'Reilly###中文"}
    rows = [{**_row(key, "chain", ["source"]), "parent_kwd": value, "compile_kwd": "dataset_nav", "type_kwd": "nav_cluster", "tag_kwd": ["a", "b"]} for key, value in parents.items()]
    assert store.insert(rows, BASE, "chain") == []
    raw, _ = db.get_table(BASE + "_chain").output(["id", "parent_kwd"]).to_df()
    assert dict(zip(raw["id"], raw["parent_kwd"], strict=True)) == parents
    fields = ["id", "parent_kwd", "tag_kwd"]
    result = store.search(fields, [], {"compile_kwd": "dataset_nav", "type_kwd": "nav_cluster"}, [], OrderByExpr(), 0, 10, BASE, ["chain"])
    records = store.get_fields(result, fields)
    assert {key: value["parent_kwd"] for key, value in records.items()} == parents
    assert all(value["tag_kwd"] == ["a", "b"] for value in records.values())
    parent = "leaf"
    for expected in ("O'Reilly###中文", "root", ""):
        parent = store.get(parent, BASE, ["chain"])["parent_kwd"]
        assert parent == expected


def test_structure_scope_is_exact_per_table_and_legacy_writes_are_safe(compilation_store: tuple[Any, Any]) -> None:
    store, db = compilation_store
    common = {k: {"type": "varchar", "default": ""} for k in ("id", "kb_id", "doc_id", "parent_kwd", "compile_kwd", "source_doc_ids")}
    db.create_table(BASE + "_old", {**common, "q_8_vec": {"type": "vector,8,float"}})
    assert not store.insert([{**_row("old", "old", ["A"]), "scope_kwd": "doc", "compile_kwd": "list"}], BASE, "old")
    assert not store.insert(
        [
            {**_row("doc", "new", ["A"]), "compile_kwd": "list"},
            {**_row("data", "new", ["A"]), "compile_kwd": "list", "scope_kwd": "dataset"},
            {**_row("other", "new", ["B"]), "compile_kwd": "list", "scope_kwd": "dataset"},
        ],
        BASE,
        "new",
    )
    assert store.get("data", BASE, ["new"])["scope_kwd"] == "dataset"
    with pytest.raises(ValueError, match="scope_kwd"):
        store.insert([{**_row("old", "old", ["B"]), "scope_kwd": "dataset"}], BASE, "old")
    for datasets in (["new", "old"], ["old", "new"]):
        for scopes, expected in ((["doc"], {"doc": "doc", "old": "doc"}), (["dataset"], {"data": "dataset"}), (["dataset", "doc"], {"old": "doc", "doc": "doc", "data": "dataset"})):
            fields = ["id", "scope_kwd"]
            where = {"compile_kwd": "list", "source_doc_ids": "A", "scope_kwd": scopes}
            result = store.search(fields, [], where, [], OrderByExpr(), 0, 10, BASE, datasets)
            assert store.get_total(result) == len(expected)
            assert {k: row["scope_kwd"] for k, row in store.get_fields(result, fields).items()} == expected
            assert where["scope_kwd"] == scopes and fields == ["id", "scope_kwd"]
    assert not store.get_total(store.search(["id"], [], {"scope_kwd": "dataset"}, [], OrderByExpr(), 0, 10, BASE, ["old"]))
