"""File linking executes the real converter using only scratch database sessions."""

from __future__ import annotations

import copy
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi import BackgroundTasks
from minio import Minio
from sqlalchemy.orm import Session

from api.apps.services import file_convert_service
from api.db.db_models import Document, File, File2Document, Knowledgebase, Task, UserTenant
from api.db.services.file_service import FileService
from common import resources, settings
from common.config_utils import CONFIGS
from common.constants import RetCode
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_update_release import release_api as release_api
from tests.support.resource_journal import ResourceJournal
from tests.support.runtime_upload import read_object


def test_file_link_http_sql_preflight(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    root, leaf, denied_folder, foreign_leaf, dataset, additional_dataset, foreign_dataset = [uuid4().hex for _ in range(7)]
    owner, other = env["owners"][:2]
    copies = [uuid4().hex for _ in range(2)]
    original = "report.v2.pptx"

    @contextmanager
    def scratch_connection() -> Any:
        with Session(env["engine"]) as db:
            yield db

    monkeypatch.setattr(file_convert_service, "db_connection", scratch_connection)
    with Session(env["engine"]) as db:
        for identifier, tenant in ((dataset, owner), (additional_dataset, owner), (foreign_dataset, other)):
            db.add(
                Knowledgebase(
                    id=identifier,
                    tenant_id=tenant,
                    created_by=tenant,
                    name=identifier,
                    embd_id="unused",
                    parser_id="book" if identifier == dataset else "manual",
                    parser_config={"chunk_token_num": 256 if identifier == dataset else 384},
                )
            )
        for identifier, parent, tenant, kind in ((root, "", owner, "folder"), (leaf, root, owner, "doc"), (denied_folder, "", other, "folder"), (foreign_leaf, root, other, "doc")):
            db.add(File(id=identifier, parent_id=parent, tenant_id=tenant, created_by=tenant, name=original if identifier == leaf else identifier + ".txt", type=kind, location=identifier))
        db.commit()

    def snapshot() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with Session(env["engine"]) as db:
            docs = [doc.to_dict() for doc in db.scalars(sa.select(Document).where(Document.kb_id.in_([dataset, additional_dataset, foreign_dataset])).order_by(Document.id))]
            links = [link.to_dict() for link in db.scalars(sa.select(File2Document).where(File2Document.file_id.in_([leaf, foreign_leaf, *copies])))]
            return docs, links

    def link(files: list[str], datasets: list[str], token: str | None = None, mode: str | None = "add") -> Any:
        return env["client"].post(
            f"{env['base']}/api/v1/files/link-to-datasets",
            params={"mode": mode} if mode else {},
            json={"file_ids": files, "kb_ids": datasets},
            headers={"Authorization": f"Bearer {token or env['keys'][0]}"},
            timeout=30,
        )

    try:
        before = snapshot()
        for files, datasets in (([denied_folder], [dataset]), ([root], [dataset]), ([leaf], [foreign_dataset]), ([leaf, uuid4().hex], [dataset])):
            result = link(files, datasets)
            assert result.status_code == 200 and result.json().get("retcode", result.json().get("code")) != 0, result.text
            assert snapshot() == before
        assert link([leaf], [dataset], "invalid").status_code == 401
        retired = env["client"].post(f"{env['base']}/api/v1/file/convert", json={"file_ids": [leaf], "kb_ids": [dataset]}, timeout=30)
        assert retired.status_code == 404 and snapshot() == before
        paths = env["client"].get(f"{env['base']}/openapi.json", timeout=30).json()["paths"]
        assert "/api/v1/file/convert" not in paths and "/api/v1/files/link-to-datasets" in paths
        # Remove only this fixture's foreign child; the same owned folder can now link.
        with Session(env["engine"]) as db:
            db.execute(sa.delete(File).where(File.id == foreign_leaf))
            db.commit()
        result = link([root, leaf, root], [dataset], env["jwts"][0])
        assert result.status_code == 200 and result.json().get("retcode", result.json().get("code")) == 0 and result.json()["data"] is True, result.text
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            docs, links = snapshot()
            if len(docs) == len(links) == 1:
                break
            time.sleep(0.05)
        assert len(docs) == len(links) == 1
        assert docs[0]["kb_id"] == dataset and docs[0]["created_by"] == owner and docs[0]["location"] == leaf
        assert links[0]["file_id"] == leaf and links[0]["document_id"] == docs[0]["id"]
        first_doc = docs[0]
        assert link([leaf], [dataset, dataset]).json()["retcode"] == 0
        assert snapshot()[0] == [first_doc]
        # If attaching the new target fails, replace must not have removed the
        # previous document or its mapping. Exercise the real conversion worker.
        before_failure = snapshot()

        def fail_new_link(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
            if context.isinsert and context.compiled.statement.table.name == File2Document.__tablename__:
                raise RuntimeError("Controlled link failure")

        sa.event.listen(env["engine"], "before_cursor_execute", fail_new_link)
        try:
            with Session(env["engine"]) as db, pytest.raises(RuntimeError, match="Controlled link failure"):
                file_convert_service.convert_files(db, [leaf], [additional_dataset], owner, "replace")
        finally:
            sa.event.remove(env["engine"], "before_cursor_execute", fail_new_link)
        assert snapshot() == before_failure
        assert link([leaf, leaf], [additional_dataset, additional_dataset]).json()["retcode"] == 0
        deadline = time.monotonic() + 10
        while len(snapshot()[0]) != 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        after_add = snapshot()
        assert len(after_add[0]) == len(after_add[1]) == 2 and first_doc in after_add[0]
        assert links[0] in after_add[1]
        with Session(env["engine"]) as db:
            file_convert_service.convert_files(db, [leaf], [dataset], owner, "add")
            assert db.get(Knowledgebase, dataset).doc_num == db.get(Knowledgebase, additional_dataset).doc_num == 1
        assert snapshot() == after_add
        assert link([leaf], [dataset], mode="invalid").status_code == 422
        assert link([leaf], [dataset], mode=None).json()["retcode"] == 0
        deadline = time.monotonic() + 10
        while len(snapshot()[0]) != 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert snapshot()[0] == [first_doc]

        with Session(env["engine"]) as db:
            for file_id in copies:
                db.add(File(id=file_id, parent_id=root, tenant_id=owner, created_by=owner, name=original, type="doc", location=file_id))
            db.commit()
            file_convert_service.convert_files(db, copies, [dataset, additional_dataset], owner, "add")
        docs, mappings = snapshot()
        assert len(docs) == len(mappings) == 5
        assert sorted(doc["name"] for doc in docs if doc["kb_id"] == dataset) == ["report.v2(1).pptx", "report.v2(2).pptx", original]
        assert sorted(doc["name"] for doc in docs if doc["kb_id"] == additional_dataset) == ["report.v2(1).pptx", original]
        for doc in docs:
            expected = ("book", 256) if doc["kb_id"] == dataset else ("manual", 384)
            assert (doc["parser_id"], doc["parser_config"]["chunk_token_num"]) == expected
            assert doc["suffix"] == "pptx"
        with Session(env["engine"]) as db:
            sources = db.scalars(sa.select(File).where(File.id.in_([leaf, *copies]))).all()
            assert len(sources) == 3 and all(source.name == original and source.location == source.id for source in sources)
            assert db.get(Knowledgebase, dataset).doc_num == 3
            assert db.get(Knowledgebase, additional_dataset).doc_num == 2
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(File2Document).where(File2Document.file_id.in_([leaf, foreign_leaf, *copies])))
            db.execute(sa.delete(Document).where(Document.kb_id.in_([dataset, additional_dataset, foreign_dataset])))
            db.execute(sa.delete(File).where(File.id.in_([root, leaf, denied_folder, foreign_leaf, *copies])))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id.in_([dataset, additional_dataset, foreign_dataset])))
            db.commit()
        assert snapshot() == ([], [])


