"""BigQuery vendor boundary under a real API, worker, SQL, object and vector store."""

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from google.cloud.bigquery import QueryJobConfig, SchemaField
from sqlalchemy.orm import Session

from api.db.db_models import Connector, Connector2Kb, Document, SyncLogs
from api.db.services.connector_service import SyncLogsService
from api.db.services.doc_metadata_service import DocMetadataService
from common.constants import ConnectorTaskType, TaskStatus
from common.data_source.bigquery_connector import BigQueryConnector
from core.svr.sync_data_source import BigQuery, func_factory
from tests.support.connector_deleted_sync import assert_deleted_sync
from tests.support.connector_deleted_sync import connector_sync_api as connector_sync_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


def bigquery_config() -> dict[str, Any]:
    return {
        "project_id": "project-a",
        "dataset_id": "ds",
        "table_id": "docs",
        "location": "US",
        "content_columns": "title, body",
        "metadata_columns": "category",
        "timestamp_column": "updated_at",
        "id_column": "id",
        "batch_size": 1,
        "sync_deleted_files": True,
        "credentials": {"service_account_json": {"type": "service_account", "client_email": "reader@example.com", "token_uri": "https://oauth2.googleapis.com/token", "private_key": "fixture-key"}},
    }


class ControlledClient:
    def __init__(self) -> None:
        self.schema = [SchemaField(name, "STRING") for name in ("title", "body", "category")] + [SchemaField("id", "INTEGER"), SchemaField("updated_at", "INTEGER")]
        self.calls: list[str] = []
        self.revision = 1
        self.fail = False

    def get_table(self, ref: str) -> Any:
        assert ref == "project-a.ds.docs"
        return self

    def query(self, query: str, job_config: QueryJobConfig, location: str) -> Any:
        self.calls.append(query)
        assert location == "US" and job_config.maximum_bytes_billed == 1024**3
        if job_config.dry_run:
            assert not job_config.use_query_cache
            return SimpleNamespace(schema=self.schema, total_bytes_processed=90)
        if query == "SELECT 1":
            return SimpleNamespace(result=lambda: [])
        if "COUNTIF" in query:
            return SimpleNamespace(result=lambda: [(8, self.revision, 0)])
        if self.fail:
            raise RuntimeError("Controlled failure")
        if query.startswith("SELECT multirag_src.id FROM"):
            return SimpleNamespace(result=lambda page_size: [{"id": 1}])
        if self.revision > 1:
            assert [(p.type_, p.value) for p in job_config.query_parameters] == [("INT64", 8), ("INT64", self.revision - 1), ("INT64", 8)]
        return SimpleNamespace(result=lambda page_size: [{"id": self.revision, "body": "content", "title": "title", "category": "cloud", "updated_at": 8}])


