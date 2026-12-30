"""Dataset contracts over a real listener, auth, PostgreSQL and owned storage."""

import copy
import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.apps.services import dataset_api_service
from api.db import FileType
from api.db.db_models import LLM, CompilationTemplateGroup, Document, DocumentMetadata, File, File2Document, Knowledgebase, LLMFactories, Tenant, UserCanvas, UserTenant
from api.db.services import knowledgebase_service
from common import settings
from common.constants import FileSource
from tests.support.database import scratch_database
from tests.support.dataset_contract_cases import CREATE_INVALID_PARSER_CASES, CREATE_VALID_PARSER_CASES, UPDATE_INVALID_PARSER_CASES, UPDATE_VALID_PARSER_CASES
from tests.support.dataset_contract_http import api, create, stored
from tests.support.dataset_contract_http import contracts as contracts
from tests.support.dataset_contract_http import existing_pipeline as existing_pipeline
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_management_http import request_api, sql_state
from tests.support.registered_model import register_model


@pytest.fixture(scope="session")
def pg_scratch_engine() -> Iterator[sa.Engine]:
    evidence = Path(os.environ.get("MULTIRAG_DATASET_CONTRACT_EVIDENCE", ".test-results/dataset-contract"))
    with scratch_database(evidence) as engine:
        yield engine


def test_dataset_pipeline_checks_owner_kind_and_definition(contracts: dict[str, Any]) -> None:
    from tests.support.document_parser_update import definition

    env = contracts
    keys = [uuid4().hex for _ in range(4)]
    env["contract_record"]["canvases"] = keys
    env["save_record"]()
    try:
        with Session(env["engine"]) as db:
            for i, key in enumerate(keys):
                db.add(UserCanvas(id=key, user_id=env["users"][int(i == 1)], title=key, canvas_category="agent_canvas" if i == 2 else "dataflow_canvas", dsl={} if i == 3 else definition()))
            db.commit()
        for key in keys:
            public = request_api(env, "GET", "/pipelines/" + key)
            assert public.status_code == 200 and public.json() == {"code": 102, "message": "pipeline not found"}
        data = create(env, parse_type=2, pipeline_id=keys[0])
        path = "/datasets/" + data["id"]
        for key in keys[1:]:
            for method, endpoint, body in [
                ("POST", "/datasets", {"name": "denied-" + key, "parse_type": 2, "pipeline_id": key}),
                ("PUT", path, {"pipeline_id": key}),
            ]:
                response = request_api(env, method, endpoint, credential=env["keys"][0], payload=body)
                assert response.json()["code"] != 0 and "Dataset pipeline" in response.text
                assert stored(env, data["id"])["pipeline_id"] == keys[0]
        api(env, "PUT", path, {"pipeline_id": ""})
        assert not stored(env, data["id"])["pipeline_id"]
    finally:
        with env["engine"].begin() as conn:
            conn.execute(sa.delete(UserCanvas).where(UserCanvas.id.in_(keys)))
        with env["engine"].connect() as conn:
            assert conn.scalar(sa.select(UserCanvas.id).where(UserCanvas.id.in_(keys))) is None


def test_dataset_pipeline_parameters_round_trip_and_reset(contracts: dict[str, Any]) -> None:
    env = contracts
    keys = [uuid4().hex for _ in range(3)]
    env["contract_record"]["canvases"] = keys
    env["save_record"]()
    base = Path(__file__).parents[2] / "agent/templates"
    general = json.loads((base / "ingestion_pipeline_general.json").read_text())["dsl"]
    second = json.loads((base / "ingestion_pipeline_qa.json").read_text())["dsl"]
    parser = next(key for key in general["components"] if key.startswith("Parser:"))
    extractor = next(key for key in general["components"] if key.startswith("Extractor:"))
    huge = copy.deepcopy(general)
    huge["components"][parser]["obj"]["params"]["pdf"]["prompt"] = "a" * 65536
    try:
        with Session(env["engine"]) as db:
            for key, dsl in zip(keys, [general, {"dsl": second}, huge], strict=True):
                db.add(UserCanvas(id=key, user_id=env["users"][0], title=key, canvas_category="dataflow_canvas", dsl=dsl))
            db.execute(sa.update(Tenant).where(Tenant.id == env["users"][0]).values(llm_id="tenant-default"))
            db.commit()

        fallback = create(env, parse_type=2, pipeline_id=keys[0], parser_config={extractor: {"llm_id": ""}})
        assert stored(env, fallback["id"])["parser_config"][extractor]["llm_id"] == "tenant-default"
        source = uuid4().hex
        first = create(
            env,
            parse_type=2,
            pipeline_id=keys[0],
            parser_config={parser: {"pdf": {"remove_toc": True}}, extractor: {"auto_questions": 3, "auto_tags": 2, "tag_file_id": source, "llm_id": "a@b@east@OpenAI"}},
        )
        path = "/datasets/" + first["id"]
        cfg = stored(env, first["id"])["parser_config"]
        assert first["parser_config"] == cfg
        assert "File" not in cfg and "outputs" not in cfg[parser] and "chunk_token_num" not in cfg
        assert cfg[parser]["pdf"] == {**general["components"][parser]["obj"]["params"]["pdf"], "remove_toc": True}
        assert cfg[extractor]["llm_id"] == "a@b@east@OpenAI" and cfg[extractor]["auto_questions"] == 3
        assert cfg[extractor]["auto_tags"] == 2 and cfg[extractor]["tag_file_id"] == source
        patch = {parser: {"pdf": {"output_format": "markdown"}}, extractor: {"auto_questions": 0, "auto_tags": 0}}
        changed = api(env, "PUT", path, {"parser_config": patch})["data"]
        cfg = stored(env, first["id"])["parser_config"]
        assert changed["parser_config"] == cfg
        assert cfg[extractor]["auto_questions"] == 0 and cfg[parser]["pdf"]["remove_toc"] is True and cfg[parser]["pdf"]["output_format"] == "markdown"
        assert cfg[extractor]["auto_tags"] == 0 and cfg[extractor]["tag_file_id"] == source
        assert cfg[extractor]["llm_id"] == "a@b@east@OpenAI"
        api(env, "PUT", path, {"pipeline_id": keys[0], "description": "keep"})
        assert stored(env, first["id"])["parser_config"] == cfg
        with Session(env["engine"]) as db:
            assert db.get(UserCanvas, keys[0]).dsl == general

        for payload in [
            {"pipeline_id": keys[2]},
            {"parser_config": {parser: {"pdf": {"prompt": "a" * 65000}}}},
            {"parser_config": {parser: {"pdf": {"output_format": "invalid"}}}},
            {"parser_config": {extractor: {"auto_questions": -1}}},
            {"parser_config": {extractor: {"llm_id": 7}}},
            {"parser_config": {parser: {"outputs": {}}}},
            {"parser_config": {"File": {"name": "changed"}}},
            {"parser_config": {"Parser:missing": {"pdf": {}}}},
        ]:
            before = sql_state(env)
            denied = request_api(env, "PUT", path, credential=env["keys"][0], payload={**payload, "description": "denied"})
            assert denied.status_code == 200 and denied.json()["code"] != 0, denied.text[:256]
            assert sql_state(env) == before
        denied = request_api(env, "POST", "/datasets", credential=env["keys"][0], payload={"name": "oversize", "parse_type": 2, "pipeline_id": keys[2]})
        assert denied.status_code == 200 and denied.json()["code"] != 0
        assert sql_state(env) == before

        other = next(key for key in second["components"] if key.startswith("Parser:"))
        api(env, "PUT", path, {"pipeline_id": keys[1], "parser_config": {other: {"pdf": {"remove_toc": False}}}})
        row = stored(env, first["id"])
        assert row["pipeline_id"] == keys[1] and extractor not in row["parser_config"]
        assert row["parser_config"][other]["pdf"]["remove_toc"] is False
        api(env, "PUT", path, {"pipeline_id": ""})
        row = stored(env, first["id"])
        assert not row["pipeline_id"] and row["parser_config"]["chunk_token_num"] == 512
        assert not set(row["parser_config"]) & set(second["components"])
    finally:
        with env["engine"].begin() as conn:
            conn.execute(sa.delete(UserCanvas).where(UserCanvas.id.in_(keys)))
            conn.execute(sa.update(Tenant).where(Tenant.id == env["users"][0]).values(llm_id=""))
            assert not conn.scalar(sa.select(sa.func.count()).select_from(UserCanvas).where(UserCanvas.id.in_(keys)))


