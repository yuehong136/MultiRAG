"""Owned documents, queue entries and index rows shared by the ingest and worker contracts."""

import json
import os
import threading
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, DocumentMetadata, File, File2Document, Knowledgebase, PipelineOperationLog, SourceRecoveryRecord, Task, UserCanvas, UserTenant
from api.db.services import document_status_service as status_service
from api.db.services.document_image_lock import task_image_reservation_key
from api.db.services.document_ingest_recovery import recovery_key
from api.db.services.document_source_recovery import SourceRecovery, source_recovery_key
from common import settings
from core.nlp import search
from core.utils.redis_conn import REDIS_CONN
from tests.support.document_parse_retirement import object_snapshot, sql_snapshot
from tests.support.document_parse_retirement import parse_api as parse_api


def evidence(env: dict[str, Any], label: str, value: Any) -> None:
    target = env["record_path"].with_suffix(f".ingest-{label}.json")
    with env.get("evidence_lock", threading.RLock()):
        target.write_text(json.dumps(value, default=str))


@pytest.fixture
def ingest_api(parse_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    env = parse_api
    env["evidence_lock"] = threading.RLock()
    env.update({key: uuid4().hex for key in ["a", "b", "c", "foreign", "other_kb", "canvas"]})
    env["other_collection"] = search.index_name_one(env["owners"][1], "ingest_" + env["other_kb"])
    env["ingest_manifest"] = {
        "run_id": uuid4().hex,
        "database": env["engine"].url.database,
        "document_ids": [env[key] for key in ["a", "b", "c", "foreign"]],
        "task_ids": [],
        "file_ids": [],
        "link_ids": [],
        "canvas_id": env["canvas"],
        "extra_dataset": env["other_kb"],
        "collections": [env["collection"], env["other_collection"]],
        "redis_keys": [env["queue"], *(recovery_key(env[key]) for key in ["a", "b", "c", "foreign"])],
        "task_image_keys": [],
        "objects": [],
        "http_port": env["record"]["port"],
    }
    evidence(env, "manifest", env["ingest_manifest"])
    env["ingest_manifest"]["listener"] = {"pid": os.getpid(), "command": "pytest with in-process uvicorn scratch listener", "port": env["record"]["port"], "recorded_before_ingest_creation": True}
    evidence(env, "manifest", env["ingest_manifest"])
    with Session(env["engine"]) as db:
        db.add(
            Knowledgebase(
                id=env["other_kb"], tenant_id=env["owners"][1], created_by=env["owners"][1], name="ingest_" + env["other_kb"], parser_id="naive", parser_config={}, embd_id="scratch-embedding"
            )
        )
        kb = db.get(Knowledgebase, env["kb"])
        assert kb is not None
        kb.parser_config = {"llm_id": "kb-chat", "enable_metadata": True, "metadata": {"origin": "kb"}, "built_in_metadata": [{"key": "source", "type": "string"}]}
        db.add(UserCanvas(id=env["canvas"], user_id=env["owners"][0], title="Ingest pipeline", canvas_category="dataflow_canvas", dsl={"components": {}, "path": []}))
        for key in ["a", "b", "c", "foreign"]:
            doc_id = env[key]
            dataset = env["other_kb"] if key == "foreign" else env["kb"]
            owner = env["owners"][1] if key == "foreign" else env["owners"][0]
            file_id, link_id = uuid4().hex, uuid4().hex
            env["ingest_manifest"]["file_ids"].append(file_id)
            env["ingest_manifest"]["link_ids"].append(link_id)
            env["ingest_manifest"]["objects"].append(f"{dataset}/{key}.txt")
            evidence(env, "manifest", env["ingest_manifest"])
            db.add(
                Document(
                    id=doc_id,
                    kb_id=dataset,
                    created_by=owner,
                    name=key + ".txt",
                    location=key + ".txt",
                    type="doc",
                    parser_id="naive",
                    parser_config={
                        "llm_id": "doc-chat",
                        "enable_metadata": False,
                        "metadata": {"origin": "doc"},
                        "raptor": {"use_raptor": False},
                        "graphrag": {"use_graphrag": False},
                        "custom": "preserve",
                    },
                    status="0" if key == "a" else "1",
                )
            )
            db.add(File(id=file_id, parent_id=dataset, tenant_id=owner, created_by=owner, name=key + ".txt", location=key + ".txt", type="doc"))
            db.add(File2Document(id=link_id, file_id=file_id, document_id=doc_id))
            env["storage_adapter"].put(dataset, key + ".txt", ("Original ingest " + key).encode())
        db.commit()

    def record_tasks(db: Session, *args: Any) -> None:
        for row in db.new:
            if isinstance(row, Task) and row.doc_id in env["ingest_manifest"]["document_ids"]:
                manifest = env["ingest_manifest"]
                if row.id not in manifest["task_ids"]:
                    manifest["task_ids"].append(row.id)
                    keys = [row.id + "-cancel", task_image_reservation_key(row.id)]
                    env["journal"].event("reserve-ingest-task-resources", task_id=row.id, redis_keys=keys)
                    manifest["redis_keys"].append(keys[0])
                    manifest["task_image_keys"].append(keys[1])
                    evidence(env, "manifest", manifest)

    sa.event.listen(Session, "before_flush", record_tasks)
    original_prepare = status_service.prepare_source_recovery

    def register_source_material(bind: Any, document_id: str, task_id: str, **data: Any) -> SourceRecovery:
        assert document_id in env["ingest_manifest"]["document_ids"]
        key = source_recovery_key(document_id, task_id)
        if key not in env["ingest_manifest"]["redis_keys"]:
            env["ingest_manifest"]["redis_keys"].append(key)
            evidence(env, "manifest", env["ingest_manifest"])
        return original_prepare(bind, document_id, task_id, **data)

    monkeypatch.setattr(status_service, "prepare_source_recovery", register_source_material)

    def record_recovery_owner(connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
        if "advisory_xact_lock" in statement:
            with env["evidence_lock"]:
                env["ingest_manifest"].setdefault("advisory_locks", []).append(parameters["key"])
                evidence(env, "manifest", env["ingest_manifest"])

    sa.event.listen(env["engine"], "before_cursor_execute", record_recovery_owner)
    try:
        yield env
    finally:
        sa.event.remove(Session, "before_flush", record_tasks)
        sa.event.remove(env["engine"], "before_cursor_execute", record_recovery_owner)
        with env["engine"].connect() as db:
            task_ids = list(db.scalars(sa.select(Task.id).where(Task.doc_id.in_(env["ingest_manifest"]["document_ids"]))))
        manifest = env["ingest_manifest"]
        manifest["task_ids"] = list(dict.fromkeys([*manifest["task_ids"], *task_ids]))
        keys = [*manifest["redis_keys"], *(f"{identifier}-cancel" for identifier in manifest["task_ids"])]
        keys = list(dict.fromkeys(key for key in keys if key != env["queue"]))
        image_keys = list(dict.fromkeys([*manifest["task_image_keys"], *(task_image_reservation_key(identifier) for identifier in manifest["task_ids"])]))
        manifest["task_image_keys"] = image_keys
        manifest["redis_keys"] = list(dict.fromkeys([*manifest["redis_keys"], *keys]))
        evidence(env, "manifest", manifest)
        evidence(env, "final", snapshot(env))
        with env["engine"].connect() as db:
            source_rows = [dict(row) for row in db.execute(sa.select(SourceRecoveryRecord.__table__).where(SourceRecoveryRecord.document_id.in_(manifest["document_ids"]))).mappings()]
        source_states = {}
        for key in keys:
            if key.startswith("document-source-recovery:"):
                raw = REDIS_CONN.REDIS.get(key)
                dump = REDIS_CONN.REDIS.dump(key)
                source_states[key] = {"value": raw, "dump_hex": dump.hex() if dump is not None else None, "pttl": REDIS_CONN.REDIS.pttl(key), "absent": raw is None}
        evidence(env, "source-recovery-cleanup-before", {"rows": source_rows, "redis_states": source_states})
        REDIS_CONN.REDIS.delete(*keys, *image_keys) if keys or image_keys else None
        settings.docStoreConn.delete_idx(env["other_collection"], env["other_kb"])
        with Session(env["engine"]) as db:
            for model, condition in [
                (SourceRecoveryRecord, SourceRecoveryRecord.document_id.in_(manifest["document_ids"])),
                (DocumentMetadata, DocumentMetadata.id.in_(manifest["document_ids"])),
                (PipelineOperationLog, PipelineOperationLog.document_id.in_(manifest["document_ids"])),
                (Task, Task.doc_id == env["foreign"]),
                (File2Document, File2Document.id.in_(manifest["link_ids"])),
                (File, File.id.in_(manifest["file_ids"])),
                (Document, Document.id == env["foreign"]),
                (UserCanvas, UserCanvas.id == env["canvas"]),
                (UserTenant, UserTenant.tenant_id.in_([env["kb"], *env["owners"]]) & UserTenant.user_id.in_(env["owners"])),
                (Knowledgebase, Knowledgebase.id == env["other_kb"]),
            ]:
                db.execute(sa.delete(model).where(condition))
            db.commit()
        assert not settings.docStoreConn.has_collection(env["other_collection"])
        assert not any(REDIS_CONN.REDIS.exists(key) for key in [*keys, *image_keys])
        env["journal"].event("ingest-image-reservation-cleanup-readback", keys=image_keys, absent=True)
        with env["engine"].connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(SourceRecoveryRecord).where(SourceRecoveryRecord.document_id.in_(manifest["document_ids"]))) == 0
            assert db.scalar(sa.select(sa.func.count()).select_from(UserCanvas).where(UserCanvas.id == env["canvas"])) == 0
            assert db.scalar(sa.select(sa.func.count()).select_from(File2Document).where(File2Document.id.in_(manifest["link_ids"]))) == 0
            assert db.scalar(sa.select(sa.func.count()).select_from(File).where(File.id.in_(manifest["file_ids"]))) == 0
            for key in manifest.get("advisory_locks", []):
                # Document finalizers lock hashtextextended(:key, 0), while recovery uses a bigint directly.
                lock_id = db.scalar(sa.text("SELECT hashtextextended(:key, 0)"), {"key": key}) if isinstance(key, str) else key
                assert isinstance(lock_id, int)
                unsigned = lock_id & ((1 << 64) - 1)
                assert (
                    db.scalar(
                        sa.text(
                            "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=:high AND objid=:low AND objsubid=1 AND database=(SELECT oid FROM pg_database WHERE datname=current_database())"
                        ),
                        {"high": unsigned >> 32, "low": unsigned & ((1 << 32) - 1)},
                    )
                    == 0
                )
        manifest["advisory_locks_remaining"] = 0
        manifest["source_recovery_remaining"] = 0
        manifest["source_recovery_keys_removed"] = True
        manifest["extra_resources_removed"] = True
        evidence(env, "manifest", manifest)


def snapshot(env: dict[str, Any]) -> dict[str, Any]:
    indexes = {}
    for name in ["collection", "other_collection"]:
        indexes[name] = index_snapshot({**env, "collection": env[name]})
    with env["engine"].connect() as db:
        extra = {model.__tablename__: [dict(row) for row in db.execute(sa.select(model.__table__)).mappings()] for model in [UserCanvas, PipelineOperationLog, DocumentMetadata]}
    # Failed SQL attempts also register potential keys in the manifest. Only
    # existing Redis values belong to the state; absence is audited at cleanup.
    flags = {key: value for key in env["ingest_manifest"]["redis_keys"] if key != env["queue"] and (value := REDIS_CONN.REDIS.get(key)) is not None}
    return {
        "sql": sql_snapshot(env),
        "extra_sql": extra,
        "index": indexes,
        "objects": {key: binary.hex() for key, binary in object_snapshot(env).items()},
        "queue": REDIS_CONN.REDIS.xrange(env["queue"]),
        "flags": flags,
    }


def index_snapshot(env: dict[str, Any]) -> list[dict[str, Any]]:
    from pymilvus import MilvusClient

    from common.config_utils import CONFIGS

    config = CONFIGS["milvus"]
    client = MilvusClient(uri=config["hosts"], user=config.get("username", ""), password=config.get("password", ""), db_name=config.get("db_name") or "default")
    try:
        if not client.has_collection(env["collection"]):
            return []
        # Include empty primary keys so a producer bug cannot disappear from
        # acceptance. These scratch collections contain at most a few rows.
        rows = client.query(env["collection"], filter="", limit=16384, output_fields=["*", "vector", "q_768_vec"], consistency_level="Strong")
        assert len(rows) < 16384
        return sorted(rows, key=lambda row: row["pk"])
    finally:
        client.close()


def post(env: dict[str, Any], ids: list[str], run: Any = 1, *, path: str = "/api/v1/documents/ingest", token: str | None = None, **options: Any) -> dict[str, Any]:
    response = requests.post(env["base"] + path, headers={"Authorization": "Bearer " + (token or env["jwt"])}, json={"doc_ids": ids, "run": run, **options}, timeout=30)
    body = response.json()
    evidence(env, "last-http", {"status": response.status_code, "body": body})
    with env["evidence_lock"]:
        history = env.setdefault("http_records", [])
        history.append({"path": path, "doc_ids": ids, "run": run, **options, "status": response.status_code, "body": body})
        evidence(env, "http-log", history)
    return body


def tasks(env: dict[str, Any], doc_id: str) -> list[dict[str, Any]]:
    with env["engine"].connect() as db:
        rows = [dict(row) for row in db.execute(sa.select(Task.__table__).where(Task.doc_id == doc_id).order_by(Task.id)).mappings()]
    manifest = env["ingest_manifest"]
    manifest["task_ids"] = list(dict.fromkeys([*manifest["task_ids"], *(row["id"] for row in rows)]))
    manifest["redis_keys"] = list(dict.fromkeys([*manifest["redis_keys"], *(f"{row['id']}-cancel" for row in rows)]))
    evidence(env, "manifest", manifest)
    return rows


def source(env: dict[str, Any], doc_id: str, *, identifier: str | None = None, text: str = "Historical content", mother: str = "") -> dict[str, Any]:
    chunk_id = identifier or uuid4().hex
    return {
        "pk": chunk_id,
        "id": chunk_id,
        "doc_id": doc_id,
        "kb_id": env["kb"],
        "content_with_weight": text,
        "docnm_kwd": "source.txt",
        "available_int": 0 if doc_id == env["a"] else 1,
        "vector": [0.2] * 768,
        "q_768_vec": [0.2] * 768,
        "create_timestamp_flt": 1790920000.0,
        "create_time": "2026-10-02 10:00:00",
        "mom_id": mother,
    }
