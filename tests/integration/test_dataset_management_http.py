"""Dataset metadata/ingestions through real HTTP, auth and isolated PostgreSQL."""

import os
import subprocess
from typing import Any

import pytest

from api.db.db_models import Document, Knowledgebase, PipelineOperationLog
from tests.support.dataset_management_http import FIELDS, PARSER, metadata_path, request_api, sql_state
from tests.support.dataset_management_http import management_api as management_api
from tests.support.smoke import smoke_command
from tests.support.web_consumer import tsx_runner


@pytest.mark.parametrize("route", ["dataset-get", "dataset-put", "document-put", "ingestions"])
@pytest.mark.parametrize("credential", [None, "bad-jwt", "bad-api-key"])
def test_management_real_auth_rejection(management_api: dict[str, Any], route: str, credential: str | None) -> None:
    env = management_api
    before = sql_state(env)
    actual = credential
    if credential == "bad-jwt":
        header, payload_segment, signature = env["jwt"][0].split(".")
        signature = ("A" if signature[0] != "A" else "B") + signature[1:]
        actual = ".".join([header, payload_segment, signature])
    suffix = f"/datasets/{env['datasets'][0]}/ingestions" if route == "ingestions" else metadata_path(env, route == "document-put")
    method = "PUT" if route.endswith("put") else "GET"
    payload = {"metadata": FIELDS}
    response = request_api(env, method, suffix, credential=actual, payload=payload if method == "PUT" else None)
    message = "`Authorization` can't be empty" if credential is None else "Authentication error: invalid credentials!"
    assert response.status_code == 401 and response.json() == {"retcode": 109, "retmsg": message, "data": False}
    assert sql_state(env) == before


@pytest.mark.parametrize("kind", ["jwt", "keys"])
def test_dataset_metadata_real_roundtrip_and_empty_fields(management_api: dict[str, Any], kind: str) -> None:
    env = management_api
    key, path = env[kind][0], metadata_path(env)
    before = sql_state(env)
    assert request_api(env, "GET", path, credential=key).json() == {"code": 0, "data": {"enabled": False, "metadata": [], "built_in_metadata": []}}
    stored = dict(PARSER)
    for config in [{"enabled": True, "metadata": FIELDS}, {}, {"enabled": False}, {"metadata": []}]:
        stored.update({key: value for key, value in config.items() if key != "enabled"})
        if "enabled" in config:
            stored["enable_metadata"] = config["enabled"]
        expected = {"enabled": stored["enable_metadata"], "metadata": stored["metadata"], "built_in_metadata": []}
        response = request_api(env, "PUT", path, credential=key, payload=config)
        assert response.status_code == 200 and response.json() == {"code": 0, "data": expected}
        assert request_api(env, "GET", path, credential=key).json() == response.json()
        after = sql_state(env)
        target = after[Knowledgebase.__tablename__][env["datasets"][0]]
        assert target["parser_config"] == stored
        for dataset in env["datasets"][1:]:
            assert after[Knowledgebase.__tablename__][dataset] == before[Knowledgebase.__tablename__][dataset]
        assert after[Document.__tablename__] == before[Document.__tablename__] and after[PipelineOperationLog.__tablename__] == before[PipelineOperationLog.__tablename__]


@pytest.mark.parametrize("kind", ["jwt", "keys"])
def test_document_metadata_real_array_schema_empty_and_admin(management_api: dict[str, Any], kind: str) -> None:
    env = management_api
    before = sql_state(env)
    path = metadata_path(env, True)
    schema = {"type": "object", "properties": {"author": {"type": "string"}}}
    for value, actor in [(FIELDS, 0), (schema, 0), ([], 2)]:
        response = request_api(env, "PUT", path, credential=env[kind][actor], payload={"metadata": value})
        assert response.status_code == 200 and response.json()["code"] == 0
        assert response.json()["data"]["parser_config"] == {**PARSER, "metadata": value}
        after = sql_state(env)
        assert after[Document.__tablename__][env["documents"][0]]["parser_config"] == {**PARSER, "metadata": value}
        for doc in env["documents"][1:]:
            assert after[Document.__tablename__][doc] == before[Document.__tablename__][doc]
        assert after[Knowledgebase.__tablename__] == before[Knowledgebase.__tablename__] and after[PipelineOperationLog.__tablename__] == before[PipelineOperationLog.__tablename__]