def test_file_link_authorization_before_background_side_effects(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """Check the complete batch before any destructive worker can be scheduled."""
    env = release_api
    owner, other = env["owners"][:2]
    file_names = (
        "root",
        "nested",
        "empty",
        "empty_child",
        "self",
        "cycle_a",
        "cycle_b",
        "branch_top",
        "foreign_branch",
        "branch_child",
        "skills",
        "skill_asset",
        "core",
        "core_asset",
        "leaf",
        "foreign_leaf",
        "foreign_root",
        "owned_child",
        "shared_file",
    )
    ids = {name: uuid4().hex for name in (*file_names, "target", "extra", "private", "team", "old_doc", "shared_doc", "shared_private_doc", "task", "sibling_task")}
    files = [ids[name] for name in file_names]
    datasets = [ids[name] for name in ("target", "extra", "private", "team")]
    bucket = f"file-auth-{uuid4().hex}"
    queue = f"file-auth:{uuid4().hex}:queue"
    cancel_key = f"{ids['task']}-cancel"
    journal = ResourceJournal(request.node.nodeid)
    journal.event("reserve-resources", database=env["engine"].url.database, ids=ids, bucket=bucket, queue=queue, cancel_key=cancel_key)
    evidence: dict[str, Any] = {"ids": ids, "database": env["engine"].url.database, "bucket": bucket, "queue": queue, "cancel_key": cancel_key, "cases": []}
    report = request.config.getoption("--test-report-dir")
    report_path = (Path(report) if report else tmp_path) / "file-link-authorization.json"
    cfg = CONFIGS["minio"]
    storage_client = Minio(cfg["host"], access_key=cfg["user"], secret_key=cfg["password"], secure=str(cfg.get("secure", False)).lower() in {"true", "1", "yes"})
    redis = REDIS_CONN.REDIS
    assert redis is not None
    scheduled: list[tuple[Any, ...]] = []
    completed = threading.Event()
    workers: list[tuple[Any, ...]] = []
    worker_errors: list[str] = []
    original_convert = file_convert_service.convert_files
    original_add_task = BackgroundTasks.add_task

    @contextmanager
    def scratch_connection() -> Iterator[Session]:
        with Session(env["engine"]) as db:
            yield db

    def track_schedule(self: BackgroundTasks, func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        if func is file_convert_service.convert_files_with_new_session:
            scheduled.append(args)
        original_add_task(self, func, *args, **kwargs)

    def track_worker(*args: Any, **kwargs: Any) -> None:
        try:
            workers.append(args[1:])
            original_convert(*args, **kwargs)
        except Exception as exc:
            worker_errors.append(type(exc).__name__)
            raise
        finally:
            completed.set()

    monkeypatch.setattr(file_convert_service, "db_connection", scratch_connection)
    monkeypatch.setattr(file_convert_service, "convert_files", track_worker)
    monkeypatch.setattr(BackgroundTasks, "add_task", track_schedule)
    monkeypatch.setattr(settings, "get_svr_queue_name", lambda priority: queue)
    storage = copy.copy(settings.STORAGE_IMPL)
    storage.conn, storage.bucket, storage.prefix_path = storage_client, bucket, ""
    monkeypatch.setitem(resources._state, "storage", storage)

    def sql_snapshot() -> dict[str, Any]:
        # Physical rows include xmin: even a same-value UPDATE would be visible.
        with env["engine"].connect() as db:
            return {
                model.__tablename__: [dict(row) for row in db.execute(sa.select(model.__table__, sa.literal_column("xmin::text").label("xmin")).where(condition).order_by(model.id)).mappings()]
                for model, condition in (
                    (File, File.id.in_(files)),
                    (Knowledgebase, Knowledgebase.id.in_(datasets)),
                    (Document, Document.kb_id.in_(datasets)),
                    (File2Document, File2Document.file_id.in_(files)),
                    (Task, sa.true()),
                )
            }

    def snapshot() -> dict[str, Any]:
        objects = {item.object_name: read_object(storage_client, bucket, item.object_name) for item in storage_client.list_objects(bucket, recursive=True)}
        return {"sql": sql_snapshot(), "objects": objects, "queue": redis.xrange(queue), "cancel": redis.get(cancel_key)}

    def link(file_ids: list[str], kb_ids: list[str], mode: str, remove: list[str] | None = None) -> Any:
        return env["client"].post(
            f"{env['base']}/api/v1/files/link-to-datasets",
            params={"mode": mode},
            json={"file_ids": file_ids, "kb_ids": kb_ids, **({"remove_kb_ids": remove} if remove is not None else {})},
            headers={"Authorization": f"Bearer {env['keys'][0]}"},
            timeout=30,
        )

    def deny(label: str, file_ids: list[str], kb_ids: list[str], mode: str) -> None:
        before = snapshot()
        schedule_count = len(scheduled)
        response = link(file_ids, kb_ids, mode)
        assert response.status_code == 200 and response.json()["code"] == int(RetCode.DATA_ERROR), response.text
        assert response.json()["message"] == "no authorization", response.text
        assert len(scheduled) == schedule_count
        assert snapshot() == before
        evidence["cases"].append({"case": label, "mode": mode, "code": response.json()["code"], "scheduled": 0, "sql_storage_redis_unchanged": True})

    def allow(file_ids: list[str], kb_ids: list[str], mode: str, remove: list[str] | None = None) -> None:
        completed.clear()
        conversions = len(workers)
        schedule_count = len(scheduled)
        response = link(file_ids, kb_ids, mode, remove)
        assert response.status_code == 200 and response.json()["retcode"] == 0 and response.json()["data"] is True, response.text
        assert completed.wait(15), "The real background converter did not finish"
        assert not worker_errors, worker_errors
        assert len(scheduled) == schedule_count + int(mode == "add")
        assert len(workers) == conversions + 1
        evidence["cases"].append({"case": "allowed", "mode": mode, "retcode": 0, "scheduled": int(mode == "add"), "worker_completed": True})

    def cleanup_sql() -> None:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(Task).where(Task.id.in_([ids["task"], ids["sibling_task"]])))
            db.execute(sa.delete(File2Document).where(File2Document.file_id.in_(files)))
            db.execute(sa.delete(Document).where(Document.kb_id.in_(datasets)))
            db.execute(sa.delete(File).where(File.id.in_(files)))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id.in_(datasets)))
            db.execute(sa.delete(UserTenant).where(UserTenant.user_id == owner, UserTenant.tenant_id == other))
            db.commit()
        remaining = sql_snapshot()
        assert remaining[Task.__tablename__] == baseline_tasks
        assert all(not rows for table, rows in remaining.items() if table != Task.__tablename__)
        evidence.update(sql_rows_removed=True, baseline_task_rows_preserved=True, task_rows_after_cleanup=remaining[Task.__tablename__])

    def cleanup_storage() -> None:
        if storage_client.bucket_exists(bucket):
            for item in storage_client.list_objects(bucket, recursive=True):
                storage_client.remove_object(bucket, item.object_name)
            storage_client.remove_bucket(bucket)
        assert not storage_client.bucket_exists(bucket)
        journal.event("bucket-cleanup-readback", bucket=bucket, absent=True)
        evidence["bucket_removed"] = True

    def cleanup_redis() -> None:
        redis.delete(queue, cancel_key)
        assert not redis.exists(queue, cancel_key)
        evidence["redis_removed"] = True

    def save_evidence() -> None:
        report_path.write_text(json.dumps(evidence, indent=2, default=str) + "\n")
        report_path.chmod(0o600)

    # The suite intentionally reuses its scratch DB. Preserve every pre-existing
    # task, including full physical rows/xmin, while cleaning only our IDs.
    baseline_tasks = sql_snapshot()[Task.__tablename__]
    evidence["baseline_task_rows"] = baseline_tasks
    with ExitStack() as cleanup:
        cleanup.callback(save_evidence)
        cleanup.callback(cleanup_storage)
        cleanup.callback(cleanup_redis)
        cleanup.callback(cleanup_sql)
        storage_client.make_bucket(bucket)
        redis.xadd(queue, {"id": ids["task"], "doc_id": ids["old_doc"]})
        with Session(env["engine"]) as db:
            for name, tenant, permission in (("target", owner, "me"), ("extra", owner, "me"), ("private", other, "me"), ("team", other, "team")):
                db.add(
                    Knowledgebase(id=ids[name], tenant_id=tenant, created_by=tenant, name=f"auth_{ids[name]}", embd_id="unused", permission=permission, doc_num={"private": 2, "team": 1}.get(name, 0))
                )
            db.add(UserTenant(id=uuid4().hex, user_id=owner, tenant_id=other, role="normal", invited_by=other))
            for name, parent, tenant, kind in (
                ("root", ids["root"], owner, "folder"),
                ("nested", ids["root"], owner, "folder"),
                ("empty", ids["nested"], owner, "folder"),
                ("empty_child", ids["empty"], owner, "folder"),
                ("self", ids["self"], owner, "folder"),
                ("cycle_a", ids["cycle_b"], owner, "folder"),
                ("cycle_b", ids["cycle_a"], owner, "folder"),
                ("branch_top", "", owner, "folder"),
                ("foreign_branch", ids["branch_top"], other, "folder"),
                ("branch_child", ids["foreign_branch"], owner, "doc"),
                ("skills", ids["root"], owner, "folder"),
                ("skill_asset", ids["skills"], owner, "virtual"),
                ("core", ids["root"], owner, "folder"),
                ("core_asset", ids["core"], owner, "doc"),
                ("leaf", ids["nested"], owner, "doc"),
                ("foreign_leaf", ids["nested"], other, "doc"),
                ("foreign_root", "", other, "folder"),
                ("owned_child", ids["foreign_root"], owner, "doc"),
                ("shared_file", "", other, "doc"),
            ):
                source = {"skills": "skill_space", "core": "python_skill_space_core"}.get(name, "")
                db.add(File(id=ids[name], parent_id=parent, tenant_id=tenant, created_by=tenant, name=name + ".txt", location=ids[name], type=kind, source_type=source))
            for doc, file, kb in (("old_doc", "leaf", "private"), ("shared_doc", "shared_file", "team"), ("shared_private_doc", "shared_file", "private")):
                db.add(
                    Document(id=ids[doc], kb_id=ids[kb], parser_id="naive", created_by=other, type="doc", name=doc + ".txt", location=ids[file], thumbnail="old-thumbnail" if doc == "old_doc" else "")
                )
                db.add(File2Document(id=uuid4().hex, file_id=ids[file], document_id=ids[doc]))
            db.add(Task(id=ids["task"], doc_id=ids["old_doc"], progress=0.25))
            db.add(Task(id=ids["sibling_task"], doc_id=ids["shared_doc"], progress=0.5))
            db.commit()
        storage.put(ids["nested"], ids["leaf"], b"owned source bytes")
        storage.put(ids["private"], "old-thumbnail", b"protected thumbnail")
        initial = snapshot()
        assert len(initial["objects"]) == 2 and initial["cancel"] is None
        for mode in ("add", "replace"):
            for key in ("empty", "empty_child", "self", "cycle_a"):
                response = link([ids[key]], [ids["target"]], mode)
                assert response.status_code == 200 and response.json()["retcode"] == 0 and response.json()["data"] is True
                assert scheduled == [] and snapshot() == initial
                evidence["cases"].append({"case": key, "mode": mode, "scheduled": 0, "unchanged": True})
            deny("empty_with_private_target", [ids["empty"]], [ids["private"]], mode)
            for key in ("skills", "skill_asset", "core", "core_asset"):
                deny(key, [ids["leaf"], ids[key]], [ids["target"]], mode)
            deny("foreign_intermediate_folder", [ids["branch_top"]], [ids["target"]], mode)
            deny("mixed_files", [ids["leaf"], ids["foreign_leaf"]], [ids["target"]], mode)
            deny("nested_folder_foreign_leaf", [ids["root"]], [ids["target"]], mode)
            deny("original_folder_with_owned_child", [ids["foreign_root"]], [ids["target"]], mode)
            deny("mixed_targets", [ids["leaf"]], [ids["target"], ids["private"]], mode)
        assert link([ids["empty"]], [], "replace").json()["retcode"] == 0
        assert scheduled == [] and snapshot() == initial
        for key in ("root", "skill_asset", "core_asset"):
            with Session(env["engine"]) as db, pytest.raises(PermissionError):
                original_convert(db, [ids[key]], [ids["target"]], owner, "replace")
            assert snapshot() == initial
        deny("owned_file_private_source", [ids["leaf"]], [ids["target"]], "replace")
        deny("team_file_private_source", [ids["shared_file"]], [ids["target"]], "replace")

        # Add only creates missing pairs, so inaccessible old datasets stay intact.
        allow([ids["leaf"], ids["shared_file"]], [ids["target"]], "add")
        added = snapshot()
        for table, rows in initial["sql"].items():
            if table != Knowledgebase.__tablename__:
                assert all(row in added["sql"][table] for row in rows), table
        initial_kbs = {row["id"]: row for row in initial["sql"][Knowledgebase.__tablename__]}
        for kb in added["sql"][Knowledgebase.__tablename__]:
            before_kb = initial_kbs[kb["id"]]
            if kb["id"] == ids["target"]:
                assert kb["doc_num"] == before_kb["doc_num"] + 2
                assert kb["xmin"] != before_kb["xmin"]
                assert {key: value for key, value in kb.items() if key not in {"doc_num", "update_time", "update_date", "xmin"}} == {
                    key: value for key, value in before_kb.items() if key not in {"doc_num", "update_time", "update_date", "xmin"}
                }
            else:
                assert kb == before_kb
        assert len(added["sql"][Document.__tablename__]) == len(added["sql"][File2Document.__tablename__]) == 5
        assert all(added[key] == initial[key] for key in ("objects", "queue", "cancel"))
        deny("replace_after_add_private_source", [ids["leaf"]], [ids["target"]], "replace")
        with Session(env["engine"]) as db:
            # Hidden links are retained internally and never projected by the public list.
            assert len(FileService.get_kb_id_by_file_id(db, ids["leaf"])) == 2
            visible, _ = FileService.get_by_pf_id(db, owner, ids["nested"], 1, 30, "name", False)
            assert [row["kb_id"] for item in visible if item["id"] == ids["leaf"] for row in item["kbs_info"]] == [ids["target"]]
        allow([ids["leaf"]], [], "replace", [])
        assert snapshot() == added
        denied = link([ids["leaf"]], [ids["extra"]], "replace", [ids["target"], ids["private"]])
        assert denied.json()["code"] == int(RetCode.DATA_ERROR) and snapshot() == added

        # Authorized nested expansion de-duplicates leaves and preserves old docs.
        with Session(env["engine"]) as db:
            db.execute(sa.delete(File).where(File.id == ids["foreign_leaf"]))
            db.commit()
        allow([ids["root"], ids["empty"], ids["leaf"], ids["cycle_b"], ids["root"]], [ids["extra"], ids["extra"]], "add")
        assert scheduled[-1] == ([ids["leaf"]], [ids["extra"], ids["extra"]], owner, "add")
        assert len(snapshot()["sql"][Document.__tablename__]) == 6

        # Grant real team access to the removed dataset, then execute real cleanup.
        with Session(env["engine"]) as db:
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == ids["private"]).values(permission="team"))
            db.commit()
        before_replace = snapshot()
        allow([ids["root"], ids["empty"], ids["leaf"]], [ids["target"], ids["extra"]], "replace")
        assert workers[-1] == ([ids["leaf"]], [ids["target"], ids["extra"]], owner, "replace", None)
        replaced = snapshot()
        assert len(replaced["sql"][Document.__tablename__]) == len(replaced["sql"][File2Document.__tablename__]) == 5
        expected_tasks = [row for row in before_replace["sql"][Task.__tablename__] if row["id"] != ids["task"]]
        assert replaced["sql"][Task.__tablename__] == expected_tasks
        assert any(row["id"] == ids["sibling_task"] for row in expected_tasks)
        evidence.update(task_rows_before_replace=before_replace["sql"][Task.__tablename__], task_rows_after_replace=replaced["sql"][Task.__tablename__], only_removed_document_task_deleted=True)
        assert all(row["id"] != ids["old_doc"] for row in replaced["sql"][Document.__tablename__])
        for table in (Document.__tablename__, File2Document.__tablename__):
            assert all(row in before_replace["sql"][table] for row in replaced["sql"][table])
        assert replaced["objects"] == {f"{ids['nested']}/{ids['leaf']}": b"owned source bytes"}
        assert replaced["queue"] == initial["queue"] and replaced["cancel"] == "x"
        evidence.update(source_bytes_preserved=True, authorized_thumbnail_removed=True, authorized_task_canceled=True, scheduled_batches=len(scheduled))

        # A dataset-sourced link must serve real bytes from the new namespace.
        # Deleting the original document must not break the remaining consumer.
        source_file, source_doc = uuid4().hex, uuid4().hex
        files.append(source_file)
        source, target = ids["target"], ids["extra"]
        content = b"source stored in the dataset"
        journal.event("reserve-copy", source_file=source_file, source_doc=source_doc)
        with Session(env["engine"]) as db:
            db.add(
                File(id=source_file, parent_id=ids["root"], tenant_id=owner, created_by=owner, name="example.txt", location="source.txt", type="doc", source_type="knowledgebase", size=len(content))
            )
            db.add(Document(id=source_doc, kb_id=source, created_by=owner, name="example.txt", location="source.txt", type="doc", parser_id="naive", size=len(content)))
            db.add(File2Document(id=uuid4().hex, file_id=source_file, document_id=source_doc))
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == source).values(doc_num=Knowledgebase.doc_num + 1))
            db.commit()
        storage.put(source, "source.txt", content)
        before_copy = snapshot()

        def fail_link(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
            if context.isinsert and context.compiled.statement.table.name == File2Document.__tablename__:
                raise RuntimeError("Controlled copy link failure")

        sa.event.listen(env["engine"], "before_cursor_execute", fail_link)
        try:
            with Session(env["engine"]) as db, pytest.raises(RuntimeError, match="Controlled copy link failure"):
                original_convert(db, [source_file], [target], owner, "add")
        finally:
            sa.event.remove(env["engine"], "before_cursor_execute", fail_link)
        assert snapshot() == before_copy
        allow([source_file], [target], "add")
        with Session(env["engine"]) as db:
            copied = db.scalars(sa.select(Document).join(File2Document, File2Document.document_id == Document.id).where(File2Document.file_id == source_file, Document.kb_id == target)).one()
            copied_id, copied_key = copied.id, copied.location
        assert storage.get_bytes(target, copied_key) == storage.get_bytes(source, "source.txt") == content
        allow([source_file], [], "replace", [source])
        assert storage.get_bytes(source, "source.txt") is None
        response = env["client"].get(f"{env['base']}/api/v1/documents/{copied_id}/download", headers={"Authorization": f"Bearer {env['jwts'][0]}"}, timeout=30)
        assert response.status_code == 200 and response.content == content, response.text
        # Reject a stale snapshot and compensate the staged object on rollback.
        before_detach = snapshot()

        def fail_detach(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
            if context.isupdate and context.compiled.statement.table.name == File.__tablename__:
                raise RuntimeError("Controlled unlink failure")

        sa.event.listen(env["engine"], "before_cursor_execute", fail_detach)
        try:
            failed = link([source_file], [], "replace", [target])
            assert failed.json().get("retcode", failed.json().get("code")) != 0
            assert worker_errors == ["RuntimeError"]
            worker_errors.clear()
        finally:
            sa.event.remove(env["engine"], "before_cursor_execute", fail_detach)
        assert snapshot() == before_detach
        original_put = storage.put

        def lost_ack(bucket: str, key: str, data: bytes) -> bool:
            original_put(bucket, key, data)
            return False

        def move_source(bucket: str, key: str, data: bytes) -> bool:
            original_put(bucket, key, data)
            with env["engine"].begin() as other_writer:
                other_writer.execute(sa.update(File).where(File.id == source_file).values(name="changed.txt"))
            return True

        with monkeypatch.context() as patch:
            patch.setattr(storage, "put", lost_ack)
            with Session(env["engine"]) as db, pytest.raises(RuntimeError, match="verify detached source"):
                original_convert(db, [source_file], [], owner, "replace")
        assert snapshot() == before_detach

        with monkeypatch.context() as patch:
            patch.setattr(storage, "put", move_source)
            with Session(env["engine"]) as db, pytest.raises(PermissionError, match="Source file changed"):
                original_convert(db, [source_file], [], owner, "replace")
        raced = snapshot()
        assert raced["objects"] == before_detach["objects"] and storage.get_bytes(target, copied_key) == content
        assert next(row["name"] for row in raced["sql"][File.__tablename__] if row["id"] == source_file) == "changed.txt"
        for table, expected in before_detach["sql"].items():
            if table != File.__tablename__:
                assert raced["sql"][table] == expected
        allow([source_file], [], "replace")
        assert storage.get_bytes(target, copied_key) is None
        with Session(env["engine"]) as db:
            detached = db.get_one(File, source_file)
            assert not detached.source_type and detached.parent_id == ids["root"]
            assert storage.get_bytes(detached.parent_id, detached.location) == content
        response = env["client"].get(f"{env['base']}/api/v1/files/{source_file}", headers={"Authorization": f"Bearer {env['jwts'][0]}"}, timeout=30)
        assert response.status_code == 200 and response.content == content, response.text
        allow([source_file], [target], "replace", [])
        allow([source_file], [], "replace", [target])
        evidence.update(verified_copy=True, download_after_original_removal=True, failed_copy_compensated=True)

        # Removing the last document must not remove a file-manager upload.
        with Session(env["engine"]) as db:
            # DELETE also initializes the tenant's knowledge-base folder. Track
            # that private fixture alongside the file being unlinked.
            files.append(FileService.get_kb_folder(db, owner)["id"])
            linked_docs = dict(db.execute(sa.select(Document.kb_id, Document.id).join(File2Document, File2Document.document_id == Document.id).where(File2Document.file_id == ids["leaf"])).all())
        assert set(linked_docs) == {source, target}
        for removed, dataset_id in enumerate((source, target), start=1):
            doc_id = linked_docs[dataset_id]
            response = env["client"].delete(
                f"{env['base']}/api/v1/datasets/{dataset_id}/documents",
                headers={"Authorization": f"Bearer {env['keys'][0]}"},
                json={"ids": [doc_id]},
                timeout=30,
            )
            assert response.status_code == 200 and response.json().get("code", response.json().get("retcode")) == 0, response.text
            with Session(env["engine"]) as db:
                assert db.get(Document, doc_id) is None
                assert db.scalar(sa.select(sa.func.count()).select_from(File2Document).where(File2Document.file_id == ids["leaf"])) == 2 - removed
                original = db.get_one(File, ids["leaf"])
                assert (original.parent_id, original.location, original.name) == (ids["nested"], ids["leaf"], "leaf.txt")
            assert storage.get_bytes(ids["nested"], ids["leaf"]) == b"owned source bytes"
        evidence.update(manager_file_preserved_after_last_document=True)
