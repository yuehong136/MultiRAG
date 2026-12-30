"""Document parser updates that overlap other writers or a changed authorization."""

import copy
import hashlib
import json
import threading
import time
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, Task, UserCanvas, UserTenant
from api.db.services import document_image_lock as image_lock
from api.db.services import document_ingest_service as ingest_service
from api.db.services import document_parser_service as parser_service
from api.db.services import document_status_service as status_service
from api.db.services import document_task_service as task_service
from api.db.services.document_ingest_recovery import recovery_key
from common import settings
from core.utils.redis_conn import REDIS_CONN
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.document_parser_update import bootstrapped_engine as bootstrapped_engine
from tests.support.document_parser_update import parser_api as parser_api
from tests.support.document_parser_update import parser_database as parser_database
from tests.support.document_parser_update import patch, save, snapshot


@pytest.mark.parametrize("change", ["deleted", "private", "category", "dsl", "foreign_owner"])
def test_actual_canvas_lookup_window_revalidation_preserves_other_state(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    env = parser_api
    original = parser_service.save_document_update
    expected: dict[str, Any] = {}

    def window(*args: Any) -> Any:
        with Session(env["engine"]) as db:
            if change == "deleted":
                db.execute(sa.delete(UserCanvas).where(UserCanvas.id == env["canvas"]))
            else:
                values = (
                    {"permission": "me"}
                    if change == "private"
                    else {"canvas_category": "agent_canvas"}
                    if change == "category"
                    else {"dsl": {}}
                    if change == "dsl"
                    else {"user_id": env["ids"]["other"]}
                )
                db.execute(sa.update(UserCanvas).where(UserCanvas.id == env["canvas"]).values(**values))
            db.commit()
        expected.update(snapshot(env))
        return original(*args)

    monkeypatch.setattr(parser_service, "save_document_update", window)
    patch(
        env,
        {"pipeline_id": env["canvas"], "parser_config": {"TokenChunker": {"chunk_token_size": 170}}, "enabled": True, "name": "new.txt", "meta_fields": {"score": 1}},
        role="admin",
        status=400 if change in {"category", "dsl"} else 404,
    )
    assert snapshot(env) == expected


@pytest.mark.parametrize("change", ["inactive_kb", "inactive_member", "removed_member", "normal_member"])
def test_document_authorization_window_preserves_other_state(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    env = parser_api
    original = parser_service.save_document_update
    expected: dict[str, Any] = {}

    def window(*args: Any) -> Any:
        with Session(env["engine"]) as db:
            member = (UserTenant.tenant_id == env["ids"]["owner"]) & (UserTenant.user_id == env["ids"]["admin"])
            if change == "inactive_kb":
                db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == env["ids"]["kb"]).values(status="0"))
            elif change == "removed_member":
                db.execute(sa.delete(UserTenant).where(member))
            else:
                db.execute(sa.update(UserTenant).where(member).values(**({"status": "0"} if change == "inactive_member" else {"role": "normal"})))
            db.commit()
        expected.update(snapshot(env))
        return original(*args)

    monkeypatch.setattr(parser_service, "save_document_update", window)
    body = patch(env, {"chunk_method": "paper", "name": "new.txt", "enabled": True, "meta_fields": {"score": 1}}, role="admin", status=403 if change == "normal_member" else 404)
    assert body["code"] == ("DOCUMENT_UPDATE_FORBIDDEN" if change == "normal_member" else "DOCUMENT_UPDATE_UNAVAILABLE")
    assert snapshot(env) == expected


def test_same_document_conflict_and_independent_document_ledger_progress(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    env = parser_api
    # Independent document operations use disjoint image keys. A shared key is
    # deliberately serialized, covered by the exact-key window tests below.
    key = "independent-b.png"
    env["parser_record"]["manifest"]["objects"].append((env["ids"]["kb"], key))
    save(env["parser_record_path"], env["parser_record"])
    env["storage"].put(env["ids"]["kb"], key, b"Independent document image bytes")
    assert settings.docStoreConn.update({"doc_id": env["docs"]["b"]}, {"img_id": env["ids"]["kb"] + "-" + key}, env["collections"]["kb"], env["ids"]["kb"]) is True
    entered, release = threading.Event(), threading.Event()
    original_set = ingest_service._set_document

    def hold(db: Session, doc: Document, kb: Knowledgebase, values: dict[str, Any]) -> None:
        if doc.id == env["docs"]["a"] and values.get("name") == "first.txt":
            entered.set()
            assert release.wait(20)
        original_set(db, doc, kb, values)

    monkeypatch.setattr(ingest_service, "_set_document", hold)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(patch, env, {"chunk_method": "paper", "name": "first.txt"})
        assert entered.wait(10)
        second = pool.submit(patch, env, {"chunk_method": "book", "name": "second.txt"}, status=409)
        try:
            other = pool.submit(patch, env, {"chunk_method": "paper"}, key="b")
            assert other.result(10)["code"] == 0
            assert not first.done()
        finally:
            release.set()
        assert first.result(10)["code"] == 0
        assert second.result(10)["code"] == "DOCUMENT_UPDATE_CONFLICT"
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).name == "first.txt"
        kb = db.get(Knowledgebase, env["ids"]["kb"])
        assert (kb.chunk_num, kb.token_num) == (0, 0)
    assert REDIS_CONN.REDIS.xlen(env["queue"]) == 0


