"""Real core generation lifecycle with PostgreSQL, MinIO, SereneDB and a local model."""

from __future__ import annotations

import asyncio
import copy
import os
from typing import Any
from uuid import uuid4

import psycopg
import pytest
import requests
from minio import Minio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from api.db import db_models
from api.skills import core_runtime
from api.skills.search_types import SkillSearchError
from api.skills.serenedb_store import SereneDBSkillStore
from common import resources, settings
from common.config_utils import CONFIGS
from tests.support.dataset_management_http import management_api as management_api
from tests.support.resource_journal import ResourceJournal
from tests.support.skills_http import skill_model_http


def test_serenedb_core_generations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOC_ENGINE", "serenedb")
    monkeypatch.setattr(core_runtime, "_search", None)
    connector = resources._create_doc_store("serenedb")
    monkeypatch.setitem(vars(settings), "docStoreConn", connector)
    runtime = core_runtime.get_core_search()
    store = runtime.store
    assert runtime.supported() and isinstance(store, SereneDBSkillStore)
    table = "skill_pycore_" + uuid4().hex
    row = {"id": uuid4().hex, "skill_id": uuid4().hex, "version_id": uuid4().hex, "field": "name", "text": "Orange 松鼠", "content_digest": "b" * 64, "vector": [0.5, 0.25]}
    try:
        with pytest.raises(SkillSearchError):
            store.create("multirag_" + uuid4().hex, 2)
        store.create(table, 2)
        with pytest.raises(SkillSearchError):
            store.create(table, 2)
        store.insert(table, [row])
        with pytest.raises(RuntimeError):
            store.insert(table, [{**row, "id": uuid4().hex}, row])
        with pytest.raises(SkillSearchError):
            store.insert(table, [{**row, "text": "界" * 10923}])
        assert store.count(table) == 1
        with pytest.raises(SkillSearchError):
            store.seal(table, [{**row, "text": "mismatch"}])
        store.seal(table, [row])
        for query, mode in (("松鼠", "keyword"), ("orange", "keyword"), ([0.5, 0.25], "vector")):
            assert [hit.version_id for hit in store.search(table, "name", query, mode, 10)] == [row["version_id"]]
            assert store.search(table, "description", query, mode, 10) == []
        store.delete(table, [uuid4().hex])
        assert store.count(table) == 1
        store.delete(table, [row["version_id"]])
        assert store.count(table) == 0
        assert store.search(table, "name", "orange", "keyword", 10) == []
        store.delete(table)
        with pytest.raises(RuntimeError):
            store.search(table, "name", "orange", "keyword", 10)
    finally:
        store.delete(table)
        connector.close()


