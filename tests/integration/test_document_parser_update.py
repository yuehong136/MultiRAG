"""Owned listener and complete PostgreSQL/Milvus/MinIO/Redis PATCH readbacks."""

import asyncio
import copy
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import numpy as np
import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.apps.services import dataset_api_service
from api.db.db_models import Document, DocumentMetadata, File, File2Document, Knowledgebase, Task, UserCanvas, UserTenant
from api.db.services import document_image_lock as image_lock
from api.db.services import document_ingest_service as ingest_service
from api.db.services import document_parser_service as parser_service
from api.db.services import document_status_service as status_service
from api.db.services import document_task_service as task_service
from api.db.services.document_ingest_recovery import recovery_key
from api.db.services.llm_service import LLMBundle
from common import resources, settings
from common.config_utils import CONFIGS
from common.doc_store.document_history import document_history
from core.utils.redis_conn import REDIS_CONN
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.document_parser_update import assert_durable_journal, assert_full_read_only, assert_nonparser_physical_allowlist, full_readback, patch, save, snapshot
from tests.support.document_parser_update import bootstrapped_engine as bootstrapped_engine
from tests.support.document_parser_update import parser_api as parser_api
from tests.support.document_parser_update import parser_database as parser_database
from tests.support.smoke import smoke_command


def _seed_legacy_metadata(env: dict[str, Any]) -> dict[str, Any]:
    with Session(env["engine"]) as db:
        doc = db.get(Document, env["docs"]["a"])
        assert doc is not None
        doc.parser_config = {
            **doc.parser_config,
            "metadata": [
                {"key": "a", "type": "number", "examples": ["2024", "2025.5"], "restrict_values": True, "description": "Year"},
                {"key": "b", "type": "string", "description": "Original b", "enum": ["one", "two"]},
            ],
            "built_in_metadata": [{"key": "filename"}],
        }
        db.commit()
    return _read_metadata_document(env)


def _read_metadata_document(env: dict[str, Any]) -> dict[str, Any]:
    response = requests.get(
        env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents",
        params={"id": env["docs"]["a"]},
        headers={"Authorization": "Bearer " + env["tokens"]["owner"]},
        timeout=30,
    )
    assert response.status_code == 200 and response.json()["code"] == 0
    documents = response.json()["data"]["docs"]
    assert len(documents) == 1
    return documents[0]


def test_metadata_legacy_schema_patch_merges_latest_locked_snapshot(parser_api: dict[str, Any]) -> None:
    env = parser_api
    initial = _seed_legacy_metadata(env)
    assert set(initial["parser_config"]["metadata"]["properties"]) == {"a", "b"}
    assert initial["parser_config"]["metadata"]["properties"]["a"]["enum"] == [2024, 2025.5]
    # Both editors first read the historical array as Schema. The second edit
    # arrives after b commits; its raw partial patch must use the latest b.
    patch(env, {"parser_config": {"metadata": {"properties": {"b": {"description": "Edited b"}}}}})
    result = patch(env, {"parser_config": {"metadata": {"properties": {"a": {"description": "Edited a"}}}}})["data"]
    listed = _read_metadata_document(env)
    with Session(env["engine"]) as db:
        stored = db.get(Document, env["docs"]["a"]).parser_config
        assert result["parser_config"] == listed["parser_config"] == stored
        assert stored["metadata"]["properties"] == {
            "a": {"type": "number", "description": "Edited a", "enum": [2024, 2025.5]},
            "b": {"type": "string", "description": "Edited b", "enum": ["one", "two"]},
        }
        assert stored["built_in_metadata"] == [{"key": "filename"}] and stored["unknown"] == [0]
    for payload in [{"parser_config": {}}, {"parser_config": {"metadata": {}}}, {"parser_config": {"metadata": {"properties": {}}}}]:
        assert patch(env, payload)["data"]["parser_config"] == stored
    replacement = {"type": "object", "properties": {"a": {"type": "number", "enum": [1, 2.5]}}}
    response = requests.put(
        env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents/{env['docs']['a']}/metadata/config",
        json={"metadata": replacement},
        headers={"Authorization": "Bearer " + env["tokens"]["owner"]},
        timeout=30,
    )
    assert response.status_code == 200 and response.json()["code"] == 0
    assert _read_metadata_document(env)["parser_config"]["metadata"] == replacement
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).parser_config["metadata"] == replacement
    assert patch(env, {"parser_config": {"metadata": [{"key": "b", "type": "string"}]}})["data"]["parser_config"]["metadata"] == [{"key": "b", "type": "string"}]
    assert set(_read_metadata_document(env)["parser_config"]["metadata"]["properties"]) == {"b"}
    cleared = patch(env, {"parser_config": {"metadata": []}})["data"]["parser_config"]
    assert cleared["metadata"] == [] and cleared["built_in_metadata"] == [{"key": "filename"}]
    assert _read_metadata_document(env)["parser_config"] == cleared
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).parser_config == cleared


def test_metadata_overlapping_edit_conflict_then_raw_patch_retry_preserves_both(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    env = parser_api
    _seed_legacy_metadata(env)
    entered, selected, release = threading.Event(), threading.Event(), threading.Event()
    original_set = ingest_service._set_document
    original_preflight = parser_service.preflight_document_update

    def hold(db: Session, doc: Document, kb: Knowledgebase, values: dict[str, Any]) -> None:
        if doc.id == env["docs"]["a"] and values.get("parser_config", {}).get("metadata", {}).get("properties", {}).get("a", {}).get("description") == "Concurrent a":
            entered.set()
            assert release.wait(20)
        original_set(db, doc, kb, values)

    def preflight(*args: Any, **kwargs: Any) -> Any:
        selection = original_preflight(*args, **kwargs)
        if args[4].model_dump(exclude_unset=True).get("parser_config", {}).get("metadata", {}).get("properties", {}).get("b", {}).get("description") == "Concurrent b":
            selected.set()
        return selection

    first_patch = {"parser_config": {"metadata": {"properties": {"a": {"description": "Concurrent a"}}}}}
    second_patch = {"parser_config": {"metadata": {"properties": {"b": {"description": "Concurrent b"}}}}}
    with monkeypatch.context() as scope:
        scope.setattr(ingest_service, "_set_document", hold)
        scope.setattr(parser_service, "preflight_document_update", preflight)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(patch, env, first_patch)
            assert entered.wait(10)
            second = pool.submit(patch, env, second_patch, status=409)
            try:
                assert selected.wait(10)
            finally:
                release.set()
            assert first.result(20)["code"] == 0
            conflict = second.result(20)
            assert conflict["code"] == "DOCUMENT_UPDATE_CONFLICT" and conflict["retcode"] == 102 and conflict["data"] == {"outcome": "unchanged"}
    assert _read_metadata_document(env)["parser_config"]["metadata"]["properties"]["b"]["description"] == "Original b"
    retried = patch(env, second_patch)["data"]["parser_config"]
    assert retried["metadata"]["properties"]["a"]["description"] == "Concurrent a"
    assert retried["metadata"]["properties"]["b"]["description"] == "Concurrent b"
    assert retried["metadata"]["properties"]["a"]["enum"] == [2024, 2025.5]
    assert _read_metadata_document(env)["parser_config"] == retried
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).parser_config == retried


def _put_metadata(env: dict[str, Any], metadata: Any) -> dict[str, Any]:
    response = requests.put(
        env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents/{env['docs']['a']}/metadata/config",
        json={"metadata": metadata},
        headers={"Authorization": "Bearer " + env["tokens"]["owner"]},
        timeout=30,
    )
    body = response.json()
    env["parser_record"]["events"].append({"method": "PUT", "payload": metadata, "status": response.status_code, "body": body})
    save(env["parser_record_path"], env["parser_record"])
    assert response.status_code == 200 and body["code"] == 0, body
    return body


