"""Folder move rejection before SQL/object mutations, through registered HTTP."""

import copy
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, File, File2Document, Knowledgebase
from common import resources, settings
from common.config_utils import CONFIGS
from core.nlp import rag_tokenizer, search
from core.utils.encrypted_storage import EncryptedStorageWrapper
from tests.support.agent_update_release import release_api as release_api


@pytest.fixture
def move_tree(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    env = release_api
    ids = {name: uuid4().hex for name in ["root", "source", "child", "grandchild", "leaf", "sibling", "other"]}
    bucket = f"move-cycle-{uuid4().hex}"
    source = settings.STORAGE_IMPL
    storage = copy.copy(source)
    adapter = copy.copy(source.storage_impl) if isinstance(source, EncryptedStorageWrapper) else storage
    if isinstance(source, EncryptedStorageWrapper):
        storage.storage_impl = adapter
    adapter.bucket, adapter.prefix_path = bucket, "move-cycle"
    client = adapter.conn
    monkeypatch.setitem(resources._state, "storage", storage)
    with ExitStack() as cleanup:

        def remove_bucket() -> None:
            if client.bucket_exists(bucket):
                for item in client.list_objects(bucket, recursive=True):
                    client.remove_object(bucket, item.object_name)
                client.remove_bucket(bucket)
            assert not client.bucket_exists(bucket)

        def remove_rows() -> None:
            with Session(env["engine"]) as db:
                db.execute(sa.delete(File).where(File.tenant_id == env["owners"][0]))
                db.commit()
            with Session(env["engine"]) as db:
                assert db.scalar(sa.select(sa.func.count()).select_from(File).where(File.tenant_id == env["owners"][0])) == 0

        cleanup.callback(remove_bucket)
        cleanup.callback(remove_rows)
        parents = {"root": "root", "source": "root", "child": "source", "grandchild": "child", "leaf": "source", "sibling": "root", "other": "root"}
        with Session(env["engine"]) as db:
            for name, identity in ids.items():
                db.add(
                    File(
                        id=identity,
                        parent_id=ids[parents[name]],
                        tenant_id=env["owners"][0],
                        created_by=env["owners"][0],
                        name=name,
                        type="doc" if name in {"leaf", "sibling"} else "folder",
                        location=name if name in {"leaf", "sibling"} else "",
                    )
                )
            db.commit()
        client.make_bucket(bucket)
        storage.put(ids["source"], "leaf", b"nested-file")
        storage.put(ids["root"], "sibling", b"first-in-batch")
        yield dict(env, ids=ids, bucket=bucket, storage=storage, objects=client)


def snapshot(env: dict[str, Any]) -> Any:
    with Session(env["engine"]) as db:
        sql = [dict(row._mapping) for row in db.execute(sa.select(File.__table__).where(File.tenant_id == env["owners"][0]).order_by(File.id))]
    objects = {}
    for item in env["objects"].list_objects(env["bucket"], recursive=True):
        response = env["objects"].get_object(env["bucket"], item.object_name)
        try:
            objects[item.object_name] = response.read()
        finally:
            response.close()
            response.release_conn()
    return sql, objects


def test_folder_moves_reject_cycles_without_partial_batch_writes(move_tree: dict[str, Any]) -> None:
    env, ids = move_tree, move_tree["ids"]
    before = snapshot(env)
    for destination in ["source", "child", "grandchild", "root"]:
        response = env["client"].post(env["base"] + "/api/v1/files/move", json={"src_file_ids": [ids["sibling"], ids["source"]], "dest_file_id": ids[destination]}, timeout=30)
        assert response.status_code == 200 and response.json()["code"] != 0, response.text
        assert "Cannot move a folder" in response.json()["message"]
        assert snapshot(env) == before


def test_folder_move_to_sibling_preserves_contents(move_tree: dict[str, Any]) -> None:
    env, ids = move_tree, move_tree["ids"]
    response = env["client"].post(env["base"] + "/api/v1/files/move", json={"src_file_ids": [ids["source"]], "dest_file_id": ids["other"]}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    with Session(env["engine"]) as db:
        assert db.get(File, ids["source"]) is None
        moved = db.scalar(sa.select(File).where(File.parent_id == ids["other"], File.name == "source"))
        assert moved is not None
        leaf = db.get(File, ids["leaf"])
        assert leaf is not None and leaf.parent_id == moved.id
        assert env["storage"].get(leaf.parent_id, leaf.location) == b"nested-file"
    assert not env["storage"].obj_exist(ids["source"], "leaf")
    assert env["storage"].get(ids["root"], "sibling") == b"first-in-batch"


def test_folder_move_to_current_parent_allows_explicit_rename(move_tree: dict[str, Any]) -> None:
    env, ids = move_tree, move_tree["ids"]
    response = env["client"].post(env["base"] + "/api/v1/files/move", json={"src_file_ids": [ids["source"]], "dest_file_id": ids["root"], "new_name": "renamed"}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    with Session(env["engine"]) as db:
        assert db.get(File, ids["source"]) is None
        renamed = db.scalar(sa.select(File).where(File.parent_id == ids["root"], File.name == "renamed"))
        leaf = db.get(File, ids["leaf"])
        assert renamed is not None and leaf is not None and leaf.parent_id == renamed.id
        assert env["storage"].get(leaf.parent_id, leaf.location) == b"nested-file"
    assert env["storage"].get(ids["root"], "sibling") == b"first-in-batch"


def test_false_move_does_not_commit_metadata(move_tree: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env, ids = move_tree, move_tree["ids"]
    before = snapshot(env)
    monkeypatch.setattr(env["storage"], "move", lambda *_: False)
    response = env["client"].post(env["base"] + "/api/v1/files/move", json={"src_file_ids": [ids["leaf"]], "dest_file_id": ids["other"]}, timeout=30)
    assert response.json()["code"] != 0
    assert snapshot(env) == before


def test_s3_copy_move_round_trip(move_tree: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    from core.utils.s3_conn import MultiRAGS3

    config = settings.MINIO
    scheme = "https" if config.get("secure") else "http"
    monkeypatch.setattr(
        settings,
        "S3",
        {
            "endpoint_url": f"{scheme}://{config['host']}",
            "access_key": config["user"],
            "secret_key": config["password"],
            "bucket": move_tree["bucket"],
            "prefix_path": "s3-test",
            "addressing_style": "path",
        },
    )
    adapter = inspect.getclosurevars(MultiRAGS3).nonlocals["cls"]()
    objects = move_tree["objects"]
    adapter.put("one", "a", b"copy me")
    assert adapter.copy("one", "a", "two", "b")
    assert adapter.move("two", "b", "three", "c")
    names = {item.object_name for item in objects.list_objects(move_tree["bucket"], prefix="s3-test/", recursive=True)}
    assert names == {"s3-test/one/a", "s3-test/three/c"}
    assert adapter.get("one", "a") == adapter.get("three", "c") == b"copy me"


def test_move_ignores_foreign_same_name_folder(move_tree: dict[str, Any]) -> None:
    env, ids = move_tree, move_tree["ids"]
    foreign = uuid4().hex
    owner, other = env["owners"][:2]
    with Session(env["engine"]) as db:
        db.add(File(id=foreign, parent_id=ids["other"], tenant_id=other, created_by=other, name="source", type="folder", location=""))
        db.commit()
    try:
        response = env["client"].post(env["base"] + "/api/v1/files/move", json={"src_file_ids": [ids["source"]], "dest_file_id": ids["other"]}, timeout=30)
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        with Session(env["engine"]) as db:
            moved = db.scalar(sa.select(File).filter_by(parent_id=ids["other"], name="source", tenant_id=owner))
            assert moved is not None and moved.id != foreign
            assert db.get(File, ids["leaf"]).parent_id == moved.id
            assert db.get(File, foreign).tenant_id == other
            assert env["storage"].get(moved.id, "leaf") == b"nested-file"
            assert not env["storage"].obj_exist(foreign, "leaf")
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(File).where(File.id == foreign))
            db.commit()
        with Session(env["engine"]) as db:
            assert db.get(File, foreign) is None


@pytest.mark.parametrize("case", ["rename", "move", "foreign", "storage_error", "db_error"])
def test_move_renames_all_links_or_rolls_back(move_tree: dict[str, Any], case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from pymilvus import MilvusClient

    env, ids = move_tree, move_tree["ids"]
    owner, other = env["owners"][:2]
    kb, foreign, first, second = (uuid4().hex for _ in range(4))
    collection = search.index_name_one(owner, kb)
    cfg = CONFIGS["milvus"]
    reader = MilvusClient(uri=cfg["hosts"], user=cfg.get("username", ""), password=cfg.get("password", ""), db_name=cfg.get("db_name") or "default")

    def titles() -> list[dict[str, Any]]:
        rows = reader.query(collection, filter="pk != ''", output_fields=["*", "vector"], consistency_level="Strong", limit=10)
        for row in rows:
            row["vector"] = list(row["vector"])
        return sorted(rows, key=lambda row: row["pk"])

    constraint = "reject_rename_" + second
    try:
        with Session(env["engine"]) as db:
            for identity, tenant in ((kb, owner), (foreign, other)):
                db.add(Knowledgebase(id=identity, name=identity, created_by=tenant, tenant_id=tenant, embd_id="unused"))
            for doc in [first, second]:
                foreign_link = doc == second and case == "foreign"
                db.add(Document(id=doc, kb_id=foreign if foreign_link else kb, parser_id="naive", type="doc", name="leaf", created_by=other if foreign_link else owner, location="leaf", chunk_num=1))
            for doc in [first, first, second]:
                db.add(File2Document(id=uuid4().hex, file_id=ids["leaf"], document_id=doc))
            db.commit()
        store = settings.docStoreConn
        assert store.db_type() == "milvus"
        assert store.create_idx(collection, kb, 768) is not False
        for n, doc in enumerate([first, second]):
            if doc == second and case == "foreign":
                continue
            row = {"id": doc, "pk": doc, "kb_id": kb, "doc_id": doc, "content_with_weight": "keep", "docnm_kwd": "leaf", "available_int": n, "vector": [0.2] * 768, "q_768_vec": [0.3] * 768}
            assert store.insert([row], collection, kb) == []
        before, expected = snapshot(env), titles()
        assert len(expected) == (1 if case == "foreign" else 2)
        if case == "db_error":
            with env["engine"].begin() as conn:
                conn.execute(sa.text(f"ALTER TABLE usr_ai.t_ai_documents ADD CONSTRAINT {constraint} CHECK(id <> '{second}' OR name <> 'renamed') NOT VALID"))
        if case == "storage_error":
            monkeypatch.setattr(env["storage"], "move", lambda *_: False)
        body: dict[str, Any] = {"src_file_ids": [ids["leaf"]], "new_name": "renamed"}
        if case != "rename":
            body["dest_file_id"] = ids["other"]
        response = env["client"].post(env["base"] + "/api/v1/files/move", json=body, timeout=30)
        success = case in {"rename", "move"}
        assert response.status_code == 200 and (response.json()["code"] == 0) == success, response.text
        with Session(env["engine"]) as db:
            assert db.get(File, ids["leaf"]).name == ("renamed" if success else "leaf")
            for doc in [first, second]:
                assert db.get(Document, doc).name == ("renamed" if success else "leaf")
        if success:
            title = rag_tokenizer.tokenize("renamed")
            for row in expected:
                row.update(docnm_kwd="renamed", title_tks=title, title_sm_tks=rag_tokenizer.fine_grained_tokenize(title))
        else:
            assert snapshot(env) == before
        assert titles() == expected
        if case == "move":
            assert env["storage"].get(ids["other"], "renamed") == b"nested-file"
            assert not env["storage"].obj_exist(ids["source"], "leaf")
        else:
            assert env["storage"].get(ids["source"], "leaf") == b"nested-file"
    finally:
        if reader.has_collection(collection):
            reader.drop_collection(collection)
        assert not reader.has_collection(collection)
        reader.close()
        with env["engine"].begin() as conn:
            if case == "db_error":
                conn.execute(sa.text(f"ALTER TABLE usr_ai.t_ai_documents DROP CONSTRAINT IF EXISTS {constraint}"))
            conn.execute(sa.delete(File2Document).where(File2Document.file_id == ids["leaf"]))
            conn.execute(sa.delete(Document).where(Document.id.in_([first, second])))
            conn.execute(sa.delete(Knowledgebase).where(Knowledgebase.id.in_([kb, foreign])))
        with Session(env["engine"]) as db:
            assert not db.scalars(sa.select(File2Document).filter_by(file_id=ids["leaf"])).all()
            assert not db.scalars(sa.select(Document).where(Document.id.in_([first, second]))).all()
            assert not db.scalars(sa.select(Knowledgebase).where(Knowledgebase.id.in_([kb, foreign]))).all()


def test_rename_without_link_preserves_object_address(move_tree: dict[str, Any]) -> None:
    env, ids = move_tree, move_tree["ids"]
    response = env["client"].post(env["base"] + "/api/v1/files/move", json={"src_file_ids": [ids["leaf"]], "new_name": "renamed"}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    with Session(env["engine"]) as db:
        file = db.get(File, ids["leaf"])
        assert file is not None and (file.parent_id, file.name, file.location) == (ids["source"], "renamed", "leaf")
    assert env["storage"].get(ids["source"], "leaf") == b"nested-file"