def test_existing_pipeline_edits_preserve_effective_families(existing_pipeline: tuple[dict[str, Any], str, str]) -> None:
    env, dataset, key = existing_pipeline
    path = "/datasets/" + dataset
    doc = {"doc": {"output_format": "json"}}
    pdf = {"parse_method": "plain_text", "output_format": "markdown"}
    shared = {"llm_id": "preserve", "future": ["kept"]}
    for old, expected in [
        ({}, {"pdf": pdf}),
        ({"Parser": doc}, {**doc, "pdf": pdf}),
        ({"Parser": {"pdf": {}}}, {"pdf": {}}),
        ({"Parser": {"pdf": {"output_format": "json"}}}, {"pdf": {"output_format": "json"}}),
        ({"Parser": {"setups": {**doc, "pdf": {"parse_method": "plain_text"}}}}, {**doc, "pdf": {"parse_method": "plain_text"}}),
        ({"Parser": {"setups": {**doc, "pdf": pdf}, "pdf": {"output_format": "json"}}}, {**doc, "pdf": {"output_format": "json"}}),
    ]:
        with env["engine"].begin() as db:
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(parser_config={**shared, **old}))
        result = api(env, "PUT", path, {"pipeline_id": key, "parser_config": {"Parser": {"pdf": {"remove_toc": True}}}})
        expected["pdf"] = {**expected["pdf"], "remove_toc": True}
        row = stored(env, dataset)
        assert row["pipeline_id"] == key
        assert row["parser_config"] == result["data"]["parser_config"] == api(env, "GET", path)["data"]["parser_config"] == {**shared, "Parser": expected}
    before = sql_state(env)
    for params in [{"pdf": {"output_format": "text"}}, {"setups": []}, {"setups": {"outputs": {"text": "runtime"}}}]:
        denied = request_api(env, "PUT", path, credential=env["keys"][0], payload={"parser_config": {"Parser": params}})
        assert denied.status_code == 200 and denied.json()["code"] != 0
        assert sql_state(env) == before


def test_pipeline_edit_merges_after_concurrent_dataset_commit(existing_pipeline: tuple[dict[str, Any], str, str]) -> None:
    from time import monotonic, sleep

    env, dataset, _ = existing_pipeline
    path = "/datasets/" + dataset
    # Keep the first edit uncommitted until the real HTTP writer waits on it.
    with ThreadPoolExecutor(max_workers=1) as pool, Session(env["engine"]) as writer:
        config = stored(env, dataset)["parser_config"]
        config["TokenChunker"]["chunk_token_size"] = 384
        writer.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(parser_config=config))
        pending = pool.submit(api, env, "PUT", path, {"parser_config": {"Parser": {"pdf": {"remove_toc": True}}}})
        deadline = monotonic() + 10
        while not writer.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))")):
            assert not pending.done() and monotonic() < deadline
            writer.execute(sa.text("SELECT pg_stat_clear_snapshot()"))
            sleep(0.02)
        writer.commit()
        saved = pending.result(timeout=15)["data"]
    config["Parser"]["pdf"]["remove_toc"] = True
    assert saved["parser_config"] == stored(env, dataset)["parser_config"] == api(env, "GET", path)["data"]["parser_config"] == config


def test_pipeline_team_read_and_owner_update_are_distinct(existing_pipeline: tuple[dict[str, Any], str, str]) -> None:
    env, dataset, _ = existing_pipeline
    path = "/datasets/" + dataset
    patch = {"parser_config": {"TokenChunker": {"chunk_token_size": 128}}}
    before = sql_state(env)
    assert request_api(env, "GET", path, credential=env["jwt"][2]).json()["code"] == 0
    for actor in (1, 2):
        denied = request_api(env, "PUT", path, credential=env["jwt"][actor], payload=patch)
        assert denied.status_code == 200 and denied.json()["code"] == 102
        assert sql_state(env) == before
    response = request_api(env, "PUT", path, credential=env["jwt"][0], payload=patch)
    assert response.status_code == 200 and response.json()["code"] == 0
    assert stored(env, dataset)["parser_config"]["TokenChunker"] == patch["parser_config"]["TokenChunker"]


def test_team_member_settings_and_revocation(contracts: dict[str, Any]) -> None:
    env = contracts
    owner, _, member = env["users"]
    dataset = env["datasets"][0]
    path = "/datasets/" + dataset
    document = f"{path}/documents/{env['documents'][0]}/metadata/config"
    metadata = path + "/metadata/config"
    definitions = [{"key": "topic", "type": "string"}]
    with env["engine"].begin() as db:
        db.execute(sa.update(UserTenant).where(UserTenant.tenant_id == owner, UserTenant.user_id == member).values(role="normal"))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(permission="team"))

    def member_request(endpoint: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        response = request_api(env, "GET" if data is None else "PUT", endpoint, credential=env["jwt"][2], payload=data)
        assert response.status_code == 200, response.text
        return response.json()

    assert member_request(path, {"description": "shared"})["code"] == 0
    assert stored(env, dataset)["description"] == "shared"
    assert member_request(metadata, {"enabled": True, "metadata": definitions})["code"] == 0
    assert member_request(metadata)["data"]["metadata"] == definitions
    assert member_request(document, {"metadata": definitions})["code"] == 0
    state = sql_state(env)
    assert state[Knowledgebase.__tablename__][dataset]["parser_config"]["metadata"] == definitions
    assert state[Document.__tablename__][env["documents"][0]]["parser_config"]["metadata"] == definitions
    assert member_request(path, {"description": "rejected", "permission": "me"})["code"] != 0
    assert sql_state(env) == state
    for patch in [{"permission": "me"}, {"doc_num": 987}]:
        denied = request_api(env, "PUT", path, credential=env["jwt"][2], payload={"description": "rejected", "ext": patch})
        assert denied.status_code == 422 and sql_state(env) == state

    for permission, role, status in [("me", "normal", "1"), ("team", "normal", "0"), ("team", "invite", "1")]:
        with env["engine"].begin() as db:
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(permission=permission))
            db.execute(sa.update(UserTenant).where(UserTenant.tenant_id == owner, UserTenant.user_id == member).values(role=role, status=status))
        before = sql_state(env)
        assert member_request(path, {"description": "rejected"})["code"] != 0
        assert member_request(metadata)["code"] != 0
        for endpoint in [document, metadata]:
            assert member_request(endpoint, {"metadata": []})["code"] != 0
        assert sql_state(env) == before

    assert api(env, "PUT", path, {"permission": "me"})["code"] == 0
    assert stored(env, dataset)["permission"] == "me"


def test_member_rename_is_scoped_to_dataset_owner(contracts: dict[str, Any]) -> None:
    env = contracts
    owner, _, member = env["users"]
    dataset, sibling = env["datasets"][:2]
    old = stored(env, dataset)["name"]
    conflict = stored(env, sibling)["name"].upper()
    member_dataset = create(env)
    target = member_dataset["name"]
    folders = [uuid4().hex for _ in range(3)]
    env["contract_record"]["files"].extend(folders)
    env["save_record"]()
    with Session(env["engine"]) as db:
        db.execute(sa.update(UserTenant).where(UserTenant.tenant_id == owner, UserTenant.user_id == member).values(role="normal"))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(permission="team"))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == member_dataset["id"]).values(tenant_id=member, created_by=member))
        for key, tenant, source in zip(folders, [owner, member, owner], [FileSource.KNOWLEDGEBASE, FileSource.KNOWLEDGEBASE, ""], strict=True):
            db.add(File(id=key, parent_id=tenant, tenant_id=tenant, created_by=tenant, name=old, type="folder", source_type=source))
        db.commit()

    def rename(name: str) -> dict[str, Any]:
        response = request_api(env, "PUT", "/datasets/" + dataset, payload={"name": name}, credential=env["jwt"][2])
        assert response.status_code == 200, response.text
        return response.json()

    def verify(expected: str) -> None:
        assert stored(env, dataset)["name"] == expected
        with env["engine"].connect() as db:
            rows = db.execute(sa.select(File.id, File.name).where(File.id.in_(folders))).all()
            assert dict(rows) == dict(zip(folders, [expected, old, old], strict=True))

    assert "already exists" in rename(conflict)["message"]
    verify(old)
    assert rename(target)["code"] == 0
    verify(target)
    with env["engine"].begin() as db:
        db.execute(sa.update(UserTenant).where(UserTenant.tenant_id == owner, UserTenant.user_id == member).values(status="0"))
    assert rename("forbidden")["code"] != 0
    verify(target)