def test_metadata_accepted_extensions_survive_put_get_partial_patch_and_sql(parser_api: dict[str, Any]) -> None:
    env = parser_api
    fields = [{"key": "a", "type": "number", "enum": ["1", "2"], "minimum": 1, "future": {"keep": True}}, {"key": "b", "type": "string"}]
    _put_metadata(env, fields)
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).parser_config["metadata"] == fields
    expected = {"description": "", "type": "number", "enum": [1, 2], "minimum": 1, "future": {"keep": True}}
    assert _read_metadata_document(env)["parser_config"]["metadata"]["properties"]["a"] == expected
    patch(env, {"parser_config": {"metadata": {"properties": {"b": {"description": "Changed b"}}}}})
    listed = _read_metadata_document(env)["parser_config"]
    with Session(env["engine"]) as db:
        stored = db.get(Document, env["docs"]["a"]).parser_config
        assert listed == stored
        assert stored["metadata"]["properties"]["a"] == expected
        assert stored["metadata"]["properties"]["b"]["description"] == "Changed b"
    # Complete PUT removes omitted properties; [] is still an explicit clear.
    replacement = {"type": "object", "properties": {"b": {"type": "string"}}}
    for value in [replacement, []]:
        _put_metadata(env, value)
        with Session(env["engine"]) as db:
            actual = db.get(Document, env["docs"]["a"]).parser_config
            assert actual == {**stored, "metadata": value}
        assert _read_metadata_document(env)["parser_config"]["metadata"] == value


@pytest.mark.parametrize("items", [False, True])
def test_metadata_put_boolean_item_schema_stays_readable_in_whole_and_filtered_lists(parser_api: dict[str, Any], items: bool) -> None:
    env = parser_api
    for values in [None, ["one"]]:
        fields: list[dict[str, Any]] = [{"key": "values", "type": "list", "items": items}, {"key": "b", "type": "string"}]
        if values is not None:
            fields[0]["enum"] = values
        _put_metadata(env, fields)
        expected = {"type": "string", "enum": values} if items and values else items
        with Session(env["engine"]) as db:
            assert db.get(Document, env["docs"]["a"]).parser_config["metadata"] == fields
        listed = _read_metadata_document(env)
        assert listed["parser_config"]["metadata"]["properties"]["values"]["items"] == expected
        for params in [{}, {"keywords": "a.txt"}]:
            response = requests.get(
                env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents",
                params=params,
                headers={"Authorization": "Bearer " + env["tokens"]["owner"]},
                timeout=30,
            )
            body = response.json()
            env["parser_record"]["events"].append({"method": "GET", "params": params, "status": response.status_code, "body": body})
            save(env["parser_record_path"], env["parser_record"])
            assert response.status_code == 200 and body["code"] == 0, body
            docs = {doc["id"]: doc for doc in body["data"]["docs"]}
            assert env["docs"]["a"] in docs
            assert docs[env["docs"]["a"]]["parser_config"]["metadata"]["properties"]["values"]["items"] == expected
        saved = patch(env, {"parser_config": {"metadata": {"properties": {"b": {"description": "Changed b"}}}}})["data"]["parser_config"]
        assert saved["metadata"]["properties"]["values"]["items"] == expected
        assert _read_metadata_document(env)["parser_config"] == saved
        with Session(env["engine"]) as db:
            assert db.get(Document, env["docs"]["a"]).parser_config == saved


def test_metadata_put_unsupported_item_shape_rejected_without_poisoning_list(parser_api: dict[str, Any]) -> None:
    env = parser_api
    before = _read_metadata_document(env)["parser_config"]
    for items in [None, "string", 0, 1.5, []]:
        response = requests.put(
            env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents/{env['docs']['a']}/metadata/config",
            json={"metadata": [{"key": "values", "type": "list", "items": items}]},
            headers={"Authorization": "Bearer " + env["tokens"]["owner"]},
            timeout=30,
        )
        body = response.json()
        env["parser_record"]["events"].append({"method": "PUT", "invalid_items": items, "status": response.status_code, "body": body})
        save(env["parser_record_path"], env["parser_record"])
        assert response.status_code == 422, body
        with Session(env["engine"]) as db:
            assert db.get(Document, env["docs"]["a"]).parser_config == before
        assert _read_metadata_document(env)["parser_config"] == before


def _wait_metadata_writer_lock(env: dict[str, Any]) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with env["engine"].connect() as db:
            # pg_stat_activity can truncate a wide ORM SELECT before its
            # trailing FOR UPDATE. Confirm real blocking PIDs on this table.
            blocked = (
                db.execute(
                    sa.text(
                        "SELECT pid, wait_event, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND cardinality(pg_blocking_pids(pid)) > 0 AND query ILIKE '%t_ai_documents%'"
                    )
                )
                .mappings()
                .all()
            )
        if blocked:
            env["parser_record"]["events"].append({"postgresql_blocked_writers": [dict(row) for row in blocked]})
            return
        time.sleep(0.02)
    raise AssertionError("Concurrent writer never waited on the PostgreSQL document row lock")


@pytest.mark.parametrize("first_writer", ["patch", "put"])
def test_metadata_put_and_parser_patch_serialize_without_lost_fields(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, first_writer: str) -> None:
    from concurrent.futures import ThreadPoolExecutor

    env = parser_api
    with Session(env["engine"]) as db:
        doc = db.get(Document, env["docs"]["a"])
        doc.parser_config = {**doc.parser_config, "auto_questions": 0}
        db.commit()
    original_config = _read_metadata_document(env)["parser_config"]
    entered, second_selected, release = threading.Event(), threading.Event(), threading.Event()
    original_scalar = AsyncSession.scalar
    original_set = ingest_service._set_document
    original_preflight = parser_service.preflight_document_update
    cached: list[Document] = []

    async def hold_put(db: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(statement, "_for_update_arg", None) is None or statement.column_descriptions[0].get("entity") is not Document:
            return await original_scalar(db, statement, *args, **kwargs)
        if first_writer == "patch":
            # Force a stale identity-map entry before the locked SELECT. The
            # writer must compose from the refreshed row after PATCH commits.
            old = await db.get(Document, env["docs"]["a"])
            assert old is not None and old.parser_config["auto_questions"] == 0
            cached.append(old)
            second_selected.set()
        doc = await original_scalar(db, statement, *args, **kwargs)
        if first_writer == "put":
            entered.set()
            assert await asyncio.to_thread(release.wait, 20)
        return doc

    def hold_patch(db: Session, doc: Document, kb: Knowledgebase, values: dict[str, Any]) -> None:
        if first_writer == "patch" and doc.id == env["docs"]["a"] and values.get("parser_config", {}).get("auto_questions") == 2:
            entered.set()
            assert release.wait(20)
        original_set(db, doc, kb, values)

    def preflight(*args: Any, **kwargs: Any) -> Any:
        selection = original_preflight(*args, **kwargs)
        if first_writer == "put" and args[2] == env["docs"]["a"]:
            second_selected.set()
        return selection

    replacement = {"type": "object", "properties": {"author": {"type": "string"}}}
    patch_body = {"parser_config": {"auto_questions": 2}}
    with monkeypatch.context() as scope:
        scope.setattr(AsyncSession, "scalar", hold_put)
        scope.setattr(ingest_service, "_set_document", hold_patch)
        scope.setattr(parser_service, "preflight_document_update", preflight)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(patch, env, patch_body) if first_writer == "patch" else pool.submit(_put_metadata, env, replacement)
            try:
                assert entered.wait(10)
                second = pool.submit(_put_metadata, env, replacement) if first_writer == "patch" else pool.submit(patch, env, patch_body, status=409)
                assert second_selected.wait(10)
                _wait_metadata_writer_lock(env)
                assert not second.done()
            finally:
                release.set()
            assert first.result(30)["code"] == 0
            second_body = second.result(30)
            if first_writer == "put":
                assert second_body["code"] == "DOCUMENT_UPDATE_CONFLICT"
                assert second_body["data"] == {"outcome": "unchanged"}
            else:
                assert second_body["code"] == 0
                assert cached and cached[0].parser_config["auto_questions"] == 2
    if first_writer == "put":
        # Existing PATCH conflict semantics remain; retry the same raw patch.
        assert patch(env, patch_body)["code"] == 0
    expected_config = {**original_config, "auto_questions": 2, "metadata": replacement}
    assert _read_metadata_document(env)["parser_config"] == expected_config
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).parser_config == expected_config