def test_metadata_real_invalid_ownership_and_body(management_api: dict[str, Any]) -> None:
    env = management_api
    before = sql_state(env)
    key, dataset, doc = env["keys"][0], env["datasets"][0], env["documents"][0]
    for method, path, credential, payload, code in [
        ("GET", "/datasets/missing/metadata/config", key, None, 102),
        ("PUT", "/datasets/missing/metadata/config", key, {"metadata": []}, 102),
        ("GET", metadata_path(env), env["jwt"][1], None, 102),
        ("PUT", metadata_path(env), env["keys"][1], {"metadata": FIELDS}, 102),
        ("GET", metadata_path(env), env["keys"][2], None, 102),
        ("PUT", metadata_path(env), env["jwt"][2], {"metadata": FIELDS}, 102),
        ("PUT", f"/datasets/missing/documents/{doc}/metadata/config", key, {"metadata": FIELDS}, 102),
        ("PUT", f"/datasets/{dataset}/documents/missing/metadata/config", key, {"metadata": FIELDS}, 102),
        ("PUT", f"/datasets/{dataset}/documents/{env['documents'][1]}/metadata/config", key, {"metadata": FIELDS}, 102),
        ("PUT", metadata_path(env, True), env["keys"][1], {"metadata": FIELDS}, 109),
    ]:
        response = request_api(env, method, path, credential=credential, payload=payload)
        body = response.json()
        assert response.status_code == 200 and body["code"] == code and isinstance(body["message"], str) and body["message"]
        assert "data" not in body and sql_state(env) == before
    for path, bodies in [(metadata_path(env), [None]), (metadata_path(env, True), [None, {}])]:
        for body in bodies:
            response = request_api(env, "PUT", path, credential=key, payload=body)
            assert response.status_code == 422
            errors = response.json()["detail"]
            assert errors[0]["type"] == "missing" and errors[0]["loc"] == (["body", "metadata"] if body == {} else ["body"])
            assert sql_state(env) == before


@pytest.mark.parametrize(
    "params,positions",
    [
        ({"desc": "false"}, [0, 1, 2]),
        ({"orderby": "create_date", "desc": "true", "page": 2, "page_size": 1}, [1]),
        ({"create_date_from": "2025-01-02", "create_date_to": "2025-01-03", "desc": "false"}, [1, 2]),
        ({"create_date_from": "2025-01-02", "create_date_to": "2025-01-02"}, [1]),
        ({"create_date_from": "2025-01-02", "desc": "false"}, [1, 2]),
        ({"create_date_to": "2025-01-02", "desc": "false"}, [0, 1]),
        ({"operation_status": ["success"]}, [2, 0]),
        ({"create_date_from": "2025-01-02T08:00:00+08:00", "create_date_to": "2025-01-02"}, [1]),
    ],
)
def test_ingestion_logs_real_filters_and_pagination(management_api: dict[str, Any], params: dict[str, Any], positions: list[int]) -> None:
    env = management_api
    before = sql_state(env)
    response = request_api(env, "GET", f"/datasets/{env['datasets'][0]}/ingestions", credential=env["keys"][0], params=params)
    assert response.status_code == 200 and response.json()["code"] == 0
    data = response.json()["data"]
    assert data["total"] == (3 if "page" in params else len(positions))
    assert [row["id"] for row in data["logs"]] == [env["logs"][i] for i in positions]
    assert all(row["kb_id"] == env["datasets"][0] for row in data["logs"])
    assert sql_state(env) == before