def test_serenedb_skill_core_http(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, owned_model_http: None) -> None:
    env = management_api
    cfg = CONFIGS["minio"]
    client = Minio(cfg["host"], access_key=cfg["user"], secret_key=cfg["password"], secure=str(cfg.get("secure", False)).lower() in ("true", "1"))
    storage = copy.copy(resources._create_storage())
    if hasattr(storage, "storage_impl"):
        storage.storage_impl = copy.copy(storage.storage_impl)
    adapter = getattr(storage, "storage_impl", storage)
    bucket = "sdb-skill-" + uuid4().hex
    ResourceJournal("SereneDB skill core").event("reserve-bucket", bucket=bucket, database=env["engine"].url.database)
    assert not client.bucket_exists(bucket)
    client.make_bucket(bucket)
    adapter.conn, adapter.bucket, adapter.prefix_path = client, bucket, "sdb-core"
    monkeypatch.setitem(resources._state, "storage", storage)
    monkeypatch.setitem(vars(settings), "STORAGE_IMPL", storage)
    monkeypatch.setenv("DOC_ENGINE", "serenedb")
    monkeypatch.setattr(core_runtime, "_search", None)
    connector = resources._create_doc_store("serenedb")
    monkeypatch.setitem(vars(settings), "docStoreConn", connector)
    engine = create_async_engine(env["engine"].url, poolclass=NullPool)
    env.update(ids={"owner": env["users"][0]}, async_engine=engine, storage=storage)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_models, "async_session_factory", sessions)
    monkeypatch.setattr(db_models, "SessionLocal", sessionmaker(env["engine"]))
    runtime = core_runtime.get_core_search()
    assert isinstance(runtime.store, SereneDBSkillStore)
    names = []
    create = runtime.store.create

    def track(name: str, dimension: int) -> None:
        names.append(name)
        create(name, dimension)

    monkeypatch.setattr(runtime.store, "create", track)
    try:
        with skill_model_http(env, monkeypatch), psycopg.connect(os.environ["SERENEDB_TEST_DSN"], autocommit=True) as independent:

            def call(method: str, path: str, *, status: int = 200, token: str | None = None, **kwargs: Any) -> Any:
                result = requests.request(method, env["base"] + "/api/v1" + path, headers={"Authorization": "Bearer " + (token or env["skill_api_token"])}, timeout=40, **kwargs)
                assert result.status_code == status, result.text
                if status == 200:
                    assert result.json()["code"] == 0, result.text
                return result.json().get("data")

            space = call("POST", "/skill-core/spaces", json={"name": "Core 专属"})
            sid = space["id"]
            config = {"space_id": sid, "embd_id": env["skill_models"][0], "vector_similarity_weight": 0, "similarity_threshold": 0.0}
            call("POST", "/skill-core/config", json=config)
            folder = call("POST", "/files", json={"parent_id": space["folder_id"], "name": "orange-ui", "type": "folder"})
            source = "---\nname: orange-ui\ndescription: orange 松鼠\n---\norange interface"
            call("POST", "/files", data={"parent_id": folder["id"]}, files={"file": ("SKILL.md", source.encode())})
            assert list(client.list_objects(bucket, recursive=True))
            build = {"space_id": sid}
            assert call("POST", "/skill-core/reindex", json=build)["indexed_count"] == 1
            active = names[-1]
            expected = independent.execute(f"SELECT id,body FROM {active} ORDER BY id").fetchall()
            assert expected and any("orange" in body for _, body in expected)
            search = {"space_id": sid, "query": "orange"}
            for weight, mode in [(0, "keyword"), (1, "vector"), (0.4, "hybrid")]:
                call("POST", "/skill-core/config", json={**config, "vector_similarity_weight": weight})
                found = call("POST", "/skill-core/search", json=search)
                assert found["search_type"] == mode and found["total"] == 1 and found["skills"][0]["name"] == "orange-ui", found
            for path, payload in [("search", search), ("reindex", build)]:
                call("POST", "/skill-core/" + path, status=404, token=env["keys"][1], json=payload)
            with monkeypatch.context() as fault:

                def reject(name: str, expected: list[dict[str, Any]]) -> None:
                    assert runtime.store.count(name) == len(expected)
                    raise SkillSearchError("INDEX_VERIFY_FAILED", "No durable publication acknowledgement")

                fault.setattr(runtime.store, "seal", reject)
                call("POST", "/skill-core/reindex", status=503, json=build)
            assert independent.execute(f"SELECT id,body FROM {active} ORDER BY id").fetchall() == expected
            assert call("POST", "/skill-core/search", json=search)["total"] == 1
            assert call("POST", "/skill-core/reindex", json=build)["indexed_count"] == 1 and names[-1] != active
            assert call("DELETE", "/skill-core/spaces/" + sid, status=202)["deleting"]

            async def await_deletion() -> None:
                async with asyncio.timeout(15):
                    while True:
                        await core_runtime.sweep(sessions, core_runtime.SkillStorage(storage), runtime)
                        async with sessions() as db:
                            space_row = await db.get(db_models.PythonSkillCoreSpace, sid)
                            if space_row is None or space_row.state == "deleted":
                                return
                            assert space_row.state == "deleting", space_row.state
                        await asyncio.sleep(0.2)

            asyncio.run(await_deletion())
            with Session(env["engine"]) as db:
                finished = db.get(db_models.PythonSkillCoreSpace, sid)
                assert finished is None or finished.state == "deleted"
            assert not any(connector._table_exists(name) for name in names)
            call("GET", "/skill-core/spaces/" + sid, status=404)
            assert not list(client.list_objects(bucket, recursive=True))
    finally:
        for name in names:
            runtime.store.delete(name)
        connector.close()
        asyncio.run(engine.dispose())
        for obj in client.list_objects(bucket, recursive=True):
            client.remove_object(bucket, obj.object_name)
        client.remove_bucket(bucket)
        assert not client.bucket_exists(bucket)