@pytest.mark.parametrize("role,key,status", [("normal", "a", 403), ("outsider", "a", 404), ("owner", "foreign", 404)])
def test_metadata_schema_patch_still_requires_document_ownership(parser_api: dict[str, Any], role: str, key: str, status: int) -> None:
    env = parser_api
    _seed_legacy_metadata(env)
    before = snapshot(env)
    result = patch(env, {"parser_config": {"metadata": {"properties": {"a": {"description": "Unauthorized"}}}}}, role=role, key=key, status=status)
    assert result["code"] == ("DOCUMENT_UPDATE_FORBIDDEN" if status == 403 else "DOCUMENT_UPDATE_UNAVAILABLE")
    assert result["retcode"] == (109 if status == 403 else 102) and result["data"] == {"outcome": "unchanged"}
    assert snapshot(env) == before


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


def test_partial_raptor_patch_preserves_siblings_and_explicit_zero(parser_api: dict[str, Any]) -> None:
    expected = {"use_raptor": False, "future": None}
    for changes in ({"clustering_threshold": 0.0, "clustering_ratio": 1.0}, {"max_token": 1024}, {"clustering_ratio": 0.0}):
        expected.update(changes)
        saved = patch(parser_api, {"parser_config": {"raptor": changes}})["data"]
        assert saved["parser_config"]["raptor"] == expected
        rows = snapshot(parser_api)["sql"][Document.__tablename__]
        row = next(row for row in rows if row["id"] == parser_api["docs"]["a"])
        assert row["parser_config"]["raptor"] == expected


def test_real_http_save_same_config_and_reset_exact_images(parser_api: dict[str, Any]) -> None:
    env = parser_api
    original = snapshot(env)
    for payload in [{}, {"chunk_method": "naive"}, {"parser_config": {}}, {"parser_config": {"chunk_token_num": 8192, "raptor": {"use_raptor": False}}}]:
        data = patch(env, payload)["data"]
        assert data["state"] == data["run"] == "DONE" and data["enabled"] is False
        assert data["pipeline_id"] is None
        assert data["parser_config"]["unknown"] == [0] and data["parser_config"]["raptor"]["future"] is None
        current = snapshot(env)
        assert current["index"] == original["index"] and current["objects"] == original["objects"] and current["queue"] == original["queue"]
        assert current["sql"][Task.__tablename__] == original["sql"][Task.__tablename__]
    for enabled in (True, False):
        data = patch(env, {"parser_config": {"raptor": {"do_raptor": enabled}}})["data"]
        cfg = data["parser_config"]["raptor"]
        assert cfg["do_raptor"] is enabled and cfg["use_raptor"] is False and cfg["future"] is None
    data = patch(env, {"pipeline_id": env["canvas"]})["data"]
    assert data["pipeline_id"] == env["canvas"] and data["chunk_method"] == "naive"
    assert data["state"] == data["run"] == "UNSTART" and data["enabled"] is False and data["chunk_count"] == data["token_count"] == 0
    current = snapshot(env)
    assert not document_history(settings.docStoreConn, env["collections"]["kb"], env["ids"]["kb"], env["docs"]["a"])
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") is None
    for namespace, key in [(env["ids"]["kb"], "a.txt"), (env["ids"]["kb"], "shared.png"), (env["ids"]["foreign"], "foreign.png")]:
        assert env["storage"].get_bytes(namespace, key) is not None
    assert current["index"]["foreign"] == original["index"]["foreign"] and current["queue"] is None
    assert all(row["doc_id"] != env["docs"]["a"] for row in current["sql"][Task.__tablename__])
    for payload in [
        {"pipeline_id": env["canvas"], "parser_config": {"delimiter": ";"}},
        {"parser_config": {"metadata": {"properties": {"year": {"type": "integer"}}}}},
        {"name": "renamed.txt", "meta_fields": {"score": 0}},
    ]:
        assert patch(env, payload)["data"]["pipeline_id"] == env["canvas"]
    assert patch(env, {"pipeline_id": ""})["data"]["pipeline_id"] == ""
    assert patch(env, {"chunk_method": "paper"})["data"]["chunk_method"] == "paper"
    smoke = subprocess.run(smoke_command(), env={**os.environ, "SMOKE_BASE_URL": env["base"]}, capture_output=True, text=True, timeout=60)
    env["parser_record_path"].with_suffix(".smoke.log").write_text(smoke.stdout + smoke.stderr + f"\nexit={smoke.returncode}\n")
    assert smoke.returncode == 0


