"""Safe replacement against an owned real Milvus schema, with independent reads."""

import copy
import hashlib
import json
import logging
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
import pytest
from pymilvus import DataType, Function, FunctionType, MilvusClient
from pymilvus.client.search_result import Hit
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from common.config_utils import CONFIGS
from common.doc_store.document_history import document_history
from core.utils.milvus_conn import MilvusConnection


def _json_default(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"Unexpected Milvus readback type: {type(value).__name__}")


@pytest.fixture(scope="module")
def mutation_collection(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    config = CONFIGS["milvus"]
    options = {
        "uri": config["hosts"],
        "user": config.get("username", ""),
        "password": config.get("password", ""),
        "db_name": config.get("db_name") or "default",
        "token": config.get("token", ""),
        "timeout": 30,
    }
    identifier = uuid4().hex
    name = "safe_mutation_" + identifier
    configured_report_dir = request.config.getoption("--test-report-dir")
    report_dir = Path(configured_report_dir) if configured_report_dir else tmp_path_factory.mktemp("milvus-safe-mutations")
    record_path = report_dir / (name + ".json")
    record: dict[str, Any] = {"collection": name, "collection_absent_after_cleanup": False, "readbacks": []}

    def save_record() -> None:
        record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2, default=_json_default))
        record_path.chmod(0o600)

    save_record()
    with ExitStack() as cleanup:
        reader = MilvusClient(**options)
        cleanup.callback(reader.close)

        def drop_owned_collection() -> None:
            if reader.has_collection(name):
                reader.drop_collection(name)
            assert reader.has_collection(name) is False
            record["collection_absent_after_cleanup"] = True
            save_record()

        cleanup.callback(drop_owned_collection)
        cls = next(cell.cell_contents for cell in MilvusConnection.__closure__ or [] if isinstance(cell.cell_contents, type))
        store = cls.__new__(cls)
        store.logger = logging.getLogger("test.milvus.safe_mutations.integration")
        writer = MilvusClient(**options)
        cleanup.callback(writer.close)
        store.get_client = lambda: writer

        schema = reader.create_schema(auto_id=False, enable_dynamic_field=True)
        schema.add_field("pk", DataType.VARCHAR, is_primary=True, max_length=512)
        for field in ("id", "doc_id", "kb_id", "img_id", "tag_kwd", "tag_feas", "source_id", "position_int", "page_num_int", "top_int", "create_time"):
            schema.add_field(field, DataType.VARCHAR, max_length=65535)
        schema.add_field("important_kwd", DataType.ARRAY, element_type=DataType.VARCHAR, max_capacity=16, max_length=512)
        schema.add_field("available_int", DataType.INT64)
        schema.add_field("pagerank_fea", DataType.INT64)
        schema.add_field("create_timestamp_flt", DataType.DOUBLE)
        schema.add_field("q_2_vec", DataType.FLOAT_VECTOR, dim=2)
        schema.add_field("content_with_weight", DataType.VARCHAR, max_length=65535, enable_analyzer=True, analyzer_params={"tokenizer": "standard"})
        schema.add_field("content_sparse", DataType.SPARSE_FLOAT_VECTOR)
        schema.add_function(Function(name="content_bm25", function_type=FunctionType.BM25, input_field_names=["content_with_weight"], output_field_names=["content_sparse"]))
        indexes = reader.prepare_index_params()
        indexes.add_index("q_2_vec", index_type="AUTOINDEX", metric_type="COSINE")
        indexes.add_index("content_sparse", index_type="SPARSE_INVERTED_INDEX", metric_type="BM25")
        reader.create_collection(name, schema=schema, index_params=indexes, consistency_level="Strong", timeout=60)
        record["schema_fields"] = [
            {"name": field["name"], "type": str(field["type"]), "is_function_output": bool(field.get("is_function_output"))} for field in reader.describe_collection(name)["fields"]
        ]
        record["server_version"] = reader.get_server_version()
        save_record()
        yield {"store": store, "reader": reader, "collection": name, "record": record, "save_record": save_record}