def test_ingestion_logs_real_errors_scope_and_smoke(management_api: dict[str, Any]) -> None:
    env = management_api
    before = sql_state(env)
    path, key = f"/datasets/{env['datasets'][0]}/ingestions", env["jwt"][0]
    for start, end in [("2025-02-01", "2025-01-01"), ("2025-01-02T01:00:00Z", "2025-01-02")]:
        response = request_api(env, "GET", path, credential=key, params={"create_date_from": start, "create_date_to": end})
        assert response.status_code == 200 and response.json() == {"code": 102, "message": "create_date_from must not be later than create_date_to"}
    for suffix, credential in [("/datasets/missing/ingestions", key), (path, env["keys"][1])]:
        response = request_api(env, "GET", suffix, credential=credential)
        assert response.status_code == 200 and response.json() == {"code": 102, "message": "No authorization."}
    for params, field in [({"create_date_from": "not-a-date"}, "create_date_from"), ({"page": -1}, "page")]:
        response = request_api(env, "GET", path, credential=key, params=params)
        assert response.status_code == 422 and response.json()["detail"][0]["loc"] == ["query", field]
    response = request_api(env, "GET", path + "/" + env["logs"][-1], credential=key)
    assert response.status_code == 200 and response.json() == {"code": 102, "message": "Log not found"}
    response = request_api(env, "GET", "/datasets//ingestions", credential=key)
    assert response.status_code == 404 and response.json()["code"] == 404
    assert sql_state(env) == before
    smoke = subprocess.run(smoke_command(), env={**os.environ, "SMOKE_BASE_URL": env["base"]}, capture_output=True, text=True, timeout=60)
    env["record_path"].with_suffix(".smoke.log").write_text(smoke.stdout + smoke.stderr + f"\nexit={smoke.returncode}\n")
    assert smoke.returncode == 0, smoke.stdout + smoke.stderr
    print("Actual metadata/ingestion HTTP auth and SQL contracts; same listener make smoke passed; exact owned IDs/readback cleanup recorded")


@pytest.mark.parametrize("kind,positions", [("file", [3]), ("dataset", [0, 1, 2])])
def test_ingestion_split_search_fields_and_permissions(management_api: dict[str, Any], kind: str, positions: list[int]) -> None:
    import sqlalchemy as sa

    env = management_api
    path = f"/datasets/{env['datasets'][0]}/ingestions"
    # Change only owned scratch rows; mixed case, Unicode and literal SQL wildcards.
    with env["engine"].begin() as db:
        db.execute(sa.update(PipelineOperationLog).where(PipelineOperationLog.id.in_(env["logs"])).values(document_name="Report_100%报告"))
    before = sql_state(env)
    params = {"log_type": kind, "keywords": "REPORT_100%报告", "desc": "false"}
    for credential in [env["keys"][0], env["jwt"][0]]:
        response = request_api(env, "GET", path, credential=credential, params=params)
        assert response.status_code == 200 and response.json()["code"] == 0
        result = response.json()["data"]
        assert result["total"] == len(positions)
        assert [row["id"] for row in result["logs"]] == [env["logs"][i] for i in positions]
        for row in result["logs"]:
            assert ("document_name" in row) is (kind == "file")
            if kind == "file":
                assert row["document_name"] == "Report_100%报告" and row["document_id"] == env["documents"][0]
                assert row["document_suffix"] == "txt" and row["document_type"] == "txt"
                assert {"pipeline_id", "pipeline_title", "dsl", "parser_id", "source_from"} <= row.keys()
        missing = request_api(env, "GET", path, credential=credential, params={**params, "keywords": "REPORT_100_报告"}).json()
        assert missing["data"] == {"total": 0, "logs": []}
        page = request_api(env, "GET", path, credential=credential, params={**params, "page": 1, "page_size": 1}).json()["data"]
        assert page["total"] == len(positions) and len(page["logs"]) == 1
    denied = request_api(env, "GET", path, credential=env["keys"][1], params=params).json()
    assert denied == {"code": 102, "message": "No authorization."}
    if kind == "file":
        for extra, count in [
            ({"types": ["pdf", "txt"], "suffix": ["txt"]}, 1),
            ({"types": ["pdf"]}, 0),
            ({"suffix": ["pdf"]}, 0),
            ({"create_date_from": "2025-01-04T08:00:00+08:00", "create_date_to": "2025-01-04"}, 1),
            ({"create_date_to": "2025-01-03"}, 0),
            ({"operation_status": ["success"]}, 0),
        ]:
            result = request_api(env, "GET", path, credential=env["keys"][0], params={**params, **extra}).json()
            assert result["code"] == 0 and result["data"]["total"] == count
    assert sql_state(env) == before


