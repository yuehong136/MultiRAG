"""Shared dataset API fixture, caller helpers, and independent storage readback."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.apps.services import dataset_api_service
from api.db.db_models import DocumentMetadata, File, File2Document, Knowledgebase, TenantModel, UserCanvas
from api.db.services import document_ingest_service, knowledgebase_service
from tests.support.dataset_management_http import request_api, sql_state


@pytest.fixture
def contracts(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    env = management_api
    record_path = env["record_path"].with_suffix(".contracts.json")
    record: dict[str, Any] = {"datasets": env["datasets"], "files": [], "links": [], "models": [], "database": env["engine"].url.database}

    def save() -> None:
        record_path.write_text(json.dumps(record))

    def identifier() -> str:
        value = uuid4().hex
        env["datasets"].append(value)
        save()  # Before the production insert, including denied/failed creates.
        return value

    @contextmanager
    def db_connection() -> Iterator[Session]:
        with Session(env["engine"]) as db:
            yield db
            db.commit()

    monkeypatch.setattr(dataset_api_service, "db_connection", db_connection)
    monkeypatch.setattr(document_ingest_service, "db_connection", db_connection)
    monkeypatch.setattr(knowledgebase_service, "get_uuid", identifier)
    env["contract_record"] = record
    env["save_record"] = save
    save()
    try:
        yield env
    finally:
        with env["engine"].begin() as db:
            for model, ids in [(DocumentMetadata, env["documents"]), (File2Document, record["links"]), (File, record["files"]), (TenantModel, record["models"])]:
                db.execute(sa.delete(model).where(model.id.in_(ids)))
        with env["engine"].connect() as db:
            remaining = {
                model.__tablename__: db.scalar(sa.select(sa.func.count()).select_from(model).where(model.id.in_(ids)))
                for model, ids in [(DocumentMetadata, env["documents"]), (File2Document, record["links"]), (File, record["files"]), (TenantModel, record["models"])]
            }
        assert not any(remaining.values()), remaining
        record["remaining"] = remaining
        from core.utils.redis_conn import REDIS_CONN

        for key in record.get("redis", []):
            REDIS_CONN.REDIS.delete(key)
            assert not REDIS_CONN.REDIS.exists(key)
        record["redis_absent"] = True
        save()


def api(env: dict[str, Any], method: str, suffix: str, payload: Any = None, params: Any = None) -> dict[str, Any]:
    response = request_api(env, method, suffix, credential=env["keys"][0], payload=payload, params=params)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["code"] == 0, result
    return result


def create(env: dict[str, Any], **fields: Any) -> dict[str, Any]:
    fields.setdefault("name", "contract_" + uuid4().hex)
    return api(env, "POST", "/datasets", fields)["data"]


def stored(env: dict[str, Any], identifier: str) -> dict[str, Any]:
    return sql_state(env)[Knowledgebase.__tablename__][identifier]


@pytest.fixture
def existing_pipeline(contracts: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str, str]]:
    from tests.support.document_parser_update import definition

    env, key = contracts, uuid4().hex
    env["contract_record"]["canvases"] = [key]
    env["save_record"]()
    dsl = definition()
    dsl["components"]["Parser"]["obj"]["params"]["setups"]["pdf"] = {"parse_method": "plain_text", "output_format": "markdown", "remove_toc": False}
    try:
        with Session(env["engine"]) as db:
            db.add(UserCanvas(id=key, user_id=env["users"][0], title=key, canvas_category="dataflow_canvas", dsl={"dsl": dsl}))
            db.commit()
        dataset = create(env, permission="team", parse_type=2, pipeline_id=key)
        yield env, dataset["id"], key
        with Session(env["engine"]) as reader:
            assert reader.get_one(UserCanvas, key).dsl == {"dsl": dsl}
    finally:
        with env["engine"].begin() as db:
            db.execute(sa.delete(UserCanvas).where(UserCanvas.id == key))
        with env["engine"].connect() as reader:
            assert reader.scalar(sa.select(UserCanvas.id).where(UserCanvas.id == key)) is None
