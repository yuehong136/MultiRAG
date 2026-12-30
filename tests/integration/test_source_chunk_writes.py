"""Batch chunk writes against real SQL/Milvus/Redis/MinIO: retry, cleanup and ownership.

Only the named store or SQL fault is controlled; every result is read back independently.
"""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, Task
from api.db.services import document_status_service as status_service
from api.db.services.document_status_service import SourceChunkWriteError, insert_source_chunks
from api.db.services.document_task_service import discard_task_chunks, put_task_image
from common import settings
from common.doc_store.document_history import document_history
from core.svr import task_executor
from core.utils.redis_conn import REDIS_CONN
from tests.support.database import scratch_database
from tests.support.document_ingest import evidence, index_snapshot, post, snapshot, source, tasks
from tests.support.document_ingest import ingest_api as ingest_api
from tests.support.document_parse_retirement import parse_api as parse_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

BULK_CHUNKS = 289


def _start(env: dict[str, Any], key: str = "b") -> str:
    # The worker creates the collection before it writes the first chunk.
    if not settings.docStoreConn.has_collection(env["collection"]):
        settings.docStoreConn.create_idx(env["collection"], env["kb"], 768)
    assert post(env, [env[key]])["code"] == 0
    return str(tasks(env, env[key])[0]["id"])


def _ledger(env: dict[str, Any], key: str = "b") -> tuple[int, int, int, int]:
    with Session(env["engine"]) as db:
        doc, kb = db.get(Document, env[key]), db.get(Knowledgebase, env["kb"])
        assert doc is not None and kb is not None
        return doc.chunk_num, doc.token_num, kb.chunk_num, kb.token_num


def _task(env: dict[str, Any], task_id: str) -> Task:
    with Session(env["engine"]) as db:
        row = db.get(Task, task_id)
        assert row is not None
        db.expunge(row)
        return row