@pytest.mark.external_consumer
def test_ingestion_actual_web_consumer(management_api: dict[str, Any]) -> None:
    import json
    from pathlib import Path

    env = management_api
    root = Path(os.environ.get("WEB_DATASET_CHECKOUT", str(Path(__file__).resolve().parents[3] / "web")))
    runner = tsx_runner(root)
    script = root / "scripts/verify-ingestion-logs.ts"
    assert runner.exists() and script.exists(), "Web checkout required for consumer acceptance"
    before = sql_state(env)
    result = subprocess.run(
        [str(runner), "--tsconfig", str(root / "tsconfig.app.json"), str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=90,
        env={**os.environ, "INGESTION_BASE": env["base"], "INGESTION_TOKEN": env["jwt"][0], "INGESTION_DATASET": env["datasets"][0], "INGESTION_LOG_IDS": json.dumps(env["logs"])},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ingestion Web acceptance passed" in result.stdout
    assert sql_state(env) == before


def test_private_dataset_denies_joined_member_over_real_http(management_api: dict[str, Any]) -> None:
    from uuid import uuid4

    import sqlalchemy as sa

    from api.db.db_models import UserTenant

    env = management_api
    with env["engine"].begin() as db:
        db.execute(sa.insert(UserTenant).values(id=uuid4().hex, tenant_id=env["users"][0], user_id=env["users"][1], role="normal", invited_by=env["users"][0]))
    before = sql_state(env)
    dataset = env["datasets"][0]
    for credential in [env["keys"][1], env["jwt"][1]]:
        for method, path, payload in [
            ("GET", f"/datasets/{dataset}/ingestions", None),
            ("GET", f"/datasets?id={dataset}", None),
            ("POST", f"/datasets/{dataset}/metadata/update", {"selector": {"document_ids": [env["documents"][0]]}, "updates": [{"key": "private", "value": "forbidden"}], "deletes": []}),
        ]:
            response = request_api(env, method, path, credential=credential, payload=payload)
            assert response.status_code == 200 and response.json()["code"] != 0, response.text
            assert sql_state(env) == before
    with env["engine"].begin() as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(permission="team"))
    for credential in [env["keys"][1], env["jwt"][1]]:
        response = request_api(env, "GET", f"/datasets/{dataset}/ingestions", credential=credential)
        assert response.status_code == 200 and response.json()["code"] == 0, response.text


def test_legacy_dataset_document_routes_share_private_visibility(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from collections.abc import Iterator
    from uuid import uuid4

    import requests
    import sqlalchemy as sa
    from sqlalchemy.orm import Session, sessionmaker

    from api import apps
    from api.db.db_models import UserTenant, get_db

    env = management_api
    sessions = sessionmaker(env["engine"], expire_on_commit=False)

    def scratch_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    monkeypatch.setattr(apps, "SessionLocal", sessions)
    monkeypatch.setitem(apps.app.dependency_overrides, get_db, scratch_db)
    dataset = env["datasets"][0]
    peer_membership = uuid4().hex
    routes = [
        ("GET", "/v1/kb/detail", {"kb_id": dataset}, None),
        ("GET", f"/v1/dataset/{dataset}", None, None),
        ("GET", "/v1/document/list", {"kb_id": dataset}, None),
        ("POST", "/v1/document/list", {"id": dataset}, {}),
        ("POST", "/v1/document/filter", None, {"kb_id": dataset}),
        ("POST", "/v1/document/metadata/summary", None, {"kb_id": dataset}),
    ]

    def check_routes(actor: int, allowed: bool) -> None:
        before = sql_state(env)
        for method, path, params, payload in routes:
            response = requests.request(method, env["base"] + path, params=params, json=payload, headers={"Authorization": "Bearer " + env["jwt"][actor]}, timeout=30)
            body = response.json()
            assert response.status_code == 200, (path, response.text)
            assert (body.get("retcode", body.get("code")) == 0) is allowed, (path, body)
            if not allowed:
                assert body.get("data") in [None, False], (path, body)
        assert sql_state(env) == before

    check_routes(1, False)  # authenticated outsider
    with env["engine"].begin() as db:
        db.execute(sa.insert(UserTenant).values(id=peer_membership, tenant_id=env["users"][0], user_id=env["users"][1], role="normal", invited_by=env["users"][0]))
    for role, status in [("normal", "1"), ("invite", "1"), ("normal", "0")]:
        with env["engine"].begin() as db:
            db.execute(sa.update(UserTenant).where(UserTenant.id == peer_membership).values(role=role, status=status))
        check_routes(1, False)
    check_routes(0, True)  # owner
    check_routes(2, True)  # admin
    with env["engine"].begin() as db:
        db.execute(sa.update(UserTenant).where(UserTenant.id == peer_membership).values(role="normal", status="1"))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(permission="team"))
    check_routes(1, True)


def test_ingestion_detail_full_projection_and_denial(management_api: dict[str, Any]) -> None:
    import sqlalchemy as sa

    from api.db.services.pipeline_operation_log_service import PipelineOperationLogService

    env = management_api
    dsl = {"components": {}, "path": [], "variables": {"secret": "[REDACTED]"}}
    with env["engine"].begin() as db:
        db.execute(sa.update(PipelineOperationLog).where(PipelineOperationLog.id == env["logs"][3]).values(pipeline_id="owned-pipeline", pipeline_title="Pipeline", dsl=dsl))
    before = sql_state(env)
    path = f"/datasets/{env['datasets'][0]}/ingestions/{env['logs'][3]}"
    expected_fields = {field.key for field in PipelineOperationLogService.get_file_logs_fields()}
    for credential in (env["jwt"][0], env["keys"][0]):
        response = request_api(env, "GET", path, credential=credential)
        assert response.status_code == 200 and response.json()["code"] == 0
        row = response.json()["data"]
        assert set(row) == expected_fields
        assert row["dsl"] == dsl and row["document_id"] == env["documents"][0]
        assert row["pipeline_id"] == "owned-pipeline" and row["pipeline_title"] == "Pipeline"
        assert row["parser_id"] == "naive" and row["source_from"] == "local"
        assert sql_state(env) == before
    for denied_path, credential in [(path, env["jwt"][1]), (path, env["keys"][1]), (f"/datasets/{env['datasets'][1]}/ingestions/{env['logs'][3]}", env["jwt"][0])]:
        response = request_api(env, "GET", denied_path, credential=credential)
        assert response.json()["code"] != 0 and "data" not in response.json()
        assert sql_state(env) == before


def test_ingestion_success_aliases_preserve_history_and_pagination(management_api: dict[str, Any]) -> None:
    import sqlalchemy as sa

    env = management_api
    path = f"/datasets/{env['datasets'][0]}/ingestions"
    with env["engine"].begin() as db:
        for key, status in zip(env["logs"], ["done", "2", "3", "done", "done"], strict=True):
            db.execute(sa.update(PipelineOperationLog).where(PipelineOperationLog.id == key).values(operation_status=status))
    before = sql_state(env)
    for credential in [env["jwt"][0], env["keys"][0]]:
        for kind, positions in [("file", [3]), ("dataset", [0, 2])]:
            for status in ["3", "done", "DONE"]:
                params = {"log_type": kind, "desc": "false", "operation_status": status, "page": 1, "page_size": 1}
                data = request_api(env, "GET", path, credential=credential, params=params).json()["data"]
                assert data["total"] == len(positions) and len(data["logs"]) == 1
                item = data["logs"][0]
                assert item["id"] == env["logs"][positions[0]] and item["operation_status"] == "3"
                detail = request_api(env, "GET", path + "/" + item["id"], credential=credential).json()["data"]
                assert detail["operation_status"] == "3"
        canceled = request_api(env, "GET", path, credential=credential, params={"operation_status": "2"}).json()["data"]
        assert [(row["id"], row["operation_status"]) for row in canceled["logs"]] == [(env["logs"][1], "2")]
        assert request_api(env, "GET", path, credential=credential).json()["data"]["total"] == 3
    assert sql_state(env) == before


def test_dataset_log_uses_its_own_task_and_commits_finish_with_log(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta
    from uuid import uuid4

    import sqlalchemy as sa
    from sqlalchemy.orm import Session

    from api.db.db_models import Task
    from api.db.services.pipeline_operation_log_service import PipelineOperationLogService
    from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID
    from common.constants import PipelineTaskType, TaskStatus
    from tests.support.resource_journal import ResourceJournal

    env = management_api
    kb, doc = env["datasets"][0], env["documents"][0]
    task_id, begin = uuid4().hex, datetime(2026, 5, 20, 10, 0)
    journal = ResourceJournal("dataset-terminal-log")
    journal.event("reserve-log-task", task=task_id, dataset=kb, doc=doc)
    created = sa.select(PipelineOperationLog).where(PipelineOperationLog.kb_id == kb, PipelineOperationLog.id.not_in(env["logs"]))

    def record(source: str = doc, task: str = task_id) -> PipelineOperationLog | None:
        with Session(env["engine"], expire_on_commit=False) as db:
            return PipelineOperationLogService.record_pipeline_operation(db, GRAPH_RAPTOR_FAKE_DOC_ID, "", PipelineTaskType.GRAPH_RAG, task, source)

    try:
        with Session(env["engine"]) as db:
            db.add(Task(id=task_id, doc_id=GRAPH_RAPTOR_FAKE_DOC_ID, task_type="graphrag", begin_at=begin, process_duration=42.5, progress=0, progress_msg="own task"))
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == kb).values(graphrag_task_id=task_id))
            db.execute(sa.update(Document).where(Document.id == doc).values(run=TaskStatus.DONE, progress=1))
            db.commit()
        before = sql_state(env)
        for progress in (0, 0.4):
            with env["engine"].begin() as conn:
                conn.execute(sa.update(Task).where(Task.id == task_id).values(progress=progress))
            assert record() is None
            with Session(env["engine"]) as db:
                assert not db.scalar(created)
            assert sql_state(env) == before

        with env["engine"].begin() as conn:
            conn.execute(sa.update(Task).where(Task.id == task_id).values(progress=-1))
            conn.execute(sa.update(Document).where(Document.id == doc).values(run=TaskStatus.RUNNING, progress=0.25))
        before = sql_state(env)
        with pytest.raises(RuntimeError, match="Task not found"):
            record(task=uuid4().hex)
        with pytest.raises(RuntimeError, match="Document for pipeline log not found"):
            record(uuid4().hex)
        assert record(env["documents"][-1]) is None
        with env["engine"].begin() as conn:
            conn.execute(sa.update(Task).where(Task.id == task_id).values(task_type="raptor"))
        with pytest.raises(RuntimeError, match="Task does not match"):
            record()
        with env["engine"].begin() as conn:
            conn.execute(sa.update(Task).where(Task.id == task_id).values(task_type="graphrag"))
        with monkeypatch.context() as guards:
            guards.setattr("api.db.services.pipeline_operation_log_service.get_uuid", lambda: "x" * 33)
            with pytest.raises(sa.exc.DataError):
                record()
        assert sql_state(env) == before
        with Session(env["engine"]) as db:
            assert not db.scalar(created)
        for progress, status in [(-1, TaskStatus.FAIL), (1, TaskStatus.DONE)]:
            with env["engine"].begin() as conn:
                conn.execute(sa.update(Task).where(Task.id == task_id).values(progress=progress, process_duration=42.5 + progress))
            row = record()
            assert row is not None
            with Session(env["engine"]) as reader:
                current = reader.get(PipelineOperationLog, row.id)
                assert current.document_id == GRAPH_RAPTOR_FAKE_DOC_ID and current.operation_status == status
                assert current.progress == progress and current.progress_msg == "own task"
                assert reader.get(Knowledgebase, kb).graphrag_task_finish_at == begin + timedelta(seconds=42.5 + progress)
                assert reader.get(Document, doc).progress == 0.25
            path = f"/datasets/{kb}/ingestions"
            data = request_api(env, "GET", path, credential=env["jwt"][0], params={"operation_status": status}).json()["data"]
            assert [item["id"] for item in data["logs"]] == [row.id]
    finally:
        with env["engine"].begin() as conn:
            conn.execute(sa.delete(Task).where(Task.id == task_id))
            conn.execute(sa.delete(PipelineOperationLog).where(PipelineOperationLog.kb_id.in_(env["datasets"]), PipelineOperationLog.id.not_in(env["logs"])))
        with Session(env["engine"]) as reader:
            assert not reader.get(Task, task_id) and not reader.scalar(created)
        journal.event("log-task-cleanup", absent=True)