def test_dataset_compilation_defaults_are_scoped_and_replaceable(contracts: dict[str, Any]) -> None:
    env = contracts
    field = "compilation_template_group_id"
    owned, foreign = uuid4().hex, uuid4().hex
    env["contract_record"]["groups"] = [owned, foreign]
    env["save_record"]()
    try:
        with Session(env["engine"]) as db:
            for key, owner in zip((owned, foreign), env["users"][:2], strict=True):
                db.add(CompilationTemplateGroup(id=key, name=key, tenant_id=owner, scope="file", templates=[{"id": key, "kind": "timeline", "config": {}}]))
            db.commit()
        data = create(env, parser_config={field: [" " + owned, owned]})
        path = "/datasets/" + data["id"]
        assert stored(env, data["id"])["parser_config"][field] == [owned]
        for method, endpoint, body in [
            ("POST", "/datasets", {"name": "denied-" + foreign, "parser_config": {field: [foreign]}}),
            ("PUT", path, {"parser_config": {field: [foreign]}}),
            ("PUT", path, {"parser_config": {field: [uuid4().hex]}}),
        ]:
            response = request_api(env, method, endpoint, credential=env["keys"][0], payload=body)
            assert response.json()["code"] != 0 and "Unknown compilation group" in response.text
            assert stored(env, data["id"])["parser_config"][field] == [owned]
        api(env, "PUT", path, {"parser_config": {field: []}})
        assert stored(env, data["id"])["parser_config"][field] == []
        with Session(env["engine"]) as db:
            assert db.scalar(sa.select(Knowledgebase.id).where(Knowledgebase.name == "denied-" + foreign)) is None
    finally:
        with env["engine"].begin() as conn:
            conn.execute(sa.delete(CompilationTemplateGroup).where(CompilationTemplateGroup.id.in_([owned, foreign])))
        with env["engine"].connect() as conn:
            assert conn.scalar(sa.select(CompilationTemplateGroup.id).where(CompilationTemplateGroup.id.in_([owned, foreign]))) is None


def test_create_dutch_from_language_setting(contracts: dict[str, Any]) -> None:
    data = create(contracts, language="Dutch")
    assert stored(contracts, data["id"])["language"] == "Dutch"
    assert data["language"] == "Dutch"


def test_update_content_language_preserves_other_settings(contracts: dict[str, Any]) -> None:
    data = create(contracts, language="Dutch")
    key = data["id"]
    path = f"/datasets/{key}"
    before = stored(contracts, key)
    for lang in ("Chinese", "English"):
        changed = api(contracts, "PUT", path, {"language": lang})["data"]
        assert changed["language"] == lang
        assert api(contracts, "GET", path)["data"]["language"] == lang
        db = stored(contracts, key)
        assert db["language"] == lang
        assert all(db[field] == before[field] for field in ("parser_id", "pipeline_id", "parser_config", "name"))
    api(contracts, "PUT", path, {"description": "kept"})
    assert stored(contracts, key)["language"] == "English"


def test_create_avatar_defaults_and_duplicate_http_sql(contracts: dict[str, Any]) -> None:
    env = contracts
    for avatar in [None, "", "data:image/png;base64,aGVsbG8="]:
        data = create(env, avatar=avatar, embedding_model=None, description="")
        row = stored(env, data["id"])
        assert row["avatar"] == data["avatar"] == avatar
        assert row["description"] == data["description"] == ""
        assert row["parser_id"] == data["chunk_method"] == "naive"
        assert data["parser_config"] == row["parser_config"]
        assert not {"raptor", "graphrag"} & data["parser_config"].keys()
        duplicate = create(env, name=data["name"])
        assert duplicate["id"] != data["id"]
        assert duplicate["name"] == stored(env, duplicate["id"])["name"] == data["name"] + "(1)"
        assert stored(env, data["id"]) == row


def test_retrieval_weights_and_ext_rejection(contracts: dict[str, Any]) -> None:
    env = contracts
    data = create(env, language="Dutch")
    path = "/datasets/" + data["id"]
    patch = {"similarity_threshold": 0, "vector_similarity_weight": 1, "description": "Saved"}
    api(env, "PUT", path, patch)
    get = api(env, "GET", path)["data"]
    row = stored(env, data["id"])
    assert all(row[key] == get[key] == value for key, value in patch.items())
    before = sql_state(env)
    for invalid in [
        {"ext": {}},
        {"ext": {"language": "German"}},
        {"parser_config": {"ext": {"chunk_token_num": 42}}},
        {"parser_config": {"raptor": {"ext": {"tree_builder": "psi"}}}},
        {"language": "x" * 33},
    ]:
        for method, url in [("POST", "/datasets"), ("PUT", path)]:
            response = request_api(env, method, url, credential=env["keys"][0], payload={"name": "not saved", **invalid})
            assert response.status_code == 422, response.text
            assert sql_state(env) == before
    for params in [{"ext": "{}"}, {"keywords": "match", "ext": '{"keywords":"different"}'}, {"type": "filter", "ext": "{}"}, {"unknown": 1}, [("keywords", "a"), ("keywords", "b")]]:
        response = request_api(env, "GET", "/datasets", credential=env["keys"][0], params=params)
        assert response.status_code == 200 and response.json()["code"] == 101, response.text
    assert sql_state(env) == before


def test_dataset_names_are_unique_within_active_tenant(contracts: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.orm import sessionmaker

    from api import apps
    from api.db.db_models import get_db

    env = contracts
    name = "Sales-" + uuid4().hex
    first = create(env, name=name)
    target = create(env)
    sessions = sessionmaker(env["engine"], expire_on_commit=False)

    def scratch_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    monkeypatch.setattr(apps, "SessionLocal", sessions)
    monkeypatch.setitem(apps.app.dependency_overrides, get_db, scratch_db)
    conflict = name.swapcase()
    expected = {"code": 102, "message": f"Dataset name '{conflict}' already exists"}
    for number in (1, 2):
        created = create(env, name=" " + conflict + " ")
        assert created["name"] == f"{conflict}({number})"
        assert stored(env, created["id"])["name"] == created["name"]
        assert created["id"] != first["id"]
    before = sql_state(env)
    canonical = request_api(env, "PUT", "/datasets/" + target["id"], credential=env["keys"][0], payload={"name": " " + conflict + " "})
    assert canonical.status_code == 200 and canonical.json() == expected
    assert sql_state(env) == before
    for method, suffix in [("POST", "/"), ("PUT", "/" + target["id"])]:
        legacy = requests.request(method, env["base"] + "/v1/dataset" + suffix, headers={"Authorization": "Bearer " + env["jwt"][0]}, json={"name": conflict}, timeout=30)
        assert legacy.status_code == 200 and legacy.json() == expected
        assert sql_state(env) == before

    # A case-only rename belongs to the same row, even with another tenant's homonym.
    foreign = request_api(env, "POST", "/datasets", credential=env["keys"][1], payload={"name": conflict})
    assert foreign.status_code == 200 and foreign.json()["code"] == 0
    assert stored(env, foreign.json()["data"]["id"])["tenant_id"] == env["users"][1]
    api(env, "PUT", "/datasets/" + first["id"], {"name": conflict})
    assert stored(env, first["id"])["name"] == conflict
    with env["engine"].begin() as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == first["id"]).values(status="0"))
    replacement = create(env, name=name)
    assert replacement["id"] != first["id"]
    assert stored(env, first["id"])["status"] == "0"