def _run(env: dict[str, Any], task_id: str, rows: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    """Drive the worker's own insertion loop, including its failure handling."""
    messages: list[str] = []
    schema = settings.docStoreConn.get_client().describe_collection(env["collection"])
    with Session(env["engine"]) as db:

        def progress(prog: float | None = None, msg: str = "") -> None:
            if prog is not None and prog < 0:
                messages.append(msg)
                task_executor.set_progress(db, task_id, prog=prog, msg=msg)

        done = asyncio.run(task_executor.insert_chunks(db, task_id, env["owners"][0], env["kb"], rows, progress, env["collection"], schema))
    return done, messages


@pytest.mark.parametrize("fault", ["exception", "rejected", "lost_reply"])
def test_brief_store_failure_is_retried_without_duplicates(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    env = ingest_api
    task_id = _start(env)
    native = settings.docStoreConn.insert
    attempts: list[int] = []

    def insert(rows: list[dict[str, Any]], *args: Any) -> Any:
        attempts.append(len(rows))
        if len(attempts) < 3:
            if fault == "lost_reply":
                assert native(rows, *args) == []
            if fault == "rejected":
                return ["controlled rejection"]
            raise ConnectionError("controlled brief outage")
        return native(rows, *args)

    monkeypatch.setattr(settings.docStoreConn, "insert", insert)
    rows = [{**source(env, env["b"], text=f"Chunk {number}"), "ingest_tokens_int": 5} for number in range(2)]
    assert insert_source_chunks(env["engine"], rows, env["collection"], env["kb"], task_id) == []
    assert attempts == [2, 2, 2]
    assert sorted(row["pk"] for row in index_snapshot(env)) == sorted(row["id"] for row in rows)
    # Rows accepted by an attempt whose reply was lost still count once.
    assert _ledger(env) == (2, 10, 2, 10)
    assert (_task(env, task_id).chunk_ids or "").split() == [row["id"] for row in rows]


@pytest.mark.parametrize("fault", ["store", "partial_store", "sql_before", "sql_after"])
def test_failed_run_removes_only_its_own_chunks(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    env = ingest_api
    monkeypatch.setattr(settings, "DOC_BULK_SIZE", 4)
    older = source(env, env["b"], text="Kept from an earlier parse")
    assert settings.docStoreConn.insert([older], env["collection"], env["kb"]) == []
    with Session(env["engine"]) as db:
        db.execute(sa.update(Document).where(Document.id == env["b"]).values(chunk_num=1, token_num=11))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == env["kb"]).values(chunk_num=1, token_num=11))
        db.commit()
    task_id = _start(env)
    env["ingest_manifest"]["objects"].append(f"{env['kb']}/failed-image")
    put_task_image(task_id, env["b"], env["kb"], env["owners"][0], bucket=env["kb"], fnm="failed-image", binary=b"Image of the failed run")
    before_objects = snapshot(env)["objects"]
    failed_image = next(key for key in before_objects if key.endswith("failed-image"))
    rows = [{**source(env, env["b"], text=f"Child {number}"), "mom": f"Mother {number // 5}"} for number in range(10)]
    rows[0].update(ingest_tokens_int=7, img_id=f"{env['kb']}-failed-image")
    native, commit = settings.docStoreConn.insert, Session.commit
    reached = refuse_commit = False

    def insert(batch: list[dict[str, Any]], *args: Any) -> Any:
        # Mothers and the first batch of children land before the outage.
        nonlocal reached, refuse_commit
        if any(row["id"] == rows[5]["id"] for row in batch):
            reached = True
            if fault.startswith("sql"):
                refuse_commit = True
            else:
                if fault == "partial_store":
                    assert native(batch[:2], *args) == []
                raise ConnectionError("controlled outage")
        return native(batch, *args)

    def failing_commit(db: Session) -> None:
        nonlocal refuse_commit
        if refuse_commit:
            refuse_commit = False
            if fault == "sql_after":
                commit(db)
            raise RuntimeError("controlled commit failure")
        commit(db)

    with monkeypatch.context() as scope:
        scope.setattr(settings.docStoreConn, "insert", insert)
        scope.setattr(Session, "commit", failing_commit)
        done, messages = _run(env, task_id, rows)
    assert not done and reached and len(messages) == 1
    step = "Saving the chunk records failed (RuntimeError)" if fault.startswith("sql") else "Writing chunks to the vector store failed (ConnectionError)"
    assert messages[0].startswith(step) and "were removed" in messages[0]
    assert [row["pk"] for row in index_snapshot(env)] == [older["id"]]
    assert _ledger(env) == (1, 11, 1, 11)
    failed = _task(env, task_id)
    assert failed.progress == -1 and not failed.chunk_ids and ":ingest-tokens:" not in (failed.digest or "")
    after = snapshot(env)
    assert after["objects"] == {key: value for key, value in before_objects.items() if key != failed_image}
    assert not REDIS_CONN.REDIS.exists(f"document-task-images:{task_id}")
    evidence(env, "failed-run", {"fault": fault, "message": messages[0], "after": after})

    # Parsing again after the outage needs no manual repair.
    retry_id = _start(env)
    done, messages = _run(env, retry_id, rows)
    assert done and not messages
    assert len(index_snapshot(env)) == 1 + 10 + 2 and _ledger(env) == (11, 18, 11, 18)


def test_cleanup_keeps_what_another_page_task_uses(ingest_api: dict[str, Any]) -> None:
    env = ingest_api
    task_id, sibling = _start(env), uuid4().hex
    env["ingest_manifest"]["task_ids"].append(sibling)
    with Session(env["engine"]) as db:
        db.add(Task(id=sibling, doc_id=env["b"], progress=0.1, chunk_ids="", digest="sibling"))
        db.commit()
    mother = source(env, env["b"], text="Shared mother")
    mother["mom_id"] = mother["id"]
    env["ingest_manifest"]["objects"].extend(f"{env['kb']}/{name}" for name in ["shared-image", "pending-image"])
    for name in ["shared-image", "pending-image"]:
        for owner in [task_id, sibling]:
            put_task_image(owner, env["b"], env["kb"], env["owners"][0], bucket=env["kb"], fnm=name, binary=b"Shared image")
    same = {**source(env, env["b"], text="Repeated page header"), "img_id": f"{env['kb']}-shared-image"}
    own = {**source(env, env["b"], text="Failed page", mother=mother["id"]), "img_id": f"{env['kb']}-shared-image"}
    other = source(env, env["b"], text="Other page", mother=mother["id"])
    for owner, batch in [(task_id, [mother]), (task_id, [same, own]), (sibling, [mother]), (sibling, [same, other])]:
        insert_source_chunks(env["engine"], [dict(row) for row in batch], env["collection"], env["kb"], owner)
    assert _ledger(env)[0] == 3
    objects = snapshot(env)["objects"]
    assert sum(key.endswith(("shared-image", "pending-image")) for key in objects) == 2
    assert discard_task_chunks(env["engine"], task_id, env["b"], env["kb"], env["collection"], [mother["id"], same["id"], own["id"]])
    assert {row["pk"] for row in index_snapshot(env)} == {mother["id"], same["id"], other["id"]}
    assert _ledger(env)[0] == 2 and set((_task(env, sibling).chunk_ids or "").split()) == {same["id"], other["id"]}
    assert snapshot(env)["objects"] == objects
    assert not REDIS_CONN.REDIS.exists(f"document-task-images:{task_id}")


@pytest.mark.parametrize("winner", ["cancel", "reparse"])
@pytest.mark.parametrize(("size", "checkpoint"), [(4, 4), (32, 256)])
def test_replaced_worker_removes_nothing(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, winner: str, size: int, checkpoint: int) -> None:
    env = ingest_api
    monkeypatch.setattr(settings, "DOC_BULK_SIZE", size)
    monkeypatch.setattr(task_executor, "CHUNK_CHECKPOINT_ROWS", checkpoint)
    task_id = _start(env)
    with Session(env["engine"]) as db:
        db.execute(sa.update(Task).where(Task.id == task_id).values(progress=0.1, progress_msg="Started"))
        db.commit()
    rows = [source(env, env["b"], text=f"Chunk {number}") for number in range(checkpoint + 2)]
    native = settings.docStoreConn.insert
    seen: list[int] = []
    messages: list[str] = []
    after: dict[str, Any] = {}

    def insert(batch: list[dict[str, Any]], *args: Any) -> Any:
        result = native(batch, *args)
        seen.append(len(batch))
        return result

    def replaced(identifier: str) -> bool:
        # The owner changes after the first committed checkpoint, before
        # the stale worker can start the next request.
        if sum(seen) == checkpoint and not after:
            if winner == "cancel":
                assert post(env, [env["b"]], 2)["code"] == 0
            else:
                assert post(env, [env["b"]], delete=True)["code"] == 0
                assert tasks(env, env["b"])[0]["id"] != task_id
                assert native([dict(rows[0])], env["collection"], env["kb"]) == []
            after.update(snapshot(env))
        return False

    def progress(prog: float | None = None, msg: str = "") -> None:
        if prog == -1:
            messages.append(msg)

    monkeypatch.setattr(settings.docStoreConn, "insert", insert)
    monkeypatch.setattr(task_executor, "has_canceled", replaced)
    schema = settings.docStoreConn.get_client().describe_collection(env["collection"])
    with Session(env["engine"]) as db:
        done = asyncio.run(task_executor.insert_chunks(db, task_id, env["owners"][0], env["kb"], rows, progress, env["collection"], schema))
    assert not done and seen == [size] * (checkpoint // size)
    assert messages == ["The task was canceled or replaced before all chunks were written."]
    assert snapshot(env) == after
    if winner == "reparse":
        assert not discard_task_chunks(env["engine"], task_id, env["b"], env["kb"], env["collection"], [row["id"] for row in rows])
        assert snapshot(env) == after


def test_unavailable_cleanup_is_reported(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = ingest_api
    task_id = _start(env)

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("controlled outage")

    with monkeypatch.context() as scope:
        scope.setattr(settings.docStoreConn, "insert", unavailable)
        scope.setattr(task_executor, "discard_task_chunks", unavailable)
        done, messages = _run(env, task_id, [source(env, env["b"])])
    assert not done and "could not be removed" in messages[0]
    assert _task(env, task_id).progress == -1 and _ledger(env) == (0, 0, 0, 0)


@pytest.mark.parametrize("fail_at", [None, 200, 288])
def test_large_document_keeps_redis_and_batch_reads_small(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fail_at: int | None) -> None:
    env = ingest_api
    task_id = _start(env)
    rows = [{**source(env, env["b"], text=f"Chunk {number} " + "x" * 2000), "vector": [number / 1000] * 768, "q_768_vec": [number / 1000] * 768} for number in range(BULK_CHUNKS)]
    rows[0]["ingest_tokens_int"] = 1000
    native = settings.docStoreConn.insert
    written: list[str] = []
    checkpoints: list[int] = []
    reads: list[int] = []
    redis_writes: list[int] = []

    def insert(batch: list[dict[str, Any]], *args: Any) -> Any:
        if fail_at is not None and len(written) >= fail_at:
            raise ConnectionError("controlled outage")
        written.extend(row["id"] for row in batch)
        return native(batch, *args)

    def history(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        reads.append(len(kwargs["ids"]))
        return document_history(*args, **kwargs)

    register = status_service.add_document_chunk_count

    def count(db: Session, document: str, dataset: str, delta: int) -> None:
        checkpoints.append(delta)
        register(db, document, dataset, delta)

    execute = REDIS_CONN.REDIS.execute_command

    def redis_command(*args: Any, **options: Any) -> Any:
        redis_writes.append(sum(len(str(arg)) for arg in args))
        return execute(*args, **options)

    with monkeypatch.context() as scope:
        scope.setattr(settings.docStoreConn, "insert", insert)
        scope.setattr(status_service, "document_history", history)
        scope.setattr(status_service, "add_document_chunk_count", count)
        scope.setattr(settings, "DOC_BULK_SIZE", 32)
        scope.setattr(REDIS_CONN.REDIS, "execute_command", redis_command)
        done, messages = _run(env, task_id, rows)
    assert max(reads) <= 32
    assert checkpoints == ([256, 33] if fail_at is None else [] if fail_at < 256 else [256])
    assert redis_writes and max(redis_writes) < 4096
    if fail_at is None:
        assert done and not messages and len(index_snapshot(env)) == BULK_CHUNKS
        assert _ledger(env) == (BULK_CHUNKS, 1000, BULK_CHUNKS, 1000)
        assert len((_task(env, task_id).chunk_ids or "").split()) == BULK_CHUNKS
    else:
        assert not done and "were removed" in messages[0] and len(written) >= fail_at
        assert index_snapshot(env) == [] and _ledger(env) == (0, 0, 0, 0)
    evidence(env, "large-document", {"fail_at": fail_at, "written": len(written), "batches": len(reads), "largest_redis_command": max(redis_writes)})


def test_write_error_names_the_store_step(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = ingest_api
    task_id = _start(env)
    monkeypatch.setattr(settings.docStoreConn, "insert", lambda *args: None)
    with pytest.raises(SourceChunkWriteError, match="after 3 attempts"):
        insert_source_chunks(env["engine"], [source(env, env["b"])], env["collection"], env["kb"], task_id)


@pytest.fixture
def migration_database(postgres_service: None, tmp_path: Path) -> Iterator[sa.Engine]:
    with scratch_database(tmp_path) as engine:
        yield engine


def test_migration_drops_the_recovery_table_with_unfinished_rows(migration_database: sa.Engine, alembic_cfg: Config) -> None:
    table = "t_document_source_recovery"
    cfg = Config(alembic_cfg.config_file_name)
    cfg.set_main_option("script_location", alembic_cfg.get_main_option("script_location"))

    def columns(db: sa.Connection) -> dict[str, tuple[str, bool]]:
        return {column["name"]: (str(column["type"]), column["nullable"]) for column in sa.inspect(db).get_columns(table, schema="usr_ai")}

    with migration_database.begin() as db:
        cfg.attributes["connection"] = db
        assert not sa.inspect(db).has_table(table, schema="usr_ai")
        command.downgrade(cfg, "94ed7d91bd2c")
        recreated = columns(db)
        db.execute(sa.text(f"INSERT INTO usr_ai.{table} (id, document_id, task_id, wire) VALUES ('n', 'd', 't', :wire)"), {"wire": json.dumps({"payload": {"phase": "applied"}})})
        command.upgrade(cfg, "5c1e8a7d3f20")
        assert not sa.inspect(db).has_table(table, schema="usr_ai")
        # A database that never had the table upgrades too.
        command.stamp(cfg, "94ed7d91bd2c")
        command.upgrade(cfg, "5c1e8a7d3f20")
        # The original revision no longer depends on the removed model and builds the same table.
        command.stamp(cfg, "e1f3a5c7b9d0")
        command.upgrade(cfg, "a9c810f1d2e3")
        assert columns(db) == recreated
        assert {tuple(sorted(key["column_names"])) for key in sa.inspect(db).get_unique_constraints(table, schema="usr_ai")} == {("document_id", "task_id")}
