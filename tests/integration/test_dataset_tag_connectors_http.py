"""Dataset connector projections and tag ownership through real HTTP and PostgreSQL."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.apps.services import dataset_api_service
from api.db.db_models import Connector, Connector2Kb, SyncLogs
from api.db.services.connector_service import ConnectorService
from common import settings
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_management_http import request_api, sql_state


def test_dataset_connectors_and_tag_ownership(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = management_api
    owner, foreign, admin = env["keys"]
    dataset = env["datasets"][0]
    path = "/datasets/" + dataset
    connector_id, other_id = uuid4().hex, uuid4().hex
    record = env["record_path"].with_suffix(".connectors.json")
    ids = [connector_id, other_id]
    record.write_text(json.dumps({"connectors": ids}))

    @contextmanager
    def scratch_db() -> Iterator[Session]:
        with Session(env["engine"]) as db:
            yield db

    monkeypatch.setattr(dataset_api_service, "db_connection", scratch_db)

    def check(expected: list[dict[str, str]], **changes: Any) -> None:
        if changes:
            updated = request_api(env, "PUT", path, credential=owner, payload=changes).json()
            assert updated["code"] == 0 and updated["data"]["connectors"] == expected
        response = request_api(env, "GET", path, credential=owner).json()
        assert response["code"] == 0 and response["data"]["connectors"] == expected
        with env["engine"].connect() as reader:
            actual = reader.execute(select(Connector2Kb.connector_id, Connector2Kb.auto_parse).where(Connector2Kb.kb_id == dataset)).all()
            assert actual == [(item["id"], item["auto_parse"]) for item in expected]

    try:
        with scratch_db() as db:
            for key, tenant in zip(ids, env["users"][:2], strict=True):
                db.add(Connector(id=key, tenant_id=tenant, name="Source", source="s3", input_type="poll", config={"private": "excluded"}))
            db.commit()
        check([])
        link = {"id": connector_id, "auto_parse": "0"}
        projected = [dict(link, name="Source", source="s3", status=dataset_api_service.TaskStatus.SCHEDULE.value)]
        # A scheduler failure must retire neither the existing values nor the
        # updated name, even after SQL has staged a binding and its first job.
        before = sql_state(env)
        schedule = ConnectorService.schedule_initial_tasks

        def fail_after_job(db: Session, connector: Connector, kb_id: str) -> None:
            schedule(db, connector, kb_id)
            raise RuntimeError("controlled schedule failure")

        with monkeypatch.context() as patch:
            patch.setattr(ConnectorService, "schedule_initial_tasks", staticmethod(fail_after_job))
            failed = request_api(env, "PUT", path, credential=owner, payload={"name": "rolled back", "description": "bad", "connectors": [link]})
            assert failed.status_code == 200 and failed.json()["code"] != 0
        assert sql_state(env) == before
        check([])
        with env["engine"].connect() as reader:
            assert reader.execute(select(SyncLogs.id).where(SyncLogs.connector_id == connector_id)).all() == []
        check(projected, connectors=[link])
        check(projected, description="saved")
        before = sql_state(env)
        response = request_api(env, "PUT", path, credential=owner, payload={"description": "bad", "connectors": [{"id": other_id}]}).json()
        assert response["code"] != 0 and sql_state(env) == before
        check(projected)
        check([], connectors=[])

        store, retriever = Mock(), Mock()
        monkeypatch.setattr(settings, "docStoreConn", store)
        monkeypatch.setattr(settings, "retriever", retriever)
        retriever.all_tags.return_value = [("old", 2)]
        tags = f"/datasets/{str(UUID(dataset)).upper()}/tags"
        body = {"from_tag": " old ", "to_tag": " new "}
        assert request_api(env, "GET", tags, credential=foreign).json()["code"] != 0
        assert request_api(env, "PUT", tags, credential=foreign, payload=body).json()["code"] != 0
        retriever.all_tags.assert_not_called()
        store.update.assert_not_called()
        assert request_api(env, "GET", tags, credential=admin).json()["data"] == [["old", 2]]
        retriever.all_tags.assert_called_once_with(env["users"][0], [dataset])
        store.update.return_value = True
        assert request_api(env, "PUT", tags, credential=admin, payload=body).json()["data"] == {"from": "old", "to": "new"}
        store.update.assert_called_once_with(
            {"tag_kwd": "old", "kb_id": [dataset]},
            {"remove": {"tag_kwd": "old"}, "add": {"tag_kwd": "new"}},
            f"multirag_{env['users'][0]}_Metadata scratch",
            dataset,
        )
        store.update.return_value = False
        assert request_api(env, "PUT", tags, credential=admin, payload=body).json()["code"] != 0
    finally:
        with env["engine"].begin() as db:
            for model in (SyncLogs, Connector2Kb):
                db.execute(delete(model).where(model.connector_id.in_(ids), model.kb_id == dataset))
            db.execute(delete(Connector).where(Connector.id.in_(ids)))
        with env["engine"].connect() as reader:
            for model in (SyncLogs, Connector2Kb):
                assert reader.scalar(select(model.id).where(model.connector_id.in_(ids))) is None
            assert reader.scalar(select(Connector.id).where(Connector.id.in_(ids))) is None
        record.write_text(json.dumps({"connectors": ids, "absent": True}))