def test_dataset_concurrent_name_conflicts_leave_no_side_effects(contracts: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    env = contracts
    winner, other = create(env), create(env)
    folder = uuid4().hex
    env["contract_record"]["files"].append(folder)
    env["save_record"]()
    owner = env["users"][0]
    with Session(env["engine"]) as db:
        db.add(File(id=folder, parent_id=owner, tenant_id=owner, created_by=owner, name=other["name"], type="folder", source_type=FileSource.KNOWLEDGEBASE))
        db.commit()
    # Model the same stale read taken by two requests. Both writes hit the real index.
    monkeypatch.setattr(knowledgebase_service.KnowledgebaseService, "name_exists", lambda *_args, **_kw: False)
    monkeypatch.setenv("DOC_ENGINE", "elasticsearch")
    store = Mock()
    monkeypatch.setattr(settings, "docStoreConn", store)
    before = sql_state(env)
    name = winner["name"].upper()
    for method, path, payload in [("POST", "/datasets", {"name": name}), ("PUT", "/datasets/" + other["id"], {"name": name, "pagerank": 40})]:
        response = request_api(env, method, path, credential=env["keys"][0], payload=payload)
        assert response.status_code == 200 and response.json() == {"code": 102, "message": f"Dataset name '{name}' already exists"}
        assert sql_state(env) == before
    store.update.assert_not_called()
    with env["engine"].connect() as reader:
        assert reader.scalar(sa.select(File.name).where(File.id == folder)) == other["name"]
    renamed = other["name"].upper()
    api(env, "PUT", "/datasets/" + other["id"], {"name": renamed})
    with env["engine"].connect() as reader:
        assert reader.scalar(sa.select(File.name).where(File.id == folder)) == renamed


@pytest.mark.parametrize("legacy", ["knowledge_graph", "tag"])
def test_public_builtin_catalog_legacy_reads_and_scope(contracts: dict[str, Any], legacy: str) -> None:
    env = contracts
    data = create(env)
    path = "/datasets/" + data["id"]
    with env["engine"].begin() as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == data["id"]).values(parser_id=legacy))
    before = sql_state(env)
    response = request_api(env, "GET", "/pipelines", params={"type": "builtin"})
    assert response.status_code == 200
    catalog = response.json()["data"]
    assert catalog["total"] == len(catalog["canvas"]) == 13
    assert any(item["id"] == "general" and item["enabled"] is True for item in catalog["canvas"])
    assert all(item["id"] not in {"naive", "knowledge_graph", "tag"} and "dsl" not in item and "parser_id" not in item for item in catalog["canvas"])
    assert request_api(env, "GET", "/pipelines/tag").json() == {"code": 102, "message": "pipeline not found"}
    detail = request_api(env, "GET", "/pipelines/general").json()["data"]
    assert set(detail) == {"dsl"} and detail["dsl"]["components"]["File"]
    assert request_api(env, "GET", "/pipelines/" + data["id"]).json() == {"code": 102, "message": "pipeline not found"}
    assert request_api(env, "GET", "/pipelines", params={"type": "user"}).status_code == 400
    denied = request_api(env, "PUT", path, payload={"chunk_method": "general"})
    assert denied.status_code == 401
    assert sql_state(env) == before
    assert api(env, "PUT", path, {"description": "retained"})["data"]["chunk_method"] == legacy
    assert stored(env, data["id"])["parser_id"] == legacy
    assert api(env, "PUT", path, {"chunk_method": "general"})["data"]["chunk_method"] == "general"
    assert stored(env, data["id"])["parser_config"]["chunk_token_num"] == 512