def test_parser_model_only_update_retains_configuration_results_and_dataset_model(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = parser_api

    @contextmanager
    def scratch_connection() -> Iterator[Session]:
        with Session(env["engine"]) as db:
            yield db
            db.commit()

    monkeypatch.setattr(dataset_api_service, "db_connection", scratch_connection)
    with env["engine"].begin() as db:
        db.execute(
            sa.update(Knowledgebase).where(Knowledgebase.id == env["ids"]["kb"]).values(parser_config={"llm_id": "glm-5-turbo@ZHIPU-AI", "raptor": {"use_raptor": True}, "future": {"keep": False}})
        )
    before = snapshot(env)
    path = env["base"] + f"/api/v1/datasets/{env['ids']['kb']}"
    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    # Synthetic references check HTTP/storage semantics, not provider calls.
    response = requests.put(path, headers=headers, json={"parser_config": {"llm_id": "54"}}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    expected_kb = {"llm_id": "54", "raptor": {"use_raptor": True}, "future": {"keep": False}}
    assert response.json()["data"]["parser_config"] == expected_kb
    readback = requests.get(path, headers=headers, timeout=30)
    assert readback.status_code == 200 and readback.json()["data"]["parser_config"] == expected_kb
    dataset_changed = snapshot(env)
    assert dataset_changed["sql"][Document.__tablename__] == before["sql"][Document.__tablename__]
    assert next(row["parser_config"] for row in dataset_changed["sql"][Knowledgebase.__tablename__] if row["id"] == env["ids"]["kb"]) == expected_kb
    original = next(row["parser_config"] for row in before["sql"][Document.__tablename__] if row["id"] == env["docs"]["a"])
    result = patch(env, {"parser_config": {"llm_id": "55"}})["data"]
    expected = {**original, "llm_id": "55"}
    assert result["parser_config"] == expected
    assert result["state"] == "DONE" and result["chunk_count"] == 2
    current = snapshot(env)
    assert next(row["parser_config"] for row in current["sql"][Document.__tablename__] if row["id"] == env["docs"]["a"]) == expected
    assert current["sql"][Knowledgebase.__tablename__] == dataset_changed["sql"][Knowledgebase.__tablename__]
    assert current["sql"][Task.__tablename__] == before["sql"][Task.__tablename__]
    for field in ["index", "objects", "queue"]:
        assert current[field] == before[field], field
    # The PATCH helper also verifies the canonical GET through independent HTTP.
    assert patch(env, {"parser_config": {"llm_id": "55"}})["data"]["parser_config"] == expected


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


def test_pipeline_switch_uses_only_selected_node_parameters(parser_api: dict[str, Any]) -> None:
    env = parser_api
    original, replacement = env["canvas"], uuid4().hex
    env["parser_record"]["manifest"]["canvas"].append(replacement)
    save(env["parser_record_path"], env["parser_record"])
    doc_id = env["docs"]["a"]
    old = {"Parser": {"text&code": {"suffix": ["txt"], "output_format": "json"}}, "TokenChunker": {"chunk_token_size": 64}}
    current = {"Parser": {"text&code": {"suffix": ["txt"], "output_format": "text"}}, "TokenChunker": {"chunk_token_size": 128}}
    with Session(env["engine"]) as db:
        graph = db.get_one(UserCanvas, original)
        db.add(UserCanvas(id=replacement, user_id=graph.user_id, title="Second dataflow", canvas_category="dataflow_canvas", permission="team", dsl=copy.deepcopy(graph.dsl)))
        kb = db.get_one(Knowledgebase, env["ids"]["kb"])
        kb.pipeline_id, kb.parser_config = original, {**current, "llm_id": "dataset", "chunk_token_num": 256, "dataset_only": {}}
        doc = db.get_one(Document, doc_id)
        retained = {**doc.parser_config, "table_column_overrides": {"table_column_mode": "manual", "table_column_roles": {"title": "both"}}, "OldOnly:1": {"enabled": True}}
        doc.pipeline_id, doc.parser_config = original, {**retained, **old}
        db.commit()

    assert patch(env, {"pipeline_id": original})["data"]["parser_config"] == {**retained, **old}
    before = snapshot(env)
    assert patch(env, {"pipeline_id": replacement, "parser_config": {**old, "File": {"name": "foreign"}}}, status=422)["code"] == "DOCUMENT_UPDATE_VALIDATION"
    for invalid in [{"missing": {"enabled": True}}, {"Parser": {"setups": {"outputs": {}}}}, {"TokenChunker": {"chunk_token_size": 0}}]:
        assert patch(env, {"pipeline_id": replacement, "parser_config": invalid}, status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
    assert snapshot(env) == before
    switched = patch(env, {"pipeline_id": replacement, "parser_config": {"chunk_token_num": 768}})["data"]
    expected = {**retained, "chunk_token_num": 768}
    assert switched["parser_config"] == _read_metadata_document(env)["parser_config"] == expected
    with Session(env["engine"]) as db:
        doc = db.get_one(Document, doc_id)
        assert doc.pipeline_id == replacement and doc.parser_config == expected
        # Losing access to the old pipeline must not prevent switching to a permitted one.
        db.get_one(UserCanvas, replacement).user_id = env["ids"]["other"]
        db.commit()
    assert patch(env, {"pipeline_id": replacement}, status=404)["code"] == "DOCUMENT_UPDATE_UNAVAILABLE"
    restored = patch(env, {"pipeline_id": original, "parser_config": {"delimiter": "|"}})["data"]
    expected = {**expected, **current, "delimiter": "|"}
    assert restored["parser_config"] == _read_metadata_document(env)["parser_config"] == expected
    updated = patch(env, {"parser_config": {"TokenChunker": {"chunk_token_size": 64, "children_delimiters": []}, "Parser": {"text&code": {"output_format": "json"}}, "raptor": {"do_raptor": False}}})[
        "data"
    ]
    expected.update({"TokenChunker": {"chunk_token_size": 64, "children_delimiters": []}, "Parser": old["Parser"], "raptor": {**expected["raptor"], "do_raptor": False}})
    assert updated["parser_config"] == _read_metadata_document(env)["parser_config"] == expected
    with Session(env["engine"]) as db:
        doc = db.get_one(Document, doc_id)
        assert doc.pipeline_id == original and doc.parser_config == expected
        assert db.get_one(Knowledgebase, env["ids"]["kb"]).parser_config["llm_id"] == "dataset"


def test_pipeline_switch_rejects_invalid_default_node_snapshot(parser_api: dict[str, Any]) -> None:
    env = parser_api
    for invalid in [{"File": {"name": "other.txt"}}, {"Parser": []}, {"TokenChunker": {"outputs": {}}}]:
        with Session(env["engine"]) as db:
            kb = db.get_one(Knowledgebase, env["ids"]["kb"])
            kb.pipeline_id, kb.parser_config = env["canvas"], invalid
            db.get_one(Document, env["docs"]["a"]).pipeline_id = ""
            db.commit()
        before = snapshot(env)
        assert patch(env, {"pipeline_id": env["canvas"]}, status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
        assert snapshot(env) == before


def test_pipeline_switch_rejects_ambiguous_global_settings(parser_api: dict[str, Any]) -> None:
    env = parser_api
    with Session(env["engine"]) as db:
        canvas = db.get_one(UserCanvas, env["canvas"])
        dsl = copy.deepcopy(canvas.dsl)
        nodes = dsl["components"]
        nodes["metadata"] = nodes.pop("Parser")
        nodes["File"]["downstream"] = nodes["TokenChunker"]["upstream"] = ["metadata"]
        canvas.dsl = dsl
        db.commit()
    before = snapshot(env)
    payload = {"pipeline_id": env["canvas"], "parser_config": {"metadata": {"type": "object", "properties": {}}}}
    assert patch(env, payload, status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
    assert snapshot(env) == before


def test_non_parser_patches_preserve_pipeline_and_history_until_explicit_switch(parser_api: dict[str, Any]) -> None:
    env = parser_api
    doc_id = env["docs"]["a"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(Document).where(Document.id == doc_id).values(pipeline_id=env["canvas"]))
        db.commit()
    before = snapshot(env)
    for payload in [{"name": "published.txt"}, {"meta_fields": {"score": 0}}, {"enabled": True}]:
        data = patch(env, payload)["data"]
        assert data["pipeline_id"] == env["canvas"] and data["chunk_count"] == 2 and data["state"] == "DONE"
        with Session(env["engine"]) as db:
            assert db.get_one(Document, doc_id).pipeline_id == env["canvas"]
        current = snapshot(env)
        assert current["sql"][Task.__tablename__] == before["sql"][Task.__tablename__]
        assert current["objects"] == before["objects"] and current["queue"] == before["queue"]
        assert current["index"]["foreign"] == before["index"]["foreign"]
        assert [row["id"] for row in current["index"]["kb"]["rows"]] == [row["id"] for row in before["index"]["kb"]["rows"]]
    data = patch(env, {"chunk_method": "naive"})["data"]
    assert data["pipeline_id"] == "" and data["chunk_count"] == 0 and data["state"] == "UNSTART"
    with Session(env["engine"]) as db:
        assert db.get_one(Document, doc_id).pipeline_id == ""
    after = snapshot(env)
    assert not document_history(settings.docStoreConn, env["collections"]["kb"], env["ids"]["kb"], doc_id)
    assert after["index"]["foreign"] == before["index"]["foreign"]
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") is None
    assert env["storage"].get_bytes(env["ids"]["kb"], "shared.png") is not None


def test_patch_combined_metadata_keeps_typed_values_and_replaces_snapshot(parser_api: dict[str, Any]) -> None:
    env = parser_api
    submitted = {"people": [" 关羽、孙权，曹操 ", "关羽|周瑜;张辽；赵云", "||"], "mixed": ["x,y", 2026, True, "2026", "x", 2026, False], "title": "Ada,Bob"}
    expected = {"people": ["关羽", "孙权", "曹操", "周瑜", "张辽", "赵云", "||"], "mixed": ["x", "y", 2026, True, "2026", False], "title": "Ada,Bob"}
    assert patch(env, {"meta_fields": submitted})["data"]["meta_fields"] == expected
    with Session(env["engine"]) as db:
        assert db.get(DocumentMetadata, env["docs"]["a"]).meta_fields == expected
    assert patch(env, {"meta_fields": {"title": "only"}})["data"]["meta_fields"] == {"title": "only"}
    with Session(env["engine"]) as db:
        assert db.get(DocumentMetadata, env["docs"]["a"]).meta_fields == {"title": "only"}


def test_rename_and_enabled_preserve_full_native_history_and_shared_sources(parser_api: dict[str, Any]) -> None:
    env = parser_api
    before = snapshot(env)
    body = patch(env, {"name": "renamed.txt", "enabled": True, "meta_fields": {"score": 0, "tags": ["a,b"]}})
    data = body["data"]
    assert data["enabled"] is True and data["state"] == "DONE" and data["chunk_count"] == 2
    assert data["pipeline_id"] is None and data["meta_fields"] == {"score": 0, "tags": ["a", "b"]}
    current = snapshot(env)
    expected = copy.deepcopy(before["index"]["kb"]["rows"])
    from core.nlp import rag_tokenizer

    title = rag_tokenizer.tokenize("renamed.txt")
    for row in expected:
        if row["doc_id"] == env["docs"]["a"]:
            row.update(docnm_kwd="renamed.txt", title_tks=title, title_sm_tks=rag_tokenizer.fine_grained_tokenize(title), available_int=0 if row["id"].endswith("mother") else 1)
    assert current["index"]["kb"]["rows"] == expected
    assert current["index"]["foreign"] == before["index"]["foreign"] and current["objects"] == before["objects"] and current["queue"] == before["queue"]
    assert current["sql"][Task.__tablename__] == before["sql"][Task.__tablename__]
    with Session(env["engine"]) as db:
        assert db.get(File, env["parser_record"]["manifest"]["files"][0]).name == "renamed.txt"
    assert patch(env, {"enabled": False})["data"]["enabled"] is False


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_canonical_patch_same_mode_config_clear_and_pipeline_presence(parser_api: dict[str, Any], role: str) -> None:
    env = parser_api
    before = snapshot(env)
    data = patch(env, {"chunk_method": "naive", "parser_config": {"chunk_token_num": 512}}, role=role)["data"]
    assert data["chunk_method"] == "naive" and data["parser_config"]["chunk_token_num"] == 512
    assert snapshot(env)["index"] == before["index"] and snapshot(env)["objects"] == before["objects"]
    assert patch(env, {"pipeline_id": env["canvas"]}, role=role)["data"]["pipeline_id"] == env["canvas"]
    data = patch(env, {"pipeline_id": "", "parser_config": {"delimiter": ";"}}, role=role)["data"]
    assert data["pipeline_id"] == "" and data["chunk_method"] == "naive" and data["parser_config"]["delimiter"] == ";" and data["status"] == "0"
    before = snapshot(env)
    assert patch(env, {"pipeline_id": None}, role=role, status=422)["code"] == "DOCUMENT_UPDATE_VALIDATION"
    assert snapshot(env) == before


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


def test_saved_pipeline_and_builtin_reenter_real_ingest_source_and_worker_chain(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import hashlib
    from types import SimpleNamespace

    import numpy as np
    from pymilvus import MilvusClient

    from api.db.services.task_service import TaskService
    from core.flow.pipeline import Pipeline
    from core.flow.tokenizer.tokenizer import Tokenizer
    from core.svr import task_executor as worker

    env = parser_api
    seen: list[dict[str, Any]] = []
    original_run = Pipeline.run

    async def run(canvas: Pipeline, *args: Any, **kwargs: Any) -> Any:
        assert canvas._tenant_id == env["ids"]["owner"] and canvas._source_document_id == env["docs"]["a"]
        try:
            assert canvas.get_component_obj("TokenChunker")._param.chunk_token_size == 137
            assert canvas.get_component_obj("Parser")._param.setups["text&code"]["suffix"] == ["txt"]
            result = await original_run(canvas, *args, **kwargs)
            seen.append({"path": list(canvas.path), "output": copy.deepcopy(result)})
            return result
        finally:
            canvas._thread_pool.shutdown(wait=True)

    async def embedding(tokenizer: Tokenizer, name: str, chunks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        assert name == "a.txt" and chunks and any("Original source a" in str(chunk) for chunk in chunks)
        seen.append({"source_name": name, "chunks": copy.deepcopy(chunks)})
        for chunk in chunks:
            chunk["q_768_vec"] = [0.2] * 768
        return chunks, 7

    monkeypatch.setattr(Pipeline, "run", run)
    monkeypatch.setattr(Tokenizer, "_embedding", embedding)
    changes = {"TokenChunker": {"chunk_token_size": 137}, "Parser": {"text&code": {"output_format": "text"}}}
    selected = patch(env, {"pipeline_id": env["canvas"], "parser_config": changes})["data"]
    assert selected["state"] == "UNSTART"
    assert selected["parser_config"] == _read_metadata_document(env)["parser_config"]
    assert selected["parser_config"]["TokenChunker"] == changes["TokenChunker"]
    assert selected["parser_config"]["Parser"] == {"text&code": {"output_format": "text", "suffix": ["txt"]}}

    def submit() -> dict[str, Any]:
        response = requests.post(env["base"] + "/api/v1/documents/ingest", json={"doc_ids": [env["docs"]["a"]], "run": 1}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
        assert response.status_code == 200 and response.json() == {"code": 0, "message": "success", "data": True}
        with Session(env["engine"]) as db:
            tasks = list(db.scalars(sa.select(Task).where(Task.doc_id == env["docs"]["a"])))
            assert len(tasks) == 1
            task = TaskService.get_task(db, tasks[0].id)
            assert task is not None
            return task

    task = submit()
    messages = [json.loads(fields.get(b"message", fields.get("message"))) for _, fields in REDIS_CONN.REDIS.xrange(env["queue"])]
    assert messages[-1]["tenant_id"] == env["ids"]["owner"] and messages[-1]["dataflow_id"] == env["canvas"] and messages[-1]["file"] is None
    with Session(env["engine"]) as db:
        doc, canvas = db.get(Document, env["docs"]["a"]), db.get(UserCanvas, env["canvas"])
        expected_digest = hashlib.sha256(json.dumps([canvas.id, canvas.dsl, doc.parser_config, doc.name], sort_keys=True, default=str).encode()).hexdigest()
        assert db.get(Task, task["id"]).digest == expected_digest
    manifest = env["parser_record"]["manifest"]
    manifest["redis_keys"].extend([f"{env['canvas']}-{task['id']}-logs", f"dataflow:{task['id']}:checkpoint"])
    save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        task.update(task_type="dataflow", dataflow_id=env["canvas"], file=None)
        asyncio.run(worker.run_dataflow(db, task))
    assert any(item.get("path") == ["File", "Parser", "TokenChunker", "Tokenizer"] for item in seen)
    with Session(env["engine"]) as db:
        doc = db.get(Document, env["docs"]["a"])
        assert doc.token_num == 7 and doc.chunk_num > 0 and db.get(Task, task["id"]).progress == 1
    # Read through a new connection before switching parsers clears the pipeline output.
    cfg = CONFIGS["milvus"]
    reader = MilvusClient(uri=cfg["hosts"], user=cfg.get("username", ""), password=cfg.get("password", ""), db_name=cfg.get("db_name") or "default")
    try:
        hits = reader.search(
            env["collections"]["kb"],
            data=[[0.2] * 768],
            anns_field="q_768_vec",
            filter=f'doc_id == "{env["docs"]["a"]}" and kb_id == "{env["ids"]["kb"]}"',
            output_fields=["content_with_weight"],
            consistency_level="Strong",
            limit=10,
            timeout=30,
        )
        assert any("Original source a" in hit["entity"]["content_with_weight"] for hit in hits[0])
    finally:
        reader.close()
    assert patch(env, {"chunk_method": "naive"})["data"]["pipeline_id"] == ""

    def model(*args: Any, **kwargs: Any) -> Any:
        def encode(texts: list[str]) -> tuple[Any, int]:
            seen.append({"builtin_embedding_input": texts})
            return np.array([[0.2] * 768 for _ in texts]), 3

        return SimpleNamespace(encode=encode, max_length=8192, llm_name="controlled-local-embedding")

    monkeypatch.setattr(worker, "get_model_config_by_type_and_name", lambda *args, **kwargs: {})
    monkeypatch.setattr(worker, "LLMBundle", model)
    task = submit()
    with Session(env["engine"]) as db:
        task.update(task_type="")
        asyncio.run(worker.do_handle_task(db, task))
    assert any("Original source a" in str(item.get("builtin_embedding_input", "")) for item in seen)
    with Session(env["engine"]) as db:
        doc = db.get(Document, env["docs"]["a"])
        assert doc.pipeline_id == "" and doc.parser_id == "naive" and doc.chunk_num > 0
        assert db.get(Task, task["id"]).progress == 1
    env["parser_record"]["real_component_source_chain"] = {"stages": seen, "stores": snapshot(env)}
    save(env["parser_record_path"], env["parser_record"])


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


def test_real_source_metadata_and_all_config_families_preserve_historical_fields(parser_api: dict[str, Any]) -> None:
    env = parser_api
    for kind, suffix, parser in [("visual", "png", "picture"), ("aural", "wav", "audio"), ("doc", "pptx", "presentation"), ("doc", "eml", "email")]:
        key = "actual-source." + suffix
        manifest = env["parser_record"]["manifest"]
        manifest["objects"].append((env["ids"]["kb"], key))
        save(env["parser_record_path"], env["parser_record"])
        env["storage"].put(env["ids"]["kb"], key, ("Controlled saved source " + suffix).encode())
        with Session(env["engine"]) as db:
            db.execute(sa.update(Document).where(Document.id == env["docs"]["a"]).values(type=kind, parser_id=parser))
            db.execute(sa.update(File).where(File.id == manifest["files"][0]).values(location=key))
            db.commit()
        before = snapshot(env)
        patch(env, {"name": "renamed-display.txt", "chunk_method": "naive", "enabled": True, "meta_fields": {"score": 1}}, status=400)
        assert snapshot(env) == before
        assert patch(env, {"chunk_method": parser})["data"]["pipeline_id"] is None
    config = {
        "chunk_token_num": 8192,
        "delimiter": ";",
        "pages": [[1, 2]],
        "html4excel": False,
        "toc_extraction": False,
        "filename_embd_weight": 0.2,
        "overlapped_percent": 0.1,
        "tag_kb_ids": [],
        "mineru_lang": "English",
        "mineru_parse_method": "auto",
        "raptor": {"use_raptor": False},
        "graphrag": {"use_graphrag": False, "entity_types": []},
        "parent_child": {"use_parent_child": True, "children_delimiter": ";"},
        "metadata": {"properties": {"year": {"type": "integer"}}},
        "enable_metadata": True,
        "built_in_metadata": [],
    }
    before = snapshot(env)
    data = patch(env, {"parser_config": config})["data"]
    assert data["parser_config"]["unknown"] == [0] and data["parser_config"]["raptor"]["future"] is None and data["parser_config"]["llm_id"] == "preserved"
    assert data["pipeline_id"] is None and data["state"] == "DONE"
    after = snapshot(env)
    assert after["index"] == before["index"] and after["objects"] == before["objects"] and after["queue"] == before["queue"]
    assert after["sql"][Task.__tablename__] == before["sql"][Task.__tablename__]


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


@pytest.mark.parametrize("source", ["gmail", "knowledgebase"])
def test_nonlocal_actual_source_address_controls_parser(parser_api: dict[str, Any], source: str) -> None:
    from api.db.services.file2document_service import File2DocumentService

    env = parser_api
    location = "actual-source.eml"
    content = b"From: sender@example.test\nTo: receiver@example.test\nSubject: Original mail\n\nStored email source."
    env["storage"].put(env["ids"]["kb"], location, content)
    env["storage"].put(env["ids"]["kb"], "origin.pdf", b"Original nonlocal catalog file")
    with Session(env["engine"]) as db:
        db.execute(sa.update(File).where(File.id == env["parser_record"]["manifest"]["files"][0]).values(source_type=source, location="origin.pdf", name="linked.pdf"))
        db.execute(sa.update(Document).where(Document.id == env["docs"]["a"]).values(source_type=source, location=location))
        db.commit()
        address = File2DocumentService.get_storage_address(db, doc_id=env["docs"]["a"])
    assert address == (env["ids"]["kb"], location) and env["storage"].get_bytes(*address) == content
    before = snapshot(env)
    assert patch(env, {"chunk_method": "naive", "name": "display.txt", "enabled": True, "meta_fields": {"score": 1}}, status=400)["details"]["outcome"] == "unchanged"
    assert snapshot(env) == before
    assert patch(env, {"chunk_method": "email", "name": "display.txt"})["data"]["chunk_method"] == "email"
    assert env["storage"].get_bytes(*address) == content
    env["parser_record"]["nonlocal_actual_source"] = {"source_type": source, "address": address, "bytes": content, "stores": snapshot(env)}
    save(env["parser_record_path"], env["parser_record"])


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


@pytest.mark.parametrize("mixed_links", [False, True])
def test_orphan_source_rename_updates_document_and_exact_index(parser_api: dict[str, Any], mixed_links: bool) -> None:
    env = parser_api
    manifest = env["parser_record"]["manifest"]
    private_file, private_link, shared_link = uuid4().hex, uuid4().hex, uuid4().hex
    if mixed_links:
        manifest["files"].append(private_file)
        manifest["links"].extend([private_link, shared_link])
        env["register"]()
        save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        db.execute(sa.delete(File).where(File.id == manifest["files"][0]))
        if mixed_links:
            db.add(File(id=private_file, parent_id=env["ids"]["kb"], tenant_id=env["ids"]["owner"], created_by=env["ids"]["owner"], name="private.txt", location="a.txt", type="doc"))
            db.add_all([File2Document(id=private_link, file_id=private_file, document_id=env["docs"]["a"]), File2Document(id=shared_link, file_id=manifest["files"][1], document_id=env["docs"]["a"])])
        db.commit()
    before = snapshot(env)
    payload = {"name": "orphan-renamed.txt", "meta_fields": {"score": 0}}
    result = patch(env, payload)["data"]
    assert result["name"] == payload["name"] and result["meta_fields"] == {"score": 0}
    after = snapshot(env)
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).name == payload["name"]
        assert db.get(File, manifest["files"][0]) is None
        assert db.get(File, manifest["files"][1]).name == "b.txt"
        if mixed_links:
            assert db.get(File, private_file).name == payload["name"]
    from core.nlp import rag_tokenizer

    expected = copy.deepcopy(before["index"]["kb"]["rows"])
    title = rag_tokenizer.tokenize(payload["name"])
    for row in expected:
        if row["doc_id"] == env["docs"]["a"]:
            row.update(docnm_kwd=payload["name"], title_tks=title, title_sm_tks=rag_tokenizer.fine_grained_tokenize(title))
    assert after["index"]["kb"]["rows"] == expected
    for field in ["objects", "queue", "redis"]:
        assert after[field] == before[field]
    assert after["index"]["foreign"] == before["index"]["foreign"]
    for model in [Task, File2Document, Knowledgebase]:
        assert after["sql"][model.__tablename__] == before["sql"][model.__tablename__]
    response = requests.get(env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents", params={"type": "filter"}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0 and response.json()["data"]["total"] == 2
    patch(env, {"name": "parser-rejected.txt", "parser_config": {}}, status=404)
    assert snapshot(env) == after
    env["parser_record"]["orphan_rename_readback"] = after
    save(env["parser_record_path"], env["parser_record"])


def test_orphan_source_parser_update_rejected_and_failed_rename_restored(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = parser_api
    with Session(env["engine"]) as db:
        db.execute(sa.delete(File).where(File.id == env["parser_record"]["manifest"]["files"][0]))
        db.commit()
    before = snapshot(env)
    for parser_patch in [{"parser_config": {}}, {"chunk_method": "paper"}, {"pipeline_id": env["canvas"]}]:
        body = patch(env, {"name": "rejected.txt", **parser_patch}, status=404)
        assert body["code"] == "DOCUMENT_UPDATE_UNAVAILABLE"
        assert snapshot(env) == before
    original_insert = settings.docStoreConn.insert
    attempted = False

    def fail_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempted
        if not attempted:
            attempted = True
            return ["Controlled orphan rename index failure"]
        return original_insert(*args, **kwargs)

    monkeypatch.setattr(settings.docStoreConn, "insert", fail_once)
    failure = patch(env, {"name": "failed.txt", "meta_fields": {"score": 0}}, status=500)
    assert attempted and failure["data"]["outcome"] == "unchanged"
    assert snapshot(env) == before
    env["parser_record"]["orphan_failed_rename_readback"] = snapshot(env)
    save(env["parser_record_path"], env["parser_record"])


def test_document_preview_missing_empty_and_storage_uncertainty(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = parser_api
    # Local preview requires a registered source folder; parser-only fixtures
    # otherwise intentionally use a bare namespace without a folder File row.
    env["parser_record"]["manifest"]["files"].append(env["ids"]["kb"])
    env["register"]()
    save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        db.add(File(id=env["ids"]["kb"], parent_id=env["ids"]["owner"], tenant_id=env["ids"]["owner"], created_by=env["ids"]["owner"], name="Owned folder", type="folder", location=""))
        db.execute(sa.update(Document).where(Document.id == env["docs"]["a"]).values(status="1"))
        db.commit()
    before = snapshot(env)
    target = (env["ids"]["kb"], "a.txt")
    original_reader = env["storage"].get_bytes
    reads: list[tuple[str, str]] = []
    value: bytes | None = None
    failure = False

    def controlled_read(namespace: str, key: str) -> bytes | None:
        reads.append((namespace, key))
        if (namespace, key) == target:
            if failure:
                raise OSError("private-storage-detail")
            return value
        return original_reader(namespace, key)

    results = []
    with monkeypatch.context() as boundary:
        boundary.setattr(env["storage"], "get_bytes", controlled_read)
        path = env["base"] + f"/api/v1/documents/{env['docs']['a']}/preview"
        for value, failure, status in [(None, False, 404), (b"", False, 200), (None, True, 500)]:
            response = requests.get(path, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
            assert response.status_code == status
            assert response.headers["cache-control"] == "no-store"
            if status == 200:
                assert response.content == b""
            else:
                assert response.json() == {"code": 102 if status == 404 else 500, "message": "document not found" if status == 404 else "Document could not be read.", "data": None}
            results.append({"status": response.status_code, "body": response.content})
        for token in [None, env["tokens"]["other"]]:
            reads.clear()
            response = requests.get(path, headers={"Authorization": "Bearer " + token} if token else {}, timeout=30)
            assert response.status_code == (401 if token is None else 404)
            assert reads == []
    assert snapshot(env) == before
    env["parser_record"]["preview_missing_empty_uncertainty"] = results
    save(env["parser_record_path"], env["parser_record"])


def test_orphan_list_keeps_dataset_filters_counts_sort_and_pages(parser_api: dict[str, Any]) -> None:
    env = parser_api
    manifest = env["parser_record"]["manifest"]
    link_id = uuid4().hex
    manifest["links"].append(link_id)
    env["register"]()
    save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        db.execute(sa.delete(File).where(File.id == manifest["files"][0]))
        db.add(File2Document(id=link_id, file_id=manifest["files"][1], document_id=env["docs"]["a"]))
        db.commit()
    before = snapshot(env)
    path = env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents"
    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    observations = []
    for descending, expected in [(False, ["a", "b"]), (True, ["b", "a"])]:
        received = []
        for page in [1, 2, 3]:
            response = requests.get(path, headers=headers, params={"orderby": "name", "desc": str(descending).lower(), "page_size": 1, "page": page}, timeout=30)
            body = response.json()
            assert response.status_code == 200 and body["code"] == 0 and body["data"]["total"] == 2
            assert len(body["data"]["docs"]) == (1 if page < 3 else 0)
            received.extend(doc["id"] for doc in body["data"]["docs"])
            observations.append({"descending": descending, "page": page, "body": body})
        assert received == [env["docs"][key] for key in expected]
    for params, expected in [({"keywords": "a.txt"}, ["a"]), ({"ids": env["docs"]["b"]}, ["b"]), ({"id": env["docs"]["foreign"]}, [])]:
        response = requests.get(path, headers=headers, params=params, timeout=30)
        body = response.json()
        if expected:
            assert response.status_code == 200 and body["code"] == 0 and body["data"]["total"] == 1
            assert [doc["id"] for doc in body["data"]["docs"]] == [env["docs"][key] for key in expected]
        else:
            assert response.status_code == 200 and body == {"code": 102, "message": f"you don't own the document {env['docs']['foreign']}"}
        observations.append({"params": params, "body": body})
    foreign = requests.get(env["base"] + f"/api/v1/datasets/{env['ids']['foreign']}/documents", headers=headers, timeout=30)
    assert foreign.status_code == 200 and foreign.json()["code"] == 102
    assert snapshot(env) == before
    env["parser_record"]["orphan_list_pages"] = observations
    save(env["parser_record_path"], env["parser_record"])


def test_template_switch_without_counts_keeps_navigation_and_pipeline_until_reset(parser_api: dict[str, Any]) -> None:
    from uuid import uuid4

    from pymilvus import MilvusClient

    from api.db.db_models import CompilationRow, CompilationTemplateGroup
    from api.db.services.compilation_template_group_service import GROUP_FIELD
    from core.utils.compilation_index import CompilationIndex

    env = parser_api
    tenant, kb, doc = env["ids"]["owner"], env["ids"]["kb"], env["docs"]["a"]
    group, template, nav = uuid4().hex, uuid4().hex, uuid4().hex
    assert patch(env, {"pipeline_id": env["canvas"]})["data"]["pipeline_id"] == env["canvas"]
    with Session(env["engine"]) as db:
        source = db.get(Document, doc)
        assert source.chunk_num == source.token_num == 0
        index = CompilationIndex(tenant, kb, db.get(Knowledgebase, kb).name)
        assert index.native and index.collection == env["collections"]["kb"]
        db.add(CompilationTemplateGroup(id=group, tenant_id=tenant, name="Trees", scope="file", templates=[{"name": "Tree", "id": template, "kind": "tree", "config": {}}]))
        (manifest,) = index.write([{"id": nav, "doc_id": kb, "compile_kwd": "dataset_nav", "doc_ids_kwd": [doc], "parent_kwd": "root", "q_768_vec": [0.1] * 768}])
        db.add(CompilationRow(id=nav, tenant_id=tenant, kb_id=kb, doc_id=kb, domain="structure", kind="dataset_nav", payload=manifest))
        db.commit()
    cfg = CONFIGS["milvus"]
    reader = MilvusClient(uri=cfg["hosts"], user=cfg.get("username", ""), password=cfg.get("password", ""), db_name=cfg.get("db_name") or "default")
    try:
        assert reader.get(index.collection, ids=manifest["parts"], output_fields=["parent_kwd"], consistency_level="Strong")[0]["parent_kwd"] == "root"
        patch(env, {"parser_config": {GROUP_FIELD: [group]}})
        with Session(env["engine"]) as db:
            source = db.get(Document, doc)
            assert source.pipeline_id == env["canvas"] and source.parser_config[GROUP_FIELD] == [group]
            assert db.get(CompilationRow, (tenant, kb, nav)) is not None
        assert reader.get(index.collection, ids=manifest["parts"], output_fields=["parent_kwd"], consistency_level="Strong")[0]["parent_kwd"] == "root"
        patch(env, {"pipeline_id": "", "parser_config": {GROUP_FIELD: []}})
        with Session(env["engine"]) as db:
            source = db.get_one(Document, doc)
            assert source.pipeline_id == "" and source.parser_config[GROUP_FIELD] == []
            assert db.get(CompilationRow, (tenant, kb, nav)) is None
        assert not reader.get(index.collection, ids=manifest["parts"], output_fields=["parent_kwd"], consistency_level="Strong")
    finally:
        reader.close()


def test_template_patch_preserves_original_chunks_vectors_and_counts(parser_api: dict[str, Any]) -> None:
    from api.db.db_models import CompilationTemplateGroup
    from api.db.services.compilation_template_group_service import GROUP_FIELD

    env = parser_api
    tenant, kb, doc = env["ids"]["owner"], env["ids"]["kb"], env["docs"]["a"]
    old, new, foreign = uuid4().hex, uuid4().hex, uuid4().hex
    with Session(env["engine"]) as db:
        for group, owner in [(old, tenant), (new, tenant), (foreign, env["ids"]["other"])]:
            db.add(CompilationTemplateGroup(id=group, tenant_id=owner, name=group, scope="file", templates=[{"name": "Tree", "id": uuid4().hex, "kind": "tree", "config": {}}]))
        source = db.get_one(Document, doc)
        source.parser_config = {**source.parser_config, GROUP_FIELD: [old]}
        source.token_num = db.get_one(Knowledgebase, kb).token_num = 41
        db.commit()
    before = snapshot(env)
    assert all(len(row["q_768_vec"]) == 768 for row in before["index"]["kb"]["rows"])
    patch(env, {"parser_config": {"ext": {GROUP_FIELD: [new]}}}, status=422)
    assert snapshot(env) == before
    patch(env, {"parser_config": {GROUP_FIELD: [foreign]}}, status=400)
    assert snapshot(env) == before
    for payload, expected in [
        ({"parser_config": {GROUP_FIELD: [" " + new, new]}}, [new]),
        ({"parser_config": {GROUP_FIELD: []}}, []),
        ({"chunk_method": "naive", "parser_config": {GROUP_FIELD: old}}, [old]),
    ]:
        data = patch(env, payload)["data"]
        assert data["parser_config"][GROUP_FIELD] == expected and data["run"] == "DONE"
        assert data["chunk_count"] == 2 and data["token_count"] == 41
        with Session(env["engine"]) as db:
            source = db.get_one(Document, doc)
            assert source.parser_config[GROUP_FIELD] == expected and source.parser_config["unknown"] == [0]
            assert source.pipeline_id is None and (source.chunk_num, source.token_num, source.process_duration) == (2, 41, 7)
        current = snapshot(env)
        for name in ("index", "objects", "queue", "redis_states"):
            assert current[name] == before[name]
        for model in (Knowledgebase, Task):
            assert current["sql"][model.__tablename__] == before["sql"][model.__tablename__]
    switched = patch(env, {"chunk_method": "book", "parser_config": {GROUP_FIELD: [new]}})["data"]
    assert switched["run"] == "UNSTART" and switched["chunk_count"] == switched["token_count"] == 0
    with Session(env["engine"]) as db:
        source, dataset = db.get_one(Document, doc), db.get_one(Knowledgebase, kb)
        assert source.parser_id == "book" and source.parser_config[GROUP_FIELD] == [new]
        assert (source.chunk_num, source.token_num, dataset.chunk_num, dataset.token_num) == (0, 0, 1, 0)
    after = snapshot(env)
    assert not any(row["doc_id"] == doc for row in after["index"]["kb"]["rows"])
    assert after["index"]["foreign"] == before["index"]["foreign"]


def test_document_pdf_page_selection_roundtrip(parser_api: dict[str, Any]) -> None:
    env = parser_api
    with Session(env["engine"]) as db:
        canvas = db.get_one(UserCanvas, env["canvas"])
        graph = copy.deepcopy(canvas.dsl)
        graph["components"]["Parser"]["obj"]["params"]["setups"]["pdf"] = {"parse_method": "plain_text", "output_format": "json"}
        canvas.dsl = graph
        db.commit()

    def config(pages: Any) -> dict[str, Any]:
        return {"parser_config": {"Parser": {"pdf": {"pages": pages}}}}

    def check(reply: dict[str, Any], expected: list[list[int]]) -> None:
        with Session(env["engine"]) as db:
            document = db.get_one(Document, env["docs"]["a"])
            assert document.pipeline_id == env["canvas"]
            assert reply["data"]["parser_config"] == document.parser_config == _read_metadata_document(env)["parser_config"]
            assert document.parser_config["Parser"]["pdf"] == {"parse_method": "plain_text", "output_format": "json", "pages": expected}
            assert db.get_one(UserCanvas, env["canvas"]).dsl == graph

    check(patch(env, {"pipeline_id": env["canvas"], **config([[4, 4], [1, 2], [2, 2]])}), [[1, 2], [4, 4]])
    before = snapshot(env)
    for invalid in ([[1, 2], [3, 0]], [[2, 1]], [[True, 2]], "1-2"):
        assert patch(env, config(invalid), status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
    for method in ("docs@MinerU", "OCR@PaddleOCR", "alias@SoMark", "test@rev@OpenDataLoader"):
        request = config([[1, 2]])
        request["parser_config"]["Parser"]["pdf"].update(parse_method=method, lang="English")
        assert patch(env, request, status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
    assert snapshot(env) == before
    check(patch(env, config([[2, 3], [3, 6]])), [[2, 6]])
    check(patch(env, config([])), [])


@pytest.mark.parametrize("writer", ["rest_switch", "rest_switch_mixed", "legacy_set", "legacy_switch", "legacy_switch_mixed"])
def test_chunk_writers_reject_other_document_before_any_mutation(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, writer: str) -> None:
    env = parser_api
    rows = env["parser_record"]["source_rows"]
    # Document a is disabled, and REST refuses to enable a disabled document's chunks before
    # any scope check. REST switching therefore writes to the enabled document b and disables
    # its chunk, so the scope check is what refuses document a's chunk.
    rest = writer.startswith("rest_switch")
    a, b = (rows[3], rows[1]) if rest else (rows[1], rows[3])
    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    before = snapshot(env)

    def write(ids: list[str]) -> requests.Response:
        if rest:
            return requests.patch(env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents/{env['docs']['b']}/chunks", json={"chunk_ids": ids, "available_int": 0}, headers=headers, timeout=20)
        if writer == "legacy_set":
            return requests.post(
                env["base"] + "/v1/chunk/set", json={"doc_id": env["docs"]["a"], "chunk_id": ids[0], "content_with_weight": "Legitimate document A replacement"}, headers=headers, timeout=20
            )
        return requests.post(env["base"] + "/v1/chunk/switch", json={"doc_id": env["docs"]["a"], "chunk_ids": ids, "available_int": 1}, headers=headers, timeout=20)

    response = write([a["id"], b["id"]] if writer.endswith("mixed") else [b["id"]])
    code_field = "code" if writer.startswith("rest_switch") else "retcode"
    assert response.status_code == 200 and response.json()[code_field] != 0
    rejected = snapshot(env)
    assert rejected == before
    env["parser_record"]["writer_target_rejected"] = {"writer": writer, "body": response.json(), "before": before, "after": rejected, "whole_batch_no_effects": True}

    class Provider:
        def encode(self, texts: list[str]) -> tuple[np.ndarray[Any, Any], int]:
            with Session(env["engine"]) as probe:
                with pytest.raises(sa.exc.OperationalError) as held:
                    probe.scalar(sa.select(Document.id).where(Document.id == env["docs"]["a"]).with_for_update(nowait=True))
                assert held.value.orig.sqlstate == "55P03"
            return np.asarray([[0.8] * 768 for _ in texts]), 3

    class Embedding(LLMBundle):
        def __init__(self, db: Session, *args: Any) -> None:
            self.db, self.langfuse, self.max_length = db, None, 8192
            self.llm_name = "controlled-local-embedding"
            self.model_config, self.mdl = {"llm_factory": "Builtin", "llm_name": self.llm_name}, Provider()

    monkeypatch.setitem(vars(sys.modules["api.apps.chunk"]), "LLMBundle", Embedding)
    monkeypatch.setitem(vars(sys.modules["api.apps.chunk"]), "get_tenant_default_model_by_type", lambda *args: {"llm_factory": "Builtin"})
    monkeypatch.setitem(vars(sys.modules["api.apps.chunk"]), "get_model_config_by_type_and_name", lambda *args: {"llm_factory": "Builtin"})
    monkeypatch.setitem(vars(sys.modules["api.apps.chunk"]), "get_model_config_by_id", lambda *args: {"llm_factory": "Builtin"})
    legitimate = write([a["id"]])
    assert legitimate.status_code == 200 and legitimate.json()[code_field] == 0
    after = snapshot(env)
    assert after["sql"] == before["sql"] and after["objects"] == before["objects"] and after["queue"] == before["queue"]
    assert after["index"]["foreign"] == before["index"]["foreign"]
    current = {item["id"]: item for item in after["index"]["kb"]["rows"]}
    original = {item["id"]: item for item in before["index"]["kb"]["rows"]}
    assert current[b["id"]] == original[b["id"]]
    assert current[a["id"]] != original[a["id"]]
    if writer == "legacy_set":
        assert current[a["id"]]["content_with_weight"] == "Legitimate document A replacement" and current[a["id"]]["vector"] and current[a["id"]]["q_768_vec"]
    else:
        assert current[a["id"]]["available_int"] == (0 if rest else 1)
    env["parser_record"]["writer_legitimate_target"] = {"writer": writer, "status": legitimate.status_code, "body": legitimate.json(), "stores": after}
    save(env["parser_record_path"], env["parser_record"])