async def test_sql_readback_and_cursor_on_success_only(connector_sync_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = connector_sync_api
    fake = ControlledClient()
    monkeypatch.setattr(BigQueryConnector, "_get_client", lambda self: fake)
    config = bigquery_config()
    url = env["base"] + "/api/v1/connectors"
    headers = {"Authorization": "Bearer " + env["jwt"]}
    created = requests.post(url, headers=headers, json={"name": "BigQuery", "source": "bigquery", "config": config | {"rdbms_sync_scopes": {"invalid": {}}}}, timeout=10)
    assert created.json()["retcode"] == 0 and "credentials" not in created.text and not fake.calls
    identifier = created.json()["data"]["id"]
    detail = f"{url}/{identifier}"
    try:
        assert requests.post(detail + "/test", timeout=10).status_code == 401
        assert not fake.calls
        assert requests.post(detail + "/test", headers=headers, timeout=10).json()["retcode"] == 0
        assert len(fake.calls) == 2
        with Session(env["engine"]) as db:
            assert db.get(Connector, identifier).config == config
            db.add(Connector2Kb(id=uuid4().hex, connector_id=identifier, kb_id=env["kb"]))
            db.add(SyncLogs(id=uuid4().hex, connector_id=identifier, kb_id=env["kb"], status=TaskStatus.SCHEDULE))
            db.commit()

        def fail_batch(*args: Any, **kwargs: Any) -> tuple[list[str], list[str]]:
            if failure == "exception":
                raise RuntimeError("controlled batch failure")
            return ["controlled parse failure"], []

        for revision, failure in [(1, ""), (2, ""), (3, "parse"), (3, "exception"), (3, "query")]:
            fake.revision = revision
            fake.fail = failure == "query"
            with Session(env["engine"]) as db:
                current = db.scalar(sa.select(SyncLogs).where(SyncLogs.connector_id == identifier, SyncLogs.status == TaskStatus.SCHEDULE, SyncLogs.task_type == ConnectorTaskType.SYNC))
                task = {
                    "id": current.id,
                    "connector_id": identifier,
                    "kb_id": env["kb"],
                    "tenant_id": env["owners"][0],
                    "poll_range_start": current.poll_range_start,
                    "reindex": "0",
                    "auto_parse": False,
                    "timeout_secs": 30,
                }
                saved = db.get(Connector, identifier).config
            with monkeypatch.context() as patch:
                if failure in ("parse", "exception"):
                    patch.setattr(SyncLogsService, "duplicate_and_parse", fail_batch)
                await func_factory["bigquery"](saved)(task)
            with Session(env["engine"]) as db:
                log = db.get(SyncLogs, task["id"])
                assert log.status == (TaskStatus.FAIL if failure else TaskStatus.DONE), log.full_exception_trace
                if failure:
                    assert "Controlled failure" not in log.full_exception_trace
                    assert ("BigQuery could not read" if fake.fail else "checkpoint was not committed") in log.error_msg
                    if failure != "query":
                        assert db.get(Connector, identifier).status == TaskStatus.FAIL
                        resumed = requests.patch(detail, headers=headers, json={"status": TaskStatus.SCHEDULE}, timeout=10)
                        assert resumed.json()["retcode"] == 0
                state = db.get(Connector, identifier).config["rdbms_sync_scopes"][env["kb"]]
                assert state["cursor"] == 8 and state["cursor_id"] == min(2, revision)
                docs = list(db.scalars(sa.select(Document).where(Document.source_type == "bigquery/" + identifier)))
                assert len(docs) == min(2, revision)
                for doc in docs:
                    assert DocMetadataService.get_document_metadata(db, doc.id)["category"] == "cloud"
                    response = env["storage"].get_object(env["bucket"], f"{env['kb']}/{doc.location}")
                    try:
                        assert response.read() == "【title】:\ntitle\n\n【body】:\ncontent".encode()
                    finally:
                        response.close()
                        response.release_conn()
        with pytest.raises(ValueError, match="scope changed"):
            await BigQuery(saved | {"table_id": "different"})._initialize_connector(task)
        public = requests.get(detail, headers=headers, timeout=10).json()["data"]["config"]
        assert "credentials" not in public and "rdbms_sync_scopes" not in public
        updated = requests.patch(detail, headers=headers, json={"config": public | {"page_size": 5, "rdbms_sync_scopes": {}}}, timeout=10)
        assert updated.json()["retcode"] == 0 and "fixture-key" not in updated.text
        with Session(env["engine"]) as db:
            persisted = db.get(Connector, identifier).config
            assert persisted["credentials"] == config["credentials"]
            assert persisted["rdbms_sync_scopes"][env["kb"]] == state
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(SyncLogs).where(SyncLogs.connector_id == identifier))
            db.execute(sa.delete(Connector2Kb).where(Connector2Kb.connector_id == identifier))
            db.execute(sa.delete(Connector).where(Connector.id == identifier))
            db.commit()


@pytest.mark.parametrize("mode", ["complete", "failure"])
async def test_bigquery_inventory_requires_complete_snapshot(connector_sync_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    client = ControlledClient()
    client.fail = mode == "failure"
    monkeypatch.setattr(BigQueryConnector, "_get_client", lambda self: client)
    await assert_deleted_sync(connector_sync_api, monkeypatch, BigQuery, "bigquery", {"retained": "bigquery:project-a:ds.docs:1", "stale": "bigquery:project-a:ds.docs:2"}, bigquery_config(), mode)


def test_connector_private_settings(connector_sync_api: dict[str, Any]) -> None:
    import json

    env = connector_sync_api
    url = env["base"] + "/api/v1/connectors"
    headers = {"Authorization": "Bearer " + env["jwt"]}
    config = bigquery_config()
    invalid = requests.post(url, headers=headers, json={"name": "invalid", "source": "bigquery", "config": config | {"id_column": "id.bad"}}, timeout=10)
    assert invalid.json()["retcode"] != 0 and "fixture-key" not in invalid.text
    credentials = {"box_tokens": json.dumps({"access_token": "fixture-access", "refresh_token": "fixture-refresh", "client_id": "fixture-client", "client_secret": "fixture-secret"})}
    created = requests.post(url, headers=headers, json={"name": "Box", "source": "box", "config": {"credentials": credentials, "folder_id": "0"}}, timeout=10)
    assert created.json()["retcode"] == 0 and "credentials" not in created.text
    identifier = created.json()["data"]["id"]
    detail = f"{url}/{identifier}"
    try:
        assert requests.get(detail, headers=headers, timeout=10).json()["data"]["config"] == {"folder_id": "0"}
        changed = requests.patch(detail, headers=headers, json={"config": {"folder_id": "1"}}, timeout=10)
        assert changed.json()["retcode"] == 0 and "fixture-" not in changed.text
        with Session(env["engine"]) as db:
            assert db.get(Connector, identifier).config == {"credentials": credentials, "folder_id": "1"}
            assert not db.scalar(sa.select(Connector).where(Connector.tenant_id == env["owners"][0], Connector.name == "invalid"))
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(Connector).where(Connector.id == identifier))
            db.commit()