def test_retired_tag_is_not_a_write_option_on_elasticsearch(contracts: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = contracts
    monkeypatch.setenv("DOC_ENGINE", "elasticsearch")
    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", False)
    target = create(env)
    before = sql_state(env)
    for method, url in [("POST", "/datasets"), ("PUT", "/datasets/" + target["id"])]:
        response = request_api(env, method, url, credential=env["keys"][0], payload={"name": "disabled-tag", "chunk_method": "tag"})
        assert response.status_code == 422, response.text
        assert sql_state(env) == before


def test_create_parser_methods_and_valid_matrices_http_sql(contracts: dict[str, Any]) -> None:
    env = contracts
    update_target = create(env)
    for method in ["naive", "general", "audio", "book", "email", "laws", "manual", "one", "paper", "picture", "presentation", "qa", "table", "resume"]:
        data = create(env, chunk_method=method)
        assert stored(env, data["id"])["parser_id"] == data["chunk_method"] == method
        updated = api(env, "PUT", "/datasets/" + update_target["id"], {"chunk_method": method})["data"]
        assert stored(env, update_target["id"])["parser_id"] == updated["chunk_method"] == method
    for name, config in CREATE_VALID_PARSER_CASES:
        data = create(env, name="matrix_" + name, parser_config=config)
        row = stored(env, data["id"])
        assert row["parser_config"] == data["parser_config"]
        for key, value in config.items():
            if key == "parent_child":
                assert row["parser_config"]["enable_children"] == value.get("use_parent_child", False)
                if "children_delimiter" in value:
                    assert row["parser_config"]["children_delimiter"] == (value["children_delimiter"] if value.get("use_parent_child", False) else "")
            elif isinstance(value, dict):
                assert all(row["parser_config"][key][k] == v for k, v in value.items())
            else:
                assert row["parser_config"][key] == value


def test_invalid_create_and_update_have_zero_sql_effect(contracts: dict[str, Any]) -> None:
    env = contracts
    data = create(env)
    for method, path, cases in [
        ("POST", "/datasets", CREATE_INVALID_PARSER_CASES),
        ("PUT", "/datasets/" + data["id"], UPDATE_INVALID_PARSER_CASES),
    ]:
        for config, _ in cases:
            before = sql_state(env)
            payload = {"parser_config": config, **({"name": "denied"} if method == "POST" else {})}
            response = request_api(env, method, path, credential=env["keys"][0], payload=payload)
            assert response.status_code == 422, response.text
            assert sql_state(env) == before
    invalid = [
        {"avatar": " "},
        {"avatar": []},
        {"avatar": "data:image/svg+xml;base64,abc"},
        {"avatar": "a" * 65536},
        {"name": " "},
        {"name": None},
        {"permission": "ME"},
        {"permission": None},
        {"chunk_method": "unknown"},
        {"chunk_method": "knowledge_graph"},
        {"ext": {"parser_id": "knowledge_graph"}},
        {"ext": {"chunk_method": "unknown"}},
        {"pagerank": -1},
        {"pagerank": None},
        {"pagerank": True},
        {"description": "a" * 65536},
        {"embedding_model": "bad"},
        {"id": "forged"},
        *({"ext": {field: "forged"}} for field in ("id", "tenant_id", "created_by", "status")),
    ]
    for payload in invalid:
        before = sql_state(env)
        response = request_api(env, "POST", "/datasets", credential=env["keys"][0], payload={"name": "invalid-create", **payload})
        assert response.status_code == 422, response.text
        assert sql_state(env) == before
        before = sql_state(env)
        response = request_api(env, "PUT", "/datasets/" + data["id"], credential=env["keys"][0], payload=payload)
        assert response.status_code == 422, response.text
        assert sql_state(env) == before
    for extension in [{"chunk_token_num": 0}, {"built_in_metadata": [{"type": "string"}]}]:
        for wrapped in [False, True]:
            payload = {"parser_config": {"ext": extension}}
            if wrapped:
                payload = {"ext": payload}
            before = sql_state(env)
            response = request_api(env, "PUT", "/datasets/" + data["id"], credential=env["keys"][0], payload=payload)
            assert response.status_code == 422, response.text
            assert sql_state(env) == before


def test_update_partial_parser_avatar_omission_and_methods_http_sql(contracts: dict[str, Any]) -> None:
    env = contracts
    data = create(env, avatar="data:image/png;base64,abc", description="retain", parser_config={"raptor": {"max_token": 512}, "built_in_metadata": [{"key": "title"}]})
    path = "/datasets/" + data["id"]
    before = stored(env, data["id"])
    for legacy in [{"ext": {"parser_config": {}}}, {"parser_config": {}, "ext": {"parser_config": {"chunk_token_num": 777}}}]:
        denied = request_api(env, "PUT", path, credential=env["keys"][0], payload=legacy)
        assert denied.status_code == 422 and stored(env, data["id"]) == before
    for noop in [{"parser_config": {}}, {"parser_config": None}]:
        original = stored(env, data["id"])
        response = api(env, "PUT", path, noop)["data"]
        assert response["parser_config"] == original["parser_config"]
        assert stored(env, data["id"]) == original
    empty = request_api(env, "PUT", path, credential=env["keys"][0], payload={})
    assert empty.status_code == 200 and empty.json()["code"] == 102
    assert stored(env, data["id"]) == original
    for patch in [{"description": "updated"}, {"avatar": ""}, {"avatar": None}, {"parser_config": {}}, {"parser_config": None}]:
        result = api(env, "PUT", path, patch)["data"]
        row = stored(env, data["id"])
        assert row["parser_config"] == before["parser_config"] == result["parser_config"]
        assert row["embd_id"] == before["embd_id"] and row["parser_id"] == before["parser_id"]
    for name, patch in UPDATE_VALID_PARSER_CASES:
        api(env, "PUT", path, {"parser_config": patch})
        row = stored(env, data["id"])
        for key, value in patch.items():
            if isinstance(value, dict):
                assert all(row["parser_config"][key][k] == v for k, v in value.items()), name
            else:
                assert row["parser_config"][key] == value, name
    for patch in [{"raptor": {"future_key": 0}}, {"built_in_metadata": []}, {"future_key": []}]:
        original = copy.deepcopy(stored(env, data["id"])["parser_config"])
        api(env, "PUT", path, {"parser_config": patch})
        actual = stored(env, data["id"])["parser_config"]
        for key in original.keys() - patch.keys():
            assert actual[key] == original[key]
        for key, value in patch.items():
            assert actual[key] == ({**original.get(key, {}), **value} if isinstance(value, dict) else value)
    api(env, "PUT", path, {"chunk_method": "qa", "parser_config": None})
    assert stored(env, data["id"])["parser_config"] == {"table_context_size": 0, "image_context_size": 0}
    api(env, "PUT", path, {"language": "English", "connectors": [], "permission": "team"})
    assert stored(env, data["id"])["language"] == "English"
    assert stored(env, data["id"])["permission"] == "team"


def test_real_auth_foreign_and_payload_denials(contracts: dict[str, Any]) -> None:
    env = contracts
    data = create(env)
    for method, path, payload in [
        ("GET", "/datasets", None),
        ("GET", "/datasets/" + data["id"], None),
        ("PUT", "/datasets/" + data["id"], {"name": "denied"}),
        ("DELETE", "/datasets", {"ids": [data["id"]]}),
        ("POST", "/datasets", {"name": "denied"}),
    ]:
        for credential in [None, "invalid-token"]:
            before = sql_state(env)
            response = request_api(env, method, path, credential=credential, payload=payload)
            assert response.status_code == 401 and response.json()["retcode"] == 109
            assert sql_state(env) == before
        if method in ["PUT", "DELETE"] or (method == "GET" and path != "/datasets"):
            before = sql_state(env)
            response = request_api(env, method, path, credential=env["keys"][1], payload=payload)
            assert response.status_code == 200 and response.json()["code"] == 102, response.text
            assert sql_state(env) == before
    import requests

    for method, path in [("POST", "/datasets"), ("PUT", "/datasets/" + data["id"]), ("DELETE", "/datasets")]:
        for content, content_type in [("invalid", "application/json"), ('"text"', "application/json"), ('{"name":"bad"}', "text/xml")]:
            before = sql_state(env)
            response = requests.request(method, env["base"] + "/api/v1" + path, headers={"Authorization": "Bearer " + env["keys"][0], "Content-Type": content_type}, data=content, timeout=30)
            assert response.status_code == 422, response.text
            assert sql_state(env) == before


def test_list_pagination_sort_filter_concurrency_sql(contracts: dict[str, Any]) -> None:
    env = contracts
    with ThreadPoolExecutor(max_workers=4) as pool:
        created = list(pool.map(lambda i: create(env, name=f"parallel_{i}"), range(8)))
    ids = {data["id"] for data in created}
    rows = sql_state(env)[Knowledgebase.__tablename__]
    assert len(ids) == 8 and ids <= rows.keys()
    assert {rows[identifier]["name"] for identifier in ids} == {f"parallel_{i}" for i in range(8)}
    before = sql_state(env)
    for orderby, desc in (("create_time", False), ("update_time", True)):
        expected = sorted(ids, key=lambda key: (rows[key][orderby], key), reverse=desc)
        for page in [1, 2, 3, 4]:
            result = api(env, "GET", "/datasets", params={"keywords": "parallel_", "orderby": orderby, "desc": str(desc).lower(), "page": page, "page_size": 3})
            assert result["total_datasets"] == 8
            assert [row["id"] for row in result["data"]] == expected[(page - 1) * 3 : page * 3]
    for data in created:
        result = api(env, "GET", "/datasets", params={"id": data["id"], "name": data["name"]})
        assert [row["id"] for row in result["data"]] == [data["id"]]
        assert api(env, "GET", "/datasets/" + data["id"])["data"]["id"] == data["id"]
    assert api(env, "GET", "/datasets", params={"id": created[0]["id"], "name": created[1]["name"]})["data"] == []
    for params, status in [({"page": 0}, 422), ({"page_size": 0}, 422), ({"desc": "unknown"}, 422), ({"orderby": "unknown"}, 200), ({"orderby": "name"}, 200), ({"id": env["datasets"][2]}, 200)]:
        response = request_api(env, "GET", "/datasets", credential=env["keys"][0], params=params)
        assert response.status_code == status
        if status == 200:
            assert response.json()["code"] == 102
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: api(env, "GET", "/datasets", params={"keywords": "parallel_", "page_size": 100}), range(12)))
    assert all({row["id"] for row in result["data"]} == ids and result["total_datasets"] == 8 for result in results)
    assert sql_state(env) == before


def attach_files(env: dict[str, Any], documents: list[str]) -> None:
    record = env["contract_record"]
    files, links = [uuid4().hex for _ in documents], [uuid4().hex for _ in documents]
    record["files"].extend(files)
    record["links"].extend(links)
    env["save_record"]()
    with Session(env["engine"]) as db:
        for file, link, document in zip(files, links, documents, strict=True):
            db.add(
                File(id=file, parent_id=env["users"][0], tenant_id=env["users"][0], created_by=env["users"][0], name="contract.txt", type=FileType.VIRTUAL.value, source_type=FileSource.KNOWLEDGEBASE)
            )
            db.add(File2Document(id=link, file_id=file, document_id=document))
        db.commit()


def test_status_aliases_both_paths_match_independent_sql(contracts: dict[str, Any]) -> None:
    env = contracts
    dataset, owner = env["datasets"][0], env["users"][0]
    docs = [uuid4().hex for _ in range(5)]
    env["documents"].extend(docs)
    env["contract_record"]["documents"] = env["documents"]
    env["save_record"]()
    with Session(env["engine"]) as db:
        for index, identifier in enumerate(docs):
            db.add(Document(id=identifier, kb_id=dataset, created_by=owner, name=f"status_{index}.txt", parser_id="naive" if index % 2 else "book", type="txt", suffix="txt", run=str(index)))
        db.commit()
    attach_files(env, docs)
    before = sql_state(env)
    path = f"/datasets/{dataset}/documents"
    for alias in ["run", "run_status", "run[]", "run_status[]"]:
        for value, statuses in [(" done ", ["3"]), (" 0 ", ["0"]), ("", [str(i) for i in range(5)]), ("  ", [str(i) for i in range(5)])]:
            params = [(alias, value), ("keywords", "status_")]
            with env["engine"].connect() as db:
                expected = dict(db.execute(sa.select(Document.id, Document.parser_id).where(Document.id.in_(docs), Document.run.in_(statuses))).tuples().all())
            listed = api(env, "GET", path, params=params)["data"]
            aggregated = api(env, "GET", path, params=params + [("type", "filter")])["data"]
            assert {row["id"]: row["chunk_method"] for row in listed["docs"]} == expected
            assert listed["total"] == aggregated["total"] == len(expected)
            assert set(aggregated["filter"]["run_status"]) == set(statuses)
        for mode in [[], [("type", "filter")]]:
            response = request_api(env, "GET", path, credential=env["keys"][0], params=[(alias, " bogus ")] + mode)
            assert response.status_code == 200 and response.json() == {"code": 102, "message": "Invalid filter run status conditions: bogus"}
    mixed = api(env, "GET", path, params=[("run", " 0 "), ("run_status[]", "done"), ("run[]", ""), ("keywords", "status_")])["data"]
    assert {row["id"] for row in mixed["docs"]} == {docs[0], docs[3]} and mixed["total"] == 2
    assert sql_state(env) == before