def test_partial_progress_file_log_follows_persisted_status(management_api: dict[str, Any]) -> None:
    import sqlalchemy as sa
    from sqlalchemy.orm import Session

    from api.db.services.pipeline_operation_log_service import PipelineOperationLogService
    from common.constants import PipelineTaskType, TaskStatus
    from tests.support.resource_journal import ResourceJournal

    env = management_api
    kb, doc = env["datasets"][0], env["documents"][0]
    path = f"/datasets/{kb}/ingestions"
    journal = ResourceJournal("partial-file-history")
    private = sa.and_(PipelineOperationLog.document_id == doc, PipelineOperationLog.kb_id == kb, PipelineOperationLog.id.not_in(env["logs"]))
    journal.event("reserve-file-logs", dataset=kb, doc=doc)
    try:
        for status in (TaskStatus.RUNNING, TaskStatus.CANCEL, TaskStatus.FAIL, TaskStatus.DONE):
            with env["engine"].begin() as conn:
                conn.execute(sa.update(Document).where(Document.id == doc).values(progress=0.375, run=status.value))
            with Session(env["engine"], expire_on_commit=False) as db:
                row = PipelineOperationLogService.record_pipeline_operation(db, doc, "", PipelineTaskType.PARSE)
            with Session(env["engine"]) as reader:
                saved = reader.scalar(sa.select(PipelineOperationLog).where(private, PipelineOperationLog.operation_status == status.value))
                if status == TaskStatus.RUNNING:
                    assert row is None and saved is None
                    continue
                assert row is not None and saved is not None and saved.id == row.id
                assert saved.progress == 0.375 and saved.operation_status == status.value
            for credential in (env["jwt"][0], env["keys"][0]):
                data = request_api(env, "GET", path, credential=credential, params={"log_type": "file", "operation_status": status.value}).json()["data"]
                assert data["total"] == 1
                assert [(entry["id"], entry["operation_status"]) for entry in data["logs"]] == [(row.id, status.value)]
        all_rows = request_api(env, "GET", path, credential=env["keys"][0], params={"log_type": "file"}).json()["data"]
        assert all_rows["total"] == 4
        assert {item["operation_status"] for item in all_rows["logs"]} == {"failed", "2", "3", "4"}
    finally:
        with env["engine"].begin() as conn:
            conn.execute(sa.delete(PipelineOperationLog).where(private))
        with Session(env["engine"]) as reader:
            assert reader.scalar(sa.select(PipelineOperationLog).where(private)) is None
        journal.event("file-logs-cleanup", absent=True)
