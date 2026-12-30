"""Document metadata edits through PATCH and PUT, with complete store readbacks."""

import asyncio
import threading
import time
from typing import Any

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import Document, DocumentMetadata, File, Knowledgebase, Task
from api.db.services import document_ingest_service as ingest_service
from api.db.services import document_parser_service as parser_service
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.document_parser_update import bootstrapped_engine as bootstrapped_engine
from tests.support.document_parser_update import parser_api as parser_api
from tests.support.document_parser_update import parser_database as parser_database
from tests.support.document_parser_update import patch, read_metadata_document, save, snapshot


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
    return read_metadata_document(env)


def test_metadata_legacy_schema_patch_merges_latest_locked_snapshot(parser_api: dict[str, Any]) -> None:
    env = parser_api
    initial = _seed_legacy_metadata(env)
    assert set(initial["parser_config"]["metadata"]["properties"]) == {"a", "b"}
    assert initial["parser_config"]["metadata"]["properties"]["a"]["enum"] == [2024, 2025.5]
    # Both editors first read the historical array as Schema. The second edit
    # arrives after b commits; its raw partial patch must use the latest b.
    patch(env, {"parser_config": {"metadata": {"properties": {"b": {"description": "Edited b"}}}}})
    result = patch(env, {"parser_config": {"metadata": {"properties": {"a": {"description": "Edited a"}}}}})["data"]
    listed = read_metadata_document(env)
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
    assert read_metadata_document(env)["parser_config"]["metadata"] == replacement
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).parser_config["metadata"] == replacement
    assert patch(env, {"parser_config": {"metadata": [{"key": "b", "type": "string"}]}})["data"]["parser_config"]["metadata"] == [{"key": "b", "type": "string"}]
    assert set(read_metadata_document(env)["parser_config"]["metadata"]["properties"]) == {"b"}
    cleared = patch(env, {"parser_config": {"metadata": []}})["data"]["parser_config"]
    assert cleared["metadata"] == [] and cleared["built_in_metadata"] == [{"key": "filename"}]
    assert read_metadata_document(env)["parser_config"] == cleared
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
    assert read_metadata_document(env)["parser_config"]["metadata"]["properties"]["b"]["description"] == "Original b"
    retried = patch(env, second_patch)["data"]["parser_config"]
    assert retried["metadata"]["properties"]["a"]["description"] == "Concurrent a"
    assert retried["metadata"]["properties"]["b"]["description"] == "Concurrent b"
    assert retried["metadata"]["properties"]["a"]["enum"] == [2024, 2025.5]
    assert read_metadata_document(env)["parser_config"] == retried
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
    assert read_metadata_document(env)["parser_config"]["metadata"]["properties"]["a"] == expected
    patch(env, {"parser_config": {"metadata": {"properties": {"b": {"description": "Changed b"}}}}})
    listed = read_metadata_document(env)["parser_config"]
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
        assert read_metadata_document(env)["parser_config"]["metadata"] == value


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
        listed = read_metadata_document(env)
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
        assert read_metadata_document(env)["parser_config"] == saved
        with Session(env["engine"]) as db:
            assert db.get(Document, env["docs"]["a"]).parser_config == saved


def test_metadata_put_unsupported_item_shape_rejected_without_poisoning_list(parser_api: dict[str, Any]) -> None:
    env = parser_api
    before = read_metadata_document(env)["parser_config"]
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
        assert read_metadata_document(env)["parser_config"] == before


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
    original_config = read_metadata_document(env)["parser_config"]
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
    assert read_metadata_document(env)["parser_config"] == expected_config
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