def test_dataset_embedding_labels_keep_registered_ids_private_to_owner(contracts: dict[str, Any]) -> None:
    env = contracts
    owner, foreign, member = env["users"]
    dataset = env["datasets"][0]
    keys = [uuid4().hex for _ in range(5)]
    env["contract_record"]["models"].extend(keys)
    env["save_record"]()
    with Session(env["engine"]) as db:
        for index, key in enumerate(keys):
            register_model(
                db,
                tenant_id=foreign if index == 2 else owner,
                provider_name="Ollama",
                instance_name=f"node-{index}",
                model_name="same-name",
                model_types=("chat",) if index == 3 else ("embedding",),
                status="inactive" if index == 4 else "active",
                identifier=key,
            )
        db.execute(sa.update(UserTenant).where(UserTenant.tenant_id == owner, UserTenant.user_id == member).values(role="normal"))
        db.commit()

    def listed(credential: str) -> dict[str, Any]:
        response = request_api(env, "GET", "/datasets", credential=credential, params={"id": dataset})
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        rows = response.json()["data"]
        assert len(rows) == 1 and rows[0]["id"] == dataset
        return rows[0]

    for explicit, expected in (
        (keys[1], "same-name@node-1@Ollama"),
        (None, "same-name@node-0@Ollama"),
        (keys[2], keys[0]),
        (keys[3], keys[0]),
        (keys[4], keys[0]),
        (uuid4().hex, keys[0]),
    ):
        with env["engine"].begin() as db:
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(permission="team", embd_id=keys[0], tenant_embd_id=explicit))
        before = sql_state(env)
        own = listed(env["keys"][0])
        assert own["embedding_model"] == expected
        assert own["tenant_embd_id"] == (explicit or keys[0])
        shared = listed(env["jwt"][2])
        assert shared["embedding_model"] == keys[0]
        assert "node-" not in json.dumps(shared)
        assert sql_state(env) == before


def test_embedding_authorization_and_indexed_switch_real_sql(contracts: dict[str, Any]) -> None:
    env = contracts
    factory = "Ollama"
    model_names = ["contract_" + uuid4().hex for _ in range(3)]
    env["contract_record"]["model_names"] = model_names
    env["save_record"]()
    with Session(env["engine"]) as db:
        db.merge(LLMFactories(name=factory, tags="EMBEDDING", status="1"))
        for i, model in enumerate(model_names):
            db.add(LLM(fid=factory, llm_name=model, mdl_type="embedding", tags="EMBEDDING"))
            row = register_model(db, tenant_id=env["users"][1 if i == 2 else 0], provider_name=factory, model_name=model, model_types=("embedding",), api_key="controlled-local-only" or "")
            db.add(row)
            db.flush()
            env["contract_record"]["models"].append(row.id)
        model_ids = env["contract_record"]["models"]
        db.execute(sa.update(Tenant).where(Tenant.id == env["users"][0]).values(embd_id=model_ids[0], tenant_embd_id=model_ids[0]))
        db.commit()
    for selection in ({}, {"embedding_model": None}, {"embedding_model": model_ids[1]}):
        created = create(env, **selection)
        binding = stored(env, created["id"])
        expected_id = selection.get("embedding_model") or model_ids[0]
        assert created["embedding_model"] == binding["embd_id"] == binding["tenant_embd_id"] == expected_id
    data = create(env, embedding_model=model_ids[0])
    dataset = data["id"]
    with env["engine"].begin() as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(chunk_num=5))
    result = api(env, "PUT", "/datasets/" + dataset, {"embedding_model": model_ids[1]})["data"]
    assert result["embedding_model"] == stored(env, dataset)["embd_id"] == model_ids[1]
    assert stored(env, dataset)["chunk_num"] == 5
    for model in [model_ids[2], uuid4().hex]:
        for method, path, payload in [("POST", "/datasets", {"name": "model-denied", "embedding_model": model}), ("PUT", "/datasets/" + dataset, {"embedding_model": model})]:
            before = sql_state(env)
            response = request_api(env, method, path, credential=env["keys"][0], payload=payload)
            assert response.status_code == 200 and response.json() == {"code": 102, "message": "Embedding model is unavailable for this tenant"}, response.text
            assert sql_state(env) == before
    before = stored(env, dataset)
    api(env, "PUT", "/datasets/" + dataset, {"embedding_model": None})
    assert stored(env, dataset)["embd_id"] == before["embd_id"]


@pytest.mark.parametrize("backend", ["elasticsearch", "opensearch"])
def test_pagerank_accepts_only_a_confirmed_missing_tenant_index(contracts: dict[str, Any], monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    import inspect
    import logging
    from types import SimpleNamespace

    from elasticsearch import NotFoundError as ESNotFoundError
    from opensearchpy import NotFoundError as OSNotFoundError

    from core.utils.es_conn import ESConnection
    from core.utils.opensearch_conn import OSConnection

    env = contracts
    dataset = env["datasets"][0]
    (index,) = dataset_api_service.search.index_name(env["users"][0])
    es = backend == "elasticsearch"
    factory = ESConnection if es else OSConnection
    store = object.__new__(inspect.getclosurevars(factory).nonlocals["cls"])
    store.logger = logging.getLogger(__name__)

    def missing(name: str, kind: str = "index_not_found_exception", status: int = 404) -> Exception:
        body = {"status": status, "error": {"type": kind, "index": name}}
        if es:
            return ESNotFoundError(kind, meta=SimpleNamespace(status=status), body=body)
        return OSNotFoundError(status, kind, body)

    outcome: Exception | dict[str, Any] = missing(index)
    writes: list[dict[str, Any]] = []

    def write(**kwargs: Any) -> dict[str, Any]:
        writes.append(kwargs)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    client = SimpleNamespace(update_by_query=write)
    if es:
        store.es = client
    else:
        store.os = client
    monkeypatch.setattr(settings, "docStoreConn", store)
    monkeypatch.setenv("DOC_ENGINE", backend)
    for rank in (17, 0):
        api(env, "PUT", "/datasets/" + dataset, {"pagerank": rank})
        assert stored(env, dataset)["pagerank"] == rank
        assert writes[-1]["index"] in (index, [index])
    # The same 404 must not acknowledge arbitrary writes to other fields.
    assert store.update({"kb_id": dataset}, {"content_with_weight": "new"}, index, dataset) is False

    before = sql_state(env)
    for outcome in (
        missing(index + "_foreign"),
        missing(index, "document_missing_exception"),
        missing(index, status=403),
        RuntimeError("index_not_found_exception"),
        ConnectionError("network unavailable"),
        {"timed_out": True, "failures": [], "total": 0, "updated": 0, "noops": 0, "version_conflicts": 0},
        {"timed_out": False, "failures": [{}], "total": 1, "updated": 0, "noops": 0, "version_conflicts": 0},
        {"timed_out": False, "failures": [], "total": 1, "updated": 0, "noops": 0, "version_conflicts": 1},
    ):
        attempt = request_api(env, "PUT", "/datasets/" + dataset, credential=env["keys"][0], payload={"pagerank": 52, "description": "must roll back"})
        assert attempt.json() == {"code": 102, "message": "Internal server error"}, outcome
        assert sql_state(env) == before


@pytest.mark.parametrize("previous", [0, 17])
def test_pagerank_lost_ack_restores_committed_dataset_only(contracts: dict[str, Any], monkeypatch: pytest.MonkeyPatch, previous: int) -> None:
    env = contracts
    dataset, sibling = env["datasets"][:2]
    with Session(env["engine"]) as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(pagerank=previous))
        db.commit()
    before = sql_state(env)
    ranks = {dataset: previous, sibling: 31}
    writes: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []

    class Store:
        def update(self, condition: dict[str, Any], update: dict[str, Any], index: str, kb_id: str) -> bool:
            writes.append((condition, update, index, kb_id))
            ranks[condition["kb_id"]] = update.get("pagerank_fea", 0)
            return len(writes) > 1

    monkeypatch.setattr(settings, "docStoreConn", Store())
    monkeypatch.setenv("DOC_ENGINE", "elasticsearch")
    failed = request_api(env, "PUT", "/datasets/" + dataset, credential=env["keys"][0], payload={"pagerank": 52, "description": "must roll back"})
    assert failed.status_code == 200 and failed.json() == {"code": 102, "message": "Internal server error"}
    index = dataset_api_service.search.index_name(env["users"][0])
    assert writes == [
        ({"kb_id": dataset}, {"pagerank_fea": 52}, index, dataset),
        ({"kb_id": dataset}, {"pagerank_fea": previous}, index, dataset) if previous else ({"kb_id": dataset, "exists": "pagerank_fea"}, {"remove": "pagerank_fea"}, index, dataset),
    ]
    assert ranks == {dataset: previous, sibling: 31}
    assert sql_state(env) == before


