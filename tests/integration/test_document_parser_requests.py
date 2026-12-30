"""Rejected and retired document parser requests leave every store unchanged."""

import sys
import time
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, Task
from api.db.services import document_ingest_service as ingest_service
from api.db.services import document_parser_service as parser_service
from api.db.services import document_status_service as status_service
from common import settings
from common.config_utils import CONFIGS
from common.doc_store.document_history import document_history
from core.utils.redis_conn import REDIS_CONN
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.document_parser_update import assert_full_read_only, assert_nonparser_physical_allowlist, full_readback, patch, save, snapshot
from tests.support.document_parser_update import bootstrapped_engine as bootstrapped_engine
from tests.support.document_parser_update import parser_api as parser_api
from tests.support.document_parser_update import parser_database as parser_database


def test_retired_parser_real_http_fullstores_zero_private_calls(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from urllib.parse import unquote, urlsplit

    from pymilvus import MilvusClient

    from api.db.db_models import APIToken
    from api.db.services.file_service import FileService

    env = parser_api
    env["tokens"]["owner_api"] = "parser-exit-" + uuid4().hex
    env["tokens"]["invalid_literal"] = "INVALID_"
    env["parser_record"]["manifest"]["oldparser_api_token"] = {"tenant_id": env["ids"]["owner"], "role": "owner_api"}
    save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        db.add(APIToken(tenant_id=env["ids"]["owner"], token=env["tokens"]["owner_api"], name="image-http"))
        db.commit()
    group, consumer = "oldparser-retirement", "oldparser-reader"
    env["parser_record"]["manifest"]["oldparser_stream_group"] = {"key": env["queue"], "group": group, "consumer": consumer}
    save(env["parser_record_path"], env["parser_record"])
    assert REDIS_CONN.queue_product(env["queue"], {"id": env["parser_record"]["manifest"]["tasks"][0], "doc_id": env["docs"]["a"], "preserved": True})
    REDIS_CONN.REDIS.xgroup_create(env["queue"], group, id="0")
    REDIS_CONN.REDIS.xreadgroup(group, consumer, {env["queue"]: ">"}, count=1)
    cfg = CONFIGS["milvus"]
    native = MilvusClient(uri=cfg["hosts"], user=cfg.get("username", ""), password=cfg.get("password", ""), db_name=cfg.get("db_name") or "default")
    try:
        for collection in env["collections"].values():
            if native.has_collection(collection):
                native.flush(collection, timeout=30)
    finally:
        native.close()
    valid = {"doc_id": env["docs"]["a"], "parser_id": "paper", "parser_config": {"chunk_token_num": 512}}
    cases: dict[str, list[tuple[str, str, str | None, dict[str, Any]]]] = {
        "credentials": [
            ("POST", "/v1/document/change_parser", role, {"json": {**valid, "doc_id": env["docs"]["foreign"] if role == "api" else env["docs"]["a"]}})
            for role in ["owner", "admin", "normal", "invite", "inactive", "outsider", "other", "owner_api", "api", "disabled", "expired", "malformed", "unknown", "invalid_literal", None]
        ],
        "bodies_and_paths": [
            ("POST", "/v1/document/change_parser", "owner", {"json": body})
            for body in [
                {},
                None,
                [],
                {"doc_id": uuid4().hex},
                {"doc_id": env["docs"]["foreign"]},
                {"doc_id": env["docs"]["a"], "pipeline_id": env["canvas"]},
                {"doc_id": env["docs"]["a"], "pipeline_id": ""},
                {"doc_id": None},
                {"doc_id": 1},
                {"parser_config": []},
                {"parser_config": None},
                {"doc_id": env["docs"]["a"], "extra": True},
            ]
        ]
        + [
            ("POST", path, "owner", {"json": valid, "params": {"doc_id": env["docs"]["foreign"], "owner": env["ids"]["other"]}})
            for path in ["/v1/document/change_parser/", "/v1/document/%63hange_parser", "/v1/document/change_parser/%25汉字"]
        ]
        + [("POST", "/v1/document/change_parser", "owner", {"data": raw, "headers": {"Content-Type": "application/json"}}) for raw in [b'{"invalid":', b"null", b'{"parser_config": {"score": NaN}}']],
        "methods": [(method, "/v1/document/change_parser", "owner", {"json": valid}) for method in ["GET", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]],
    }
    record: dict[str, Any] = {"groups": {}, "private_calls": [], "auth": "real JWT/API tokens; no principal override", "redirects": "disabled"}
    evidence = env["evidence"] / f"{env['ids']['kb']}.oldparser-retirement.json"
    save(evidence, record)
    for label, requests_in_group in cases.items():
        observation: dict[str, Any] = {"before": full_readback(env), "requests": []}
        record["groups"][label] = observation
        start = time.monotonic()

        def forbid(*args: Any, **kwargs: Any) -> Any:
            record["private_calls"].append("private parser/storage/queue")
            save(evidence, record)
            raise AssertionError("retired parser reached private service")

        def sql_guard(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
            record["private_calls"].append({"sql": statement})
            save(evidence, record)
            raise AssertionError("retired parser reached business SQL")

        with monkeypatch.context() as guard:
            for module in [parser_service, sys.modules["api.apps.restful_apis.document"]]:
                guard.setattr(module, "update_document_parser", forbid)
            for target, attributes in [
                (env["storage"], ["get", "get_bytes", "put", "rm"]),
                (settings.docStoreConn, ["search", "insert", "update", "delete"]),
                (REDIS_CONN, ["queue_product"]),
                (FileService, ["parse", "parse_docs", "upload_info", "upload_infos"]),
                (status_service, ["insert_source_chunks"]),
                (ingest_service, ["_operate"]),
            ]:
                for attr in attributes:
                    guard.setattr(target, attr, forbid)
            engines = [env["engine"], env["async_engine"].sync_engine]
            for engine in engines:
                sa.event.listen(engine, "before_cursor_execute", sql_guard)
            try:
                for method, path, role, payload in requests_in_group:
                    params = dict(payload)
                    headers = params.pop("headers", {})
                    if role:
                        headers["Authorization"] = "Bearer " + env["tokens"][role]
                    response = requests.request(method, env["base"] + path, headers=headers, timeout=30, allow_redirects=False, **params)
                    actual_path = unquote(urlsplit(response.request.url).path)
                    item = {
                        "method": method,
                        "path": path,
                        "actual_path": actual_path,
                        "url": response.request.url,
                        "role": role,
                        "request_payload": payload,
                        "status": response.status_code,
                        "headers": dict(response.headers),
                        "raw": response.content,
                    }
                    observation["requests"].append(item)
                    save(evidence, record)
                    assert response.status_code == 404 and "location" not in response.headers and response.headers["content-type"] == "application/json"
                    if method == "HEAD":
                        assert response.content == b""
                    else:
                        assert response.json() == {"code": 404, "message": "Not Found: " + actual_path, "data": None, "error": "Not Found"}
                if label == "methods":
                    response = requests.options(
                        env["base"] + "/v1/document/change_parser", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"}, timeout=30, allow_redirects=False
                    )
                    observation["cors_preflight"] = {
                        "status": response.status_code,
                        "headers": dict(response.headers),
                        "raw": response.content,
                        "classification": "existing CORS middleware; not counted as route404",
                    }
                    assert response.status_code in {200, 400} and "access-control-allow-methods" in response.headers
            finally:
                for engine in engines:
                    sa.event.remove(engine, "before_cursor_execute", sql_guard)
        observation["after"] = full_readback(env)
        observation["elapsed"] = time.monotonic() - start
        save(evidence, record)
        assert_full_read_only(observation["before"], observation["after"], observation["elapsed"])
        observation["unchanged_except_exact_bounded_relative_age"] = True
        save(evidence, record)
    assert not record["private_calls"]
    record["verified_requests"] = sum(len(item["requests"]) for item in record["groups"].values())
    paths = requests.get(env["base"] + "/openapi.json", timeout=30, allow_redirects=False).json()
    record["openapi"] = paths
    assert "/v1/document/change_parser" not in paths["paths"]
    assert "ChangeParserRequest" not in paths["components"]["schemas"] and "LegacyDocumentParserPatch" not in paths["components"]["schemas"]
    for payload in [{}, {"chunk_method": "naive"}, {"parser_config": {}}, {"parser_config": {"raptor": {"use_raptor": False}}}]:
        before = full_readback(env)
        data = patch(env, payload)["data"]
        after = full_readback(env)
        assert data["run"] == "DONE" and data["enabled"] is False and data["chunk_count"] == 2
        assert_nonparser_physical_allowlist(env, before, after, payload)
        for name in ["index", "objects", "native_objects", "queue", "redis", "image_reservations"]:
            assert before[name] == after[name]
    save(evidence, record)


@pytest.mark.parametrize(
    "role,status", [(None, 401), ("normal", 403), ("invite", 403), ("inactive", 404), ("outsider", 404), ("disabled", 401), ("expired", 401), ("malformed", 401), ("unknown", 401)]
)
def test_real_http_authorization_and_no_effects(parser_api: dict[str, Any], role: str | None, status: int) -> None:
    before = snapshot(parser_api)
    patch(parser_api, {"pipeline_id": parser_api["canvas"], "name": "invalid-mixed.txt", "enabled": True}, role=role, status=status)
    assert snapshot(parser_api) == before


def test_retired_tag_requires_explicit_authorized_document_switch(parser_api: dict[str, Any]) -> None:
    env = parser_api
    with env["engine"].begin() as conn:
        conn.execute(sa.update(Document).where(Document.id == env["docs"]["a"]).values(parser_id="tag"))
    before = snapshot(env)
    patch(env, {"chunk_method": "tag"}, status=400)
    patch(env, {"chunk_method": "book"}, role="outsider", status=404)
    assert snapshot(env) == before
    kept = patch(env, {"meta_fields": {"source": "legacy"}})["data"]
    assert kept["chunk_method"] == "tag" and kept["chunk_count"] == 2
    after = snapshot(env)
    assert after["objects"] == before["objects"] and after["queue"] == before["queue"]
    assert after["sql"][Task.__tablename__] == before["sql"][Task.__tablename__]
    saved = patch(env, {"chunk_method": "book"})["data"]
    assert saved["chunk_method"] == "book" and saved["chunk_count"] == 0 and saved["state"] == "UNSTART"
    with Session(env["engine"]) as db:
        assert db.get_one(Document, env["docs"]["a"]).parser_id == "book"
    assert not document_history(settings.docStoreConn, env["collections"]["kb"], env["ids"]["kb"], env["docs"]["a"])


def test_general_alias_does_not_reset_existing_naive_generation(parser_api: dict[str, Any]) -> None:
    before = snapshot(parser_api)
    result = patch(parser_api, {"chunk_method": "general"})["data"]
    assert result["chunk_method"] == "naive" and result["state"] == "DONE" and result["chunk_count"] == 2
    after = snapshot(parser_api)
    for key in ("index", "objects", "queue"):
        assert after[key] == before[key]
    for model in (Knowledgebase, Task):
        assert after["sql"][model.__tablename__] == before["sql"][model.__tablename__]


@pytest.mark.parametrize(
    "payload,status",
    [
        ({"pipeline_id": None}, 422),
        ({"chunk_method": "knowledge_graph"}, 400),
        ({"pipeline_id": "INVALID"}, 400),
        ({"pipeline_id": "a" * 32, "chunk_method": "paper"}, 400),
        ({"parser_config": {"ext": {}}}, 422),
        ({"parser_config": {"raptor": {"clustering_threshold": 0, "threshold": 0.3}}}, 422),
        ({"parser_config": {"raptor": {"clustering_ratio": False}}}, 422),
        ({"parser_config": {"raptor": {"max_token": 511}}}, 400),
        ({"parser_config": {"chunk_token_num": "512"}}, 422),
        ({"parser_config": {"chunk_token_num": 8193}}, 400),
        ({"parser_config": {"pages": [[3, 2]]}}, 400),
        ({"chunk_count": 123}, 400),
        ({"meta_fields": {"nested": {"key": "secret"}}}, 422),
    ],
)
def test_real_http_invalid_mixed_request_zero_writes(parser_api: dict[str, Any], payload: dict[str, Any], status: int) -> None:
    before = snapshot(parser_api)
    patch(parser_api, {"name": "new.txt", "enabled": True, "meta_fields": {"a": 1}, **payload}, status=status)
    assert snapshot(parser_api) == before


def test_actual_api_key_jwt_disable_sdk_and_missing_paths(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.db_models import APIToken, User

    env = parser_api
    assert patch(env, {"parser_config": {}}, role="api", key="foreign", dataset=env["ids"]["foreign"])["data"]["enabled"] is True
    before = snapshot(env)
    with monkeypatch.context() as disabled:
        disabled.setenv("DISABLE_SDK", "1")
        patch(env, {}, role="api", key="foreign", dataset=env["ids"]["foreign"], status=401)
        assert snapshot(env) == before
        assert patch(env, {}, role="owner")["code"] == 0
    with Session(env["engine"]) as db:
        db.execute(sa.update(User).where(User.id == env["ids"]["owner"]).values(access_token="INVALID_controlled"))
        db.add(APIToken(tenant_id=env["ids"]["other"], token=env["tokens"]["owner"], name="image-http"))
        db.commit()
    before = snapshot(env)
    patch(env, {}, role="owner", status=401)
    assert snapshot(env) == before
    patch(env, {}, role="admin", dataset=env["ids"]["foreign"], status=404)
    patch(env, {}, role="api", key="foreign", dataset=uuid4().hex, status=404)
    assert snapshot(env) == before
