"""Failed document parser updates restore SQL, vectors and image bytes."""

import copy
import sys
import threading
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, DocumentMetadata, File, File2Document, Knowledgebase, Task
from api.db.services import document_ingest_service as ingest_service
from api.db.services.document_ingest_recovery import recovery_key
from common import resources, settings
from core.utils.redis_conn import REDIS_CONN
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.document_parser_update import assert_durable_journal, full_readback, patch, save, snapshot
from tests.support.document_parser_update import bootstrapped_engine as bootstrapped_engine
from tests.support.document_parser_update import parser_api as parser_api
from tests.support.document_parser_update import parser_database as parser_database


@pytest.mark.parametrize("fault", ["delete_false", "delete_raise", "delete_remaining", "delete_wrong_ack", "object_false", "object_raise", "object_remaining", "late_sql", "metadata", "commit_before"])
def test_faults_restore_full_sql_native_vectors_and_exact_image_bytes(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    from api.db.services.metadata_store_sql import SqlMetadataStore

    env = parser_api
    before = snapshot(env)
    once = False
    import common.doc_store.document_history as history_store

    original_delete = history_store._delete_history_rows
    original_rm = env["storage"].rm
    original_set = ingest_service._set_document

    def store_delete(*args: Any, **kwargs: Any) -> Any:
        nonlocal once
        if not once:
            once = True
            if fault == "delete_raise":
                original_delete(*args, **kwargs)
                raise OSError("Controlled delete response failure")
            return False if fault == "delete_false" else 0 if fault == "delete_remaining" else True
        return original_delete(*args, **kwargs)

    def object_rm(*args: Any, **kwargs: Any) -> Any:
        nonlocal once
        if not once:
            once = True
            if fault == "object_raise":
                original_rm(*args, **kwargs)
                raise OSError("Controlled object response failure")
            return False if fault == "object_false" else None
        return original_rm(*args, **kwargs)

    def set_document(db: Session, doc: Document, kb: Knowledgebase, values: dict[str, Any]) -> None:
        nonlocal once
        if not once and doc.id == env["docs"]["a"]:
            once = True
            raise RuntimeError("Controlled late SQL failure")
        original_set(db, doc, kb, values)

    def metadata(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Controlled metadata failure")

    def before_commit(db: Session) -> None:
        nonlocal once
        if db.bind is env["engine"] and not once and db.scalar(sa.select(Document.name).where(Document.id == env["docs"]["a"])) == "fault-new.txt":
            once = True
            raise RuntimeError("Controlled COMMIT boundary")

    with monkeypatch.context() as fault_scope:
        if fault.startswith("delete_"):
            fault_scope.setattr(history_store, "_delete_history_rows", store_delete)
        elif fault.startswith("object_"):
            fault_scope.setattr(env["storage"], "rm", object_rm)
        elif fault == "late_sql":
            fault_scope.setattr(ingest_service, "_set_document", set_document)
        elif fault == "metadata":
            fault_scope.setattr(SqlMetadataStore, "upsert_in_transaction", metadata)
        elif fault == "commit_before":
            sa.event.listen(Session, "before_commit", before_commit)
        try:
            body = patch(env, {"chunk_method": "paper", "name": "fault-new.txt", "enabled": True, "meta_fields": {"score": 1}}, status=500)
        finally:
            if fault == "commit_before":
                sa.event.remove(Session, "before_commit", before_commit)
    if fault.startswith("delete_"):
        assert once, "the native history deletion boundary was not exercised"
    assert body["code"] == "DOCUMENT_UPDATE_FAILED" and body["details"]["outcome"] == "unchanged"
    assert snapshot(env) == before
    assert not REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"]))


def test_failed_restore_retains_durable_material_and_retry_restores_exact_state(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = parser_api
    before = snapshot(env)
    original_set = ingest_service._set_document
    original_insert = settings.docStoreConn.insert

    def late_sql(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Controlled SQL failure")

    def restore_fail(*args: Any, **kwargs: Any) -> list[str]:
        return ["Controlled full-history restore failure"]

    with monkeypatch.context() as failure:
        failure.setattr(ingest_service, "_set_document", late_sql)
        failure.setattr(settings.docStoreConn, "insert", restore_fail)
        body = patch(env, {"chunk_method": "paper", "name": "fault-new.txt", "enabled": True}, status=500)
    assert body["code"] == "DOCUMENT_UPDATE_OUTCOME_UNKNOWN" and body["details"]["outcome"] == "unknown"
    assert REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"]))
    assert_durable_journal(env)
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") is None
    assert original_set is ingest_service._set_document and original_insert == settings.docStoreConn.insert
    patch(env, {"parser_config": {}})
    after = snapshot(env)
    for field in ["index", "objects", "queue", "redis"]:
        assert after[field] == before[field]
    for model in [Knowledgebase, Task, File, File2Document, DocumentMetadata]:
        assert after["sql"][model.__tablename__] == before["sql"][model.__tablename__]
    assert not REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"]))


def test_canonical_patch_preserves_unknown_finalization_and_recovers(parser_api: dict[str, Any]) -> None:
    env = parser_api
    before = snapshot(env)
    once = False

    def before_commit(db: Session) -> None:
        nonlocal once
        if db.bind is env["engine"] and not once and db.scalar(sa.select(Document.parser_id).where(Document.id == env["docs"]["a"])) == "paper":
            db.info["parser_lost_commit_response"] = True
            once = True

    def after_commit(db: Session) -> None:
        if db.info.pop("parser_lost_commit_response", False):
            raise RuntimeError("Controlled parser lost COMMIT response")

    sa.event.listen(Session, "before_commit", before_commit)
    sa.event.listen(Session, "after_commit", after_commit)
    try:
        body = patch(env, {"chunk_method": "paper"}, status=500)
    finally:
        sa.event.remove(Session, "before_commit", before_commit)
        sa.event.remove(Session, "after_commit", after_commit)
    assert body["code"] == "DOCUMENT_UPDATE_OUTCOME_UNKNOWN" and body["retcode"] == 500 and body["data"] == body["details"] == {"outcome": "unknown"}
    assert REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"]))
    assert_durable_journal(env)
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).parser_id == "paper"
    data = patch(env, {"parser_config": {}})["data"]
    assert data["chunk_method"] == "naive" and data["run"] == "DONE" and data["chunk_count"] == 2 and data["enabled"] is False
    after = snapshot(env)
    for name in ["index", "objects", "queue"]:
        assert after[name] == before[name]
    for name in before["sql"]:
        if name != Document.__tablename__:
            assert after["sql"][name] == before["sql"][name], name
    assert not REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"]))


def test_actual_deferred_postgresql_commit_rolls_back_all_effects(parser_api: dict[str, Any]) -> None:
    env = parser_api
    name = "parser_fault_" + uuid4().hex
    manifest = env["parser_record"]["manifest"]
    manifest["sql_functions"], manifest["sql_triggers"] = ["usr_ai." + name], [name]
    save(env["parser_record_path"], env["parser_record"])
    with env["engine"].begin() as db:
        db.execute(
            sa.text(
                f"CREATE FUNCTION usr_ai.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.id = '{env['docs']['a']}' AND NEW.parser_id = 'paper' THEN RAISE EXCEPTION 'controlled deferred parser failure'; END IF; RETURN NEW; END $$"
            )
        )
        db.execute(sa.text(f"CREATE CONSTRAINT TRIGGER {name} AFTER UPDATE ON usr_ai.t_ai_documents DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION usr_ai.{name}()"))
    before = snapshot(env)
    try:
        body = patch(env, {"chunk_method": "paper", "name": "new.txt", "enabled": True, "meta_fields": {"score": 1}}, status=500)
        assert body["details"]["outcome"] == "unchanged" and snapshot(env) == before
    finally:
        with env["engine"].begin() as db:
            db.execute(sa.text(f"DROP TRIGGER {name} ON usr_ai.t_ai_documents"))
            db.execute(sa.text(f"DROP FUNCTION usr_ai.{name}()"))
        with env["engine"].connect() as db:
            assert db.scalar(sa.text("SELECT count(*) FROM pg_trigger WHERE tgname=:name"), {"name": name}) == 0
            assert db.scalar(sa.text("SELECT count(*) FROM pg_proc WHERE proname=:name"), {"name": name}) == 0
    assert patch(env, {"chunk_method": "paper"})["data"]["chunk_method"] == "paper"


def test_c810_reset_revokes_all_late_old_generation_writes(parser_api: dict[str, Any]) -> None:
    from api.db.services.document_status_service import insert_source_chunks
    from api.db.services.document_task_service import SupersededDocumentTask, discard_task_chunks, increment_task_document, put_task_image, write_task_metadata

    env = parser_api
    old_id = env["parser_record"]["manifest"]["tasks"][0]
    assert patch(env, {"chunk_method": "paper"})["code"] == 0
    before = snapshot(env)
    row = copy.deepcopy(env["parser_record"]["source_rows"][1])
    operations = [
        lambda: insert_source_chunks(env["engine"], [row], env["collections"]["kb"], env["ids"]["kb"], old_id),
        lambda: increment_task_document(env["engine"], old_id, env["docs"]["a"], env["ids"]["kb"], 99, 1, 0),
        lambda: put_task_image(old_id, env["docs"]["a"], env["ids"]["kb"], env["ids"]["owner"], bucket=env["ids"]["kb"], fnm="history.png", binary=b"Late old image"),
        lambda: write_task_metadata(env["engine"], old_id, env["docs"]["a"], env["ids"]["kb"], {"stale": True}),
    ]
    for operation in operations:
        with pytest.raises(SupersededDocumentTask):
            operation()
        assert snapshot(env) == before
    discard_task_chunks(env["engine"], old_id, env["docs"]["a"], env["ids"]["kb"], env["collections"]["kb"], [row["id"]])
    assert snapshot(env) == before


def test_committed_unknown_recovery_preserves_later_same_value_fields_and_other_doc_ledger(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from api.db.services.document_status_service import insert_source_chunks
    from api.db.services.document_task_service import increment_task_document, put_task_image

    env = parser_api
    assert patch(env, {"enabled": True})["data"]["enabled"] is True
    ready, release = threading.Event(), threading.Event()
    once = False

    def before_commit(db: Session) -> None:
        nonlocal once
        if db.bind is env["engine"] and not once and db.scalar(sa.select(Document.name).where(Document.id == env["docs"]["a"])) == "committed.txt":
            db.info["c810_lost_commit_response"] = True
            once = True

    def after_commit(db: Session) -> None:
        if db.info.pop("c810_lost_commit_response", False):
            ready.set()
            assert release.wait(20)
            raise RuntimeError("Controlled lost COMMIT response")

    sa.event.listen(Session, "before_commit", before_commit)
    sa.event.listen(Session, "after_commit", after_commit)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            failed = pool.submit(patch, env, {"chunk_method": "paper", "name": "committed.txt", "enabled": False, "meta_fields": {"score": 1}}, status=500)
            try:
                assert ready.wait(10)
                status = requests.post(
                    env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents/batch-update-status",
                    json={"doc_ids": [env["docs"]["a"]], "status": 0},
                    headers={"Authorization": "Bearer " + env["tokens"]["owner"]},
                    timeout=10,
                )
                assert status.status_code == 200 and status.json()["code"] == 0
                # These controlled independent writers intentionally assign the
                # exact same values. PostgreSQL xmin distinguishes ownership.
                with Session(env["engine"]) as db:
                    db.execute(sa.update(File).where(File.id == env["parser_record"]["manifest"]["files"][0]).values(name="committed.txt"))
                    db.execute(sa.update(DocumentMetadata).where(DocumentMetadata.id == env["docs"]["a"]).values(meta_fields={"score": 1}))
                    db.commit()
                response = requests.post(
                    env["base"] + "/api/v1/documents/ingest", json={"doc_ids": [env["docs"]["b"]], "run": 1}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=10
                )
                assert response.json()["code"] == 0
                with Session(env["engine"]) as db:
                    task = db.scalar(sa.select(Task).where(Task.doc_id == env["docs"]["b"]))
                    task_id = task.id
                later_image = pool.submit(
                    put_task_image, task_id, env["docs"]["b"], env["ids"]["kb"], env["ids"]["owner"], bucket=env["ids"]["kb"], fnm="history.png", binary=b"Later generation image bytes"
                )
                # This exact key is serialized until the first writer drains.
                # Its durable unknown outcome still precedes the later winner
                # and the explicit recovery retry.
                release.set()
                assert failed.result(10)["code"] == "DOCUMENT_UPDATE_OUTCOME_UNKNOWN"
                later_image.result(10)
                row = copy.deepcopy(env["parser_record"]["source_rows"][3])
                row.update(id=uuid4().hex, doc_id=env["docs"]["b"], img_id=env["ids"]["kb"] + "-history.png")
                row["pk"] = row["id"]
                insert_source_chunks(env["engine"], [row], env["collections"]["kb"], env["ids"]["kb"], task_id)
                increment_task_document(env["engine"], task_id, env["docs"]["b"], env["ids"]["kb"], 5, 1, 0)
                later = snapshot(env)
                env["parser_record"]["later_winners_before_recovery"] = later
                save(env["parser_record_path"], env["parser_record"])
            finally:
                release.set()
            assert failed.result(10)["code"] == "DOCUMENT_UPDATE_OUTCOME_UNKNOWN"
    finally:
        sa.event.remove(Session, "before_commit", before_commit)
        sa.event.remove(Session, "after_commit", after_commit)
    assert REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"]))
    assert_durable_journal(env)
    data = patch(env, {"parser_config": {}})["data"]
    assert data["name"] == "a.txt" and data["chunk_method"] == "naive" and data["enabled"] is False and data["chunk_count"] == 2
    assert data["meta_fields"] == {"score": 1}
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") == b"Later generation image bytes"
    after = snapshot(env)
    with Session(env["engine"]) as db:
        assert db.get(File, env["parser_record"]["manifest"]["files"][0]).name == "committed.txt"
        kb = db.get(Knowledgebase, env["ids"]["kb"])
        assert (kb.chunk_num, kb.token_num) == (4, 5)
    for model, field in [(Document, "id"), (Task, "doc_id")]:
        expected = [row for row in later["sql"][model.__tablename__] if row[field] == env["docs"]["b"]]
        assert [row for row in after["sql"][model.__tablename__] if row[field] == env["docs"]["b"]] == expected
    assert [row for row in after["index"]["kb"]["rows"] if row["doc_id"] == env["docs"]["b"]] == [row for row in later["index"]["kb"]["rows"] if row["doc_id"] == env["docs"]["b"]]
    assert after["queue"] == later["queue"] and not REDIS_CONN.REDIS.exists(recovery_key(env["docs"]["a"]))


def test_encrypted_image_restore_preserves_native_ciphertext(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from core.utils.encrypted_storage import EncryptedStorageWrapper

    env = parser_api
    storage = EncryptedStorageWrapper(env["adapter"], key="scratch-parser-key")
    plaintext = b"Exact encrypted history image"
    storage.put(env["ids"]["kb"], "history.png", plaintext)
    ciphertext = env["adapter"].get_bytes(env["ids"]["kb"], "history.png")
    assert ciphertext is not None and ciphertext != plaintext
    before = snapshot(env)

    def late_sql(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Controlled SQL failure after encrypted image deletion")

    with monkeypatch.context() as failure:
        failure.setitem(resources._state, "storage", storage)
        failure.setattr(ingest_service, "_set_document", late_sql)
        assert patch(env, {"chunk_method": "paper"}, status=500)["details"]["outcome"] == "unchanged"
        assert storage.get_bytes(env["ids"]["kb"], "history.png") == plaintext
        assert env["adapter"].get_bytes(env["ids"]["kb"], "history.png") == ciphertext
    assert snapshot(env) == before
    env["parser_record"]["encrypted_restore"] = {"plaintext": plaintext, "ciphertext": ciphertext, "stores": snapshot(env)}
    save(env["parser_record_path"], env["parser_record"])
    with monkeypatch.context() as encrypted:
        encrypted.setitem(resources._state, "storage", storage)
        assert patch(env, {"chunk_method": "paper"})["data"]["chunk_count"] == 0
        assert env["adapter"].get_bytes(env["ids"]["kb"], "history.png") is None


def test_missing_native_table_and_failed_availability_ack_are_safe(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = parser_api
    before = snapshot(env)
    original = settings.docStoreConn.update
    once = False

    def update(*args: Any, **kwargs: Any) -> bool:
        nonlocal once
        result = original(*args, **kwargs)
        if not once:
            once = True
            return False
        return result

    with monkeypatch.context() as fault:
        fault.setattr(settings.docStoreConn, "update", update)
        assert patch(env, {"enabled": True}, status=500)["details"]["outcome"] == "unchanged"
    assert snapshot(env) == before
    settings.docStoreConn.delete_idx(env["collections"]["kb"], env["ids"]["kb"])
    missing = snapshot(env)
    assert patch(env, {"chunk_method": "paper", "meta_fields": {"score": 1}, "name": "new.txt"}, status=500)["details"]["outcome"] == "unchanged"
    assert snapshot(env) == missing


@pytest.mark.parametrize("stage", ["initial_sql", "unexpected_save"])
def test_canonical_generic_failure_is_safe_and_keeps_outcome(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    env = parser_api
    before = snapshot(env)
    full_before = full_readback(env)

    def sql_failure(connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
        if "FROM usr_ai.t_ai_documents" in statement:
            raise RuntimeError("private SQL bind secret")

    async def save_failure(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("private SQL bind secret")

    if stage == "initial_sql":
        sa.event.listen(env["async_engine"].sync_engine, "before_cursor_execute", sql_failure)
    else:
        monkeypatch.setattr(sys.modules["api.apps.restful_apis.document"], "update_document_parser", save_failure)
    try:
        # The injected SELECT only affects the mutation; independent readback is
        # performed after removing the failure event below.
        response = requests.patch(
            env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents/{env['docs']['a']}",
            json={"chunk_method": "paper"},
            headers={"Authorization": "Bearer " + env["tokens"]["owner"]},
            timeout=30,
            allow_redirects=False,
        )
    finally:
        if stage == "initial_sql":
            sa.event.remove(env["async_engine"].sync_engine, "before_cursor_execute", sql_failure)
    readback = requests.get(env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents", params={"id": env["docs"]["a"]}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
    assert readback.status_code == 200 and readback.json()["code"] == 0 and len(readback.json()["data"]["docs"]) == 1
    body = response.json()
    assert response.status_code == 500 and body["retcode"] == 500 and "private" not in response.text and "secret" not in response.text
    assert body["code"] == ("DOCUMENT_UPDATE_FAILED" if stage == "initial_sql" else "DOCUMENT_UPDATE_OUTCOME_UNKNOWN")
    assert body["details"] == body["data"] == {"outcome": "unchanged" if stage == "initial_sql" else "unknown"}
    assert body["detail"] == body["message"] == body["retmsg"] and body["request_id"] == response.headers["X-Request-ID"]
    assert snapshot(env) == before
    env["parser_record"]["events"].append(
        {
            "path": response.request.path_url,
            "status": response.status_code,
            "body": body,
            "headers": dict(response.headers),
            "raw": response.content,
            "stage": stage,
            "stores": snapshot(env),
            "full_stores_before": full_before,
            "full_stores_after": full_readback(env),
            "authenticated_list_readback": {"status": readback.status_code, "body": readback.json(), "headers": dict(readback.headers), "raw": readback.content},
        }
    )
    save(env["parser_record_path"], env["parser_record"])