def test_pagerank_zero_store_scope_and_infinity_denial(contracts: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = contracts
    dataset, sibling = env["datasets"][:2]
    values = {dataset: 7, sibling: 11}
    calls: list[dict[str, Any]] = []

    class Store:
        def update(self, condition: dict[str, Any], update: dict[str, Any], index: Any, kb_id: str) -> bool:
            calls.append(condition)
            for key in values:
                if condition.get("kb_id") == key:
                    values[key] = update.get("pagerank_fea", 0)
            return True

    monkeypatch.setattr(settings, "docStoreConn", Store())
    monkeypatch.setenv("DOC_ENGINE", "elasticsearch")
    for value in [50, 100, 0]:
        api(env, "PUT", "/datasets/" + dataset, {"pagerank": value})
        assert stored(env, dataset)["pagerank"] == value
        assert calls[-1]["kb_id"] == dataset and values[sibling] == 11
    before = sql_state(env)
    monkeypatch.setenv("DOC_ENGINE", "infinity")
    denied = request_api(env, "PUT", "/datasets/" + dataset, credential=env["keys"][0], payload={"pagerank": 50})
    assert denied.status_code == 200 and denied.json() == {"code": 102, "message": "'pagerank' can only be set when doc_engine is elasticsearch"}
    assert sql_state(env) == before and len(calls) == 3


def test_delete_contract_real_sql_objects_and_indexes(contracts: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    from minio import Minio
    from pymilvus import DataType, MilvusClient

    from common.config_utils import CONFIGS
    from core.nlp import search
    from core.utils.minio_conn import MultiRAGMinio

    env = contracts
    owner, foreign = env["users"][:2]
    targets = env["datasets"][:3]
    name = "delete_contract_" + uuid4().hex
    # Only cross-tenant homonyms are valid. Verify both owner collections
    # are removed and the same name in the foreign tenant survives.
    entries = [(owner, name), (owner, name + "_second"), (foreign, name)]
    collections = [search.index_name_one(user, dataset_name) for user, dataset_name in entries]
    record = env["contract_record"]
    record.update(collections=collections, buckets=targets, objects=["contract.txt"], folders=[uuid4().hex for _ in targets])
    record["files"].extend(record["folders"])
    env["save_record"]()  # Before any RPC or SQL write.
    cfg = CONFIGS["milvus"]
    reader = MilvusClient(uri=cfg["hosts"], user=cfg.get("username", ""), password=cfg.get("password", ""), db_name=cfg.get("db_name") or "default")
    cfg = CONFIGS["minio"]
    object_reader = Minio(cfg["host"], access_key=cfg["user"], secret_key=cfg["password"], secure=bool(cfg.get("secure", False)))
    assert settings.docStoreConn.db_type() == "milvus"
    # Use a fresh real adapter in physical-bucket mode for this test.
    storage = type(MultiRAGMinio())()
    storage.bucket = storage.prefix_path = None
    monkeypatch.setitem(vars(settings), "STORAGE_IMPL", storage)
    owned_buckets: list[str] = []
    owned_collections: list[str] = []
    try:
        assert all(not object_reader.bucket_exists(bucket) for bucket in targets)
        assert all(not reader.has_collection(collection) for collection in collections)
        owned_buckets.extend(targets)
        owned_collections.extend(collections)
        with Session(env["engine"]) as db:
            for dataset, identifier, (tenant, dataset_name) in zip(targets, record["folders"], entries, strict=True):
                db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(name=dataset_name))
                db.add(File(id=identifier, parent_id=tenant, tenant_id=tenant, created_by=tenant, name=dataset_name, type="folder", source_type=FileSource.KNOWLEDGEBASE))
            db.commit()
        attach_files(env, env["documents"][:3])
        for bucket in targets:
            object_reader.make_bucket(bucket)
            object_reader.put_object(bucket, "contract.txt", io.BytesIO(b"owned bytes"), len(b"owned bytes"))
        for collection in collections:
            schema = reader.create_schema(auto_id=False)
            schema.add_field("pk", DataType.VARCHAR, is_primary=True, max_length=128)
            schema.add_field("kb_id", DataType.VARCHAR, max_length=128)
            schema.add_field("doc_id", DataType.VARCHAR, max_length=128)
            schema.add_field("vector", DataType.FLOAT_VECTOR, dim=2)
            indexes = reader.prepare_index_params()
            indexes.add_index("vector", index_type="AUTOINDEX", metric_type="COSINE")
            reader.create_collection(collection, schema=schema, index_params=indexes, consistency_level="Strong")
        for i, dataset in enumerate(targets):
            reader.insert(collections[i], [{"pk": dataset, "kb_id": dataset, "doc_id": env["documents"][i], "vector": [0.25, 0.75]}])
        for collection in collections:
            reader.flush(collection)
        before = sql_state(env)
        for ids in [[targets[2], targets[0]], [targets[0], targets[2]], [targets[0], "nonexistent"]]:
            response = request_api(env, "DELETE", "/datasets", credential=env["keys"][0], payload={"ids": ids})
            assert response.status_code == 200 and response.json()["code"] == 102
            assert sql_state(env) == before
            assert all(object_reader.bucket_exists(bucket) for bucket in targets)
            assert all(reader.has_collection(collection) for collection in collections)
        duplicate = request_api(env, "DELETE", "/datasets", credential=env["keys"][0], payload={"ids": [targets[0], targets[0]]})
        assert duplicate.status_code == 422 and sql_state(env) == before
        for payload in [{}, {"ids": []}, {"ids": None}]:
            api(env, "DELETE", "/datasets", payload)
            assert sql_state(env) == before
        api(env, "DELETE", "/datasets", {"ids": targets[:2]})
        after = sql_state(env)
        assert set(after[Knowledgebase.__tablename__]) == {targets[2]}
        assert set(after[Document.__tablename__]) == {env["documents"][2]}
        bucket_readback = [object_reader.bucket_exists(bucket) for bucket in targets]
        collection_readback = [reader.has_collection(collection) for collection in collections]
        foreign_object_size = object_reader.stat_object(targets[2], "contract.txt").size
        assert bucket_readback == [False, False, True]
        assert collection_readback == [False, False, True]
        assert foreign_object_size == len(b"owned bytes")
        with env["engine"].connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(File).where(File.id == record["folders"][2])) == 1
            assert db.scalar(sa.select(sa.func.count()).select_from(File).where(File.id.in_(record["folders"][:2]))) == 0
        repeated = request_api(env, "DELETE", "/datasets", credential=env["keys"][0], payload={"ids": targets[:2]})
        assert repeated.status_code == 200 and repeated.json()["code"] == 102
        assert sql_state(env) == after
        record["delete_readback"] = {
            "datasets": list(after[Knowledgebase.__tablename__]),
            "documents": list(after[Document.__tablename__]),
            "buckets_exist": bucket_readback,
            "collections_exist": collection_readback,
            "foreign_object_size": foreign_object_size,
        }
        env["save_record"]()
    finally:
        for bucket in owned_buckets:
            if object_reader.bucket_exists(bucket):
                for item in object_reader.list_objects(bucket, recursive=True):
                    object_reader.remove_object(bucket, item.object_name)
                object_reader.remove_bucket(bucket)
            assert not object_reader.bucket_exists(bucket)
        for collection in owned_collections:
            if reader.has_collection(collection):
                reader.drop_collection(collection)
            assert not reader.has_collection(collection)
        reader.close()
        record.update(buckets_absent=True, collections_absent=True)
        env["save_record"]()