def test_actual_http_repeated_cancellation_drains_owned_patch_work(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    env = parser_api
    entered, release, captured = threading.Event(), threading.Event(), threading.Event()
    handler: dict[str, Any] = {}
    original_finish, original_set = parser_service.finish_status_write, ingest_service._set_document

    async def finish(work: Any) -> Any:
        handler.update(loop=asyncio.get_running_loop(), task=asyncio.current_task())
        captured.set()
        return await original_finish(work)

    def hold(*args: Any, **kwargs: Any) -> None:
        entered.set()
        assert release.wait(15)
        original_set(*args, **kwargs)

    monkeypatch.setattr(parser_service, "finish_status_write", finish)
    monkeypatch.setattr(ingest_service, "_set_document", hold)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            requests.patch,
            env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents/{env['docs']['a']}",
            json={"chunk_method": "paper"},
            headers={"Authorization": "Bearer " + env["tokens"]["owner"]},
            timeout=30,
        )
        try:
            assert entered.wait(10) and captured.wait(5)
            for _ in range(2):
                with Session(env["engine"]) as db:
                    with pytest.raises(sa.exc.OperationalError):
                        db.scalar(sa.select(Document).where(Document.id == env["docs"]["a"]).with_for_update(nowait=True))
                delivered = threading.Event()
                handler["loop"].call_soon_threadsafe(handler["task"].cancel)
                handler["loop"].call_soon_threadsafe(delivered.set)
                assert delivered.wait(3) and not future.done()
        finally:
            release.set()
        assert future.result(10).status_code == 500
    with Session(env["engine"]) as db:
        doc = db.scalar(sa.select(Document).where(Document.id == env["docs"]["a"]).with_for_update(nowait=True))
        assert doc.parser_id == "paper" and doc.run == "0" and doc.chunk_num == doc.token_num == 0
    assert not REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"])) and REDIS_CONN.REDIS.xlen(env["queue"]) == 0
    env["parser_record"]["cancelled_http_owned_drain"] = snapshot(env)
    save(env["parser_record_path"], env["parser_record"])


def test_foreign_native_orphan_reference_protects_history_image(parser_api: dict[str, Any]) -> None:
    env = parser_api
    row = copy.deepcopy(env["parser_record"]["source_rows"][4])
    row.update(id=uuid4().hex, doc_id=uuid4().hex, img_id=env["ids"]["kb"] + "-history.png")
    row["pk"] = row["id"]
    env["parser_record"]["manifest"]["native_orphan"] = {"collection": env["collections"]["foreign"], "row_id": row["id"], "document_id": row["doc_id"]}
    save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        assert db.get(Document, row["doc_id"]) is None
    assert settings.docStoreConn.insert([row], env["collections"]["foreign"], env["ids"]["foreign"]) == []
    before = snapshot(env)
    data = patch(env, {"chunk_method": "paper"})["data"]
    assert data["chunk_count"] == 0 and data["state"] == "UNSTART"
    after = snapshot(env)
    assert after["index"]["foreign"] == before["index"]["foreign"] and after["objects"] == before["objects"]
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") is not None