@pytest.fixture(autouse=True)
def scratch_write_locks(pg_scratch_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db import db_models

    monkeypatch.setattr(db_models, "SessionLocal", sessionmaker(bind=pg_scratch_engine))


@pytest.fixture
def mutation_row(mutation_collection: dict[str, Any], request: pytest.FixtureRequest) -> dict[str, Any]:
    env = mutation_collection
    env["case"] = request.node.nodeid
    row = {
        "pk": "owned-chunk",
        "id": "owned-chunk",
        "doc_id": "owned-document",
        "kb_id": "owned-dataset",
        "img_id": "owned-dataset/original.png",
        "tag_kwd": '["原标签"]',
        "tag_feas": '{"原标签": 0.75}',
        "source_id": "source-a\nsource-b",
        "position_int": "00000001_0000000a_00000014_0000001e_00000028",
        "page_num_int": "00000001",
        "top_int": "0000001e",
        "important_kwd": ["original"],
        "available_int": 1,
        "pagerank_fea": 99,
        "create_time": "2026-10-06 12:00:00",
        "create_timestamp_flt": 1791259200.0,
        "q_2_vec": [0.25, -0.5],
        "content_with_weight": "Original content and image caption.",
        "extra_metadata": {"source": "retained", "labels": ["财务"]},
    }
    assert env["reader"].upsert(env["collection"], [row])["upsert_count"] == 1
    before = _read_row(env)
    assert before["q_2_vec"] == [0.25, -0.5]
    return {**env, "before": before, "source": row}


def _read_row(env: dict[str, Any]) -> dict[str, Any]:
    # This client has a connection independent from the production write handler.
    rows = env["reader"].query(env["collection"], filter='pk == "owned-chunk"', output_fields=["*", "q_2_vec"], consistency_level="Strong", timeout=30)
    assert len(rows) == 1, rows
    env["record"]["readbacks"].append({"case": env["case"], "row": rows[0]})
    env["save_record"]()
    return rows[0]


def test_raw_varchar_schema_rejection_preserves_existing_row(mutation_row: dict[str, Any]) -> None:
    env = mutation_row
    replacement = {**env["source"], "img_id": "replacement.png", "tag_kwd": []}
    with pytest.raises(Exception, match=r"varchar|VarChar"):
        env["reader"].upsert(env["collection"], [replacement])
    assert _read_row(env) == env["before"]


@pytest.mark.parametrize("tags", [[], ["财务", "重要🚀", '含"引号']])
def test_image_update_retains_vector_metadata_and_creation_time(mutation_row: dict[str, Any], tags: list[str]) -> None:
    env = mutation_row
    condition = {"id": "owned-chunk", "doc_id": "owned-document", "kb_id": "owned-dataset"}
    payload = {"img_id": "owned-dataset/replacement.png", "tag_kwd": tags, "tag_feas": {"财务": 0.8}}
    inputs = copy.deepcopy((condition, payload))
    assert env["store"].update(condition, payload, env["collection"], "owned-dataset") is True
    expected = {**env["before"], "img_id": payload["img_id"], "tag_kwd": json.dumps(tags, ensure_ascii=False), "tag_feas": json.dumps(payload["tag_feas"], ensure_ascii=False)}
    assert _read_row(env) == expected
    assert (condition, payload) == inputs
    decoded = env["store"].get("owned-chunk", env["collection"], ["owned-dataset"])
    assert decoded is not None and decoded["tag_kwd"] == tags and decoded["tag_feas"] == payload["tag_feas"]
    fields = env["store"].get_fields([_read_row(env)], ["tag_kwd", "tag_feas"])
    assert fields["owned-chunk"] == {"pk": "owned-chunk", "tag_kwd": tags, "tag_feas": payload["tag_feas"]}


@pytest.mark.parametrize("payload", [{"content_with_weight": ["invalid varchar"]}, {"q_2_vec": [0.25]}])
def test_failed_update_preserves_complete_source(mutation_row: dict[str, Any], payload: dict[str, Any]) -> None:
    env = mutation_row
    assert env["store"].update({"id": "owned-chunk"}, payload, env["collection"], "owned-dataset") is False
    assert _read_row(env) == env["before"]


def test_failed_insert_replacement_keeps_existing_row(mutation_row: dict[str, Any]) -> None:
    env = mutation_row
    replacement = {**env["source"], "img_id": "replacement.png", "q_2_vec": [0.25]}
    before_input = copy.deepcopy(replacement)
    assert env["store"].insert([replacement], env["collection"], "owned-dataset")
    assert _read_row(env) == env["before"]
    assert replacement == before_input


@pytest.mark.parametrize("scope", [{"doc_id": "foreign-document"}, {"kb_id": "foreign-dataset"}])
def test_update_rejects_foreign_document_or_dataset(mutation_row: dict[str, Any], scope: dict[str, str]) -> None:
    env = mutation_row
    assert env["store"].update({"id": "owned-chunk", **scope}, {"img_id": "replacement.png"}, env["collection"], "owned-dataset") is False
    assert _read_row(env) == env["before"]


@pytest.mark.parametrize("delta, expected", [(5, 100), (-200, 0)])
def test_feedback_clamps_weight_and_preserves_complete_row(mutation_row: dict[str, Any], delta: int, expected: int) -> None:
    env = mutation_row
    assert env["store"].adjust_chunk_pagerank_fea("owned-chunk", env["collection"], "owned-dataset", delta) is True
    assert _read_row(env) == {**env["before"], "pagerank_fea": expected}


def test_feedback_native_schema_rejection_keeps_source(mutation_row: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = mutation_row
    rpc = env["store"].get_client()
    calls: list[list[dict[str, Any]]] = []

    def reject_feedback_rows(collection_name: str, rows: list[dict[str, Any]], **kwargs: Any) -> Any:
        # Inject an invalid type only at the write boundary; the real SDK/schema
        # rejects it. The read, row merge, storage call and Strong readback stay real.
        invalid_rows = copy.deepcopy(rows)
        for row in invalid_rows:
            row["pagerank_fea"] = [100]
        calls.append(invalid_rows)
        return rpc.upsert(collection_name, invalid_rows, **kwargs)

    class RejectedFeedbackWriter:
        def __getattr__(self, name: str) -> Any:
            return getattr(rpc, name)

        def upsert(self, collection_name: str, rows: list[dict[str, Any]], **kwargs: Any) -> Any:
            return reject_feedback_rows(collection_name, rows, **kwargs)

    monkeypatch.setattr(env["store"], "get_client", lambda: RejectedFeedbackWriter())
    assert env["store"].adjust_chunk_pagerank_fea("owned-chunk", env["collection"], "owned-dataset", 5) is False
    assert len(calls) == 1
    assert _read_row(env) == env["before"]


def test_ann_sdk_hit_decodes_tags_and_preserves_payload(mutation_row: dict[str, Any]) -> None:
    env = mutation_row
    selected_fields = ["tag_kwd", "tag_feas", "content_with_weight", "q_2_vec"]
    results = env["reader"].search(
        env["collection"],
        data=[[0.25, -0.5]],
        anns_field="q_2_vec",
        filter='pk == "owned-chunk"',
        limit=1,
        output_fields=selected_fields,
        consistency_level="Strong",
        timeout=30,
    )
    assert len(results) == 1 and len(results[0]) == 1
    hit = results[0][0]
    assert isinstance(hit, Hit)
    before = copy.deepcopy(dict(hit))
    fields = env["store"].get_fields([hit], [*selected_fields, "_score"])
    decoded = fields["owned-chunk"]
    assert decoded["tag_kwd"] == ["原标签"]
    assert decoded["tag_feas"] == {"原标签": 0.75}
    assert decoded["content_with_weight"] == env["before"]["content_with_weight"]
    assert decoded["q_2_vec"] == [0.25, -0.5]
    assert decoded["_score"] == pytest.approx(float(hit.distance))
    assert fields["distance"] == [hit.distance]
    assert dict(hit) == before
    assert _read_row(env) == env["before"]


def test_first_manual_chunk_creates_searchable_dense_and_sparse_schema(mutation_collection: dict[str, Any]) -> None:
    env = mutation_collection
    name = "manual_bootstrap_" + uuid4().hex
    reader = env["reader"]
    vector = [1.0] + [0.0] * 1023
    row = {
        "id": "first-manual-chunk",
        "doc_id": "unparsed-document",
        "kb_id": "manual-dataset",
        "content_with_weight": "quasar telescope observation",
        "content_ltks": "quasar telescope observation",
        "content_sm_ltks": "quasar telescope observation",
        "q_1024_vec": vector,
    }
    record: dict[str, Any] = {"collection": name, "collection_absent_after_cleanup": False}
    env["record"]["manual_bootstrap"] = record
    env["save_record"]()
    try:
        assert reader.has_collection(name) is False
        assert env["store"].insert([row], name, "manual-dataset") == []
        fields = {field["name"]: field for field in reader.describe_collection(name)["fields"]}
        record["schema_fields"] = {key: {"type": str(value["type"]), "params": value.get("params", {})} for key, value in fields.items()}
        env["save_record"]()
        assert fields["q_1024_vec"]["type"] == DataType.FLOAT_VECTOR
        assert int(fields["q_1024_vec"]["params"]["dim"]) == 1024
        assert int(fields["vector"]["params"]["dim"]) == 1024
        assert fields["content_ltks_sparse"]["type"] == DataType.SPARSE_FLOAT_VECTOR
        rows = reader.query(name, filter='pk == "first-manual-chunk"', output_fields=["*", "q_1024_vec"], consistency_level="Strong", timeout=30)
        assert len(rows) == 1 and rows[0]["q_1024_vec"] == vector
        for field, query in [("q_1024_vec", vector), ("content_ltks_sparse", "quasar telescope")]:
            hits = reader.search(name, data=[query], anns_field=field, limit=1, consistency_level="Strong", timeout=30)
            assert len(hits) == 1 and [hit.id for hit in hits[0]] == ["first-manual-chunk"]
            record[field + "_hits"] = [hit.id for hit in hits[0]]
        assert env["store"].create_idx(name, "manual-dataset", 1024) is True
        assert reader.query(name, filter='pk == "first-manual-chunk"', output_fields=["q_1024_vec"], consistency_level="Strong", timeout=30)[0]["q_1024_vec"] == vector
    finally:
        if reader.has_collection(name):
            reader.drop_collection(name)
        record["collection_absent_after_cleanup"] = not reader.has_collection(name)
        env["save_record"]()
        assert record["collection_absent_after_cleanup"] is True


def test_insert_rejects_dynamic_only_embedding_without_mutating_source(mutation_row: dict[str, Any]) -> None:
    env = mutation_row
    replacement = {**env["source"], "content_with_weight": "must not acknowledge an unsearchable embedding", "q_1024_vec": [1.0] + [0.0] * 1023}
    errors = env["store"].insert([replacement], env["collection"], "owned-dataset")
    assert errors and "embedding field is not indexed" in errors[0]
    assert _read_row(env) == env["before"]


def test_history_waits_for_concurrent_collection_initialization(mutation_collection: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = mutation_collection
    name = "history_bootstrap_" + uuid4().hex
    store, reader = env["store"], env["reader"]
    created, release, waiting = threading.Event(), threading.Event(), threading.Event()
    original_create_index, original_ready = store.create_index, store.ensure_collection_loaded
    record: dict[str, Any] = {"collection": name, "collection_absent_after_cleanup": False}
    env["record"]["history_bootstrap"] = record
    env["save_record"]()

    def pause_indexing(collection_name: str, *args: Any, **kwargs: Any) -> None:
        if not created.is_set():
            created.set()
            assert release.wait(15), "Test did not release owned collection initialization"
        original_create_index(collection_name, *args, **kwargs)

    def observe_wait(collection_name: str, timeout: float = 60.0) -> None:
        waiting.set()
        original_ready(collection_name, timeout)

    monkeypatch.setattr(store, "create_index", pause_indexing)
    monkeypatch.setattr(store, "ensure_collection_loaded", observe_wait)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            creation = pool.submit(store.create_idx, name, "owned-dataset", 1024)
            try:
                assert created.wait(15), "Owned schema was not created"
                assert reader.has_collection(name) is True
                history = pool.submit(document_history, store, name, "owned-dataset", "unparsed-document")
                assert waiting.wait(5), "History bypassed collection readiness"
                assert history.done() is False
            finally:
                release.set()
            assert creation.result(timeout=30) is True
            assert history.result(timeout=30) == []
            record["complete_history"] = []
            record["concurrent_reader_waited"] = True
            # An already released collection must be loaded before an exact
            # history read, rather than being mistaken for empty history.
            row = {"id": "retained", "doc_id": "unparsed-document", "kb_id": "owned-dataset", "content_with_weight": "retained quasar", "q_1024_vec": [1.0] + [0.0] * 1023}
            assert store.insert([row], name, "owned-dataset") == []
            reader.release_collection(name)
            retained = document_history(store, name, "owned-dataset", "unparsed-document")
            assert [item["id"] for item in retained] == ["retained"]
            assert retained[0]["q_1024_vec"] == row["q_1024_vec"]
            record["released_collection_history_ids"] = [item["id"] for item in retained]
    finally:
        release.set()
        if reader.has_collection(name):
            reader.drop_collection(name)
        record["collection_absent_after_cleanup"] = not reader.has_collection(name)
        env["save_record"]()
        assert record["collection_absent_after_cleanup"] is True


def test_delete_retains_empty_zero_and_dataset_constraints(mutation_row: dict[str, Any]) -> None:
    env = mutation_row
    store, collection = env["store"], env["collection"]
    for condition in ({"id": []}, {"available_int": 0}, {"id": "owned-chunk", "kb_id": "different"}, {"id": None}):
        assert store.delete(condition, collection, "owned-dataset") == 0
        assert _read_row(env) == env["before"]
    assert store.delete({"id": ["owned-chunk"], "available_int": 1}, collection, "owned-dataset") == 1
    assert env["reader"].query(collection, filter='pk == "owned-chunk"', output_fields=["pk"], consistency_level="Strong") == []


@pytest.mark.parametrize("patch_field", ["id", "doc_id"])
def test_concurrent_feedback_and_patches_preserve_all_fields(mutation_row: dict[str, Any], patch_field: str) -> None:
    env = mutation_row
    original = {**env["source"], "pagerank_fea": 10}
    assert env["reader"].upsert(env["collection"], [original])["upsert_count"] == 1
    before = _read_row(env)
    client = env["reader"]
    second = copy.copy(env["store"])
    second.get_client = lambda: client
    barrier = threading.Barrier(8)

    def mutate(i: int) -> bool:
        barrier.wait(timeout=10)
        store = second if i % 2 else env["store"]
        if i < 4:
            return store.adjust_chunk_pagerank_fea(original["pk"], env["collection"], original["kb_id"], 1)
        return store.update({patch_field: original[patch_field]}, {"add": {"important_kwd": f"tag-{i}"}}, env["collection"], original["kb_id"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(mutate, range(8)))
    after = _read_row(env)
    assert after.pop("pagerank_fea") == 14
    assert sorted(after.pop("important_kwd")) == ["original", "tag-4", "tag-5", "tag-6", "tag-7"]
    assert after == {key: value for key, value in before.items() if key not in {"pagerank_fea", "important_kwd"}}


def test_distinct_chunk_progress_and_previous_worker_lock(mutation_row: dict[str, Any], pg_scratch_engine: Engine, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    env = mutation_row
    store, reader, collection = env["store"], env["reader"], env["collection"]
    source = env["source"]
    other_row = {**source, "pk": "parallel", "id": "parallel", "pagerank_fea": 10}
    request.addfinalizer(lambda: reader.delete(collection, ids=[other_row["pk"]]))
    assert reader.upsert(collection, [other_row])["upsert_count"] == 1
    second = copy.copy(store)
    second.get_client = lambda: reader

    entered, resume = threading.Event(), threading.Event()
    writer = store.get_client()
    original_upsert = writer.upsert

    def paused_upsert(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert resume.wait(30)
        return original_upsert(*args, **kwargs)

    monkeypatch.setattr(writer, "upsert", paused_upsert)
    # Use the previous worker's SQL and key derivation independently of the new adapter.
    legacy_key = int.from_bytes(hashlib.sha256(("milvus:chunk-write:" + collection).encode()).digest()[:8], signed=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            with pg_scratch_engine.begin() as previous_worker:
                previous_worker.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": legacy_key})
                first = pool.submit(store.update, {"_id": [source["pk"]]}, {"img_id": "new-image"}, collection, source["kb_id"])
                blocked_by_me = text("SELECT EXISTS (SELECT FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))")
                deadline = time.monotonic() + 10
                while not previous_worker.scalar(blocked_by_me):
                    assert time.monotonic() < deadline, "The point writer never waited on the previous worker's lock"
                    time.sleep(0.02)

            assert entered.wait(10)
            with pg_scratch_engine.begin() as previous_worker:
                assert previous_worker.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": legacy_key}) is False
            # The first writer is between its Strong read and upsert. Another PK
            # in the very same document must be able to finish during that interval.
            assert pool.submit(second.adjust_chunk_pagerank_fea, other_row["pk"], collection, source["kb_id"], 1).result(timeout=10)
            assert reader.get(collection, ids=[other_row["pk"]], output_fields=["pagerank_fea"], consistency_level="Strong")[0]["pagerank_fea"] == 11
        finally:
            resume.set()
        assert first.result(timeout=10)

    assert _read_row(env) == {**env["before"], "img_id": "new-image"}


def test_element_patches_decode_old_lists_and_preserve_dataset_scope(mutation_row: dict[str, Any]) -> None:
    env = mutation_row
    store, reader, collection = env["store"], env["reader"], env["collection"]
    dataset = "tag-patch-scratch"
    old, new = '旧,标签"🚀', "新标签"
    rows = [
        {**env["source"], "kb_id": dataset, "pk": "replace", "tag_kwd": json.dumps([old, "keep"])},
        {**env["source"], "kb_id": dataset, "pk": "similar", "tag_kwd": json.dumps([old + "b"])},
        {**env["source"], "kb_id": "foreign", "pk": "foreign", "tag_kwd": json.dumps([old])},
        {**env["source"], "kb_id": dataset, "pk": "legacy", "tag_kwd": "plain, keep"},
    ]
    assert reader.upsert(collection, rows)["upsert_count"] == len(rows)
    assert store.update({"tag_kwd": old, "kb_id": [dataset]}, {"remove": {"tag_kwd": old}, "add": {"tag_kwd": new}}, collection, dataset)
    assert store.update({"tag_kwd": "plain", "kb_id": [dataset]}, {"remove": {"tag_kwd": "plain"}}, collection, dataset)
    assert store.update({"source_id": "source-a", "kb_id": dataset}, {"remove": {"source_id": "source-a"}}, collection, dataset)
    actual = reader.get(collection, ids=[row["pk"] for row in rows], output_fields=["pk", "tag_kwd", "source_id", "q_2_vec"], consistency_level="Strong")
    by_pk = {row["pk"]: row for row in actual}
    assert json.loads(by_pk["replace"]["tag_kwd"]) == ["keep", new]
    assert json.loads(by_pk["similar"]["tag_kwd"]) == [old + "b"]
    assert json.loads(by_pk["legacy"]["tag_kwd"]) == ["keep"]
    assert json.loads(by_pk["foreign"]["tag_kwd"]) == [old]
    assert by_pk["foreign"]["source_id"] == "source-a\nsource-b"
    assert all(by_pk[key]["source_id"] == "source-b" for key in ("replace", "similar", "legacy"))
    assert all(list(row["q_2_vec"]) == env["source"]["q_2_vec"] for row in actual)


def test_native_tag_array_rename_preserves_other_members(mutation_collection: dict[str, Any]) -> None:
    store, reader = mutation_collection["store"], mutation_collection["reader"]
    name = mutation_collection["collection"] + "_array"
    schema = reader.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("pk", DataType.VARCHAR, is_primary=True, max_length=64)
    schema.add_field("kb_id", DataType.VARCHAR, max_length=64)
    schema.add_field("tag_kwd", DataType.ARRAY, element_type=DataType.VARCHAR, max_length=64, max_capacity=20)
    schema.add_field("vec", DataType.FLOAT_VECTOR, dim=2)
    indexes = reader.prepare_index_params()
    indexes.add_index("vec", index_type="FLAT", metric_type="COSINE")
    try:
        reader.create_collection(name, schema=schema, index_params=indexes)
        rows = [{"pk": key, "kb_id": "owned", "tag_kwd": tags, "vec": [0.25, -0.5]} for key, tags in (("a", ["x", "y", "z"]), ("b", ["xy"]))]
        assert reader.upsert(name, rows)["upsert_count"] == 2
        assert store.update({"kb_id": ["owned"], "tag_kwd": "x"}, {"remove": {"tag_kwd": "x"}, "add": {"tag_kwd": "z"}}, name, "owned")
        actual = {row["pk"]: row for row in reader.get(name, ids=["a", "b"], output_fields=["pk", "tag_kwd", "vec"], consistency_level="Strong")}
        assert list(actual["a"]["tag_kwd"]) == ["y", "z"]
        assert list(actual["b"]["tag_kwd"]) == ["xy"]
        assert all(list(row["vec"]) == [0.25, -0.5] for row in actual.values())
    finally:
        reader.drop_collection(name)