def test_metadata_summary_patch_and_foreign_denial(contracts: dict[str, Any]) -> None:
    env = contracts
    dataset = env["datasets"][0]
    docs = [env["documents"][0], uuid4().hex, uuid4().hex]
    env["documents"].extend(docs[1:])
    env["contract_record"]["documents"] = env["documents"]
    env["save_record"]()
    with Session(env["engine"]) as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(name="metadata_" + uuid4().hex))
        for identifier in docs[1:]:
            db.add(Document(id=identifier, kb_id=dataset, created_by=env["users"][0], name="metadata.txt", parser_id="naive", type="txt"))
        db.commit()
    from api.db.services.document_ingest_recovery import recovery_key

    env["contract_record"]["redis"] = [recovery_key(identifier) for identifier in docs]
    env["save_record"]()
    for identifier, metadata in zip(docs, [{"tags": ["foo", "bar"], "author": "alice"}, {"tags": ["foo"], "author": "bob"}, {"tags": ["bar", "baz"], "author": ""}], strict=True):
        api(env, "PATCH", f"/datasets/{dataset}/documents/{identifier}", {"meta_fields": metadata})
        with env["engine"].connect() as db:
            assert db.scalar(sa.select(DocumentMetadata.meta_fields).where(DocumentMetadata.id == identifier)) == metadata
    before = sql_state(env)
    summary = api(env, "GET", f"/datasets/{dataset}/metadata/summary")["data"]["summary"]
    counts = {key: dict(field["values"]) for key, field in summary.items()}
    assert counts["tags"] == {"foo": 2, "bar": 2, "baz": 1}
    assert counts["author"] == {"alice": 1, "bob": 1, "": 1}
    assert "None" not in counts["author"]
    for identifier, credential in [(dataset, env["keys"][1]), ("missing", env["keys"][0])]:
        response = request_api(env, "GET", f"/datasets/{identifier}/metadata/summary", credential=credential)
        assert response.status_code == 200 and response.json()["code"] == 102
    assert sql_state(env) == before


def test_bounded_concurrent_update_and_delete_readback(contracts: dict[str, Any]) -> None:
    env = contracts
    data = create(env)
    path = "/datasets/" + data["id"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        updates = list(pool.map(lambda i: api(env, "PUT", path, {"description": f"update_{i}"}), range(12)))
    assert len(updates) == 12 and stored(env, data["id"])["description"] in {f"update_{i}" for i in range(12)}
    targets = [create(env) for _ in range(6)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda row: api(env, "DELETE", "/datasets", {"ids": [row["id"]]}), targets))
    assert len(results) == 6
    rows = sql_state(env)[Knowledgebase.__tablename__]
    assert not {row["id"] for row in targets} & rows.keys()
    assert data["id"] in rows and set(env["datasets"][:3]) <= rows.keys()


def test_failed_embedding_update_does_not_rename_folder(contracts: dict[str, Any]) -> None:
    env = contracts
    data = create(env)
    identifier = uuid4().hex
    env["contract_record"]["files"].append(identifier)
    env["save_record"]()
    with Session(env["engine"]) as db:
        db.add(File(id=identifier, parent_id=env["users"][0], tenant_id=env["users"][0], created_by=env["users"][0], name=data["name"], type="folder", source_type=FileSource.KNOWLEDGEBASE))
        db.commit()
    before = sql_state(env)
    denied = request_api(env, "PUT", "/datasets/" + data["id"], credential=env["keys"][0], payload={"name": "must-not-rename", "embedding_model": uuid4().hex})
    assert denied.status_code == 200 and denied.json()["code"] == 102
    assert sql_state(env) == before
    with env["engine"].connect() as db:
        assert db.scalar(sa.select(File.name).where(File.id == identifier)) == data["name"]


def test_parent_child_fields_round_trip_without_stale_values(contracts: dict[str, Any]) -> None:
    env = contracts
    row = create(env, chunk_method="naive", parser_config={"enable_children": True, "children_delimiter": "。", "chunk_token_num": 320})
    identifier = row["id"]
    path = "/datasets/" + identifier

    def check(data: dict[str, Any], enabled: bool, delimiter: str) -> None:
        config = stored(env, identifier)["parser_config"]
        assert config == data["parser_config"] == api(env, "GET", path)["data"]["parser_config"]
        assert config["enable_children"] is enabled and config["children_delimiter"] == delimiter
        assert config["parent_child"] == ({"use_parent_child": True, "children_delimiter": delimiter} if enabled else {})
        assert config["chunk_token_num"] == 320

    check(row, True, "。")
    for patch, enabled, delimiter in [
        ({"children_delimiter": "!"}, True, "!"),
        ({"parent_child": {"children_delimiter": "；"}}, True, "；"),
        ({"enable_children": False}, False, ""),
        ({"parent_child": {"use_parent_child": True, "children_delimiter": "?"}}, True, "?"),
        ({"enable_children": True, "children_delimiter": "\n", "parent_child": {"use_parent_child": True, "children_delimiter": "\n"}}, True, "\n"),
        ({"parent_child": {"use_parent_child": False}, "enable_children": False, "children_delimiter": ""}, False, ""),
        ({"enable_children": True, "children_delimiter": "；"}, True, "；"),
        ({"parent_child": {}, "enable_children": False, "children_delimiter": ""}, False, ""),
    ]:
        check(api(env, "PUT", path, {"parser_config": patch})["data"], enabled, delimiter)

    before = stored(env, identifier)
    for patch in [
        {"parent_child": {"use_parent_child": True}, "enable_children": False},
        {"parent_child": {"children_delimiter": "a"}, "children_delimiter": "b"},
        {"enable_children": True, "children_delimiter": ""},
        {"children_delimiter": []},
    ]:
        response = request_api(env, "PUT", path, credential=env["keys"][0], payload={"parser_config": patch})
        assert response.status_code in (400, 422) or response.json()["code"] != 0
        assert stored(env, identifier) == before
    response = request_api(env, "PUT", path, credential=env["keys"][1], payload={"parser_config": {"enable_children": True}})
    assert response.status_code in (403, 404) or response.json()["code"] != 0
    assert stored(env, identifier) == before


def test_pipeline_metadata_preserves_omissions_and_explicit_empty_values(existing_pipeline: tuple[dict[str, Any], str, str]) -> None:
    env, dataset, pipeline_id = existing_pipeline
    path = f"/datasets/{dataset}"
    metadata: dict[str, Any] = {"metadata": [{"key": "topic", "type": "string"}], "built_in_metadata": [{"key": "title"}], "enable_metadata": True}
    disabled = {"metadata": [], "built_in_metadata": [], "enable_metadata": False}
    for patch, expected in [
        (metadata, metadata),
        ({"Parser": {"pdf": {"remove_toc": True}}}, metadata),
        ({"enable_metadata": False}, {**metadata, "enable_metadata": False}),
        (disabled, disabled),
        ({"Parser": {"pdf": {"remove_toc": False}}}, disabled),
    ]:
        saved = api(env, "PUT", path, {"pipeline_id": pipeline_id, "parser_config": patch})["data"]
        read = api(env, "GET", path)["data"]
        with Session(env["engine"]) as reader:
            row = reader.get_one(Knowledgebase, dataset)
            assert row.pipeline_id == pipeline_id
            assert row.parser_config == saved["parser_config"] == read["parser_config"]
            assert {name: row.parser_config[name] for name in expected} == expected
            if "Parser" in patch:
                assert row.parser_config["Parser"]["pdf"]["remove_toc"] is patch["Parser"]["pdf"]["remove_toc"]
    for selected in ("", pipeline_id):
        api(env, "PUT", path, {"pipeline_id": selected})
        retained = stored(env, dataset)["parser_config"]
        assert {name: retained[name] for name in disabled} == disabled
    before = sql_state(env)
    denied = request_api(env, "PUT", path, credential=env["keys"][1], payload={"parser_config": metadata})
    assert denied.status_code == 200 and denied.json()["code"] != 0
    assert sql_state(env) == before