@pytest.mark.parametrize("window", ["delete", "restore"])
@pytest.mark.parametrize("first", ["image_write", "reference_insert"])
def test_actual_exact_image_lock_serializes_mutation_windows(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, window: str, first: str) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from api.db.services.document_status_service import insert_source_chunks
    from api.db.services.document_task_service import put_task_image

    env = parser_api
    response = requests.post(env["base"] + "/api/v1/documents/ingest", json={"doc_ids": [env["docs"]["b"]], "run": 1}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    with Session(env["engine"]) as db:
        task_id = db.scalar(sa.select(Task.id).where(Task.doc_id == env["docs"]["b"]))
    before = snapshot(env)
    row = copy.deepcopy(env["parser_record"]["source_rows"][3])
    row.update(id=uuid4().hex, doc_id=env["docs"]["b"], img_id=env["ids"]["kb"] + "-history.png")
    row["pk"] = row["id"]
    env["parser_record"]["manifest"]["new_native_chunk_id"] = row["id"]
    save(env["parser_record_path"], env["parser_record"])
    original_raw = env["adapter"].get_bytes(env["ids"]["kb"], "history.png")
    ready, release, attempted = threading.Event(), threading.Event(), threading.Event()
    writer_thread: list[int] = []
    key = int.from_bytes(hashlib.sha256(("document-image\0" + env["ids"]["kb"] + "\0history.png").encode()).digest()[:8], signed=True)
    original_rm, original_put = env["storage"].rm, env["adapter"].put

    def pause() -> None:
        ready.set()
        assert release.wait(20)

    def rm(*args: Any, **kwargs: Any) -> Any:
        if args[:2] == (env["ids"]["kb"], "history.png"):
            pause()
        return original_rm(*args, **kwargs)

    def put(*args: Any, **kwargs: Any) -> Any:
        namespace = args[0] if args else kwargs["bucket"]
        name = args[1] if len(args) > 1 else kwargs["fnm"]
        binary = args[2] if len(args) > 2 else kwargs["binary"]
        if (namespace, name, binary) == (env["ids"]["kb"], "history.png", original_raw):
            pause()
        return original_put(*args, **kwargs)

    def late_sql(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Controlled failure before image compensation")

    def lock_attempt(connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
        if writer_thread and threading.get_ident() == writer_thread[0] and "pg_advisory_xact_lock(" in statement and parameters.get("key") == key:
            attempted.set()

    winner = b"Later writer bytes inside the image mutation window"

    def writer() -> None:
        writer_thread.append(threading.get_ident())

        def image() -> None:
            put_task_image(task_id, env["docs"]["b"], env["ids"]["kb"], env["ids"]["owner"], bucket=env["ids"]["kb"], fnm="history.png", binary=winner)

        def reference() -> None:
            insert_source_chunks(env["engine"], [row], env["collections"]["kb"], env["ids"]["kb"], task_id)

        if first == "image_write":
            image()
            reference()
        else:
            reference()
            image()

    sa.event.listen(env["engine"], "before_cursor_execute", lock_attempt)
    try:
        with monkeypatch.context() as fault:
            if window == "delete":
                fault.setattr(env["storage"], "rm", rm)
            else:
                fault.setattr(ingest_service, "_set_document", late_sql)
                fault.setattr(env["adapter"], "put", put)
            with ThreadPoolExecutor(max_workers=2) as pool:
                mutation = pool.submit(patch, env, {"chunk_method": "paper"}, status=200 if window == "delete" else 500)
                try:
                    assert ready.wait(10)
                    later = pool.submit(writer)
                    assert attempted.wait(10)
                    unsigned = key & ((1 << 64) - 1)
                    deadline = time.monotonic() + 4
                    while True:
                        with env["engine"].connect() as db:
                            locks = [
                                dict(r)
                                for r in db.execute(
                                    sa.text(
                                        "SELECT pid, granted FROM pg_locks WHERE locktype='advisory' AND classid=:high AND objid=:low AND objsubid=1 AND database=(SELECT oid FROM pg_database WHERE datname=current_database())"
                                    ),
                                    {"high": unsigned >> 32, "low": unsigned & ((1 << 32) - 1)},
                                ).mappings()
                            ]
                        if any(not lock["granted"] for lock in locks):
                            break
                        assert time.monotonic() < deadline
                        time.sleep(0.02)
                    assert not later.done()
                    env["parser_record"]["blocked_mutation_window"] = {"window": window, "first": first, "sql_locks": locks, "stores": snapshot(env)}
                    save(env["parser_record_path"], env["parser_record"])
                finally:
                    release.set()
                body = mutation.result(30)
                later.result(30)
                if window == "restore":
                    assert body["code"] == "DOCUMENT_UPDATE_FAILED" and body["details"]["outcome"] == "unchanged"
    finally:
        release.set()
        sa.event.remove(env["engine"], "before_cursor_execute", lock_attempt)
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") == winner
    after = snapshot(env)
    native = next(item for item in after["index"]["kb"]["rows"] if item["id"] == row["id"])
    assert native["img_id"] == row["img_id"] and native["q_768_vec"] and native["vector"]
    assert after["index"]["foreign"] == before["index"]["foreign"] and after["queue"] == before["queue"]
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["b"]).chunk_num == 2
        assert db.get(Knowledgebase, env["ids"]["kb"]).chunk_num == (2 if window == "delete" else 4)
    assert not REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"]))
    env["parser_record"]["mutation_window_winner"] = {"bytes": winner, "native_row": native, "stores": after}
    save(env["parser_record_path"], env["parser_record"])


@pytest.mark.parametrize("completion", ["insert", "cancel"])
def test_current_task_pending_image_survives_put_to_reference_gap(parser_api: dict[str, Any], completion: str) -> None:
    from concurrent.futures import ThreadPoolExecutor

    env = parser_api
    response = requests.post(env["base"] + "/api/v1/documents/ingest", json={"doc_ids": [env["docs"]["b"]], "run": 1}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    with Session(env["engine"]) as db:
        task_id = db.scalar(sa.select(Task.id).where(Task.doc_id == env["docs"]["b"], Task.progress < 1, Task.progress >= 0))
    assert task_id is not None
    row = copy.deepcopy(env["parser_record"]["source_rows"][3])
    row.update(id=uuid4().hex, img_id=env["ids"]["kb"] + "-history.png")
    row["pk"] = row["id"]
    winner = b"Current producer bytes, put returned before native reference"
    ready, release = threading.Event(), threading.Event()

    def producer() -> str:
        task_service.put_task_image(task_id, env["docs"]["b"], env["ids"]["kb"], env["ids"]["owner"], bucket=env["ids"]["kb"], fnm="history.png", binary=winner)
        ready.set()
        assert release.wait(20)
        try:
            assert status_service.insert_source_chunks(env["engine"], [row], env["collections"]["kb"], env["ids"]["kb"], task_id) == []
            return "inserted"
        except task_service.SupersededDocumentTask:
            assert completion == "cancel"
            return "superseded"

    before = snapshot(env)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(producer)
        try:
            assert ready.wait(10)
            pending = snapshot(env)
            assert pending["sql"] == before["sql"] and pending["index"] == before["index"] and pending["queue"] == before["queue"]
            assert REDIS_CONN.REDIS.sismember(image_lock.task_image_reservation_key(task_id), json.dumps([env["ids"]["kb"], "history.png"], separators=(",", ":")))
            env["parser_record"]["after_put_before_reference"] = pending
            save(env["parser_record_path"], env["parser_record"])
            if completion == "cancel":
                canceled = requests.post(
                    env["base"] + "/api/v1/documents/ingest", json={"doc_ids": [env["docs"]["b"]], "run": 2}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30
                )
                assert canceled.status_code == 200 and canceled.json()["code"] == 0
                assert not REDIS_CONN.REDIS.exists(image_lock.task_image_reservation_key(task_id))
            patch(env, {"chunk_method": "paper"})
            middle = snapshot(env)
            assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") == (winner if completion == "insert" else None)
            assert middle["index"]["foreign"] == before["index"]["foreign"] and middle["queue"] == before["queue"]
            env["parser_record"]["reset_before_reference"] = middle
            save(env["parser_record_path"], env["parser_record"])
        finally:
            release.set()
        assert future.result(20) == ("inserted" if completion == "insert" else "superseded")
    after = snapshot(env)
    native = [item for item in after["index"]["kb"]["rows"] if item["id"] == row["id"]]
    if completion == "insert":
        assert len(native) == 1 and native[0]["img_id"] == row["img_id"]
        assert native[0]["vector"] == before["index"]["kb"]["rows"][0]["vector"] and native[0]["q_768_vec"]
        assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") == winner
    else:
        assert not native
    with Session(env["engine"]) as db:
        doc = db.get(Document, env["docs"]["b"])
        task = db.get(Task, task_id)
        assert doc.chunk_num == (2 if completion == "insert" else 1)
        assert db.get(Knowledgebase, env["ids"]["kb"]).chunk_num == doc.chunk_num
        assert task.chunk_ids == (row["id"] if completion == "insert" else "")
        assert task.progress >= 0 if completion == "insert" else task.progress < 0
    assert after["queue"] == before["queue"] and not REDIS_CONN.REDIS.exists(image_lock.task_image_reservation_key(task_id))
    env["parser_record"]["completed_pending_reference"] = {"completion": completion, "native": native, "stores": after}
    save(env["parser_record_path"], env["parser_record"])


def test_failed_source_cleanup_keeps_document_before_image_lock_order(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    env = parser_api
    response = requests.post(env["base"] + "/api/v1/documents/ingest", json={"doc_ids": [env["docs"]["b"]], "run": 1}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    with Session(env["engine"]) as db:
        task_id = db.scalar(sa.select(Task.id).where(Task.doc_id == env["docs"]["b"], Task.progress < 1, Task.progress >= 0))
    assert task_id is not None
    row = copy.deepcopy(env["parser_record"]["source_rows"][3])
    row.update(id=uuid4().hex, img_id=env["ids"]["kb"] + "-history.png")
    row["pk"] = row["id"]
    before = snapshot(env)
    rolled_back, winner_locked, cleanup_attempted = threading.Event(), threading.Event(), threading.Event()
    source_thread: list[int] = []
    original_insert, original_owner = settings.docStoreConn.insert, task_service.current_document_task
    winner_bytes = b"Same current task image winner after source rollback"

    def failing_insert(chunks: list[dict[str, Any]], *args: Any, **kwargs: Any) -> list[str]:
        result = original_insert(chunks, *args, **kwargs)
        if threading.get_ident() == source_thread[0] and any(chunk.get("id") == row["id"] for chunk in chunks):
            assert result == []
            raise RuntimeError("Controlled source insert failure before SQL flush")
        return result

    from contextlib import contextmanager

    @contextmanager
    def owner(db: Session, *args: Any, **kwargs: Any) -> Iterator[Any]:
        if source_thread and threading.get_ident() == source_thread[0] and rolled_back.is_set():
            cleanup_attempted.set()
        with original_owner(db, *args, **kwargs) as task:
            if source_thread and threading.get_ident() != source_thread[0]:
                winner_locked.set()
                assert cleanup_attempted.wait(10)
            yield task

    def source() -> str:
        source_thread.append(threading.get_ident())
        try:
            status_service.insert_source_chunks(env["engine"], [row], env["collections"]["kb"], env["ids"]["kb"], task_id)
        except RuntimeError as error:
            assert str(error.__cause__) == "Controlled source insert failure before SQL flush"
            # The failed write released every lock, so another writer can take the document.
            rolled_back.set()
            assert winner_locked.wait(10)
            assert task_service.discard_task_chunks(env["engine"], task_id, env["docs"]["b"], env["ids"]["kb"], env["collections"]["kb"], [row["id"]])
            return "failed-and-removed"
        raise AssertionError("Failed source insert reported success")

    def winner() -> None:
        assert rolled_back.wait(10)
        task_service.put_task_image(task_id, env["docs"]["b"], env["ids"]["kb"], env["ids"]["owner"], bucket=env["ids"]["kb"], fnm="history.png", binary=winner_bytes)

    def bounded_wait(connection: sa.Connection) -> None:
        # A future lock-order regression must fail the assertions and drain
        # both real transactions, rather than leave daemon threads behind.
        connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '8s'")

    sa.event.listen(env["engine"], "begin", bounded_wait)
    try:
        with monkeypatch.context() as fault:
            fault.setattr(settings.docStoreConn, "insert", failing_insert)
            fault.setattr(task_service, "current_document_task", owner)
            fault.setattr(status_service, "current_document_task", owner)
            with ThreadPoolExecutor(max_workers=2) as pool:
                insertion, writer = pool.submit(source), pool.submit(winner)
                assert insertion.result(20) == "failed-and-removed"
                writer.result(20)
    finally:
        sa.event.remove(env["engine"], "begin", bounded_wait)
    assert rolled_back.is_set() and winner_locked.is_set() and cleanup_attempted.is_set()
    after = snapshot(env)
    assert after["index"] == before["index"] and after["queue"] == before["queue"]
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["b"]).chunk_num == 1 and db.get(Knowledgebase, env["ids"]["kb"]).chunk_num == 3
        assert not db.get(Task, task_id).chunk_ids
    # Another document still references this image, so the cleanup must keep it.
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") == winner_bytes
    env["parser_record"]["source_failure_same_task_winner"] = {"outcome": "failed-and-removed", "stores": after, "bytes": winner_bytes}
    save(env["parser_record_path"], env["parser_record"])
    assert status_service.insert_source_chunks(env["engine"], [row], env["collections"]["kb"], env["ids"]["kb"], task_id) == []
    final = snapshot(env)
    native = next(item for item in final["index"]["kb"]["rows"] if item["id"] == row["id"])
    assert native["img_id"] == row["img_id"] and native["vector"] and native["q_768_vec"]
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") == winner_bytes
    assert not REDIS_CONN.REDIS.exists(image_lock.task_image_reservation_key(task_id))
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["b"]).chunk_num == 2 and db.get(Knowledgebase, env["ids"]["kb"]).chunk_num == 4
        assert db.get(Task, task_id).chunk_ids == row["id"]
    env["parser_record"]["source_failure_retry"] = final
    save(env["parser_record_path"], env["parser_record"])
