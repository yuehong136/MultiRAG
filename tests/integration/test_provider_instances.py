"""Owned PostgreSQL and HTTP evidence for provider-instance model lifecycles."""

import json
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from api.db.db_models import Tenant, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.joint_services.tenant_model_service import get_model_config_by_id, get_model_config_by_type_and_name, get_tenant_default_model_by_type
from api.db.model_contract import MODEL_TYPE_BITS, ConnectionCandidate, ModelRegistration, parse_model_id
from api.db.services import provider_verification
from common import resources, settings
from common.constants import ActiveStatusEnum
from tests.support.provider_instances import REAL_VERIFY_MODEL, create, registered_provider, tenant, use_owned_provider_probe
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.registered_model import register_model
from tests.support.resource_journal import ResourceJournal

pytestmark = pytest.mark.integration


def _exercise_discovery(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, web_checkout: Path | None = None) -> None:
    """A discovered declaration is not an ID until verified atomic SQL creation."""
    import hashlib
    import socket
    import threading
    from contextlib import ExitStack
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from api.db.services import model_provider_service

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "Ollama", "llm": []}, {"name": "MinerU", "llm": []}])
    journal = ResourceJournal("discovery-real-http-atomic-sql")

    use_owned_provider_probe(monkeypatch, journal)
    state = {"bad_show": False, "bad_chat": False}
    seen: list[tuple[str, str]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def reply(self, value: dict[str, Any]) -> None:
            content = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self) -> None:
            assert self.path == "/api/tags"
            seen.append((self.path, self.headers.get("Authorization", "")))
            self.reply({"models": [{"name": "first"}, {"name": "second"}]})

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers.get("Authorization", "")))
            if self.path == "/api/show":
                self.reply(
                    {"model_info": {"fixture.context_length": 0}, "details": {"family": "fixture"}, "capabilities": None if state["bad_show"] else ["completion", "vision", "tools", "thinking"]}
                )
            else:
                assert self.path == "/api/chat" and payload["model"] == "first"
                self.reply({"model": "first", "message": {"role": "assistant", "content": "" if state["bad_chat"] else "OK"}, "done": True, "prompt_eval_count": 0, "eval_count": 0})

    def counts() -> list[int]:
        with Session(engine) as reader:
            return [reader.scalar(select(func.count()).select_from(model)) for model in (TenantModelProvider, TenantModelInstance, TenantModel)]

    with ExitStack() as cleanup:
        journal.event("reserve-listener", address=["127.0.0.1", 0], input_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider, bind_and_activate=False)
        cleanup.callback(server.server_close)
        server.server_bind()
        address = server.server_address
        journal.event("listener-bound", address=list(address))
        server.server_activate()
        thread = threading.Thread(target=server.serve_forever, name="discovery-provider-fixture")
        thread.start()

        def stop_listener() -> None:
            server.shutdown()
            thread.join(5)
            server.server_close()
            assert not thread.is_alive()
            with socket.socket() as reader_socket:
                assert reader_socket.connect_ex(address) != 0
            journal.event("listener-independent-readback", address=list(address), absent=True, thread_absent=True)

        cleanup.callback(stop_listener)
        body = {"api_key": "fixture-discovery-key", "base_url": f"http://127.0.0.1:{address[1]}", "region": ""}
        from api.utils.api_utils import async_current_user

        authenticated = client.app.dependency_overrides.pop(async_current_user)
        try:
            denied = client.post("/api/v1/providers/Ollama/models/discovery", json=body, headers={"Authorization": "Bearer invalid-fixture-token"})
            assert denied.status_code == 401 and not seen
        finally:
            client.app.dependency_overrides[async_current_user] = authenticated
        response = client.post("/api/v1/providers/Ollama/models/discovery?page_size=1", json=body)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        data = response.json()["data"]
        assert data["total"] == 2 and len(data["items"]) == 1
        item = data["items"][0]
        assert "id" not in item and "status" not in item
        assert item["max_tokens"] == 0 and item["model_types"] == ["chat", "image2text"] and item["features"] == ["is_tools", "thinking"]
        items = client.post("/api/v1/providers/Ollama/models/discovery", json=body).json()["data"]["items"]
        candidate = {**body, "model_ids": [], "custom_models": [{key: item[key] for key in ("model_name", "model_types", "max_tokens", "is_tools")} for item in items]}
        assert counts() == [0, 0, 0]
        verified = client.post("/api/v1/providers/Ollama/connection", json=candidate)
        assert verified.status_code == 200 and verified.json()["data"]["verified"] is True, verified.text
        assert counts() == [0, 0, 0]
        state["bad_show"] = True
        failed = client.post("/api/v1/providers/Ollama/models/discovery", json=body)
        assert failed.status_code == 502 and "fixture-discovery-key" not in failed.text
        state["bad_show"] = False
        assert client.post("/api/v1/providers/Ollama/models/discovery?api_key=forbidden", json=body).status_code == 422
        state["bad_chat"] = True
        assert client.post("/api/v1/providers/Ollama/instances", json={**candidate, "instance_name": "failed"}).status_code == 400
        assert counts() == [0, 0, 0]
        state["bad_chat"] = False
        original = model_provider_service.add_model

        async def fail_second(*args: Any, **kwargs: Any) -> dict[str, Any]:
            if args[4].model_name == "second":
                raise ValueError("Controlled second model failure")
            return await original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(model_provider_service, "add_model", fail_second)
            assert client.post("/api/v1/providers/Ollama/instances", json={**candidate, "instance_name": "rolled-back"}).status_code == 400
        assert counts() == [0, 0, 0]
        created = client.post("/api/v1/providers/Ollama/instances", json={**candidate, "instance_name": "selected"})
        assert created.status_code == 200, created.text
        rows = client.get("/api/v1/models").json()["data"]["items"]
        assert len(rows) == 2 and all(parse_model_id(row["id"]) == row["id"] and row["max_tokens"] == 0 for row in rows)
        with Session(engine) as reader:
            assert [model.model_types for model in reader.scalars(select(TenantModel).order_by(TenantModel.model_name))] == [["chat", "image2text"], ["chat", "image2text"]]
        assert counts() == [1, 1, 2]
        before = len(seen)
        placeholder = client.post("/api/v1/providers/MinerU/models/discovery", json={}).json()["data"]["items"]
        assert placeholder[0]["model_types"] == ["ocr"] and placeholder[0]["max_tokens"] == 0 and "id" not in placeholder[0]
        selected_placeholder = {key: placeholder[0][key] for key in ("model_name", "model_types", "max_tokens", "is_tools")}
        assert model_provider_service.candidate_models("MinerU", ConnectionCandidate(api_key="", model_ids=[], custom_models=[selected_placeholder]))[0].model_name == "MinerU"
        assert len(seen) == before
        assert client.delete("/api/v1/providers/Ollama").status_code == 200
        assert counts() == [0, 0, 0]
        keyless_start = len(seen)
        keyless = {key: value for key, value in candidate.items() if key != "api_key"}
        assert client.post("/api/v1/providers/Ollama/connection", json=keyless).json()["data"]["verified"]
        saved = client.post("/api/v1/providers/Ollama/instances", json={**keyless, "instance_name": "keyless"})
        assert saved.status_code == 200 and saved.json()["data"]["has_api_key"] is False
        with Session(engine) as reader:
            assert reader.scalar(select(TenantModelInstance.api_key)) == ""
        assert client.delete("/api/v1/providers/Ollama").status_code == 200
        assert counts() == [0, 0, 0]
        keyless_end = len(seen)
        assert seen[keyless_start:keyless_end] == [("/api/chat", ""), ("/api/chat", "")]
        if web_checkout is not None:
            from tests.support.model_discovery_web import run_web_discovery

            run_web_discovery(client, owner, engine, body["base_url"], journal, web_checkout, tmp_path)
        assert keyless_start and all(header == "Bearer fixture-discovery-key" for _path, header in seen[:keyless_start] + seen[keyless_end:])
        journal.event("sql-independent-readback", tenant=owner, counts=counts(), failures_zero_writes=True, numeric_model_ids=[row["id"] for row in rows])


def test_discovery_http_candidates_verify_and_create_atomically(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _exercise_discovery(http, monkeypatch, tmp_path)


@pytest.mark.external_consumer
def test_discovery_pinned_web_consumer_and_independent_sql(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import os

    checkout = Path(os.environ["WEB_COMPLETION_CHECKOUT"])
    assert (checkout / "scripts/verify-provider-discovery-routes.ts").is_file()
    _exercise_discovery(http, monkeypatch, tmp_path, checkout)


@pytest.mark.parametrize("suffix", ["", "@Builtin"])
def test_builtin_default_is_readonly_without_selectable_placeholder(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    client, owner, engine, _module = http
    name = "org/embedding"
    monkeypatch.setenv("COMPOSE_PROFILES", "milvus,tei-cpu")
    monkeypatch.setenv("TEI_MODEL", name)
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [*settings.FACTORY_LLM_INFOS, {"name": "Builtin", "llm": []}])
    monkeypatch.setattr(settings, "EMBEDDING_CFG", {"api_key": "", "base_url": "http://tei.invalid", "max_tokens": 0})
    with Session(engine) as db:
        db.get(Tenant, owner).embd_id = name + suffix
        db.commit()
    response = client.get("/api/v1/models/default")
    assert response.status_code == 200
    embedding = next(row for row in response.json()["data"]["models"] if row["model_type"] == "embedding")
    assert embedding == {"model_type": "embedding", "model_id": "", "enable": True, "model_provider": "Builtin", "model_instance": "default", "model_name": name}
    assert client.get("/api/v1/models").json()["data"]["items"] == []
    assert client.patch("/api/v1/models/default", json={"model_type": "embedding", "model_id": name}).status_code == 422
    with Session(engine) as reader:
        config = get_tenant_default_model_by_type(reader, owner, "embedding")
        assert config["id"] is None and config["llm_name"] == name and config["llm_factory"] == "Builtin" and config["max_tokens"] == 0
        assert reader.get(Tenant, owner).tenant_embd_id is None
        assert reader.get(Tenant, owner).embd_id == name + suffix
        assert all(reader.scalar(select(func.count()).select_from(model)) == 0 for model in (TenantModelProvider, TenantModelInstance, TenantModel))


def test_builtin_selection_registration_switch_and_inference(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services.tenant_llm_service import TenantLLMService

    client, owner, engine, _ = http
    name = "org/embed @revision"
    monkeypatch.setenv("COMPOSE_PROFILES", "postgres, tei-cpu")
    monkeypatch.setenv("TEI_MODEL", name)
    seen: list[tuple[str, dict[str, Any], str | None]] = []

    class TEI(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"]))), self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[[0,1]]")

    path = "/api/v1/models/default"
    selection = {"model_type": "embedding", "model_provider": "Builtin", "model_instance": "default", "model_name": name}
    display = {**selection, "model_id": "", "enable": True}
    other = uuid4().hex
    with registered_provider(TEI, "builtin-embedding-registered-switch") as endpoint:
        monkeypatch.setattr(settings, "EMBEDDING_CFG", {"api_key": "must-not-forward", "base_url": endpoint + "/embed", "max_tokens": 0})
        with Session(engine) as db:
            db.add(tenant(other))
            registered = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="registered", model_types=("embedding",)).id
            db.commit()
        assert client.get(path).json()["data"] == {"models": []}
        assert client.get(path + "?include_builtin=true").json()["data"] == {"models": [], "builtin_models": [display]}
        assert client.get(path + "?include_builtin=true&include_builtin=false").status_code == 422
        assert client.patch(path, json={"model_type": "embedding", "model_id": registered}).status_code == 200
        for change in ({"model_type": "chat"}, {"model_instance": "wrong"}, {"model_name": "other"}, {"model_id": registered}):
            assert client.patch(path, json=selection | change).status_code == 404
        for key, value in (("COMPOSE_PROFILES", "not-tei-cpu"), ("TEI_MODEL", "other")):
            with monkeypatch.context() as patch:
                patch.setenv(key, value)
                assert client.get(path + "?include_builtin=true").json()["data"]["builtin_models"] == ([] if key == "COMPOSE_PROFILES" else [{**display, "model_name": value}])
                assert client.patch(path, json=selection).status_code == 404
        with Session(engine) as reader:
            assert reader.get(Tenant, owner).tenant_embd_id == registered
            with pytest.raises(LookupError):
                get_model_config_by_type_and_name(reader, owner, "embedding", name + "@Builtin")
        assert client.patch(path, json=selection).status_code == 200
        assert client.get(path).json()["data"] == {"models": [display]}
        with Session(engine) as reader:
            row = reader.get(Tenant, owner)
            assert row.embd_id == name + "@Builtin" and row.tenant_embd_id is None
            assert all(reader.scalar(select(func.count()).select_from(model)) == 1 for model in (TenantModelProvider, TenantModelInstance, TenantModel))
            for tenant_id in (other, uuid4().hex):
                with pytest.raises(LookupError):
                    get_model_config_by_type_and_name(reader, tenant_id, "embedding", name + "@Builtin")
            config = get_tenant_default_model_by_type(reader, owner, "embedding")
            assert config["id"] is None and config["llm_name"] == name and config["api_base"] == endpoint
            assert config["api_key"] == ""
            for reference in (name, name + "@Builtin", name + "@default@Builtin"):
                assert get_model_config_by_type_and_name(reader, owner, "embedding", reference) == config
            driver = TenantLLMService.model_instance(reader, owner, config)
            vectors, _ = driver.encode(["owned input"])
            assert vectors.tolist() == [[0, 1]]
            query, _ = driver.encode_queries("owned query")
            assert query.tolist() == [0, 1]
        assert seen == [("/embed", {"inputs": ["owned input"]}, None), ("/embed", {"inputs": "owned query"}, None)]
        assert client.patch(path, json={"model_type": "embedding", "model_id": registered}).status_code == 200
        assert client.get(path).json()["data"]["models"][0]["model_id"] == registered
        assert client.patch(path, json={"model_type": "embedding", "model_id": ""}).status_code == 200
        with Session(engine) as reader:
            row = reader.get(Tenant, owner)
            assert row.embd_id == "" and row.tenant_embd_id is None
            assert reader.get(Tenant, other).embd_id == ""
        assert len(seen) == 2


def test_search_stream_uses_registered_default_and_rejects_foreign_override(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from api.db.services import dialog_service

    client, owner, engine, _module = http
    create(client)
    default_id = client.get("/api/v1/models").json()["data"]["items"][0]["id"]
    assert client.patch("/api/v1/models/default", json={"model_type": "chat", "model_id": default_id}).status_code == 200
    selected = client.post("/api/v1/providers/OpenAI/instances/first/models", json={"model_name": "selected-chat", "model_type": ["chat"], "max_tokens": 0})
    assert selected.status_code == 200
    selected_id = selected.json()["data"]["id"]
    foreign_owner = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(foreign_owner))
        db.flush()
        foreign = register_model(db, tenant_id=foreign_owner, provider_name="OpenAI", model_name="private", api_key="foreign-key", max_tokens=0)
        db.commit()
        foreign_id = foreign.id

    from unittest.mock import AsyncMock

    kb = SimpleNamespace(id="selected", name="Dataset", tenant_id="dataset-owner", parser_id="naive", tenant_embd_id=None, embd_id="embedding")
    monkeypatch.setattr(dialog_service.KnowledgebaseService, "accessible", lambda *_a, **_k: True)
    monkeypatch.setattr(dialog_service.KnowledgebaseService, "get_by_ids", lambda *_: [kb])
    monkeypatch.setattr(dialog_service.KnowledgebaseService, "ensure_same_embedding_model", lambda _, **_kwargs: None)
    monkeypatch.setattr(dialog_service, "_resolve_model_config", lambda *_: {"mdl_type": "embedding"})
    configurations: list[dict[str, Any]] = []

    async def chunks(*_args: Any, **_kwargs: Any) -> AsyncIterator[str]:
        yield "<think>reason</think>Visible answer"

    def bundle(_db: Any, tenant_id: str, config: dict[str, Any]) -> Any:
        if config["mdl_type"] == "embedding":
            return object()
        assert tenant_id == owner
        configurations.append(config)
        return SimpleNamespace(max_length=4096, async_chat_streamly_delta=chunks)

    monkeypatch.setattr(dialog_service, "detached_bundle", bundle)
    retrieve = AsyncMock(return_value={"chunks": [], "doc_aggs": []})
    monkeypatch.setitem(settings.__dict__, "retriever", SimpleNamespace(retrieval=retrieve, insert_citations=lambda answer, *_a, **_k: (answer, [])))
    monkeypatch.setattr(dialog_service, "label_question", lambda *_: {})
    monkeypatch.setattr(dialog_service, "enrich_reference_metadata_async", AsyncMock())

    async def exercise() -> None:
        async_engine = create_async_engine(engine.url)
        try:
            for config, expected_id in [({}, default_id), ({"chat_id": None}, default_id), ({"chat_id": ""}, default_id), ({"chat_id": str(selected_id)}, selected_id)]:
                async with AsyncSession(async_engine) as db:
                    emitted = [item async for item in dialog_service.async_ask(db, "Question", ["selected"], owner, search_config={"doc_ids": [], **config})]
                assert emitted[-1]["final"] is True and emitted[-1]["answer"].endswith("Visible answer")
                assert configurations[-1]["id"] == expected_id and configurations[-1]["tenant_id"] == owner
                assert retrieve.call_args.kwargs["doc_ids"] == []
            assert configurations[-1]["max_tokens"] == 0
            before = len(configurations), retrieve.await_count
            async with AsyncSession(async_engine) as db:
                with pytest.raises(LookupError):
                    await anext(dialog_service.async_ask(db, "Question", ["selected"], owner, search_config={"chat_id": str(foreign_id)}))
            assert (len(configurations), retrieve.await_count) == before
        finally:
            await async_engine.dispose()

    asyncio.run(exercise())
    from api.apps.restful_apis import search_api
    from api.db.db_models import Search, User
    from api.utils.api_utils import async_current_tenant_id

    client.app.include_router(search_api.router, prefix="/api/v1")
    client.app.dependency_overrides[async_current_tenant_id] = lambda: owner
    search_id = uuid4().hex
    saved_config = {"kb_ids": ["selected"], "doc_ids": [], "similarity_threshold": 0, "vector_similarity_weight": 0}
    with Session(engine) as db:
        db.add(User(id=owner, nickname="Search owner", email=f"{owner}@fixture.invalid", password="unused", status="1"))
        db.add(Search(id=search_id, tenant_id=owner, created_by=owner, name="Saved default", search_config=saved_config, status="1"))
        db.commit()
    response = client.post(f"/api/v1/searches/{search_id}/completions", json={"question": "Question", "kb_ids": ["ignored"]})
    frames = [json.loads(part[5:]) for part in response.text.split("\n\n") if part.startswith("data:")]
    assert response.status_code == 200 and all(frame["code"] == 0 for frame in frames)
    assert any(isinstance(frame["data"], dict) and frame["data"].get("final") for frame in frames)
    assert configurations[-1]["id"] == default_id
    assert retrieve.call_args.kwargs["doc_ids"] == []
    assert retrieve.call_args.kwargs["kb_ids"] == ["selected"]
    assert retrieve.call_args.kwargs["similarity_threshold"] == retrieve.call_args.kwargs["vector_similarity_weight"] == 0
    before = len(configurations), retrieve.await_count
    with Session(engine) as db:
        db.get(Tenant, owner).tenant_llm_id = foreign_id
        db.commit()
    rejected = client.post(f"/api/v1/searches/{search_id}/completions", json={"question": "Question"})
    assert any(json.loads(part[5:])["code"] == 500 for part in rejected.text.split("\n\n") if part.startswith("data:"))
    assert (len(configurations), retrieve.await_count) == before
    with Session(engine) as db:
        db.get(Tenant, owner).tenant_llm_id = default_id
        db.commit()
    with Session(engine) as reader:
        assert reader.get(Tenant, owner).tenant_llm_id == default_id
        assert reader.get(TenantModelProvider, reader.get(TenantModel, foreign_id).provider_id).tenant_id == foreign_owner
        assert reader.scalar(select(func.count()).select_from(TenantModel)) == 3
        assert reader.get(Search, search_id).search_config == saved_config


def test_instances_preserve_credentials_capabilities_defaults_and_secret_projection(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    create(client, "first")
    create(client, "second")
    items = client.get("/api/v1/models").json()["data"]["items"]
    assert len(items) == 2 and len({item["id"] for item in items}) == 2
    assert {tuple(item["model_types"]) for item in items} == {("chat", "image2text")}
    instances = client.get("/api/v1/providers/OpenAI/instances").json()["data"]
    assert instances["total"] == 2 and "fixture-shared-key" not in json.dumps(instances)
    for item in items:
        with Session(engine) as db:
            config = get_model_config_by_type_and_name(db, owner, "image2text", str(item["id"]))
            assert config["llm_name"] == "catalog-chat"
            assert config["api_base"] == f"https://{item['instance_name']}.invalid/v1"
            assert config["api_key"] == "fixture-shared-key" and config["mdl_type"] == "image2text"
            assert get_model_config_by_id(db, item["id"], tenant_id=owner, model_type="chat")["is_tools"] is True
            with pytest.raises(LookupError, match="capability"):
                get_model_config_by_id(db, item["id"], tenant_id=owner)
            with pytest.raises(LookupError):
                get_model_config_by_id(db, item["id"], allowed_tenant_ids=set(), model_type="chat")
            with pytest.raises(LookupError):
                get_model_config_by_type_and_name(db, uuid4().hex, "chat", str(item["id"]))
    chosen = items[1]
    assert client.patch("/api/v1/models/default", json={"model_type": "image2text", "model_id": chosen["id"]}).status_code == 200
    with Session(engine) as db:
        assert get_tenant_default_model_by_type(db, owner, "image2text")["api_base"] == "https://second.invalid/v1"
    response = client.get("/api/v1/models/default").json()["data"]["models"]
    assert next(item for item in response if item["model_type"] == "image2text")["model_id"] == chosen["id"]
    assert client.delete("/api/v1/providers/OpenAI").status_code == 409
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(TenantModelInstance)) == 2
    assert client.patch("/api/v1/models/default", json={"model_type": "image2text", "model_id": ""}).status_code == 200
    assert client.delete("/api/v1/providers/OpenAI").status_code == 200
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(TenantModelProvider)) == 0
        assert db.scalar(select(func.count()).select_from(TenantModelInstance)) == 0
        assert db.scalar(select(func.count()).select_from(TenantModel)) == 0


def test_instance_rename_keeps_references_and_is_atomic_per_owner(http: tuple[Any, ...]) -> None:
    from api.utils.api_utils import async_current_user

    client, owner, engine, _module = http
    primary = create(client, "primary")
    taken = create(client, "taken")
    prefix = "/api/v1/providers/OpenAI/instances/"
    model_id = client.get(prefix + "primary/models").json()["data"]["items"][0]["id"]
    assert client.patch("/api/v1/models/default", json={"model_type": "chat", "model_id": model_id}).status_code == 200
    for name, status in (("taken", 409), (taken["id"], 409), ("", 422), ("new@bad", 422)):
        failed = client.put(prefix + "primary", json={"instance_name": name, "api_key": "never-saved", "status": "inactive"})
        assert failed.status_code == status and "never-saved" not in failed.text
    with Session(engine) as db:
        saved = db.get(TenantModelInstance, primary["id"])
        assert saved is not None and (saved.instance_name, saved.api_key, saved.status) == ("primary", "fixture-shared-key", "active")
        other = uuid4().hex
        db.add(tenant(other))
        db.commit()
    client.app.dependency_overrides[async_current_user] = lambda: SimpleNamespace(id=other)
    foreign = create(client, "primary")
    assert client.put(prefix + primary["id"], json={"instance_name": "forbidden", "api_key": "never-saved"}).status_code == 404
    assert client.get(prefix + primary["id"] + "/connection").status_code == 404
    client.app.dependency_overrides[async_current_user] = lambda: SimpleNamespace(id=owner)
    response = client.put(prefix + primary["id"], json={"instance_name": "backup"})
    assert response.status_code == 200 and response.json()["data"] == {**primary, "instance_name": "backup"}
    assert "fixture-shared-key" not in response.text
    assert client.put(prefix + "primary", json={"instance_name": "stale"}).status_code == 404
    assert client.put(prefix + "backup", json={"instance_name": "backup"}).status_code == 200
    assert client.get(prefix + "backup/models").json()["data"]["items"][0]["id"] == model_id
    default = client.get("/api/v1/models/default").json()["data"]["models"][0]
    assert default["model_instance"] == "backup" and default["model_id"] == model_id
    assert client.request("DELETE", prefix.rstrip("/"), json={"instances": ["backup"]}).status_code == 409
    with Session(engine) as db:
        assert db.get(TenantModelInstance, foreign["id"]).instance_name == "primary"
        assert db.get(TenantModelInstance, primary["id"]).api_key == "fixture-shared-key"
        assert db.get(TenantModel, model_id).instance_id == primary["id"]
        assert db.get(Tenant, owner).tenant_llm_id == model_id


def test_batch_instance_model_types_drive_inventory_defaults_and_inference(http: tuple[Any, ...]) -> None:
    from api.db.joint_services.tenant_model_service import resolve_model_type

    client, owner, engine, _module = http
    create(client, "first")
    create(client, "second", models=[])
    path = "/api/v1/providers/OpenAI/instances/first/models"
    defaults = "/api/v1/models/default"
    catalog = "/api/v1/providers/OpenAI/models"
    assert client.post(path, json={"model_name": "owned/custom", "model_type": ["chat"], "max_tokens": 0, "extra": {"thinking": True}}).status_code == 200
    before = {row["name"]: row for row in client.get(path).json()["data"]["items"]}
    ids = {name: row["id"] for name, row in before.items()}
    catalog_id = ids["catalog-chat"]
    custom_id = ids["owned/custom"]
    assert client.patch(defaults, json={"model_type": "image2text", "model_id": catalog_id}).status_code == 200
    assert client.patch(f"{path}/owned%2Fcustom", json={"model_id": custom_id, "status": "inactive"}).status_code == 200
    with Session(engine) as db:
        db.get(TenantModel, custom_id).used_tokens = 13
        db.commit()

    request = {"model_name": list(ids), "model_type": ["chat", "embedding"]}
    for _ in range(2):
        response = client.put(path, json=request)
        assert response.status_code == 200, response.text
        assert response.json() == {"code": 0, "message": "success", "data": None}
    inventory = {row["name"]: row for row in client.get(path).json()["data"]["items"]}
    assert {name: row["id"] for name, row in inventory.items()} == ids
    assert {tuple(row["model_types"]) for row in inventory.values()} == {("chat", "embedding")}
    assert inventory["owned/custom"]["status"] == "inactive"
    assert client.get("/api/v1/models?active=true&model_type=image2text").json()["data"]["items"] == []
    assert [row["id"] for row in client.get("/api/v1/models?active=true&model_type=embedding").json()["data"]["items"]] == [catalog_id]
    assert client.get(defaults).json()["data"]["models"] == [
        {"model_type": "image2text", "model_id": catalog_id, "model_provider": "OpenAI", "model_instance": "first", "model_name": "catalog-chat", "enable": False}
    ]
    assert client.patch(defaults, json={"model_type": "image2text", "model_id": catalog_id}).status_code == 400
    assert client.patch(defaults, json={"model_type": "embedding", "model_id": catalog_id}).status_code == 200

    declared = client.get(catalog).json()["data"]["items"]
    common = {"model_name": "catalog-chat", "model_types": ["chat", "image2text"], "is_tools": True, "rank": 500}
    assert declared == [{**common, "context_length": 8192}]
    assert client.get(path + "?supported=true").json()["data"]["items"] == [{**common, "max_tokens": 8192}]
    assert client.post(catalog + "/discovery", json={}).json()["data"]["items"][0]["model_types"] == ["chat", "image2text"]
    with pytest.raises((DataError, IntegrityError)) as rejected, engine.begin() as conn:
        conn.execute(text("UPDATE usr_ai.t_ai_tenant_models SET status = 'unsupported' WHERE id = :id"), {"id": catalog_id})
    assert rejected.value.orig.sqlstate in {"22001", "23514"}
    with engine.connect() as reader:
        stored = reader.execute(
            text("SELECT id, model_type, status FROM usr_ai.t_ai_tenant_models WHERE instance_id = :instance_id"),
            {"instance_id": inventory["catalog-chat"]["instance_id"]},
        ).all()
        mask = MODEL_TYPE_BITS["chat"] | MODEL_TYPE_BITS["embedding"]
        assert {model_id: (bits, status) for model_id, bits, status in stored} == {
            catalog_id: (mask, ActiveStatusEnum.ACTIVE.value),
            custom_id: (mask, ActiveStatusEnum.INACTIVE.value),
        }
    with Session(engine) as db:
        row = db.get(TenantModel, custom_id)
        assert row.model_types == ["chat", "embedding"] and row.status == "inactive" and row.used_tokens == 13
        assert row.extra == {"max_tokens": 0, "is_tools": False, "thinking": True}
        assert resolve_model_type(db, owner, catalog_id) == ["chat", "embedding"]
        assert get_tenant_default_model_by_type(db, owner, "embedding")["id"] == catalog_id
        assert get_model_config_by_id(db, catalog_id, tenant_id=owner, model_type="chat")["is_tools"] is True
        with pytest.raises(LookupError, match="does not support"):
            get_model_config_by_id(db, catalog_id, tenant_id=owner, model_type="image2text")
        with pytest.raises(LookupError, match="does not support"):
            get_tenant_default_model_by_type(db, owner, "image2text")

    second_path = "/api/v1/providers/OpenAI/instances/second/models"
    assert client.put(second_path, json={"model_name": ["catalog-chat"], "model_type": ["chat"]}).status_code == 200
    second = {row["name"]: row for row in client.get(second_path).json()["data"]["items"]}["catalog-chat"]
    assert second["model_types"] == ["chat"] and second["id"] != catalog_id
    assert second["max_tokens"] == 8192 and second["is_tools"] is True

    assert client.patch(f"{path}/catalog-chat", json={"status": "inactive"}).status_code == 200
    assert client.patch(f"{path}/catalog-chat", json={"status": "active"}).status_code == 200
    assert client.get("/api/v1/models?active=true&model_type=image2text").json()["data"]["items"] == []
    assert client.put(path, json={"model_name": ["catalog-chat"], "model_type": ["chat", "image2text"]}).status_code == 200
    assert next(row for row in client.get(defaults).json()["data"]["models"] if row["model_type"] == "image2text")["enable"] is True


def test_batch_instance_model_types_reject_and_rollback_without_side_effects(http: tuple[Any, ...]) -> None:
    from api.utils.api_utils import async_current_user

    client, _owner, engine, _module = http
    create(client)
    path = "/api/v1/providers/OpenAI/instances/first/models"
    assert client.post(path, json={"model_name": "custom", "model_type": ["chat"], "max_tokens": 1}).status_code == 200
    request = {"model_name": ["custom", "catalog-chat"], "model_type": ["rerank"]}
    openapi_path = "/api/v1/providers/{provider_name}/instances/{instance_name}/models"
    assert "put" in client.get("/openapi.json").json()["paths"][openapi_path]

    original_principal = client.app.dependency_overrides.pop(async_current_user)
    response = client.put(path, headers={"Authorization": "Bearer invalid-token"}, json=request)
    assert response.status_code == 401, response.text
    other = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(other))
        db.commit()
    client.app.dependency_overrides[async_current_user] = lambda: SimpleNamespace(id=other)
    assert client.put(path, json=request).status_code == 404
    client.app.dependency_overrides[async_current_user] = original_principal

    assert client.put(path, json={**request, "model_name": ["custom", "missing"]}).status_code == 404
    for invalid in (
        {"model_name": "custom", "model_type": ["chat"]},
        {"model_name": [], "model_type": ["chat"]},
        {"model_name": ["custom", "custom"], "model_type": ["chat"]},
        {"model_name": ["custom"], "model_type": []},
        {"model_name": ["custom"], "model_type": ["telepathy"]},
        {"model_name": ["custom"], "model_type": ["chat", "chat"]},
    ):
        assert client.put(path, json=invalid).status_code == 422

    with engine.begin() as db:
        db.execute(text("ALTER TABLE usr_ai.t_ai_tenant_models ADD CHECK (model_name <> 'catalog-chat' OR model_type <> 16)"))
    response = client.put(path, json=request)
    assert response.status_code == 409, response.text
    with Session(engine) as db:
        assert {row.model_name: row.model_types for row in db.scalars(select(TenantModel))} == {"catalog-chat": ["chat", "image2text"], "custom": ["chat"]}


def test_image_generation_models_are_registered_and_listed_and_have_no_tenant_default(http: tuple[Any, ...]) -> None:
    client, _owner, engine, _module = http
    create(client)
    path = "/api/v1/providers/OpenAI/instances/first/models"
    registered = client.post(path, json={"model_name": "gpt-image-2", "model_type": ["image_generation"], "max_tokens": 0})
    assert registered.status_code == 200, registered.text
    identifier = registered.json()["data"]["id"]

    inventory = {row["name"]: row for row in client.get(path).json()["data"]["items"]}
    assert inventory["gpt-image-2"]["model_types"] == ["image_generation"]
    listed = client.get("/api/v1/models?model_type=image_generation").json()["data"]["items"]
    assert [row["id"] for row in listed] == [identifier]
    # A listed image model says which parameters its driver takes; other models say nothing of the kind.
    assert inventory["gpt-image-2"]["image_generation"] == listed[0]["image_generation"]
    assert listed[0]["image_generation"]["per_request"] == ["size", "quality", "background"]
    assert listed[0]["image_generation"]["parameters"]["background"]["enum"] == ["auto", "transparent", "opaque"]
    assert all("image_generation" not in row for row in client.get("/api/v1/models?model_type=chat").json()["data"]["items"])
    assert identifier not in {row["id"] for row in client.get("/api/v1/models?model_type=chat").json()["data"]["items"]}
    with Session(engine) as db:
        # Its own bit, clear of the ones RAGFlow assigns.
        assert db.get(TenantModel, identifier).model_type == 1 << 16

    # An image model is named by the call that uses it: there is no tenant-wide default to point at it.
    defaults = client.get("/api/v1/models/default").json()["data"]["models"]
    assert "image_generation" not in {item["model_type"] for item in defaults}
    assert client.patch("/api/v1/models/default", json={"model_type": "image_generation", "model_id": identifier}).status_code == 422
    # It cannot stand in for a capability it does not have.
    assert client.patch("/api/v1/models/default", json={"model_type": "chat", "model_id": identifier}).status_code == 400

    # The capability is declared with the others, and taken away again.
    assert client.put(path, json={"model_name": ["gpt-image-2"], "model_type": ["chat", "image_generation"]}).status_code == 200
    assert {row["name"]: row["model_types"] for row in client.get(path).json()["data"]["items"]}["gpt-image-2"] == ["chat", "image_generation"]
    assert client.put(path, json={"model_name": ["gpt-image-2"], "model_type": ["chat"]}).status_code == 200
    assert client.get("/api/v1/models?model_type=image_generation").json()["data"]["items"] == []


def test_inactive_instances_and_models_keep_stable_order_across_pages(http: tuple[Any, ...]) -> None:
    client, _owner, engine, _module = http
    ids = {name: create(client, name)["id"] for name in ("c_last", "a_first", "b_middle")}
    with Session(engine) as db:
        for name, timestamp in [("b_middle", 30), ("c_last", 20), ("a_first", 20)]:
            db.execute(update(TenantModelInstance).where(TenantModelInstance.id == ids[name]).values(create_time=timestamp))
        db.commit()
    prefix = "/api/v1/providers/OpenAI/instances"
    assert client.put(prefix + "/a_first", json={"status": "inactive"}).status_code == 200
    pages = [client.get(f"{prefix}?page={page}&page_size=1").json()["data"] for page in (1, 2, 3)]
    assert all(page["total"] == 3 for page in pages)
    instances = [page["items"][0] for page in pages]
    assert [row["instance_name"] for row in instances] == ["b_middle", "a_first", "c_last"]
    assert [row["status"] for row in instances] == ["active", "inactive", "active"]
    with Session(engine) as db:
        assert db.execute(select(TenantModelInstance.create_time).order_by(TenantModelInstance.instance_name)).scalars().all() == [20, 30, 20]
        db.execute(update(TenantModelInstance).where(TenantModelInstance.id == ids["a_first"]).values(create_time=None))
        db.commit()
    assert [row["id"] for row in client.get(prefix).json()["data"]["items"]] == [ids["b_middle"], ids["c_last"], ids["a_first"]]

    model_path = prefix + "/b_middle/models"
    for name in ("z_last", "a_first", "m_middle"):
        response = client.post(model_path, json={"model_name": name, "model_type": ["chat"], "max_tokens": 0})
        assert response.status_code == 200, response.text
    before = client.get(model_path).json()["data"]["items"]
    assert [row["name"] for row in before] == ["a_first", "catalog-chat", "m_middle", "z_last"]
    for row in before[::2]:
        assert client.patch(f"{model_path}/{row['name']}", json={"model_id": row["id"], "status": "inactive"}).status_code == 200
    pages = [client.get(f"{model_path}?page={page}&page_size=1").json()["data"] for page in range(1, 5)]
    after = [page["items"][0] for page in pages]
    assert all(page["total"] == 4 for page in pages)
    assert [row["id"] for row in after] == [row["id"] for row in before]
    assert [row["status"] for row in after] == ["inactive", "active", "inactive", "active"]
    with Session(engine) as reader:
        assert {row.id: row.status for row in reader.scalars(select(TenantModel).where(TenantModel.id.in_([row["id"] for row in after])))} == {row["id"]: row["status"] for row in after}


def test_blank_patch_status_and_rejections_have_independent_readback(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    create(client, models=[])
    assert client.get("/api/v1/models").json()["data"]["items"] == []
    registered = client.post("/api/v1/providers/OpenAI/instances/first/models", json={"model_name": "zero", "model_type": ["ocr", "image2text"], "max_tokens": 0, "extra": {"is_tools": False}})
    assert registered.status_code == 200, registered.text
    identifier = registered.json()["data"]["id"]
    assert client.put("/api/v1/providers/OpenAI/instances/first", json={"api_key": "", "region": ""}).status_code == 200
    assert client.put("/api/v1/providers/OpenAI/instances/first", json={"clear_api_key": True}).status_code == 400
    assert client.patch("/api/v1/models/default", json={"model_type": "embedding", "model_id": identifier}).status_code == 400
    for query in ["page=0", "page=1&page=2", "page_size=101", "page_size=1.0", "page_size=nan", "active=1", "model_type=unknown"]:
        assert client.get("/api/v1/models?" + query).status_code == 422
    assert client.put("/api/v1/providers/OpenAI/instances/first", json={"status": "inactive"}).status_code == 200
    assert client.get("/api/v1/models?active=true").json()["data"]["items"] == []
    with Session(engine) as db:
        instance = db.scalar(select(TenantModelInstance))
        assert instance.api_key == "fixture-shared-key" and instance.region == "" and instance.status == "inactive"
        row = db.get(TenantModel, identifier)
        assert row.max_tokens == 0
        assert db.get(Tenant, owner).tenant_embd_id is None
        with pytest.raises(LookupError, match="unavailable"):
            get_model_config_by_type_and_name(db, owner, "ocr", str(identifier))


def test_atomic_create_failure_and_empty_provider_deletion(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, _owner, engine, module = http
    assert client.put("/api/v1/providers", json={"provider_name": "OpenAI"}).status_code == 200
    assert client.delete("/api/v1/providers/OpenAI").status_code == 200
    assert client.put("/api/v1/providers", json={"provider_name": "OpenAI"}).status_code == 200

    async def fail(*args: Any, **kwargs: Any) -> None:
        raise SQLAlchemyError("synthetic storage failure containing fixture-key")

    monkeypatch.setattr(module.service, "add_model", fail)
    response = client.post("/api/v1/providers/OpenAI/instances", json={"instance_name": "failed", "api_key": "fixture-key"})
    assert response.status_code == 500 and "fixture-key" not in response.text
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(TenantModelProvider)) == 1
        assert db.scalar(select(func.count()).select_from(TenantModelInstance)) == 0
        assert db.scalar(select(func.count()).select_from(TenantModel)) == 0


def test_long_base_url_strict_paths_and_validation_never_echo_secrets(http: tuple[Any, ...]) -> None:
    client, _owner, engine, _module = http
    create(client, models=[])
    registered = client.post("/api/v1/providers/OpenAI/instances/first/models", json={"model_name": "long-url", "model_type": ["chat"], "max_tokens": 0})
    identifier = registered.json()["data"]["id"]
    long_url = "https://long.invalid/" + "path" * 90
    response = client.put("/api/v1/providers/OpenAI/instances/first", json={"base_url": long_url})
    assert response.status_code == 200, response.text
    for invalid in ["0", "01", "+1", "1.0", "-1", "9223372036854775808"]:
        model_path = "/api/v1/providers/OpenAI/instances/first/models"
        assert client.patch(model_path + "/long-url", json={"model_id": invalid, "status": "inactive"}).status_code == 422
        assert client.delete(f"{model_path}/{invalid}").status_code == 405
    secret = "secret-must-never-echo"
    invalid = client.post("/api/v1/providers/OpenAI/instances", json={"instance_name": "bad", "api_key": {"secret": secret}})
    assert invalid.status_code == 422 and secret not in invalid.text
    with Session(engine) as db:
        assert db.get(TenantModelInstance, db.get(TenantModel, identifier).instance_id).base_url == long_url
        assert db.get(TenantModel, identifier).status == "active"
        assert db.scalar(select(func.count()).select_from(TenantModelInstance)) == 1


@pytest.mark.parametrize("scope", ["provider", "instance", "model"])
def test_deletion_lists_all_references_without_leaking_foreign_resources(http: tuple[Any, ...], scope: str) -> None:
    from api.db.db_models import Search, UserCanvas, UserCanvasVersion

    client, owner, engine, _module = http
    create(client)
    identifier = client.get("/api/v1/models").json()["data"]["items"][0]["id"]
    other, canvas_id, version_id, search_id, private_id = (uuid4().hex for _ in range(5))
    with Session(engine) as db:
        db.add(tenant(other))
        db.add(UserCanvas(id=canvas_id, user_id=owner, title="Current agent", dsl={"llm_id": str(identifier), "tenant_llm_id": identifier}))
        db.add(UserCanvasVersion(id=version_id, user_canvas_id=canvas_id, title="Published agent", release=True, create_time=2, dsl={"llm_id": identifier}))
        db.add(Search(id=search_id, tenant_id=owner, name="Deleted search", created_by=owner, status="0", search_config={"chat_id": str(identifier)}))
        db.add(Search(id=private_id, tenant_id=other, name="Private foreign name", created_by=other, search_config={"chat_id": str(identifier)}))
        db.commit()
    assert client.patch("/api/v1/models/default", json={"model_type": "chat", "model_id": identifier}).status_code == 200
    path = "/api/v1/providers/OpenAI"
    if scope == "provider":
        response = client.delete(path)
    elif scope == "instance":
        response = client.request("DELETE", path + "/instances", json={"instances": ["first"]})
    else:
        response = client.request("DELETE", path + "/instances/first/models", json={"model_name": ["catalog-chat"]})
    assert response.status_code == 409
    payload = response.json()
    assert payload["error_code"] == "MODEL_REFERENCED"
    references = payload["data"]["references"]
    assert len(references) == 4
    by_type = {item["resource_type"]: item for item in references}
    assert by_type["UserCanvas"]["resource_name"] == "Current agent"
    assert by_type["UserCanvasVersion"]["resource_id"] == version_id
    assert by_type["UserCanvasVersion"]["resource_name"] == "Published agent"
    assert "Search" not in by_type
    assert all(item["is_deleted"] is False for item in references)
    assert by_type["Tenant"]["resource_id"] == owner
    assert by_type["SharedResource"]["resource_id"] is None
    assert by_type["SharedResource"]["resource_name"] is None
    assert all(item["model_names"] == ["catalog-chat"] for item in references)
    assert "fixture-shared-key" not in response.text and "Private foreign name" not in response.text and private_id not in response.text
    with Session(engine) as reader:
        assert reader.get(TenantModel, identifier) is not None
        assert reader.scalar(select(func.count()).select_from(TenantModelProvider)) == 1
        assert reader.scalar(select(func.count()).select_from(TenantModelInstance)) == 1
        assert reader.get(Tenant, owner).tenant_llm_id == identifier
        assert reader.get(UserCanvasVersion, version_id).dsl == {"llm_id": identifier}


def test_deleting_memory_releases_model_but_canvas_file_parser_still_blocks(http: tuple[Any, ...]) -> None:
    from api.db.db_models import Memory, UserCanvas
    from api.db.memory_revision_models import ManagedMemoryState

    client, owner, engine, _module = http
    create(client)
    identifier = client.get("/api/v1/models").json()["data"]["items"][0]["id"]
    memory_id, canvas_id = uuid4().hex, uuid4().hex
    path = "/api/v1/providers/OpenAI/instances"
    with Session(engine) as db:
        db.add(Memory(id=memory_id, tenant_id=owner, name="Bank", llm_id=identifier, tenant_llm_id=identifier, embd_id=""))
        db.add(UserCanvas(id=canvas_id, user_id=owner, title="Agent", dsl={"components": {"begin": {"obj": {"params": {"layout_recognize": identifier}}}}}))
        db.commit()
        for state in (None, "active", "deleting"):
            if state:
                db.merge(ManagedMemoryState(memory_id=memory_id, tenant_id=owner, state=state))
                db.commit()
            response = client.request("DELETE", path, json={"instances": ["first"]})
            assert response.status_code == 409, response.text
            expected = ["UserCanvas"] if state == "deleting" else ["Memory", "UserCanvas"]
            assert [ref["resource_type"] for ref in response.json()["data"]["references"]] == expected
        db.execute(update(UserCanvas).where(UserCanvas.id == canvas_id).values(dsl={"components": {"begin": {"obj": {"params": {"layout_recognize": "DeepDOC"}}}}}))
        db.commit()
    response = client.request("DELETE", path, json={"instances": ["first"]})
    assert response.status_code == 200, response.text
    with Session(engine) as reader:
        assert reader.get(TenantModel, identifier) is None
        assert reader.get(Memory, memory_id).llm_id == identifier
        assert reader.get(ManagedMemoryState, memory_id).state == "deleting"


@pytest.mark.parametrize("scope", ["provider", "instance", "model"])
def test_model_deletion_preserves_history_and_ignores_deleted_consumers(http: tuple[Any, ...], scope: str) -> None:
    from api.db.db_models import API4Conversation, Document, Knowledgebase, PipelineOperationLog, Search, UserCanvas, UserCanvasVersion

    client, owner, engine, _module = http
    create(client)
    identifier = client.get("/api/v1/models").json()["data"]["items"][0]["id"]
    canvas_id, version_id, published_id, current_id, conversation_id, deleted_search_id, kb_id, deleted_kb_id, document_id, parent_deleted_doc_id, log_id = (uuid4().hex for _ in range(11))
    snapshot = {"components": {"agent": {"params": {"llm_id": str(identifier)}}}}
    with Session(engine) as db:
        db.add(UserCanvas(id=canvas_id, user_id=owner, title="Current agent", dsl={}))
        db.add(UserCanvasVersion(id=published_id, user_canvas_id=canvas_id, title="Previous release", release=True, create_time=1, dsl=snapshot))
        db.add(UserCanvasVersion(id=current_id, user_canvas_id=canvas_id, title="Serving release", release=True, create_time=2, dsl={}))
        db.add(UserCanvasVersion(id=version_id, user_canvas_id=canvas_id, title="Draft history", release=False, create_time=3, dsl=snapshot))
        db.add(API4Conversation(id=conversation_id, dialog_id=canvas_id, user_id=owner, name="Existing conversation", source="agent", dsl=snapshot))
        db.add(Search(id=deleted_search_id, tenant_id=owner, name="Deleted search", created_by=owner, status="0", search_config={"chat_id": str(identifier)}))
        db.add(Knowledgebase(id=kb_id, tenant_id=owner, created_by=owner, name="Dataset", embd_id="", status="1"))
        db.add(Knowledgebase(id=deleted_kb_id, tenant_id=owner, created_by=owner, name="Deleted dataset", embd_id=str(identifier), status="0"))
        for doc_id, parent, status in ((document_id, kb_id, "0"), (parent_deleted_doc_id, deleted_kb_id, "1")):
            db.add(Document(id=doc_id, kb_id=parent, created_by=owner, name="Archived document", type="txt", parser_id="naive", parser_config={"llm_id": str(identifier)}, status=status))
        db.add(
            PipelineOperationLog(
                id=log_id,
                tenant_id=owner,
                kb_id=kb_id,
                parser_id="naive",
                document_name="Processed document",
                document_suffix="txt",
                document_type="txt",
                source_from="local",
                operation_status="completed",
                dsl=snapshot,
            )
        )
        # BaseModel's insert hook owns timestamps; establish the persisted
        # version ordering after insertion rather than relying on constructor values.
        db.flush()
        for version, timestamp in ((published_id, 1), (current_id, 2), (version_id, 3)):
            db.execute(update(UserCanvasVersion).where(UserCanvasVersion.id == version).values(create_time=timestamp))
        db.commit()
    path = "/api/v1/providers/OpenAI"
    if scope == "provider":
        response = client.delete(path)
    elif scope == "instance":
        response = client.request("DELETE", path + "/instances", json={"instances": ["first"]})
    else:
        response = client.request("DELETE", path + "/instances/first/models", json={"model_name": ["catalog-chat"]})
    assert response.status_code == 200, response.text
    with Session(engine) as reader:
        assert reader.get(TenantModel, identifier) is None
        assert reader.get(UserCanvasVersion, version_id).dsl == snapshot
        assert reader.get(UserCanvasVersion, published_id).dsl == snapshot
        assert reader.get(UserCanvasVersion, current_id).dsl == {}
        assert reader.get(API4Conversation, conversation_id).dsl == snapshot
        assert reader.get(PipelineOperationLog, log_id).dsl == snapshot
        assert reader.get(Search, deleted_search_id).status == "0"
        assert reader.get(Document, document_id).parser_config == {"llm_id": str(identifier)}
        assert reader.get(Document, parent_deleted_doc_id).status == "1"
        with pytest.raises(LookupError, match="not found"):
            get_model_config_by_id(reader, identifier, tenant_id=owner, model_type="chat")


def test_published_version_and_live_document_remain_protected_until_replaced(http: tuple[Any, ...]) -> None:
    from api.db.db_models import Document, Knowledgebase, UserCanvas, UserCanvasVersion

    client, owner, engine, _module = http
    create(client)
    identifier = client.get("/api/v1/models").json()["data"]["items"][0]["id"]
    canvas_id, published_id, draft_id, kb_id, document_id = (uuid4().hex for _ in range(5))
    with Session(engine) as db:
        db.add(UserCanvas(id=canvas_id, user_id=owner, title="Agent draft", dsl={}))
        db.add(UserCanvasVersion(id=published_id, user_canvas_id=canvas_id, title="Serving version", release=True, create_time=1, dsl={"llm_id": str(identifier)}))
        db.add(UserCanvasVersion(id=draft_id, user_canvas_id=canvas_id, title="Newer draft", release=False, create_time=2, dsl={}))
        db.add(Knowledgebase(id=kb_id, tenant_id=owner, created_by=owner, name="Dataset", embd_id="", status="1"))
        db.add(Document(id=document_id, kb_id=kb_id, created_by=owner, name="Live document", type="txt", parser_id="naive", parser_config={"llm_id": identifier}, status="1"))
        db.commit()
    path = "/api/v1/providers/OpenAI/instances/first/models"
    response = client.request("DELETE", path, json={"model_name": ["catalog-chat"]})
    assert response.status_code == 409, response.text
    references = {item["resource_type"]: item for item in response.json()["data"]["references"]}
    assert set(references) == {"UserCanvasVersion", "Document"}
    assert references["UserCanvasVersion"]["resource_id"] == published_id
    assert references["Document"]["resource_name"] == "Live document"
    with Session(engine) as db:
        assert db.get(TenantModel, identifier) is not None
        db.get(Document, document_id).status = "0"
        db.add(UserCanvasVersion(id=uuid4().hex, user_canvas_id=canvas_id, title="Replacement release", release=True, create_time=3, dsl={}))
        db.commit()
    assert client.request("DELETE", path, json={"model_name": ["catalog-chat"]}).status_code == 200
    with Session(engine) as reader:
        assert reader.get(UserCanvasVersion, published_id).dsl == {"llm_id": str(identifier)}
        assert reader.get(TenantModel, identifier) is None


def test_reference_checks_use_model_fields_and_owner_scope(http: tuple[Any, ...]) -> None:
    from api.db.db_models import Search, UserCanvas

    client, owner, engine, _module = http
    create(client)
    identifier = client.get("/api/v1/models").json()["data"]["items"][0]["id"]
    other = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(other))
        db.add(Search(id=uuid4().hex, tenant_id=other, name="catalog-chat@OpenAI", created_by=other, description="catalog-chat@OpenAI", search_config={"chat_id": "catalog-chat@OpenAI"}))
        canvas = UserCanvas(id=uuid4().hex, user_id=owner, title="Agent", dsl={"components": {"llm": {"params": {"llm_id": str(identifier)}}}})
        db.add(canvas)
        db.commit()
        canvas_id = canvas.id
    assert client.delete("/api/v1/providers/OpenAI").status_code == 409
    with Session(engine) as db:
        assert db.get(TenantModel, identifier) is not None
        canvas = db.get(UserCanvas, canvas_id)
        canvas.dsl = {"components": {"parser": {"params": {"layout_recognize": str(identifier)}}}}
        db.commit()
    assert client.delete("/api/v1/providers/OpenAI").status_code == 409
    with Session(engine) as db:
        canvas = db.get(UserCanvas, canvas_id)
        canvas.dsl = {}
        db.commit()
    with Session(engine) as db:
        search = Search(id=uuid4().hex, tenant_id=owner, name="Model search", created_by=owner, search_config={"chat_id": str(identifier)})
        db.add(search)
        db.commit()
        search_id = search.id
    assert client.delete("/api/v1/providers/OpenAI").status_code == 409
    with Session(engine) as db:
        search = db.get(Search, search_id)
        search.search_config = {"chat_id": identifier}
        db.commit()
    assert client.delete("/api/v1/providers/OpenAI").status_code == 409
    with Session(engine) as db:
        db.delete(db.get(Search, search_id))
        db.commit()
    assert client.delete("/api/v1/providers/OpenAI").status_code == 200
    with Session(engine) as db:
        assert db.get(TenantModel, identifier) is None
        assert db.scalar(select(func.count()).select_from(Search).where(Search.tenant_id == other)) == 1


def test_foreign_owner_denials_have_no_writes(http: tuple[Any, ...]) -> None:
    from api.utils.api_utils import async_current_user

    client, _owner, engine, _module = http
    create(client)
    identifier = client.get("/api/v1/models").json()["data"]["items"][0]["id"]
    other = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(other))
        db.commit()
    client.app.dependency_overrides[async_current_user] = lambda: SimpleNamespace(id=other)
    assert client.get("/api/v1/models").json()["data"]["items"] == []
    assert client.get("/api/v1/providers/OpenAI/instances").status_code == 404
    assert client.put("/api/v1/providers/OpenAI/instances/first", json={"api_key": "forbidden"}).status_code == 404
    assert client.delete("/api/v1/providers/OpenAI").status_code == 404
    assert client.patch("/api/v1/models/default", json={"model_type": "chat", "model_id": identifier}).status_code == 404
    with Session(engine) as db:
        assert db.scalar(select(TenantModelInstance.api_key)) == "fixture-shared-key"
        assert db.scalar(select(func.count()).select_from(TenantModel)) == 1
        assert db.get(Tenant, other).tenant_llm_id is None


def test_logout_persists_invalidation_and_commit_failure_rolls_back(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from fastapi import HTTPException

    from api.db.db_models import APIToken, User

    monkeypatch.setitem(resources._state, "secret_key", "test-only-logout-key")
    from datetime import UTC, datetime

    from api.apps import load_user, manager
    from api.apps.restful_apis.user_api import log_out
    from api.identity.principal import AuthenticatedActor, AuthenticationContext, AuthenticationSource, IdentityAssurance, TenantMembershipEvidence, build_principal_from_authenticated_actor

    owner = uuid4().hex
    email = f"{owner}@fixture.invalid"
    with Session(owned_engine) as db:
        db.add(User(id=owner, nickname="Logout", email=email, access_token="old-access", password="unused"))
        db.add(tenant(owner))
        db.add(APIToken(tenant_id=owner, token="fixture-independent-api-key", name="separate"))
        db.commit()
    principal = build_principal_from_authenticated_actor(
        actor=AuthenticatedActor(platform_user_id=owner, display_name="Logout"),
        membership=TenantMembershipEvidence(platform_user_id=owner, tenant_id=owner),
        authentication=AuthenticationContext(source=AuthenticationSource.WEB_SESSION, assurance=IdentityAssurance.AUTHENTICATED, validated_at=datetime.now(UTC)),
    )
    jwt = manager.create_access_token(data={"sub": owner})

    async def invoke(fail: bool = False, marker: str = "old-access") -> None:
        async_engine = create_async_engine(owned_engine.url)
        async with AsyncSession(async_engine, expire_on_commit=False) as db:
            if fail:

                async def fail_commit() -> None:
                    raise SQLAlchemyError("fixture storage error")

                monkeypatch.setattr(db, "commit", fail_commit)
            try:
                await log_out(db, (principal, marker))
            finally:
                await db.close()
                await async_engine.dispose()

    with pytest.raises(HTTPException, match="500"):
        asyncio.run(invoke(True))
    with Session(owned_engine) as db:
        assert db.get(User, owner).access_token == "old-access"
        assert load_user(owner, db) is not None
        # Rotate after authentication but before the first logout is written.
        later = "session:" + uuid4().hex
        db.execute(update(User).where(User.id == owner).values(access_token=later))
        db.commit()
    asyncio.run(invoke())
    with Session(owned_engine) as db:
        assert db.get(User, owner).access_token == later
    asyncio.run(invoke(marker=later))
    with Session(owned_engine) as db:
        assert db.get(User, owner).access_token.startswith("INVALID_")
        assert load_user(manager._get_payload(jwt)["sub"], db) is None
        assert db.scalar(select(APIToken.token).where(APIToken.tenant_id == owner)) == "fixture-independent-api-key"


def test_real_model_http_and_worker_rebind_keep_instance_identity(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import socket
    import threading
    from contextlib import ExitStack
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from api.db.joint_services.tenant_model_service import rebind_model_config
    from api.db.services import tenant_llm_service
    from api.db.services.llm_service import LLMBundle

    client, owner, engine, _module = http
    journal = ResourceJournal("model-http-worker-rebind")
    requests_seen: list[tuple[str, str, str]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests_seen.append((self.path, self.headers["Authorization"], payload["model"]))
            content = json.dumps(
                {
                    "id": "chatcmpl-fixture",
                    "object": "chat.completion",
                    "created": 1,
                    "model": payload["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "fixture answer"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with ExitStack() as cleanup:
        journal.event("reserve-listener", address=["127.0.0.1", 0])
        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider, bind_and_activate=False)
        cleanup.callback(server.server_close)
        server.server_bind()
        address = server.server_address
        port = address[1]
        journal.event("listener-bound", address=list(address))
        server.server_activate()
        thread = threading.Thread(target=server.serve_forever, name="provider-fixture")
        thread.start()
        cleanup.callback(thread.join, 5)
        cleanup.callback(server.shutdown)
        for name in ("first", "second"):
            create(client, name, models=[])
            assert client.put(f"/api/v1/providers/OpenAI/instances/{name}", json={"api_key": "fixture-" + name, "base_url": f"http://127.0.0.1:{port}/{name}/v1"}).status_code == 200
            assert client.post(f"/api/v1/providers/OpenAI/instances/{name}/models", json={"model_name": "same-raw-name", "model_type": ["chat"], "max_tokens": 8192}).status_code == 200
        identifiers = [item["id"] for item in client.get("/api/v1/models").json()["data"]["items"]]

        async def infer() -> None:
            import aiohttp
            import httpx
            import litellm
            from litellm.caching.llm_caching_handler import LLMClientCache
            from litellm.litellm_core_utils.logging_worker import GLOBAL_LOGGING_WORKER

            task = GLOBAL_LOGGING_WORKER._worker_task
            assert task is None or task.done()
            assert not GLOBAL_LOGGING_WORKER._running_tasks
            owned_cache = LLMClientCache()
            monkeypatch.setattr(litellm, "in_memory_llm_clients_cache", owned_cache)
            async_engine = create_async_engine(engine.url)
            event.listen(async_engine.sync_engine, "before_cursor_execute", engine._provider_reserve)
            monkeypatch.setattr(tenant_llm_service, "async_session_factory", async_sessionmaker(async_engine, expire_on_commit=False))
            journal.event("reserve-sdk-logging-worker", purpose="owned isolated model inference")
            try:
                GLOBAL_LOGGING_WORKER.start()
                for identifier in identifiers:
                    with Session(engine) as db:
                        config = get_model_config_by_id(db, identifier, tenant_id=owner, model_type="chat")
                        original = LLMBundle(db, owner, config, max_retries=1)
                        original.db = None
                        rebuilt = rebind_model_config(db, original, "chat")
                        assert rebuilt["id"] == identifier and rebuilt["api_base"] == config["api_base"]
                        bundle = LLMBundle(db, owner, rebuilt, max_retries=1)
                        bundle.db = None
                    try:
                        assert await bundle.async_chat("", [{"role": "user", "content": "hello"}], {"temperature": 0}) == "fixture answer"
                    finally:
                        await bundle.aclose()
                        await original.aclose()
            finally:
                await GLOBAL_LOGGING_WORKER.stop()
                await GLOBAL_LOGGING_WORKER.clear_queue()
                await litellm.close_litellm_async_clients()
                seen: set[int] = set()
                sessions: list[Any] = []

                def collect(value: Any) -> None:
                    if id(value) in seen:
                        return
                    seen.add(id(value))
                    if isinstance(value, (aiohttp.ClientSession, httpx.AsyncClient)):
                        sessions.append(value)
                    fields = vars(value) if hasattr(value, "__dict__") else {}
                    for key in ("client", "_client", "client_session", "_transport", "transport"):
                        if key in fields:
                            collect(fields[key])

                for handler in owned_cache.cache_dict.values():
                    collect(handler)
                collect(getattr(litellm, "base_llm_aiohttp_handler", None))
                # This test owns the isolated SDK cache. The installed SDK's
                # cleanup hook misses some wrapped transports, so close the
                # exact remaining sessions and independently read their state.
                for value in sessions:
                    if isinstance(value, aiohttp.ClientSession):
                        if not value.closed:
                            await value.close()
                    elif not value.is_closed:
                        await value.aclose()
                assert all(value.closed if isinstance(value, aiohttp.ClientSession) else value.is_closed for value in sessions)
                assert GLOBAL_LOGGING_WORKER._worker_task is None and not GLOBAL_LOGGING_WORKER._running_tasks
                assert GLOBAL_LOGGING_WORKER._queue is None or GLOBAL_LOGGING_WORKER._queue.empty()
                journal.event("sdk-clients-cleaned", sessions=len(sessions), closed=True, logging_tasks_stopped=True)
                await async_engine.dispose()

        asyncio.run(infer())
        assert requests_seen == [("/first/v1/chat/completions", "Bearer fixture-first", "same-raw-name"), ("/second/v1/chat/completions", "Bearer fixture-second", "same-raw-name")]
        with Session(engine) as db:
            assert [db.get(TenantModel, identifier).used_tokens for identifier in identifiers] == [3, 3]
    with ExitStack() as probes:
        probe = probes.enter_context(socket.socket())
        probe.bind(("127.0.0.1", 0))
        if probe.getsockname()[1] == port:
            probe = probes.enter_context(socket.socket())
            probe.bind(("127.0.0.1", 0))
        probe.settimeout(1)
        assert probe.getsockname()[1] != port
        assert probe.connect_ex(address) != 0
    assert not thread.is_alive()
    journal.event("listener-cleaned", address=list(address), absent=True, thread_stopped=True)


def test_default_ocr_and_parser_model_reference_preserve_model_tool_override(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.db_models import UserTenant
    from api.db.joint_services.tenant_model_service import resolve_parser_reference
    from api.db.services.user_service import TenantService

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "PaddleOCR", "llm": []}])
    assert client.put("/api/v1/providers", json={"provider_name": "PaddleOCR"}).status_code == 200
    key = json.dumps({"api_key": "fixture-ocr", "is_tools": True, "PADDLEOCR_URL": "https://ocr.invalid", "PADDLEOCR_API_TOKEN": "fixture-token"})
    response = client.post(
        "/api/v1/providers/PaddleOCR/instances",
        json={"instance_name": "local", "api_key": key, "model_ids": [], "custom_model": {"model_name": "ocr-model", "model_types": ["ocr"], "max_tokens": 0, "is_tools": False}},
    )
    assert response.status_code == 200, response.text
    model = client.get("/api/v1/providers/PaddleOCR/instances/local/models").json()["data"]["items"][0]
    assert client.patch("/api/v1/models/default", json={"model_type": "ocr", "model_id": model["id"]}).status_code == 200
    with Session(engine) as db:
        db.add(UserTenant(id=uuid4().hex, tenant_id=owner, user_id=owner, role="owner", invited_by=owner))
        db.commit()
    with Session(engine) as db:
        (info,) = TenantService.get_info_by(db, owner)
        assert info["tenant_ocr_id"] == info["ocr_id"] == model["id"]
        config = get_tenant_default_model_by_type(db, owner, "ocr")
        assert config["mdl_type"] == "ocr" and config["max_tokens"] == 0 and config["is_tools"] is False
        assert json.loads(config["api_key_payload"])["PADDLEOCR_API_TOKEN"] == "fixture-token"
        assert resolve_parser_reference(db, owner, str(model["id"])) == ("PaddleOCR", str(model["id"]))
    assert client.delete("/api/v1/providers/PaddleOCR").status_code == 409


def test_workflow_embedding_consumer_selects_owner_and_capability(http: tuple[Any, ...]) -> None:
    from workflow_v2.component.knowledge_base_search_component import KnowledgeBaseSearchComponent

    client, owner, engine, _module = http
    create(client, models=[])
    response = client.post(
        "/api/v1/providers/OpenAI/instances/first/models",
        json={
            "model_name": "shared-embedding",
            "model_type": ["rerank", "embedding"],
            "max_tokens": 0,
            "extra": {"is_tools": False},
        },
    )
    assert response.status_code == 200, response.text
    identifier = response.json()["data"]["id"]
    with Session(engine) as db:
        component = object.__new__(KnowledgeBaseSearchComponent)
        component.db = db
        kb = SimpleNamespace(tenant_id=owner, tenant_embd_id=identifier, embd_id="ignored-legacy-name")
        bundle = component._build_embedding_model([kb])
        assert bundle.llm_type == "embedding" and bundle.llm_name == "shared-embedding"
        assert bundle.tenant_id == owner
        foreign = SimpleNamespace(tenant_id=uuid4().hex, tenant_embd_id=identifier, embd_id="ignored")
        with pytest.raises(LookupError, match="not found"):
            component._build_embedding_model([foreign])


def test_async_construction_detaches_before_callback_returns(http: tuple[Any, ...]) -> None:
    import asyncio

    from api.db.joint_services.tenant_model_service import detached_bundle

    client, owner, engine, _module = http
    create(client)
    identifier = client.get("/api/v1/models").json()["data"]["items"][0]["id"]

    async def check() -> None:
        async_engine = create_async_engine(engine.url)
        try:
            async with AsyncSession(async_engine) as db:

                def construct(session: Session) -> Any:
                    config = get_model_config_by_id(session, identifier, tenant_id=owner, model_type="chat")
                    bundle = detached_bundle(session, owner, config)
                    assert bundle.db is None
                    return bundle

                bundle = await db.run_sync(construct)
                assert bundle.db is None
                assert await db.scalar(select(Tenant.id).where(Tenant.id == owner)) == owner
        finally:
            await async_engine.dispose()

    asyncio.run(check())


@pytest.mark.parametrize("provider_name,base_path", [("OpenAI", "/v1"), ("BaiduYiyan", "/v2"), ("Tongyi-Qianwen", "/compatible-mode/v1"), ("VLLM", "/mount"), ("VLLM", "/mount/v1/")])
def test_provider_connection_and_atomic_create_use_real_adapter_and_zero_write_failures(
    http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, provider_name: str, base_path: str
) -> None:
    import socket
    import threading
    from contextlib import ExitStack
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": provider_name, "llm": []}])
    journal = ResourceJournal("provider-connection-atomic-http")
    use_owned_provider_probe(monkeypatch, journal)
    requests_seen: list[str] = []
    state = {"failure": False, "malformed": False}
    unblock = threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def do_POST(self) -> None:
            assert self.path == (base_path.rstrip("/") + ("/v1" if provider_name == "VLLM" and not base_path.rstrip("/").endswith("/v1") else "") + "/chat/completions")
            assert self.headers["Authorization"] == "Bearer probe-SECRET-key"
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests_seen.append(payload["model"])
            if payload["model"] == "delayed":
                unblock.wait(5)
                return
            if state["failure"]:
                status, body = 401, {"error": {"message": "probe-SECRET-key", "type": "authentication_error"}}
            elif state["malformed"]:
                status, body = 200, {"choices": []}
            else:
                status, body = (
                    200,
                    {
                        "id": "chatcmpl-probe",
                        "object": "chat.completion",
                        "created": 1,
                        "model": payload["model"],
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    },
                )
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    def counts() -> tuple[int, ...]:
        with Session(engine) as db:
            return tuple(db.scalar(select(func.count()).select_from(model)) for model in (TenantModelProvider, TenantModelInstance, TenantModel))

    with ExitStack() as cleanup:
        journal.event("reserve-listener", address=["127.0.0.1", 0])
        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider, bind_and_activate=False)
        cleanup.callback(server.server_close)
        server.server_bind()
        address = server.server_address
        journal.event("listener-bound", address=list(address))
        server.server_activate()
        thread = threading.Thread(target=server.serve_forever, name="owned-provider-probe")
        thread.start()
        cleanup.callback(thread.join, 5)
        cleanup.callback(server.shutdown)
        candidate = {
            "api_key": "probe-SECRET-key",
            "base_url": f"http://127.0.0.1:{address[1]}{base_path}",
            "region": "",
            "model_ids": [],
            "custom_model": {"model_name": "custom-zero", "model_types": ["chat", "image2text"], "max_tokens": 0, "is_tools": False},
        }
        endpoint = f"/api/v1/providers/{provider_name}"
        assert counts() == (0, 0, 0)
        verified = client.post(endpoint + "/connection", json=candidate)
        assert verified.status_code == 200, verified.text
        assert verified.json()["data"] == {"verified": True, "model_name": "custom-zero", "model_type": "chat"}
        assert counts() == (0, 0, 0)
        state["failure"] = True
        rejected = client.post(endpoint + "/instances", json={"instance_name": "first", **candidate})
        assert rejected.status_code == 400 and "probe-SECRET-key" not in rejected.text
        assert counts() == (0, 0, 0)
        state["failure"], state["malformed"] = False, True
        assert client.post(endpoint + "/instances", json={"instance_name": "first", **candidate}).status_code == 400
        assert counts() == (0, 0, 0)
        state["malformed"] = False
        for name in ("first", "second"):
            saved = client.post(endpoint + "/instances", json={"instance_name": name, **candidate})
            assert saved.status_code == 200, saved.text
            assert "probe-SECRET-key" not in saved.text
        assert counts() == (1, 2, 2)
        assert requests_seen == ["custom-zero"] * 5  # Verify + two failed creates + two actual revalidations.
        path = endpoint + "/instances/first"
        state["failure"] = True
        failed = client.get(path + "/connection")
        assert failed.status_code == 400 and "probe-SECRET-key" not in failed.text
        state["failure"] = False
        checked = client.get(path + "/connection")
        assert checked.status_code == 200 and checked.json() == verified.json()
        assert checked.headers["cache-control"] == "no-store"
        assert client.put(path, json={"status": "inactive"}).status_code == 200
        assert client.get(path + "/connection").status_code == 400
        assert len(requests_seen) == 7
        before = len(requests_seen)
        assert client.post(endpoint + "/instances", json={"instance_name": "first", **candidate}).status_code == 409
        assert client.post(endpoint + "/instances", json={"instance_name": "empty", **candidate, "custom_model": None}).status_code == 400
        assert len(requests_seen) == before and counts() == (1, 2, 2)
        with Session(engine) as db:
            rows = db.scalars(select(TenantModelInstance)).all()
            assert all(row.api_key == "probe-SECRET-key" for row in rows)
            assert all(row.max_tokens == 0 for row in db.scalars(select(TenantModel)))
            assert all(row.model_types == ["chat", "image2text"] for row in db.scalars(select(TenantModel)))
        assert "probe-SECRET-key" not in caplog.text
        assert client.delete(endpoint).status_code == 200
        assert counts() == (0, 0, 0)
        if provider_name == "OpenAI":
            monkeypatch.setenv("LLM_PROBE_TIMEOUT_SECONDS", "0.5")
            delayed = {**candidate, "custom_model": {**candidate["custom_model"], "model_name": "delayed"}}
            try:
                timed_out = client.post(endpoint + "/instances", json={"instance_name": "delay", **delayed})
                assert timed_out.status_code == 400 and "timed out" in timed_out.text and "probe-SECRET-key" not in timed_out.text
                assert requests_seen[-1] == "delayed" and counts() == (0, 0, 0)
            finally:
                unblock.set()
        journal.event("sql-independent-readback", tenant=owner, counts=list(counts()), provider_calls=len(requests_seen))
    with socket.socket() as reader:
        assert reader.connect_ex(address) != 0
    assert not thread.is_alive()
    journal.event("listener-independent-readback", address=list(address), absent=True, thread_absent=True)


@pytest.mark.parametrize("instance_url", ["", "https://office.test/xiaomi/v1/"])
async def test_xiaomi_catalog_and_registered_instance_send_chat(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, instance_url: str) -> None:
    import httpx2

    from api.db.services.tenant_llm_service import TenantLLMService
    from common import model_http
    from common.app_config import get_factory_llm_infos
    from core.llm import ChatModel, chat

    client, owner, engine, _module = http
    default_url = "https://api.xiaomimimo.com/v1"
    model_limits = {"mimo-v2.5": 1048576, "mimo-v2.5-pro": 1048576, "mimo-v2-flash": 262144}
    calls: list[tuple[str, bool]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert str(request.url) == f"{(instance_url or default_url).rstrip('/')}/chat/completions"
        assert request.headers["api-key"] == "fixture-xiaomi-key" and "Authorization" not in request.headers
        payload = json.loads(request.content)
        model = payload["model"]
        stream = payload.get("stream", False)
        assert payload.get("stream_options") == ({"include_usage": True} if stream else None)
        assert model in model_limits
        assert payload["messages"][-1]["content"] in {"Reply OK", "Tell me about RAG"}
        calls.append((model, stream))
        result = {"id": "fixture-mimo", "created": 1, "model": model, "usage": {"total_tokens": 7}}
        if stream:
            chunk = {**result, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": "stop"}]}
            return httpx2.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n", headers={"Content-Type": "text/event-stream"})
        return httpx2.Response(
            200,
            json={**result, "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    monkeypatch.setattr(model_http.AsyncSDKTransport, "handle_async_request", httpx2.MockTransport(respond).handle_async_request)

    endpoint = "/api/v1/providers/Xiaomi"
    available = client.get("/api/v1/providers?available=true&page_size=100").json()["data"]["items"]
    xiaomi = {"name": "Xiaomi", "model_types": ["chat"], "status": "active", "has_instance": False}
    assert xiaomi in available
    candidate = {"instance_name": "mimo", "base_url": instance_url, "api_key": "fixture-xiaomi-key"}
    response = client.post(endpoint + "/models/discovery", json={"base_url": instance_url, "api_key": candidate["api_key"]})
    assert response.status_code == 200, response.text
    declared = response.json()["data"]["items"]
    assert {model["model_name"]: model["max_tokens"] for model in declared} == model_limits
    assert all(model["model_types"] == ["chat"] and model["features"] == ["is_tools"] and model["source"] == "static" for model in declared)
    assert not calls

    response = client.post(endpoint + "/instances", json=candidate)
    assert response.status_code == 200 and "fixture-xiaomi-key" not in response.text, response.text
    assert calls == [("mimo-v2.5-pro", False)]
    saved = client.get("/api/v1/providers?available=true&page_size=100").json()["data"]["items"]
    assert {**xiaomi, "has_instance": True} in saved
    assert ChatModel["Xiaomi"] is chat.Xiaomi
    with Session(engine) as reader:
        assert reader.scalar(select(TenantModelInstance.base_url)) == instance_url
        rows = reader.scalars(select(TenantModel).order_by(TenantModel.model_name)).all()
        assert {model.model_name: model.max_tokens for model in rows} == model_limits
        for row in rows:
            config = get_model_config_by_id(reader, row.id, tenant_id=owner, model_type="chat")
            adapter = TenantLLMService.model_instance(reader, owner, config)
            assert isinstance(adapter, chat.Xiaomi)
            history = [{"role": "user", "content": "Tell me about RAG"}]
            try:
                assert await adapter.async_chat("", history) == ("OK", 7)
                assert [part async for part in adapter.async_chat_streamly("", history)] == ["OK", 7]
            finally:
                await adapter.async_client.close()
                adapter.client.close()
    assert calls[1:] == [(name, stream) for name in sorted(model_limits) for stream in (False, True)]


def test_region_catalog_effective_status_order_and_provider_key_readback(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.joint_services.tenant_model_service import resolve_model_type

    client, owner, engine, _module = http
    factories = [
        {"name": "SILICONFLOW", "rank": "950", "llm": [{"llm_name": "CN_only", "mdl_type": "embedding", "max_tokens": 0}]},
        {"name": "siliconflow_intl", "llm": [{"llm_name": "intl_only", "mdl_type": "chat", "max_tokens": 0}]},
        {"name": "LocalProvider", "llm": []},
        {"name": "OpenAI", "rank": "999", "llm": [{"llm_name": "chat", "mdl_type": "chat", "max_tokens": 0}]},
    ]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", factories)
    candidate = {"api_key": "shared", "region": "intl", "model_ids": ["intl_only"]}
    for name in ("z_last", "a_first"):
        response = client.post("/api/v1/providers/SILICONFLOW/instances", json={"instance_name": name, **candidate})
        assert response.status_code == 200, response.text
    assert client.post("/api/v1/providers/OpenAI/instances", json={"instance_name": "other", "api_key": "shared"}).status_code == 200
    assert client.put("/api/v1/providers", json={"provider_name": "LocalProvider"}).status_code == 200
    providers = client.get("/api/v1/providers").json()["data"]["items"]
    assert [row["name"] for row in providers] == ["OpenAI", "SILICONFLOW", "LocalProvider"]
    assert "siliconflow_intl" not in {row["name"] for row in client.get("/api/v1/providers?available=true").json()["data"]["items"]}
    supported = client.get("/api/v1/providers/SILICONFLOW/instances/a_first/models?supported=true").json()["data"]["items"]
    assert [row["model_name"] for row in supported] == ["intl_only"]
    assert client.get("/api/v1/providers/SILICONFLOW/models?region=intl").json()["data"]["items"][0]["model_name"] == "intl_only"
    items = client.get("/api/v1/models").json()["data"]["items"]
    assert [(row["provider_name"], row["instance_name"]) for row in items] == [("OpenAI", "other"), ("SILICONFLOW", "a_first"), ("SILICONFLOW", "z_last")]
    identifier = items[1]["id"]
    assert client.put("/api/v1/providers/SILICONFLOW/instances/a_first", json={"status": "inactive"}).status_code == 200
    with Session(engine) as db:
        assert db.get(TenantModel, identifier).status == "active"
        with pytest.raises(LookupError):
            resolve_model_type(db, owner, str(identifier))
        with pytest.raises(LookupError):
            resolve_model_type(db, uuid4().hex, str(items[0]["id"]))
        other = db.scalar(select(TenantModelInstance).where(TenantModelInstance.instance_name == "z_last"))
        assert other is not None
        other.api_key = json.dumps({"api_key": "historical-key", "source_fid": "siliconflow_intl"})
        other.region = ""
        db.commit()
    with Session(engine) as db:
        config = get_model_config_by_id(db, items[2]["id"], tenant_id=owner, model_type="chat")
        assert config["api_key"] == "historical-key" and config["region"] == "intl" and config["api_base"] == "https://api.siliconflow.com/v1"
    for connection in items[1:]:
        url = "/api/v1/providers/SILICONFLOW/instances/" + connection["instance_id"] + "/model-catalog"
        assert [row["model_name"] for row in client.get(url).json()["data"]["items"]] == ["intl_only"]
        assert client.get(url + "?region=cn").status_code == 422
    item = next(row for row in client.get("/api/v1/models").json()["data"]["items"] if row["id"] == identifier)
    assert item["status"] == "active" and item["effective_status"] == "inactive"


def test_empty_ocr_provider_directories_advertise_capability_without_models(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _module = http
    names = ["MinerU", "PaddleOCR", "OpenDataLoader"]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": name, "llm": []} for name in names])
    available = client.get("/api/v1/providers?available=true")
    assert available.status_code == 200, available.text
    items = available.json()["data"]["items"]
    assert {item["name"]: item["model_types"] for item in items} == {name: ["ocr"] for name in names}
    assert all("id" not in item for item in items)
    for name in names:
        assert client.put("/api/v1/providers", json={"provider_name": name}).status_code == 200
        directory = client.get(f"/api/v1/providers/{name}/models").json()["data"]
        assert directory["items"] == [] and directory["total"] == 0
        instances = client.get(f"/api/v1/providers/{name}/instances").json()["data"]
        assert instances["items"] == [] and instances["total"] == 0
    configured = client.get("/api/v1/providers").json()["data"]["items"]
    assert {item["name"]: item["model_types"] for item in configured} == {name: ["ocr"] for name in names}
    assert len({item["id"] for item in configured}) == 3
    # Catalog OCR declarations merge with the provider capability once.
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": name, "llm": [{"llm_name": "declared", "mdl_type": ["ocr", "image2text"], "max_tokens": 0}]} for name in names])
    for query in ("", "?available=true"):
        result = client.get("/api/v1/providers" + query)
        assert {item["name"]: item["model_types"] for item in result.json()["data"]["items"]} == {name: ["image2text", "ocr"] for name in names}
    assert client.get("/api/v1/models").json()["data"]["items"] == []
    with Session(engine) as reader:
        assert reader.scalar(select(func.count()).select_from(TenantModelProvider).where(TenantModelProvider.tenant_id == owner)) == 3
        for model in (TenantModel, TenantModelInstance):
            assert reader.scalar(select(func.count()).select_from(model)) == 0
        assert reader.get(Tenant, owner).tenant_ocr_id is None


def test_provider_inventory_projects_owned_capabilities_without_credentials(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, module = http
    create(client)
    registered = client.post("/api/v1/providers/OpenAI/instances/first/models", json={"model_name": "custom-ocr", "model_type": ["ocr"], "max_tokens": 0})
    assert registered.status_code == 200
    assert client.put("/api/v1/providers/OpenAI/instances/first", json={"status": "inactive"}).status_code == 200
    foreign = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(foreign))
        register_model(db, tenant_id=foreign, provider_name="OpenAI", model_name="foreign-only", instance_name="foreign", model_types=("rerank",), api_key="private-foreign-key", max_tokens=0)
        db.commit()
    # A provider can disappear from the static catalog while its registered
    # tenant inventory remains visible, including disabled custom capabilities.
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [])
    statements: list[str] = []

    async def projected(db: AsyncSession, tenant_id: str) -> dict[str, set[str]]:
        def capture(_conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _many: bool) -> None:
            statements.append(statement)

        connection = await db.connection()
        event.listen(connection.sync_connection, "before_cursor_execute", capture)
        try:
            return await original(db, tenant_id)
        finally:
            event.remove(connection.sync_connection, "before_cursor_execute", capture)

    original = module.service.provider_capabilities_for_owner
    monkeypatch.setattr(module.service, "provider_capabilities_for_owner", projected)
    result = client.get("/api/v1/providers")
    assert result.status_code == 200, result.text
    assert result.json()["data"]["items"][0]["model_types"] == ["chat", "image2text", "ocr"]
    assert len(statements) == 1
    projection = statements[0].split("FROM", 1)[0].lower()
    assert "provider_name" in projection and "model_type" in projection
    assert "api_key" not in projection and "base_url" not in projection
    with Session(engine) as db:
        assert db.scalar(select(TenantModelInstance).where(TenantModelInstance.instance_name == "first")).status == "inactive"
        assert db.scalar(select(func.count()).select_from(TenantModelProvider).where(TenantModelProvider.tenant_id != owner)) == 1
        assert db.scalar(select(TenantModelInstance.api_key).where(TenantModelInstance.instance_name == "foreign")) == "private-foreign-key"


@pytest.mark.external_consumer
@pytest.mark.parametrize("case", ["cn", "intl", "explicit", "mineru", "mixed"])
def test_after298_fixed_web_regions_and_ocr(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str) -> None:
    """Real Web API client → JWT → Python → controlled HTTP → independent SQL."""
    import errno
    import io
    import os
    import socket
    import tempfile
    import threading
    import zipfile
    from contextlib import ExitStack
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx
    import httpx2

    from common import model_http
    from tests.support.model_discovery_web import run_web_discovery

    client, owner, engine, _module = http
    checkout = Path(os.environ["WEB_COMPLETION_CHECKOUT"])
    provider_name = "MinerU" if case == "mineru" else "Tongyi-Qianwen"
    monkeypatch.setattr(
        settings, "FACTORY_LLM_INFOS", [{"name": provider_name, "llm": [] if case == "mineru" else [{"llm_name": "controlled-qwen", "mdl_type": "chat", "max_tokens": 0, "is_tools": False}]}]
    )
    journal = ResourceJournal("after298-web-" + case)
    calls: list[dict[str, Any]] = []
    expected_host = "dashscope-intl.aliyuncs.com" if case in {"intl", "mixed"} else "dashscope.aliyuncs.com"
    model_path = "/custom/v1/models" if case == "explicit" else "/compatible-mode/v1/models"

    from api.db.services import model_provider_service

    original_verify_candidate = model_provider_service.verify_candidate

    def snapshot_counts() -> list[int]:
        with Session(engine) as reader:
            return [reader.scalar(select(func.count()).select_from(model)) for model in (TenantModelProvider, TenantModelInstance, TenantModel)]

    async def measured_verify(db: AsyncSession, tenant_id: str, provider: str, request: ConnectionCandidate) -> dict[str, Any]:
        before = snapshot_counts()
        try:
            return await original_verify_candidate(db, tenant_id, provider, request)
        finally:
            after = snapshot_counts()
            assert before == after
            journal.event("verify-independent-sql-readback", before=before, after=after, unchanged=True)

    monkeypatch.setattr(model_provider_service, "verify_candidate", measured_verify)

    use_owned_provider_probe(monkeypatch, journal)
    original_mkdtemp = tempfile.mkdtemp

    def reserve_parser_temp(suffix: str | None = None, prefix: str | None = None, dir: str | None = None) -> str:
        # Name is fixed before mkdir, rather than recording a random path later.
        path = Path(dir or tempfile.gettempdir()) / ((prefix or "tmp") + uuid4().hex + (suffix or ""))
        journal.event("reserve-parser-directory", path=str(path))
        path.mkdir(mode=0o700)
        return str(path)

    monkeypatch.setattr(tempfile, "mkdtemp", reserve_parser_temp)

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def reply(self, status: int, content: bytes, mime: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_HEAD(self) -> None:
            assert self.path == "/openapi.json"
            calls.append({"path": self.path, "method": "HEAD"})
            self.send_response(200)
            self.end_headers()

        def do_GET(self) -> None:
            if case != "mineru":
                assert self.path == model_path and self.headers["Authorization"] == "Bearer fixture-after298"
                calls.append({"method": "GET", "path": self.path})
                self.reply(200, b'{"data":[{"id":"controlled-qwen"}]}', "application/json")
                return
            assert self.path == "/openapi.json"
            calls.append({"path": self.path})
            self.reply(200, b"{}", "application/json")

        def do_POST(self) -> None:
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/file_parse":
                assert b"%PDF" in payload and b"connection.pdf" in payload
                calls.append({"path": self.path, "pdf": True})
                data = io.BytesIO()
                with zipfile.ZipFile(data, "w") as archive:
                    archive.writestr("connection/connection_content_list.json", json.dumps([{"type": "text", "text": "Connection test", "page_idx": 0, "bbox": [0, 0, 100, 40]}]))
                self.reply(200, data.getvalue(), "application/zip")
                return
            body = json.loads(payload)
            assert self.path.endswith("/chat/completions") and self.headers["Authorization"] == "Bearer fixture-after298"
            calls.append({"path": self.path, "model": body["model"]})
            if body["model"] == "controlled-fail":
                self.reply(401, b'{"error":{"message":"controlled rejection","type":"authentication_error"}}', "application/json")
            else:
                self.reply(
                    200,
                    json.dumps(
                        {
                            "id": "controlled",
                            "object": "chat.completion",
                            "created": 1,
                            "model": body["model"],
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                            "usage": {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0},
                        }
                    ).encode(),
                    "application/json",
                )

    with ExitStack() as cleanup:
        for attempt in range(32):
            address = ("127.0.0.1", 30000 + int(uuid4().hex[:4], 16) % 20000)
            journal.event("reserve-listener", address=list(address), attempt=attempt + 1)
            server = ThreadingHTTPServer(address, Provider, bind_and_activate=False)
            cleanup.callback(server.server_close)
            try:
                server.server_bind()
            except OSError as error:
                server.server_close()
                journal.event("listener-bind-failed", address=list(address), attempt=attempt + 1, errno=error.errno, socket_closed=server.socket.fileno() == -1)
                if error.errno != errno.EADDRINUSE or attempt == 31:
                    raise
            else:
                break
        server.server_activate()
        thread = threading.Thread(target=server.serve_forever, name="after298-provider-" + case)
        journal.event("reserve-thread", name=thread.name, listener=list(address))
        thread.start()

        def stop() -> None:
            server.shutdown()
            thread.join(5)
            server.server_close()
            with socket.socket() as reader:
                absent = reader.connect_ex(address) != 0
            assert absent and not thread.is_alive()
            journal.event("provider-listener-readback", absent=True, thread_absent=True, calls=calls)

        cleanup.callback(stop)
        origin = f"http://{address[0]}:{address[1]}"
        original_send = httpx2.AsyncClient.send

        async def redirect(client: httpx2.AsyncClient, request: httpx2.Request, *args: Any, **kwargs: Any) -> httpx2.Response:
            if request.url.host in {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"}:
                assert case in {"cn", "intl", "mixed"} and request.url.host == expected_host
                assert request.url.path == "/compatible-mode/v1/chat/completions"
                journal.event("controlled-official-request", host=request.url.host, path=request.url.path)
                request.url = request.url.copy_with(scheme="http", host=address[0], port=address[1])
            return await original_send(client, request, *args, **kwargs)

        monkeypatch.setattr(httpx2.AsyncClient, "send", redirect)
        if case != "mineru":
            # Discovery uses the model metadata transport, independent of the chat SDK.
            send_discovery = model_http.AsyncModelTransport.handle_async_request

            async def discover(transport: model_http.AsyncModelTransport, request: httpx.Request) -> httpx.Response:
                assert request.method == "GET" and request.url.path == model_path
                if case == "explicit":
                    assert str(request.url) == origin + model_path
                else:
                    assert str(request.url) == f"https://{expected_host}{model_path}"
                    journal.event("controlled-official-discovery", host=request.url.host, path=request.url.path)
                    request.url = request.url.copy_with(scheme="http", host=address[0], port=address[1])
                return await send_discovery(transport, request)

            monkeypatch.setattr(model_http.AsyncModelTransport, "handle_async_request", discover)
        key = json.dumps({"api_key": {"mineru_apiserver": origin, "mineru_delete_output": 1}}) if case == "mineru" else "fixture-after298"
        base = origin + "/custom/v1" if case == "explicit" else ""
        region = "intl" if case in {"intl", "explicit", "mixed"} else "cn" if case == "cn" else ""
        expected = {"MinerU" if case == "mineru" else "controlled-qwen": {"model_types": ["ocr" if case == "mineru" else "chat"], "max_tokens": 0, "is_tools": False}}
        if case == "mixed":
            expected["manual-qwen"] = {"model_types": ["chat"], "max_tokens": 0, "is_tools": False}
        run_web_discovery(
            client,
            owner,
            engine,
            base,
            journal,
            checkout,
            tmp_path,
            provider_name=provider_name,
            api_key=key,
            expected_models=expected,
            invalid_base_url="",
            region=region,
            descriptor_extra={"after298Case": case, "rejectedModelName": "controlled-fail"},
        )
        assert calls
        if case == "mineru":
            assert sum(call["path"] == "/file_parse" for call in calls) >= 2
        else:
            assert [call for call in calls if call.get("method") == "GET"] == [{"method": "GET", "path": model_path}]
            assert sum(call.get("model") == "controlled-fail" for call in calls) == 2
            assert sum(call.get("model") == "controlled-qwen" for call in calls) >= 2
        monkeypatch.setattr(tempfile, "mkdtemp", original_mkdtemp)


def test_localai_custom_tag_rest_uses_authoritative_callable_id(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "LocalAI", "llm": []}])
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    state: dict[str, Any] = {"ambiguous": False, "calls": []}

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def reply(self, value: dict[str, Any]) -> None:
            content = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self) -> None:
            if self.path == "/api/tags":
                names = ["llama3:7b", "llama3:q4"] if state["ambiguous"] else ["llama3:7b"]
                self.reply({"models": [{"name": name} for name in names]})
            else:
                assert self.path == "/v1/models"
                self.reply({"data": [{"id": "llama3"}]})

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append((self.path, payload["model"]))
            if self.path == "/api/show":
                assert payload["model"] == "llama3:7b"
                self.reply({"capabilities": ["completion"], "model_info": {"general.context_length": 0}})
            else:
                assert self.path == "/v1/chat/completions" and payload["model"] == "llama3"
                self.reply({"id": "controlled", "model": "llama3", "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]})

    with registered_provider(Provider, "localai-custom-tag-http") as base:
        discovered = client.post("/api/v1/providers/LocalAI/models/discovery", json={"base_url": base, "api_key": ""})
        assert discovered.status_code == 200, discovered.text
        declarations = discovered.json()["data"]["items"]
        assert [item["model_name"] for item in declarations] == ["llama3"]
        candidate = {"base_url": base, "api_key": "", "model_ids": [], "custom_models": [{key: item[key] for key in ("model_name", "model_types", "max_tokens", "is_tools")} for item in declarations]}
        verified = client.post("/api/v1/providers/LocalAI/connection", json=candidate)
        assert verified.status_code == 200 and verified.json()["data"]["model_name"] == "llama3", verified.text
        created = client.post("/api/v1/providers/LocalAI/instances", json={"instance_name": "local", **candidate})
        assert created.status_code == 200, created.text
        with Session(engine) as reader:
            model = reader.scalar(select(TenantModel))
            row = reader.get(TenantModel, model.id)
            assert model.model_name == "llama3" and model.model_types == ["chat"]
            assert reader.get(TenantModelProvider, row.provider_id).tenant_id == owner and row.max_tokens == 0
            assert get_model_config_by_id(reader, row.id, tenant_id=owner, model_type="chat")["llm_name"] == "llama3"
        assert state["calls"] == [("/api/show", "llama3:7b"), ("/v1/chat/completions", "llama3"), ("/v1/chat/completions", "llama3")]
        state["ambiguous"] = True
        ambiguous = client.post("/api/v1/providers/LocalAI/models/discovery", json={"base_url": base, "api_key": ""})
        assert ambiguous.status_code == 502
        with Session(engine) as reader:
            assert reader.scalar(select(func.count()).select_from(TenantModel)) == 1


def test_fish_audio_real_adapter_verification_and_atomic_sql(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    import ormsgpack

    from api.db.services.llm_service import LLMBundle
    from api.utils.api_utils import async_current_user

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "Fish Audio", "llm": []}])
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    voice = "1234567890abcdef12345678"
    state: dict[str, Any] = {"status": 200, "empty": False, "calls": 0}

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            payload = ormsgpack.unpackb(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/tts" and self.headers["api-key"] == "synthetic-fish-key"
            assert self.headers["content-type"] == "application/msgpack" and payload["reference_id"] == voice
            state["calls"] += 1
            content = (b"" if state["empty"] else b"ID3-controlled-fish-audio") if state["status"] == 200 else b"private provider diagnostic"
            self.send_response(state["status"])
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    def counts() -> list[int]:
        with Session(engine) as reader:
            return [reader.scalar(select(func.count()).select_from(model)) for model in (TenantModelProvider, TenantModelInstance, TenantModel)]

    with registered_provider(Provider, "fish-audio-real-http") as base:
        candidate = {"api_key": "synthetic-fish-key", "base_url": base + "/v1/tts", "model_ids": [], "custom_models": [{"model_name": voice, "model_types": ["tts"], "max_tokens": 0}]}
        verified = client.post("/api/v1/providers/Fish Audio/connection", json=candidate)
        assert verified.status_code == 200 and verified.json()["data"] == {"verified": True, "model_name": voice, "model_type": "tts"}, verified.text
        assert counts() == [0, 0, 0]
        created = client.post("/api/v1/providers/Fish Audio/instances", json={"instance_name": "speech", **candidate})
        assert created.status_code == 200 and "synthetic-fish-key" not in created.text, created.text
        assert counts() == [1, 1, 1]
        model = client.get("/api/v1/models?model_type=tts").json()["data"]["items"][0]
        identifier = model["id"]
        assert parse_model_id(identifier) == identifier and model["name"] == voice and model["reference"] == str(identifier)
        assert client.patch("/api/v1/models/default", json={"model_type": "tts", "model_id": identifier}).status_code == 200
        with Session(engine) as reader:
            config = get_tenant_default_model_by_type(reader, owner, "tts")
            assert config["id"] == identifier and config["llm_name"] == voice and config["max_tokens"] == 0
            bundle = LLMBundle(reader, owner, config)
            assert b"".join(bundle.tts("Runtime speech")) == b"ID3-controlled-fish-audio"
        before_denial = state["calls"]
        authenticated = client.app.dependency_overrides[async_current_user]
        client.app.dependency_overrides[async_current_user] = lambda: SimpleNamespace(id=uuid4().hex)
        try:
            denied = client.post("/api/v1/providers/Fish Audio/instances", json={"instance_name": "foreign", **candidate})
            assert denied.status_code == 404 and state["calls"] == before_denial
        finally:
            client.app.dependency_overrides[async_current_user] = authenticated
        state["status"] = 401
        rejected = client.post("/api/v1/providers/Fish Audio/instances", json={"instance_name": "rejected", **candidate})
        assert rejected.status_code == 400 and "private provider diagnostic" not in rejected.text and "synthetic-fish-key" not in rejected.text
        state.update(status=200, empty=True)
        empty = client.post("/api/v1/providers/Fish Audio/instances", json={"instance_name": "empty", **candidate})
        assert empty.status_code == 400 and counts() == [1, 1, 1]


def test_retired_calls_and_aliases_fail_without_writing(http: tuple[Any, ...]) -> None:
    from api.apps.llm_app import router

    client, owner, engine, _module = http
    create(client)
    row = client.get("/api/v1/models").json()["data"]["items"][0]
    routes = {(method, route.path) for route in router.routes for method in route.methods}
    assert not routes.intersection({("GET", "/my_llms"), ("GET", "/list"), ("POST", "/add_llm"), ("POST", "/set_api_key")})
    for old in ("catalog-chat@OpenAI", "model:" + row["id"], "42"):
        response = client.patch("/api/v1/models/default", json={"model_type": "chat", "model_id": old})
        assert response.status_code == 422, response.text
        with Session(engine) as db, pytest.raises(LookupError):
            get_model_config_by_type_and_name(db, owner, "chat", old)
    with Session(engine) as db:
        assert db.get(Tenant, owner).tenant_llm_id is None
        assert db.get(TenantModel, row["id"]).model_name == "catalog-chat"


def test_quantized_names_survive_registration_listing_and_default_resolution(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    create(client, "first")
    for name in ("model@q8_0", "model@a@b|x"):
        created = client.post("/api/v1/providers/OpenAI/instances/first/models", json={"model_name": name, "model_type": ["chat"], "max_tokens": 8192})
        assert created.status_code == 200, created.text
        models = client.get("/api/v1/models").json()["data"]["items"]
        (target,) = [model for model in models if model["name"] == name and model["instance_name"] == "first"]
        selection = {"model_type": "chat", "model_provider": "OpenAI", "model_instance": "first", "model_name": name}
        assert client.patch("/api/v1/models/default", json=selection).status_code == 200
        with Session(engine) as reader:
            assert reader.get(Tenant, owner).tenant_llm_id == target["id"]
            assert reader.get(TenantModel, target["id"]).model_name == name


def test_named_default_resolves_only_the_selected_active_registration(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    create(client, "first")
    create(client, "second")
    url = "/api/v1/models/default"
    selection = {"model_type": "chat", "model_provider": "OpenAI", "model_instance": "second", "model_name": "catalog-chat"}
    rows = client.get("/api/v1/models").json()["data"]["items"]
    ids = {model["instance_name"]: model["id"] for model in rows if model["name"] == "catalog-chat"}
    assert client.patch(url, json=selection).status_code == 200
    assert client.patch(url, json={**selection, "model_id": ids["second"]}).status_code == 200
    for invalid, status in [
        ({**selection, "model_id": ids["first"]}, 404),
        ({**selection, "model_type": "embedding"}, 400),
        ({**selection, "model_name": "catalog@chat"}, 404),
        ({**selection, "model_instance": "second@OpenAI"}, 422),
        ({"model_type": "chat", "model_name": "catalog-chat"}, 422),
    ]:
        assert client.patch(url, json=invalid).status_code == status
        with Session(engine) as reader:
            assert reader.get(Tenant, owner).tenant_llm_id == ids["second"]
    assert client.patch(url, json={"model_type": "chat"}).status_code == 200
    with Session(engine) as reader:
        assert reader.get(Tenant, owner).tenant_llm_id is None


def test_google_instance_patch_preserves_the_private_envelope(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _module = http
    provider = "Google Cloud"
    path = "/api/v1/providers/Google%20Cloud/instances"
    model_name = "gemini-2.5-flash"
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": provider, "llm": [{"llm_name": model_name, "mdl_type": "chat", "max_tokens": 8192, "tags": "LLM,IMAGE2TEXT"}]}])
    envelope = {"google_project_id": "fixture-project", "google_region": " EU ", "google_service_account_key": "e30=", "extra": {"code": "private-marker"}}
    created = client.post(path, json={"instance_name": "first", "api_key": json.dumps(envelope), "region": "eu"})
    assert created.status_code == 200 and created.json()["data"]["region"] == "eu"
    instance_id = created.json()["data"]["id"]
    model_id = client.get("/api/v1/models").json()["data"]["items"][0]["id"]

    def readback() -> tuple[str, str, str]:
        with Session(engine) as db:
            instance = db.get(TenantModelInstance, instance_id)
            assert instance is not None
            for capability in ("chat", "image2text"):
                config = get_model_config_by_id(db, model_id, tenant_id=owner, model_type=capability)
                assert config["api_key"] == instance.api_key
            return instance.api_key, instance.region, instance.status

    # Older rows can have an empty or stale outer region. Only the envelope drives inference.
    with Session(engine) as db:
        db.execute(update(TenantModelInstance).where(TenantModelInstance.id == instance_id).values(region="stale"))
        other = uuid4().hex
        db.add(tenant(other))
        db.flush()
        foreign = register_model(db, tenant_id=other, provider_name=provider, model_name=model_name, api_key=json.dumps(envelope)).instance_id
        db.commit()
    listed = client.get(path)
    assert [row["region"] for row in listed.json()["data"]["items"]] == ["eu"]
    assert client.put(f"{path}/{foreign}", json={"region": "us"}).status_code == 404
    before = readback()
    assert client.put(f"{path}/first", json={"status": "active"}).status_code == 200
    assert readback() == before
    edited = client.put(f"{path}/{instance_id}", json={"region": " US "})
    assert edited.status_code == 200 and edited.json()["data"]["region"] == "us"
    key, region, status = readback()
    assert region == "us" and status == "active"
    assert json.loads(key) == {**envelope, "google_region": "us"}
    assert client.put(f"{path}/first", json={"api_key": "", "region": "eu"}).status_code == 200
    assert json.loads(readback()[0]) == {**envelope, "google_region": "eu"}

    before = readback()
    responses = [created, listed, edited]
    for patch in ({"api_key": "raw-private-marker"}, {"api_key": "e30="}, {"api_key": json.dumps(envelope)}, {"region": "bad/region"}, {"clear_api_key": True}):
        failed = client.put(f"{path}/first", json={**patch, "status": "inactive"})
        assert failed.status_code == 400
        assert readback() == before
        responses.append(failed)
    with Session(engine) as db:
        other_instance = db.get(TenantModelInstance, foreign)
        assert other_instance is not None and other_instance.region == "" and json.loads(other_instance.api_key) == envelope
    for response in responses:
        assert all(value not in response.text for value in ("fixture-project", "e30=", "private-marker", "google_service_account_key"))


def test_provider_instance_selectors_cover_catalog_models_and_chat(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve IDs under the current owner and prefer them over legacy colliding names."""
    from api.db.services.tenant_llm_service import TenantLLMService

    client, owner, engine, _module = http
    model_name = "acme/chat-v1"
    declarations = [{"llm_name": name, "mdl_type": "chat", "max_tokens": 128} for name in (model_name, "not-installed")]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "OpenAI", "llm": declarations, "url": "https://model.invalid/v1"}, {"name": "Other", "llm": []}])
    providers = "/api/v1/providers"
    by_name = providers + "/OpenAI"
    assert client.get(by_name).json()["data"]["total_models"] == 2
    assert client.get(providers + "/Other/models").json()["data"]["items"] == []
    provider = client.put(providers, json={"provider_name": "OpenAI"}).json()["data"]["id"]
    path = f"{providers}/{provider}"
    assert client.get(path).json()["data"] == client.get(by_name).json()["data"]
    assert client.get(path + "/models/acme%2Fchat-v1").json()["data"]["name"] == model_name
    assert client.get(path + "/models").json()["data"]["total"] == 2
    candidate = {"api_key": "fixture-tenant-key", "model_ids": [model_name]}
    assert client.post(path + "/connection", json=candidate).json()["data"]["verified"]
    created = client.post(path + "/instances", json={**candidate, "instance_name": "team-east"})
    assert created.status_code == 200, created.text
    instance = created.json()["data"]["id"]
    instance_path = path + "/instances/" + instance
    model_path = instance_path + "/models"
    chat_path = model_path + "/acme%2Fchat-v1"
    assert client.get(path + "/instances").json()["data"]["items"] == [created.json()["data"]]
    assert client.get(by_name + "/instances/team-east").json()["data"] == client.get(instance_path).json()["data"] == created.json()["data"]
    assert "fixture-tenant-key" not in client.get(instance_path).text
    assert client.get(instance_path + "/connection").status_code == 200
    assert [row["model_name"] for row in client.get(model_path + "?supported=true").json()["data"]["items"]] == [model_name, "not-installed"]
    stored = client.get(model_path).json()["data"]["items"]
    assert [row["name"] for row in stored] == [model_name]
    model_id = stored[0]["id"]
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(TenantModel)) == 1
        # Simulate preexisting rows from before collision checks on new writes.
        db.add(TenantModelProvider(id=uuid4().hex, tenant_id=owner, provider_name=provider, status="active"))
        db.add(TenantModelInstance(id=uuid4().hex, provider_id=provider, instance_name=instance, api_key="", status="active"))
        db.commit()
    assert client.get(path).json()["data"]["name"] == "OpenAI"
    assert client.get(instance_path).json()["data"]["instance_name"] == "team-east"
    assert client.post(model_path, json={"model_name": "custom", "model_type": ["chat"], "max_tokens": 256}).status_code == 200
    assert client.put(model_path, json={"model_name": ["custom"], "model_type": ["chat", "embedding"]}).status_code == 200
    assert client.patch(chat_path, json={"model_id": model_id, "status": "inactive"}).status_code == 200
    assert client.post(chat_path, json={"message": "hi"}).status_code == 404
    assert client.patch(chat_path, json={"status": "active"}).status_code == 200
    assert client.post(chat_path, json={"message": "  "}).status_code == 422
    assert client.post(chat_path, json={"message": "hi", "api_key": "denied"}).status_code == 422
    defaults = "/api/v1/models/default"
    assert client.patch(defaults, json={"model_provider": provider, "model_instance": instance, "model_name": model_name, "model_type": "chat"}).status_code == 200
    with Session(engine) as db:
        assert db.get(Tenant, owner).tenant_llm_id == model_id
        assert db.scalar(select(TenantModel).where(TenantModel.model_name == "custom")).model_types == ["chat", "embedding"]
    assert client.patch(defaults, json={"model_type": "chat", "model_id": ""}).status_code == 200

    constructed = []

    class Chat:
        async def async_chat(self, system: str, history: list[dict[str, str]], options: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
            assert history == [{"role": "user", "content": "hi"}] and kwargs["thinking"] is True
            return "answer", 0

        async def async_chat_streamly(self, system: str, history: list[dict[str, str]], options: dict[str, Any], **kwargs: Any) -> AsyncIterator[str | int]:
            yield "hello"
            yield " world"
            yield 0

    def bind(config: dict[str, Any], **kwargs: Any) -> Chat:
        assert config["tenant_id"] == owner and config["instance_id"] == instance and config["api_key"] == "fixture-tenant-key"
        constructed.append(config["id"])
        return Chat()

    monkeypatch.setattr(TenantLLMService, "model_instance_from_config", staticmethod(bind))
    reply = client.post(chat_path, json={"message": "hi", "thinking": True})
    assert reply.status_code == 200 and reply.json()["data"] == {"answer": "answer", "reasoning_content": ""}, reply.text
    stream = client.post(by_name + "/instances/team-east/models/" + model_name, json={"message": "hi", "stream": True})
    assert stream.headers["content-type"].startswith("text/event-stream") and stream.text.endswith("data: [DONE]\n\n"), stream.text
    assert stream.text.replace("data: [MESSAGE]", "").replace("\n\n", "") == "hello worlddata: [DONE]"
    assert constructed == [model_id, model_id]
    assert client.put(instance_path, json={"instance_name": "east-renamed"}).status_code == 200
    assert client.get(instance_path).json()["data"]["instance_name"] == "east-renamed"
    assert client.request("DELETE", path + "/instances", json={"instances": [instance]}).status_code == 200
    assert client.delete(path).status_code == 200
    with Session(engine) as db:
        assert db.get(TenantModelProvider, provider) is None
        assert db.get(TenantModelInstance, instance) is None
        assert db.get(TenantModel, model_id) is None
        assert db.scalar(select(func.count()).select_from(TenantModelProvider)) == 1


def test_provider_selector_foreign_and_mixed_deletes_leave_sql_unchanged(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    created = create(client, "team-east")
    foreign, provider, instance = uuid4().hex, uuid4().hex, uuid4().hex
    with Session(engine) as db:
        db.add(tenant(foreign))
        db.add(TenantModelProvider(id=provider, tenant_id=foreign, provider_name="OpenAI", status="active"))
        db.flush()
        db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="team-east", api_key="private", status="active"))
        db.commit()
    root = "/api/v1/providers"
    other = root + "/" + provider
    own = root + "/" + created["provider_id"]
    for endpoint in [
        other,
        other + "/models",
        other + "/models/catalog-chat",
        other + "/instances",
        other + "/instances/team-east",
        own + "/instances/" + instance,
        own + "/instances/" + instance + "/models?supported=true",
    ]:
        assert client.get(endpoint).status_code == 404, endpoint
    assert client.post(other + "/connection", json={"api_key": "fixture"}).status_code == 404
    assert client.post(other + "/instances", json={"instance_name": "intruder", "api_key": "fixture"}).status_code == 404
    assert client.post(own + "/instances/" + instance + "/models/catalog-chat", json={"message": "hi"}).status_code == 404
    assert client.patch(own + "/instances/" + instance + "/models/catalog-chat", json={"status": "inactive"}).status_code == 404
    assert client.request("DELETE", own + "/instances", json={"instances": [created["id"], instance]}).status_code == 404
    assert client.delete(other).status_code == 404
    with Session(engine) as db:
        assert db.get(TenantModelProvider, provider).tenant_id == foreign
        assert db.get(TenantModelProvider, created["provider_id"]).tenant_id == owner
        assert db.get(TenantModelInstance, instance).api_key == "private"
        assert db.get(TenantModelInstance, created["id"]).instance_name == "team-east"
        assert db.scalar(select(func.count()).select_from(TenantModelInstance)) == 2
        assert db.scalar(select(TenantModel)).status == "active"


def test_replaced_provider_cannot_receive_previously_verified_credentials(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _module = http
    old = client.put("/api/v1/providers", json={"provider_name": "OpenAI"}).json()["data"]["id"]
    replacement = uuid4().hex

    async def replace(_provider: str, _key: str, _base: str, declaration: ModelRegistration) -> dict[str, Any]:
        with Session(engine) as other:
            other.delete(other.get(TenantModelProvider, old))
            other.flush()
            other.add(TenantModelProvider(id=replacement, tenant_id=owner, provider_name="OpenAI", status="active"))
            other.commit()
        return {"verified": True, "model_name": declaration.model_name, "model_type": declaration.model_types[0]}

    monkeypatch.setattr(provider_verification, "verify_model", replace)
    response = client.post(f"/api/v1/providers/{old}/instances", json={"instance_name": "east", "api_key": "fixture-private"})
    assert response.status_code == 409 and "fixture-private" not in response.text
    with Session(engine) as db:
        assert db.get(TenantModelProvider, old) is None
        assert db.get(TenantModelProvider, replacement).provider_name == "OpenAI"
        assert db.scalar(select(func.count()).select_from(TenantModelInstance)) == 0
        assert db.scalar(select(func.count()).select_from(TenantModel)) == 0


def test_owned_provider_tasks(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from api.utils.api_utils import async_current_user
    from common.app_config import get_factory_llm_infos

    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    calls: list[tuple[str, bool]] = []
    task = {"task_id": "job-1", "status": "running"}
    key = "fixture-task-token"
    status, payload = 200, {"items": [{**task, "debug": key, "segments": [{"content": "private"}]}]}

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            calls.append((self.path, self.headers.get("Authorization") == "Bearer " + key))
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/other")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    with registered_provider(Provider, "gitee-owned-tasks") as origin:
        base = "/api/v1/providers"
        body = {"instance_name": "one", "api_key": key, "base_url": origin + "/v1/", "model_ids": [], "custom_model": {"model_name": "fixture", "model_types": ["chat"], "max_tokens": 4096}}
        created = client.post(base + "/GiteeAI/instances", json=body)
        assert created.status_code == 200, created.text
        instance = created.json()["data"]
        assert client.post(base + "/OpenAI/instances", json=body).status_code == 200
        path = base + "/GiteeAI/instances/one/tasks"
        by_id = f"{base}/{instance['provider_id']}/instances/{instance['id']}/tasks"
        with monkeypatch.context() as patch:
            patch.delitem(client.app.dependency_overrides, async_current_user)
            assert client.get(path, headers={"Authorization": "Bearer invalid-fixture-token"}).status_code == 401
            patch.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=uuid4().hex))
            assert client.get(path).status_code == client.get(by_id).status_code == 404
        assert client.get(base + "/OpenAI/instances/one/tasks").status_code == 501
        assert client.get(path.replace("one", "unknown")).status_code == 404
        assert not calls
        response = client.get(path)
        assert response.json() == {"code": 0, "message": "success", "data": [task]}
        assert response.headers["cache-control"] == "no-store"
        payload = {"items": []}
        assert client.get(by_id).json()["data"] == []
        for status, payload in (
            (302, {}),
            (403, {"message": key}),
            (200, {"items": None}),
            (200, {"items": [task, task]}),
            (200, {"items": [{**task, "task_id": key}]}),
            (200, {"items": [{"task_id": "bad/id", "status": "running"}]}),
            (200, {"items": [{**task, "status": "unknown"}]}),
            (200, {"items": [], "error": key}),
            (200, {"code": 1, "items": []}),
        ):
            bad = client.get(path)
            assert bad.status_code == bad.json()["code"] == 502 and key not in bad.text
        assert calls == [("/v1/tasks", True)] * 11
        assert client.put(path.removesuffix("/tasks"), json={"status": "inactive"}).status_code == 200
        assert client.get(path).status_code == 400 and len(calls) == 11
        with Session(engine) as reader:
            assert reader.scalar(select(TenantModelProvider.tenant_id).where(TenantModelProvider.id == instance["provider_id"])) == owner
            assert reader.scalar(select(TenantModelInstance.api_key).where(TenantModelInstance.id == instance["id"])) == key
            assert reader.scalar(select(func.count()).select_from(TenantModel)) == 2
        assert key not in caplog.text


async def test_vllm_without_key_discovery_probe_create_and_runtime(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services.tenant_llm_service import TenantLLMService
    from common.app_config import get_factory_llm_infos

    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("vllm-keyless-probe"))
    calls: list[tuple[str, bool]] = []

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def reply(self, body: dict[str, Any]) -> None:
            calls.append((self.path, self.headers.get("Authorization") == "Bearer x"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self) -> None:
            self.reply({"data": [{"id": "served-chat", "max_tokens": 512}]})

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert payload["model"] == "served-chat"
            self.reply(
                {
                    "id": "vllm-fixture",
                    "model": payload["model"],
                    "object": "chat.completion",
                    "created": 1,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                    "usage": {"total_tokens": 7},
                }
            )

    with registered_provider(Supplier, "owned-vllm-keyless") as origin:
        base = "/api/v1/providers/VLLM"
        inventory = client.post(base + "/models/discovery", json={"base_url": origin})
        assert inventory.status_code == 200 and inventory.json()["data"]["items"][0]["model_name"] == "served-chat"
        candidate = {"base_url": origin, "model_ids": [], "custom_model": {"model_types": ["chat"], "model_name": "served-chat", "max_tokens": 512}}
        for other in ("OpenAI", "Anthropic"):
            for suffix, extra in (("connection", {}), ("instances", {"instance_name": "bad"})):
                rejected = client.post(f"/api/v1/providers/{other}/{suffix}", json={**candidate, **extra})
                assert rejected.status_code == 400 and "API key is required" in rejected.text
        assert client.post(base + "/connection", json={**candidate, "api_key": None}).status_code == 422
        assert client.post(base + "/connection", json={**candidate, "api_key": " "}).status_code == 400
        assert calls == [("/v1/models", True)]
        for extra in ({}, {"api_key": ""}):
            response = client.post(base + "/connection", json={**candidate, **extra})
            assert response.status_code == 200 and response.json()["data"]["verified"] is True
        with Session(engine) as reader:
            assert reader.scalar(select(func.count()).select_from(TenantModelProvider)) == 0
        created = client.post(base + "/instances", json={**candidate, "instance_name": "keyless"})
        assert created.status_code == 200 and created.json()["data"]["has_api_key"] is False
        saved = created.json()["data"]
        assert client.get(f"/api/v1/providers/{saved['provider_id']}/instances/{saved['id']}/connection").json()["data"]["verified"]
        with Session(engine) as reader:
            assert reader.scalar(select(TenantModelInstance.api_key)) == ""
            model_id = reader.scalars(select(TenantModel.id)).one()
            config = get_model_config_by_id(reader, model_id, tenant_id=owner, model_type="chat")
            adapter = TenantLLMService.model_instance(reader, owner, config)
        try:
            assert await adapter.async_chat("", [{"role": "user", "content": "Reply OK"}]) == ("OK", 7)
        finally:
            await adapter.async_client.close()
            adapter.client.close()
        assert calls == [("/v1/models", True)] + [("/v1/chat/completions", True)] * 5
        # The CLI may check credentials without spending tokens, including when
        # the stored model has previously failed an inference check.
        with Session(engine) as writer:
            row = writer.get(TenantModel, model_id)
            assert row is not None
            row.extra = {**row.extra, "verify": "fail"}
            writer.commit()
        connection = base + "/instances/keyless/connection"
        check = "?connection_only=true"
        before = calls.copy()
        for response in (client.get(connection + check), client.post(base + "/connection" + check, json={"base_url": origin})):
            assert response.status_code == 200 and response.json()["data"] is None
            assert response.headers["cache-control"] == "no-store"
        assert client.post("/api/v1/providers/OpenAI/connection" + check, json={"api_key": "test", "base_url": origin}).status_code == 501
        assert client.post(base + "/connection" + check, json=candidate).status_code == 400
        for suffix in ("?connection_only=invalid", check + "&connection_only=false"):
            assert client.get(connection + suffix).status_code == 422
        assert client.get(connection + check + "&model_id=" + model_id).status_code == 400
        assert calls == before + [("/v1/models", True)] * 2
        with Session(engine) as reader:
            assert reader.scalars(select(TenantModel)).one().extra["verify"] == "fail"


def test_provider_case_fallback_preserves_explicit_identity(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    root = "/api/v1/providers"
    created = client.put(root, json={"provider_name": " oPeNaI "})
    assert created.status_code == 200 and created.json()["data"]["name"] == "OpenAI"
    registered = created.json()["data"]["id"]
    repeated = client.put(root, json={"provider_name": "OPENAI"})
    assert repeated.status_code == 200 and repeated.json()["data"] == created.json()["data"]
    assert client.get(root + "/openai/instances").json()["data"]["items"] == []
    assert client.get(root + "/openai").json()["data"]["name"] == "OpenAI"
    legacy = uuid4().hex
    with Session(engine) as db:
        db.add(TenantModelProvider(id=legacy, tenant_id=owner, provider_name="OPENAI", status="active"))
        db.commit()
    assert client.put(root, json={"provider_name": "OpenAI"}).status_code == 409
    assert client.delete(root + "/openai").status_code == 404
    with Session(engine) as reader:
        assert reader.get(TenantModelProvider, legacy) and reader.get(TenantModelProvider, registered)
    assert client.delete(root + "/OPENAI").status_code == 200
    with Session(engine) as reader:
        assert reader.get(TenantModelProvider, legacy) is None
        assert reader.get(TenantModelProvider, registered).provider_name == "OpenAI"
    assert client.delete(root + "/openai").status_code == 200


def test_empty_catalog_registration_is_not_verification(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    name = "OpenAI-API-Compatible"
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [*settings.FACTORY_LLM_INFOS, {"name": name, "llm": []}])
    calls: list[str] = []

    async def reject(_provider: str, _key: str, _base: str, model: ModelRegistration) -> dict[str, Any]:
        calls.append(model.model_name)
        raise ValueError("controlled verification failure")

    monkeypatch.setattr(provider_verification, "verify_model", reject)
    endpoint = f"/api/v1/providers/{name}"
    payload = {"base_url": "https://provider.invalid/v1", "api_key": "fixture-credential"}
    reads: list[str] = []

    class EmptyCatalog(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            reads.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"data":[]}')

    with registered_provider(EmptyCatalog, "empty-probe-catalog") as target:
        assert client.post(endpoint + "/connection", json={**payload, "base_url": target + "/v1"}).status_code == 400
        assert reads == ["/v1/models"]
    for provider in (name, "OpenAI"):
        assert client.post(f"/api/v1/providers/{provider}/instances", json={**payload, "instance_name": "invalid", "model_ids": []}).status_code == 400
    created = client.post(endpoint + "/instances", json={**payload, "instance_name": "empty"})
    assert created.status_code == 200 and payload["api_key"] not in created.text
    assert not created.json()["data"].get("verified")
    assert client.get(endpoint + "/instances/empty/connection").status_code == 400
    assert calls == []
    declaration = {"model_name": "declared", "model_types": ["chat"], "max_tokens": 1024}
    assert client.post(endpoint + "/instances", json={**payload, "instance_name": "probe", "custom_model": declaration}).status_code == 400
    assert calls == ["declared"]
    with Session(engine) as db:
        provider = db.scalar(select(TenantModelProvider).where(TenantModelProvider.tenant_id == owner))
        assert provider.provider_name == name
        assert db.scalars(select(TenantModelInstance.instance_name).where(TenantModelInstance.provider_id == provider.id)).all() == ["empty"]
        assert db.scalar(select(func.count()).select_from(TenantModel)) == 0
    assert client.post(endpoint + "/instances/empty/models", json={"model_name": "later", "model_type": ["chat"], "max_tokens": 1024}).status_code == 200
    assert [item["name"] for item in client.get(endpoint + "/instances/empty/models").json()["data"]["items"]] == ["later"]


def test_draft_targeted_model_receipts_and_changed_credentials(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, engine, _ = http
    root = "/api/v1/providers/OpenAI/instances"
    draft = client.post(root, json={"instance_name": "draft"}).json()["data"]
    assert not draft["has_api_key"] and draft["status"] == "inactive"
    path = root + "/" + draft["id"]
    assert client.get(path + "/models").json()["data"]["items"] == []
    assert client.put(path, json={"status": "active"}).status_code == 400
    assert client.put(path, json={"status": "active", "api_key": "fixture-key"}).status_code == 200
    ids = [client.post(path + "/models", json={"model_name": name, "model_type": ["chat"], "max_tokens": 128}).json()["data"]["id"] for name in ("first", "second")]
    calls: list[str] = []

    async def probe(provider: str, key: str, base_url: str, model: ModelRegistration) -> dict[str, Any]:
        calls.append(model.model_name)
        if len(calls) == 2:
            raise ValueError("Controlled probe failure")
        if len(calls) == 3:
            with Session(engine) as other:
                saved = other.get(TenantModelInstance, draft["id"])
                assert saved
                saved.api_key = "replaced"
                other.commit()
        return {"verified": True, "model_name": model.model_name, "model_type": "chat"}

    def statuses() -> list[str]:
        return [item["extra"]["verify"] for item in client.get(path + "/models").json()["data"]["items"]]

    monkeypatch.setattr(provider_verification, "verify_model", probe)
    check = path + "/connection?model_id="
    assert client.get(check + "f" * 32).status_code == 404
    assert client.get(check + ids[1]).json()["data"]["model_name"] == "second"
    assert statuses() == ["unknown", "success"]
    assert client.get(check + ids[1]).status_code == 400
    assert statuses() == ["unknown", "fail"]
    assert client.put(path, json={"api_key": "updated"}).status_code == 200
    assert statuses() == ["unknown", "unknown"]
    assert client.get(check + ids[1]).status_code == 409
    assert statuses() == ["unknown", "unknown"]
    assert client.get(check + ids[1]).status_code == 200
    assert client.patch(path + "/models/second", json={"model_id": ids[1], "model_type": ["chat", "image2text"], "max_tokens": 512, "extra": {"is_tools": True}}).status_code == 200
    assert calls == ["second"] * 4
    with Session(engine) as reader:
        row = reader.get(TenantModel, ids[1])
        assert row and row.extra["verify"] == "unknown" and row.model_type == 9 and row.max_tokens == 512 and row.is_tools


def test_model_rank_applies_before_paging_and_empty_inventory_is_valid(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _module = http
    declarations = [{"llm_name": name, "mdl_type": "chat", "rank": rank} for name, rank in (("a", "bad"), ("z", "998"), ("b", True))]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "OpenAI", "llm": declarations}, {"name": "Static", "llm": []}])
    with Session(engine) as db, db.begin():
        for name in ("a", "z", "b", "custom"):
            register_model(db, tenant_id=owner, provider_name="OpenAI", model_name=name)
    for route, key in (("/models", "name"), ("/providers/OpenAI/instances/fixture/models", "name"), ("/providers/OpenAI/models", "model_name")):
        data = client.get("/api/v1" + route, params={"page_size": 2}).json()["data"]
        assert [(row[key], row["rank"]) for row in data["items"]] == [("z", 998), ("a", 500)]
    model = client.get("/api/v1/models").json()["data"]["items"][0]
    assert model["tenant_name"] == "Provider fixture"
    endpoint = "/api/v1/providers/OpenAI/instances/fixture/models"
    assert client.get(endpoint).json()["data"]["items"][0] == model
    changed = client.patch(endpoint + "/z", json={"max_tokens": 4096}).json()["data"]
    assert changed == {**model, "max_tokens": 4096} == client.get("/api/v1/models").json()["data"]["items"][0]
    assert client.get("/api/v1/providers/Static/models").json()["data"]["items"] == []
    assert client.post("/api/v1/providers/Static/models/discovery", json={}).json()["data"]["items"] == []
    assert client.get("/api/v1/providers/not-known/models").status_code == 404


def test_owner_model_inventory_requires_active_membership_and_is_read_only(http: tuple[Any, ...]) -> None:
    from api.db.db_models import UserTenant

    client, user_id, engine, _module = http
    owner, membership_id = uuid4().hex, uuid4().hex
    with Session(engine) as db, db.begin():
        db.add(tenant(owner))
        db.add(UserTenant(id=membership_id, tenant_id=owner, user_id=user_id, role="invite", invited_by=owner))
        model = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="model", api_key="secret-probe")
        visible = model.id
        register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="disabled", status="inactive", api_key="secret-probe")
    url = f"/api/v1/models?owner_tenant_id={owner}"
    assert client.get("/api/v1/models?owner_tenant_id=").status_code == 422
    assert client.get(url + "&owner_tenant_id=ignored").status_code == 422
    assert client.get(url).status_code == 403
    with Session(engine) as db, db.begin():
        db.execute(update(UserTenant).where(UserTenant.id == membership_id).values(role="normal"))
    assert client.get("/api/v1/models").json()["data"]["items"] == []
    response = client.get(url + "&active=false&model_type=chat")
    assert response.status_code == 200 and "secret-probe" not in response.text and "base_url" not in response.text
    assert [(row["id"], row["tenant_id"], row["tenant_name"]) for row in response.json()["data"]["items"]] == [(visible, owner, "Provider fixture")]
    assert client.get(url + "&model_type=embedding").json()["data"]["items"] == []
    assert client.delete(f"/api/v1/providers/OpenAI?owner_tenant_id={owner}").status_code == 404
    with Session(engine) as db, db.begin():
        assert db.get(TenantModel, visible) is not None
        with pytest.raises(LookupError, match="authorization"):
            get_model_config_by_id(db, visible, model_type="chat")
        with pytest.raises(LookupError, match="authorized"):
            get_model_config_by_id(db, visible, tenant_id=user_id, model_type="chat")
        db.execute(update(UserTenant).where(UserTenant.id == membership_id).values(status="0"))
    assert client.get(url).status_code == 403


def test_same_embedding_name_requires_active_matching_dataset_registrations(owned_engine: Engine) -> None:
    from api.db.db_models import Knowledgebase
    from api.db.services.knowledgebase_service import EmbeddingModelMismatchError, KnowledgebaseService

    owner = uuid4().hex
    with Session(owned_engine) as db, db.begin():
        db.add(tenant(owner))
        bindings = [register_model(db, tenant_id=owner, provider_name="OpenAI", instance_name=name, model_name="same", model_types=("embedding",)).id for name in ("one", "two")]
    kbs = [Knowledgebase(tenant_id=owner, tenant_embd_id=identifier, embd_id="") for identifier in bindings]
    with Session(owned_engine) as db, db.begin():
        KnowledgebaseService.ensure_same_embedding_model(kbs, db=db)
        other = update(TenantModelInstance).where(TenantModelInstance.instance_name == "two")
        for values in ({"base_url": "https://distinct.invalid/v1"}, {"base_url": "", "region": "other-region"}):
            db.execute(other.values(**values))
            with pytest.raises(EmbeddingModelMismatchError, match="deployments") as mismatch:
                KnowledgebaseService.ensure_same_embedding_model(kbs, db=db)
            assert "distinct.invalid" not in str(mismatch.value)
        db.execute(other.values(region="", status="inactive"))
    with Session(owned_engine) as reader, pytest.raises(EmbeddingModelMismatchError):
        KnowledgebaseService.ensure_same_embedding_model(kbs, db=reader)


def test_openai_provider_all_probe_transports_keep_proxy_and_version(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, _owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "OpenAI", "llm": []}])
    use_owned_provider_probe(monkeypatch, ResourceJournal("proxy-probe"))
    seen: list[str] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            seen.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/audio/transcriptions"):
                reply: dict[str, Any] = {"text": "ok"}
            elif self.path.endswith("/embeddings"):
                reply = {"object": "list", "data": [{"embedding": [0.5, 0.6], "index": 0, "object": "embedding"}], "model": "m", "usage": {"prompt_tokens": 1, "total_tokens": 1}}
            else:
                reply = {
                    "id": "probe",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "m",
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop", "index": 0}],
                }
            data = b"RIFF" if self.path.endswith("/audio/speech") else json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav" if data == b"RIFF" else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    routes = {"chat": "chat/completions", "image2text": "chat/completions", "embedding": "embeddings", "speech2text": "audio/transcriptions", "tts": "audio/speech"}
    with registered_provider(Provider, "openai-proxy-version") as base:
        for path, expected in (("/proxy/", "/proxy/v1"), ("/mount/v3/openai", "/mount/v3/openai")):
            for capability, route in routes.items():
                payload = {"api_key": "fixture", "base_url": base + path, "custom_model": {"model_name": "m", "model_types": [capability], "max_tokens": 8192}}
                verified = client.post("/api/v1/providers/OpenAI/connection", json=payload)
                assert verified.status_code == 200, (capability, verified.text, seen)
                assert seen[-1] == f"{expected}/{route}"
    assert len(seen) == 2 * len(routes)
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(TenantModel)) == 0


def test_compilation_templates_follow_registered_defaults_without_overwriting_explicit_ids(http: tuple[Any, ...]) -> None:
    from api.apps.restful_apis import compilation_template_api
    from api.db.db_models import CompilationTemplateGroup

    client, owner, engine, _module = http
    client.app.include_router(compilation_template_api.router, prefix="/api/v1")
    client.app.dependency_overrides[compilation_template_api.async_current_tenant_id] = lambda: owner
    create(client, "first")
    create(client, "second")
    rows = client.get("/api/v1/models").json()["data"]["items"]
    ids = {model["instance_name"]: model["id"] for model in rows if model["name"] == "catalog-chat"}
    url = "/api/v1/models/default"
    assert client.patch(url, json={"model_type": "chat", "model_id": ids["second"]}).status_code == 200
    with Session(engine) as db:
        db.execute(update(Tenant).where(Tenant.id == owner).values(llm_id="stale-name"))
        db.commit()
    builtins = client.get("/api/v1/compilation-templates/builtins").json()["data"]
    assert builtins and {template["config"]["llm_id"] for template in builtins} == {ids["second"]}
    groups = "/api/v1/compilation-template-groups"
    body = {
        "name": "Defaults",
        "templates": [
            {"name": "Inherited", "kind": "tree", "config": {}},
            {"name": "Pinned", "kind": "mind_map", "config": {"llm_id": ids["first"]}},
        ],
    }
    saved = client.post(groups, json=body)
    assert saved.status_code == 200 and saved.json()["code"] == 0, saved.text
    group = saved.json()["data"]
    assert [template["config"]["llm_id"] for template in group["templates"]] == [ids["second"], ids["first"]]
    with Session(engine) as db:
        stored = db.get(CompilationTemplateGroup, group["id"])
        assert stored is not None and not stored.templates[0]["config"].get("llm_id") and stored.templates[1]["config"]["llm_id"] == ids["first"]
    assert client.patch(url, json={"model_type": "chat"}).status_code == 200
    path = f"{groups}/{group['id']}"
    after = client.get(path).json()["data"]
    assert [template["config"]["llm_id"] for template in after["templates"]] == ["", ids["first"]]
    invalid = {"templates": [{"name": "Invalid", "kind": "wiki", "config": {"llm_id": uuid4().hex}}]}
    assert client.put(path, json=invalid).json()["code"] != 0
    assert client.get(path).json()["data"] == after


def test_instance_inventory_aliases_atomic_replace_and_secret_retention(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    path = "/api/v1/providers/OpenAI/instances"
    assert client.put("/api/v1/providers", json={"provider_name": "OpenAI"}).status_code == 200
    assert not client.get("/api/v1/providers").json()["data"]["items"][0]["has_instance"]
    first = {"model_name": "probe", "model_type": ["vision", "asr"], "max_tokens": 2048, "extra": {"thinking": True}}
    second = {"model_name": "old", "model_type": ["chat"], "max_tokens": 1}
    response = client.post(path, json={"instance_name": "test", "api_key": "private-test-key", "model_info": [first, second]})
    assert response.status_code == 200 and "private-test-key" not in response.text, response.text
    assert client.get("/api/v1/providers").json()["data"]["items"][0]["has_instance"]
    identifier = client.get("/api/v1/models?model_type=vision").json()["data"]["items"][0]["id"]
    assert client.get("/api/v1/models?model_type=asr").json()["data"]["items"][0]["id"] == identifier
    assert client.patch("/api/v1/models/default", json={"model_type": "vision", "model_id": identifier}).status_code == 200
    path += "/test"
    assert client.put(path, json={"api_key": "", "model_info": [{**first, "max_tokens": 4096}]}).status_code == 200
    assert client.put(path, json={"api_key": "other", "model_info": [second], "verify": False}).status_code == 409
    assert client.put(path, json={"model_info": [{**first, "model_type": ["vision", "image2text"]}]}).status_code == 422
    with Session(engine) as db:
        model = db.scalars(select(TenantModel)).one()
        assert model.id == identifier and model.model_type == 12 and model.extra["max_tokens"] == 4096
        assert model.extra["thinking"] and model.extra["verify"] == "success"
        assert db.scalars(select(TenantModelInstance)).one().api_key == "private-test-key"
        assert get_tenant_default_model_by_type(db, owner, "vision")["mdl_type"] == "image2text"
        assert get_model_config_by_id(db, identifier, tenant_id=owner, model_type="asr")["mdl_type"] == "speech2text"


def test_instance_catalog_is_additive_scoped_and_atomic(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    first = create(client)
    second = create(client, "second")
    path = "/api/v1/providers/OpenAI/instances/" + first["id"]
    existing = client.get(path + "/models").json()["data"]["items"][0]
    assert client.patch("/api/v1/models/default", json={"model_type": "chat", "model_id": existing["id"]}).status_code == 200
    original = client.get(path + "/model-catalog").json()["data"]
    assert original["total"] == 1 and original["supports_remote"] is False
    assert client.post(path + "/model-catalog", json={}).status_code == 400
    assert client.patch(path + "/models/catalog-chat", json={"status": "inactive"}).status_code == 200
    presets = [
        {"llm_name": "catalog-chat", "mdl_type": "chat", "max_tokens": 42},
        {"llm_name": "org/voice", "mdl_type": "tts", "max_tokens": 0},
        {"llm_name": "new-chat", "mdl_type": "chat", "max_tokens": 100000, "max_completion_tokens": 12000, "features": ["is_tools", "thinking"]},
    ]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "OpenAI", "llm": presets}])
    refreshed = client.get(path + "/model-catalog")
    assert refreshed.status_code == 200 and refreshed.headers["cache-control"] == "no-store"
    catalog = refreshed.json()["data"]
    assert catalog["total"] == 3 and catalog["version"] != original["version"]
    (imported,) = (item for item in catalog["items"] if item["model_name"] == "new-chat")
    assert (imported["max_tokens"], imported["max_output"]) == (100000, 12000)
    assert "context_length" not in imported
    models = [
        {"model_name": "org/voice", "model_types": ["tts"], "max_tokens": 0},
        {"model_name": "catalog-chat", "model_types": ["embedding"], "max_tokens": 42},
        {"model_name": "new-chat", "model_types": ["chat", "image2text"], "max_tokens": 65536, "is_tools": False},
    ]
    names = [model["model_name"] for model in models]
    selection = {"models": models, "version": catalog["version"], "remote": False}
    url = path + "/model-imports"
    assert client.post(url, json={**selection, "models": [{**models[2], "max_output": 999999}]}).status_code == 422
    assert client.post(url, json={**selection, "version": original["version"]}).status_code == 409
    assert client.post(url.replace(first["id"], second["id"]), json=selection).status_code == 409
    assert client.post(url, json={"model_names": names, "version": catalog["version"], "remote": False}).status_code == 422
    assert client.post(url, json={**selection, "models": [models[0], {**models[1], "model_name": "unknown"}]}).status_code == 400
    assert client.post(url, json={**selection, "models": [models[0], models[0]]}).status_code == 422
    assert client.post(url, json={**selection, "models": [models[0], {**models[2], "max_tokens": -1}]}).status_code == 422
    assert client.post(url, json={**selection, "models": [models[0], {**models[2], "model_types": ["video_generation"]}]}).status_code == 400
    assert client.post(url, json={**selection, "models": [{**models[0], "extra": {"thinking": True}}]}).status_code == 422
    with engine.begin() as db:
        db.execute(text("ALTER TABLE usr_ai.t_ai_tenant_models ADD CONSTRAINT reject_one CHECK (model_name <> 'new-chat')"))
    assert client.post(url, json=selection).status_code == 409
    with Session(engine) as db:
        assert list(db.scalars(select(TenantModel.model_name))) == ["catalog-chat", "catalog-chat"]
    with engine.begin() as db:
        db.execute(text("ALTER TABLE usr_ai.t_ai_tenant_models DROP CONSTRAINT reject_one"))
    result = client.post(url, json=selection)
    assert result.status_code == 200, result.text
    assert result.json()["data"]["skipped"] == ["catalog-chat"]
    assert [(item["name"], item["extra"]["verify"]) for item in result.json()["data"]["added"]] == [("org/voice", "unknown"), ("new-chat", "unknown")]
    replay = client.post(url, json=selection).json()["data"]
    assert replay["added"] == [] and replay["skipped"] == names
    with Session(engine) as db:
        rows = {row.model_name: row for row in db.scalars(select(TenantModel).where(TenantModel.instance_id == first["id"]))}
        assert set(rows) == set(names)
        assert rows["org/voice"].max_tokens == 0 and rows["org/voice"].model_types == ["tts"]
        assert rows["new-chat"].extra["max_output"] == 12000
        assert "max_output" not in rows["org/voice"].extra
        assert rows["new-chat"].max_tokens == 65536 and not rows["new-chat"].is_tools
        assert set(rows["new-chat"].model_types) == {"chat", "image2text"} and rows["new-chat"].extra["thinking"] is True
        assert rows["catalog-chat"].id == existing["id"] and rows["catalog-chat"].status == "inactive"
        assert rows["catalog-chat"].max_tokens == 8192 and rows["catalog-chat"].is_tools
        assert db.get(Tenant, owner).tenant_llm_id == existing["id"]
        assert db.scalar(select(func.count()).select_from(TenantModel).where(TenantModel.instance_id == second["id"])) == 1


def test_saved_model_discovery_uses_owned_connection_and_no_inference(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils.api_utils import async_current_user

    client, _, engine, _ = http
    name = "OpenAI-API-Compatible"
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": name, "llm": [{"llm_name": "known", "mdl_type": "tts", "max_tokens": 0}]}])
    calls: list[str] = []
    data = [{"id": "known"}, {"id": "org/embed", "context_length": 123}]
    rotate_key = False

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            calls.append(self.path)
            assert self.headers["Authorization"] == "Bearer owned-provider-fixture"
            if rotate_key:
                with engine.begin() as db:
                    db.execute(update(TenantModelInstance).where(TenantModelInstance.id == instance_id).values(api_key="rotated-fixture"))
            body = json.dumps({"data": data}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with registered_provider(Provider, "instance-remote-catalog") as base:
        prefix = f"/api/v1/providers/{name}/instances"
        created = client.post(prefix, json={"instance_name": "local", "api_key": "owned-provider-fixture", "base_url": base + "/v1"})
        assert created.status_code == 200, created.text
        instance_id = created.json()["data"]["id"]
        path = prefix + "/" + instance_id
        url = path + "/model-catalog"
        assert client.get(url).json()["data"]["supports_remote"] is True
        assert client.post(url, json={"base_url": "https://override.invalid"}).status_code == 422
        assert client.post(url + "?api_key=invalid", json={}).status_code == 422
        assert not calls
        response = client.post(url, json={})
        assert response.status_code == 200 and "owned-provider-fixture" not in response.text
        assert response.headers["cache-control"] == "no-store" and calls == ["/v1/models"]
        catalog = response.json()["data"]
        assert [(item["model_name"], item["model_types"], item["source"]) for item in catalog["items"]] == [("known", ["tts"], "static"), ("org/embed", ["embedding"], "remote")]
        selection = {"remote": True, "version": catalog["version"], "models": [{"model_name": "org/embed", "model_types": ["embedding"], "max_tokens": 123}]}
        data.append({"id": "changed"})
        assert client.post(path + "/model-imports", json=selection).status_code == 409
        data.pop()
        data.append({"id": "owned-provider-fixture"})
        failed = client.post(url, json={})
        assert failed.status_code == 502 and "owned-provider-fixture" not in failed.text
        data.pop()
        with Session(engine) as db:
            assert list(db.scalars(select(TenantModel.model_name))) == ["known"]
        assert client.post(path + "/model-imports", json=selection).status_code == 200
        with Session(engine) as db:
            row = db.scalars(select(TenantModel).where(TenantModel.model_name == "org/embed")).one()
            assert row.model_types == ["embedding"] and row.max_tokens == 123
        assert calls == ["/v1/models"] * 4
        with monkeypatch.context() as override:
            override.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=uuid4().hex))
            assert client.get(url).status_code == 404
            assert client.post(url, json={}).status_code == 404
            assert client.post(path + "/model-imports", json=selection).status_code == 404
        assert len(calls) == 4
        # Rotate the credential in a separate transaction while the catalog is in flight.
        # The original response must never be applied to the revised connection.
        rotate_key = True
        assert client.post(path + "/model-imports", json=selection).status_code == 409
        assert len(calls) == 5
        with Session(engine) as db:
            assert db.get(TenantModelInstance, instance_id).api_key == "rotated-fixture"
            assert set(db.scalars(select(TenantModel.model_name))) == {"known", "org/embed"}


def test_historical_provider_spelling_uses_catalog_without_rewriting_identity(http: tuple[Any, ...]) -> None:
    client, owner, engine, _ = http
    root = "/api/v1/providers"
    instance = create(client)
    identifier = instance["provider_id"]
    with Session(engine) as db:
        db.execute(update(TenantModelProvider).where(TenantModelProvider.id == identifier).values(provider_name="openai"))
        db.commit()

    for suffix in ("", "?available=true"):
        response = client.get(root + suffix, follow_redirects=False)
        assert response.status_code == 200
        (row,) = response.json()["data"]["items"]
        assert row["name"] == "OpenAI" and row["has_instance"] is True
        assert "image2text" in row["model_types"]
    repeated = client.put(root, json={"provider_name": " OpEnAi "}, follow_redirects=False)
    assert repeated.status_code == 200
    assert repeated.json()["data"] == {"id": identifier, "name": "OpenAI", "status": "active"}
    for selector in (identifier, "OpenAI", "openai"):
        path = f"{root}/{selector}"
        assert client.get(path).json()["data"]["name"] == "OpenAI"
        assert client.get(f"{path}/instances").json()["data"]["items"][0]["id"] == instance["id"]
        for suffix in ("/models", "/instances/first/models?supported=true"):
            response = client.get(path + suffix)
            assert response.status_code == 200 and "catalog-chat" in response.text
    draft = client.post(root + "/OpenAI/instances", json={"instance_name": "draft"})
    assert draft.status_code == 200 and draft.json()["data"]["provider_id"] == identifier

    other = uuid4().hex
    with Session(engine) as reader:
        assert reader.scalar(select(TenantModelProvider.provider_name).where(TenantModelProvider.id == identifier)) == "openai"
        assert reader.scalar(select(func.count()).select_from(TenantModelProvider).where(TenantModelProvider.tenant_id == owner)) == 1
        assert reader.scalar(select(func.count()).select_from(TenantModelInstance).where(TenantModelInstance.provider_id == identifier)) == 2
        reader.add(TenantModelProvider(id=other, tenant_id=owner, provider_name="OpenAI", status="active"))
        reader.commit()

    # Two exact selectors must never be collapsed or inherit each other's instances.
    rows = client.get(root).json()["data"]["items"]
    assert {row["name"]: (row["id"], row["has_instance"]) for row in rows} == {"OpenAI": (other, False), "openai": (identifier, True)}
    assert client.get(root + "/OpenAI/instances").json()["data"]["items"] == []
    assert client.get(root + "/OPENAI/instances").status_code == 404
    assert client.put(root, json={"provider_name": "openai"}).status_code == 409


def test_ocr_catalog_selection_saves_only_selected_models(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _module = http
    factories = json.loads((Path(__file__).resolve().parents[2] / "configs" / "llm_factories.json").read_text(encoding="utf-8"))["factory_llm_infos"]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", factories)
    for provider in ["MinerU", "PaddleOCR", "OpenDataLoader", "SoMark"]:
        path = f"/api/v1/providers/{provider}"
        rows = client.get(path + "/models").json()["data"]["items"]
        name = "PaddleOCR-VL" if provider == "PaddleOCR" else provider + "-model"
        assert len(rows) == len({row["model_name"] for row in rows})
        (preset,) = [row for row in rows if row["model_name"] == name]
        assert preset["model_types"] == ["ocr"] and preset["context_length"] == (16384 if provider == "PaddleOCR" else 8192)
        assert "max_tokens" not in preset and "max_output" not in preset
        payload = {"instance_name": "configured", "model_ids": [name], "base_url": "https://private.invalid/ocr", "api_key": ""}
        saved = client.post(path + "/instances", json=payload)
        assert saved.status_code == 200, saved.text
        assert client.post(path + "/instances", json=payload).status_code == 409
        models = client.get(path + "/instances/configured/models").json()["data"]["items"]
        assert [(row["name"], row["model_types"], row["max_tokens"]) for row in models] == [(name, ["ocr"], preset["context_length"])]
        with Session(engine) as db:
            assert db.get_one(TenantModel, models[0]["id"]).model_name == name
            assert db.get_one(TenantModelInstance, saved.json()["data"]["id"]).base_url == payload["base_url"]
            assert db.get_one(Tenant, owner).tenant_ocr_id is None


def test_inventory_repairs_only_unambiguous_owned_zero_masks(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.db_models import UserTenant

    client, owner, engine, _module = http
    foreign = uuid4().hex
    declarations = [
        {"llm_name": "transcriber", "mdl_type": "asr"},
        {"llm_name": "multimodal", "mdl_type": ["chat", "vision"]},
        {"llm_name": "voice", "mdl_type": "tts"},
        {"llm_name": "explicit", "mdl_type": "asr"},
        {"llm_name": "incomplete", "mdl_type": ["tts", "unknown"]},
        {"llm_name": "ambiguous", "mdl_type": "chat"},
        {"llm_name": "ambiguous", "mdl_type": "vision"},
    ]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "OpenAI", "llm": declarations}])
    with Session(engine) as db:
        db.add(tenant(foreign))
        ids = {
            name: register_model(db, tenant_id=owner, model_name=name, provider_name="OpenAI", model_types=(), used_tokens=27).id
            for name in ("transcriber", "multimodal", "voice", "ambiguous", "incomplete", "unknown")
        }
        explicit = register_model(db, tenant_id=owner, model_name="explicit", provider_name="OpenAI", model_types=("embedding",)).id
        unlisted = register_model(db, tenant_id=owner, model_name="transcriber", provider_name="Other", model_types=()).id
        other = register_model(db, tenant_id=foreign, model_name="transcriber", provider_name="OpenAI", model_types=()).id
        db.commit()

    def masks() -> dict[str, int]:
        with Session(engine) as reader:
            return dict(reader.execute(select(TenantModel.id, TenantModel.model_type)).all())

    initial = masks()
    inventory = "/api/v1/models"
    defaults = inventory + "/default"
    assert client.get(inventory, params={"owner_tenant_id": foreign}).status_code == 403
    with Session(engine) as db, db.begin():
        db.add(UserTenant(id=uuid4().hex, tenant_id=foreign, user_id=owner, role="normal", invited_by=foreign))
    assert client.get(inventory, params={"owner_tenant_id": foreign}).json()["data"]["items"] == []
    assert client.get(inventory, params={"page": "invalid"}).status_code == 422
    assert client.patch(defaults, json={"model_id": ids["voice"], "model_type": "asr"}).status_code == 400
    assert masks() == initial
    # A direct selection also repairs its own row, with no OCR prerequisite.
    assert client.patch(defaults, json={"model_id": ids["voice"], "model_type": "tts"}).status_code == 200
    assert masks() == {**initial, ids["voice"]: 32}
    for capability, name in [("asr", "transcriber"), ("speech2text", "transcriber"), ("vision", "multimodal"), ("image2text", "multimodal"), ("tts", "voice")]:
        rows = client.get(inventory, params={"active": "true", "model_type": capability}).json()["data"]
        assert rows["total"] == 1 and rows["items"][0]["id"] == ids[name]
        assert client.patch(defaults, json={"model_id": ids[name], "model_type": capability}).status_code == 200
    expected = {**initial, ids["voice"]: 32, ids["transcriber"]: 4, ids["multimodal"]: 9}
    assert masks() == expected and expected[explicit] == 2 and expected[unlisted] == expected[other] == 0
    assert [row["id"] for row in client.get(inventory, params={"model_type": "chat"}).json()["data"]["items"]] == [ids["multimodal"]]
    saved = {row["model_type"]: row for row in client.get(defaults).json()["data"]["models"]}
    assert set(saved) == {"tts", "speech2text", "image2text"} and all(row["enable"] for row in saved.values())
    with Session(engine) as reader:
        selected = reader.get(Tenant, owner)
        assert selected.tenant_tts_id == selected.tts_id == ids["voice"]
        assert selected.tenant_asr_id == selected.asr_id == ids["transcriber"]
        assert selected.tenant_img2txt_id == selected.img2txt_id == ids["multimodal"]
        assert reader.get(TenantModel, ids["transcriber"]).used_tokens == 27
        for capability in saved:
            assert get_tenant_default_model_by_type(reader, owner, capability)["id"] == saved[capability]["model_id"]
    assert client.patch(defaults, json={"model_type": "tts"}).status_code == 200
    assert {row["model_type"] for row in client.get(defaults).json()["data"]["models"]} == {"speech2text", "image2text"}
    assert masks() == expected
    historical = {row["id"]: row for row in client.get(inventory).json()["data"]["items"]}
    for name in ("ambiguous", "incomplete", "unknown"):
        row = historical[ids[name]]
        assert row["model_types"] == [] and row["effective_status"] == "inactive"
    # A user can explicitly configure a previously unknown model. The next
    # inventory read must preserve that edit and the registration metadata.
    changed = client.patch(
        "/api/v1/providers/OpenAI/instances/fixture/models/unknown",
        json={"model_id": ids["unknown"], "model_type": ["asr"], "extra": {"is_tools": False}, "max_tokens": 0},
    )
    assert changed.status_code == 200 and changed.json()["data"]["model_types"] == ["speech2text"]
    assert client.get(inventory, params={"model_type": "asr"}).json()["data"]["total"] == 2
    with Session(engine) as reader:
        updated = reader.get_one(TenantModel, ids["unknown"])
        assert updated.model_type == 4 and updated.used_tokens == 27
        assert updated.extra == {"verify": "unknown", "is_tools": False, "max_tokens": 0}


def test_inventory_repair_rollback_and_instance_scope(http: tuple[Any, ...]) -> None:
    client, owner, engine, _module = http
    with Session(engine) as db:
        ids = [register_model(db, tenant_id=owner, model_name="catalog-chat", provider_name="OpenAI", instance_name=name, model_types=()).id for name in ("first", "second")]
        db.execute(text("ALTER TABLE usr_ai.t_ai_tenant_models ADD CONSTRAINT reject_repair CHECK (model_type = 0) NOT VALID"))
        db.commit()
    inventory = "/api/v1/providers/OpenAI/instances/first/models"
    result = client.get(inventory)
    assert result.status_code == 500 and "reject_repair" not in result.text
    with Session(engine) as reader:
        assert all(reader.get(TenantModel, identifier).model_type == 0 for identifier in ids)
        reader.execute(text("ALTER TABLE usr_ai.t_ai_tenant_models DROP CONSTRAINT reject_repair"))
        reader.commit()
    (item,) = client.get(inventory).json()["data"]["items"]
    assert item["id"] == ids[0] and item["model_types"] == ["chat", "image2text"]
    with Session(engine) as reader:
        assert [reader.get(TenantModel, identifier).model_type for identifier in ids] == [9, 0]


def test_inventory_repair_rechecks_after_concurrent_explicit_edit(http: tuple[Any, ...]) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    client, owner, engine, _module = http
    with Session(engine) as db, db.begin():
        identifier = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="catalog-chat", model_types=()).id
    # Hold the explicit writer's row lock until PostgreSQL reports the reader
    # waiting on it. Its catalog value (9) must not overwrite the new mask (2).
    with ThreadPoolExecutor(max_workers=1) as pool, Session(engine) as writer:
        writer.execute(update(TenantModel).where(TenantModel.id == identifier).values(model_type=2))
        request = pool.submit(client.get, "/api/v1/models")
        deadline = monotonic() + 10
        while not writer.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid)))")):
            assert not request.done() and monotonic() < deadline
            writer.execute(text("SELECT pg_stat_clear_snapshot()"))
            sleep(0.02)
        writer.commit()
        (item,) = request.result(timeout=10).json()["data"]["items"]
        assert item["id"] == identifier and item["model_types"] == ["embedding"]
    with Session(engine) as reader:
        assert reader.get(TenantModel, identifier).model_type == 2


def test_inventory_repair_distinguishes_provider_spelling_region_and_ambiguity(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _module = http
    monkeypatch.setattr(
        settings,
        "FACTORY_LLM_INFOS",
        [
            {"name": "SILICONFLOW", "llm": [{"llm_name": "shared", "mdl_type": "asr"}]},
            {"name": "siliconflow_intl", "llm": [{"llm_name": "shared", "mdl_type": ["chat", "vision"]}]},
            {"name": "Other", "llm": [{"llm_name": "shared", "mdl_type": "tts"}]},
            {"name": "OTHER", "llm": [{"llm_name": "shared", "mdl_type": "chat"}]},
        ],
    )
    with Session(engine) as db, db.begin():
        ids = []
        for provider, region in [("siliconflow", "default"), ("siliconflow", "intl"), ("siliconflow", "invalid"), ("Other", "default")]:
            row = register_model(db, tenant_id=owner, provider_name=provider, model_name="shared", instance_name=region, model_types=())
            db.execute(update(TenantModelInstance).where(TenantModelInstance.id == row.instance_id).values(region=region))
            ids.append(row.id)
    items = client.get("/api/v1/models").json()["data"]["items"]
    assert {item["id"] for item in items} == set(ids)
    assert {item["id"] for item in items if not item["model_types"] and item["effective_status"] == "inactive"} == set(ids[2:])
    active = client.get("/api/v1/models?active=true").json()["data"]["items"]
    assert {item["id"] for item in active} == set(ids[:2])
    with Session(engine) as reader:
        assert [reader.get(TenantModel, identifier).model_type for identifier in ids] == [4, 9, 0, 0]
        assert {row.provider_name for row in reader.scalars(select(TenantModelProvider))} == {"siliconflow", "Other"}


def test_unknown_nonzero_capabilities_abort_inventory_repair(http: tuple[Any, ...]) -> None:
    client, owner, engine, _ = http
    with Session(engine) as db, db.begin():
        repair = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="catalog-chat", model_types=())
        invalid = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="invalid", model_types=("chat",))
        repair_id, invalid_id = repair.id, invalid.id
        invalid.model_type |= 1 << 28
        mask = invalid.model_type
    response = client.get("/api/v1/models")
    assert response.status_code == 500 and "Model inventory operation failed" in response.text
    with Session(engine) as reader:
        assert reader.get_one(TenantModel, repair_id).model_type == 0
        assert reader.get_one(TenantModel, invalid_id).model_type == mask


def test_builtin_dataset_creation_preserves_the_selected_embedding(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.apps.restful_apis import dataset_api
    from api.db.db_models import Knowledgebase
    from api.utils.api_utils import async_current_tenant_id

    client, owner, engine, _ = http
    client.app.include_router(dataset_api.router, prefix="/api/v1")
    client.app.dependency_overrides[async_current_tenant_id] = lambda: owner
    name = "org/embed @revision"
    monkeypatch.setenv("COMPOSE_PROFILES", "postgres,tei-cpu")
    monkeypatch.setenv("TEI_MODEL", name)
    monkeypatch.setattr(settings, "EMBEDDING_CFG", {"api_key": "", "base_url": "http://tei.invalid"})
    choice = {"model_type": "embedding", "model_provider": "Builtin", "model_instance": "default", "model_name": name}
    assert client.patch("/api/v1/models/default", json=choice).status_code == 200
    with Session(engine) as db:
        registered = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="registered", model_types=("embedding",)).id
        db.commit()
    dataset_path = "/api/v1/datasets"
    for label, model in (("builtin", name + "@Builtin"), ("registered", registered)):
        response = client.post(dataset_path, json={"name": label, "embedding_model": model, "chunk_method": "naive"})
        assert response.status_code == 200 and response.json()["code"] == 0
        with Session(engine) as reader:
            stored = reader.scalars(select(Knowledgebase).where(Knowledgebase.tenant_id == owner, Knowledgebase.name == label)).one()
            assert stored.embd_id == model
            assert stored.tenant_embd_id == (registered if label == "registered" else None)
    with monkeypatch.context() as patch:
        patch.setenv("COMPOSE_PROFILES", "not-tei-cpu")
        assert client.post(dataset_path, json={"name": "inactive", "embedding_model": name + "@Builtin"}).status_code == 422
    assert client.post(dataset_path, json={"name": "arbitrary", "embedding_model": "other@Builtin"}).status_code == 422
    assert client.post(dataset_path, json={"name": "unregistered", "embedding_model": uuid4().hex}).json()["code"] != 0
    with Session(engine) as reader:
        assert set(reader.scalars(select(Knowledgebase.name).where(Knowledgebase.tenant_id == owner))) == {"registered", "builtin"}


def test_chat_usage_is_per_request_and_matches_sql(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services import tenant_llm_service
    from api.db.services.tenant_llm_service import TenantLLMService
    from common.token_utils import AgentRunUsage, ChatTokens, agent_run_usage, chat_tokens_from_response

    client, owner, engine, _ = http
    with Session(engine) as db:
        identifier = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="catalog-chat", model_types=("chat",), api_key="fixture-chat-key").id
        db.commit()
    path = "/api/v1/providers/OpenAI/instances/fixture/models/catalog-chat"
    writer = create_async_engine(engine.url)
    event.listen(writer.sync_engine, "before_cursor_execute", engine._provider_reserve)
    monkeypatch.setattr(tenant_llm_service, "async_session_factory", async_sessionmaker(writer, expire_on_commit=False))

    class Chat:
        async def async_chat(self, system: str, history: list[dict[str, str]], options: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
            match history[0]["content"]:
                case "hi":
                    return "first", ChatTokens(10, 7, 3)
                case "second":
                    return "second", ChatTokens(8, 5, 3)
                case "reported-zero":
                    return "free", chat_tokens_from_response({"usage": {"total_tokens": 0}})
                case "fail":
                    raise RuntimeError("private-provider-error")
                case _:
                    return "unknown", 0

    monkeypatch.setattr(TenantLLMService, "model_instance_from_config", staticmethod(lambda *_args, **_kwargs: Chat()))
    enclosing = AgentRunUsage(tenant_id=owner, session_id=None, user_id=owner)
    enclosing.record(10, 10, 20)
    token = agent_run_usage.set(enclosing)
    try:
        first = client.post(path, json={"message": "hi"})
        assert first.status_code == 200 and first.json()["data"] == {"answer": "first", "reasoning_content": "", "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}
        failed = client.post(path, json={"message": "fail"})
        assert failed.status_code == 502 and "private-provider-error" not in failed.text and "usage" not in failed.text
        second = client.post(path, json={"message": "second"})
        assert second.status_code == 200 and second.json()["data"]["usage"] == {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
        unknown = client.post(path, json={"message": "unknown"})
        assert unknown.json()["data"] == {"answer": "unknown", "reasoning_content": ""}
        assert enclosing.snapshot() == {"prompt_tokens": 22, "completion_tokens": 16, "total_tokens": 38, "calls": 3}
        free = client.post(path, json={"message": "reported-zero"})
        assert free.status_code == 200 and free.json()["data"] == {"answer": "free", "reasoning_content": "", "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
        assert enclosing.snapshot() == {"prompt_tokens": 22, "completion_tokens": 16, "total_tokens": 38, "calls": 4}
        with Session(engine) as reader:
            assert reader.get(TenantModel, identifier).used_tokens == 18
    finally:
        agent_run_usage.reset(token)
        client.portal.call(writer.dispose)


def test_selected_probe_results_are_scoped_and_atomic(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import core.llm as drivers

    client, owner, engine, _ = http
    calls: list[str] = []
    closed: list[str] = []

    class Driver:
        def __init__(self, model_name: str, **_: Any) -> None:
            self.name = model_name

        async def async_chat(self, *_: Any) -> tuple[str, int]:
            calls.append(self.name)
            if self.name == "slow":
                await asyncio.sleep(5)
            return ("OK" if self.name == "good" else " ", 1)

        async def aclose(self) -> None:
            closed.append(self.name)

    def stored() -> dict[str, str]:
        with Session(engine) as db:
            assert all(row.tenant_id == owner for row in db.scalars(select(TenantModelProvider)))
            return {row.model_name: row.extra["verify"] for row in db.scalars(select(TenantModel))}

    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    monkeypatch.setitem(drivers.ChatModel, "OpenAI", Driver)
    monkeypatch.setenv("LLM_PROBE_TIMEOUT_SECONDS", "0.5")
    endpoint = "/api/v1/providers/OpenAI"
    instances = endpoint + "/instances"
    models = [{"model_name": name, "model_types": ["chat"], "max_tokens": 64} for name in ("slow", "good", "empty")]
    candidate = {"api_key": "private-test-marker", "model_ids": [], "custom_models": models}
    for url, additional in ((endpoint + "/connection", {}), (instances, {"instance_name": "bad"})):
        response = client.post(url, json={**candidate, "custom_models": models[::2], **additional})
        assert response.status_code == 400 and "private-test-marker" not in response.text
        assert [row["reason"] for row in response.json()["data"]["results"]] == ["timeout", "empty"]
        assert not stored()
        with Session(engine) as db:
            assert db.scalar(select(TenantModelInstance)) is None and db.scalar(select(TenantModelProvider)) is None
    verified = client.post(endpoint + "/connection", json=candidate)
    assert verified.status_code == 200 and "private-test-marker" not in verified.text
    data = verified.json()["data"]
    assert data["model_name"] == "good" and data["model_type"] == "chat" and data["verified"] is True
    assert [(row["model_name"], row["verified"], row.get("reason")) for row in data["results"]] == [("slow", False, "timeout"), ("good", True, None), ("empty", False, "empty")]
    assert not stored()
    result = client.post(instances, json={**candidate, "instance_name": "mixed"})
    assert result.status_code == 200 and "private-test-marker" not in result.text
    expected = {"slow": "fail", "good": "success", "empty": "fail"}
    path = instances + "/mixed"
    assert stored() == expected
    projected = client.get(path + "/models").json()["data"]["items"]
    assert {row["name"]: row["extra"]["verify"] for row in projected} == expected
    inventory = [{"model_name": model["model_name"], "model_type": ["chat"], "max_tokens": 128} for model in models]
    assert client.put(path, json={"model_info": inventory[::2]}).status_code == 400
    assert stored() == expected
    assert client.put(path, json={"model_info": inventory[1:]}).status_code == 200
    assert stored() == {"good": "success", "empty": "fail"}
    assert sorted(calls) == sorted(closed) and calls.count("good") == 3


def test_instance_edits_keep_tool_and_token_overrides_separate_from_catalog(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils.api_utils import async_current_user
    from common.app_config import get_factory_llm_infos

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    path = "/api/v1/providers/Tongyi-Qianwen"
    name = "qwen3-vl-plus"
    records: dict[str, str] = {}
    for instance, limit, tools in [("a", 8192, False), ("b", 0, True)]:
        response = client.post(path + "/instances", json={"instance_name": instance, "api_key": "fixture-edit", "model_ids": [name]})
        assert response.status_code == 200 and "fixture-edit" not in response.text, response.text
        endpoint = f"{path}/instances/{instance}/models"
        (model,) = client.get(endpoint).json()["data"]["items"]
        assert model["name"] == name and model["is_tools"] and model["max_tokens"] == 256000
        assert set(model["model_types"]) == {"chat", "image2text"}
        records[instance] = model["id"]
        with Session(engine) as db:
            for capability in ("chat", "image2text"):
                preset = get_model_config_by_id(db, model["id"], tenant_id=owner, model_type=capability)
                assert preset["is_tools"] is True and preset["max_tokens"] == 256000 and preset["mdl_type"] == capability
        changes = {"model_id": model["id"], "max_tokens": limit, "model_type": ["chat"], "extra": {"is_tools": tools}}
        saved = client.patch(f"{endpoint}/{name}", json=changes)
        assert saved.status_code == 200, saved.text
        actual = saved.json()["data"]
        assert actual["id"] == model["id"] and actual["max_tokens"] == limit and actual["is_tools"] is tools and actual["model_types"] == ["chat"]
    assert records["a"] != records["b"]
    patch = {"model_id": records["a"], "max_tokens": 12345, "extra": {"is_tools": True}}
    assert client.patch(path + f"/instances/b/models/{name}", json=patch).status_code == 404
    assert client.patch(path + "/instances/a/models/wrong", json=patch).status_code == 404
    other = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(other))
        db.commit()
    with monkeypatch.context() as denied:
        denied.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=other))
        assert client.patch(path + f"/instances/a/models/{name}", json=patch).status_code == 404
        assert client.get(path + "/instances/a/models").status_code == 404
    for instance, limit, tools in [("a", 8192, False), ("b", 0, True)]:
        (item,) = client.get(path + f"/instances/{instance}/models?page=1&page_size=1").json()["data"]["items"]
        assert item["id"] == records[instance] and item["max_tokens"] == limit and item["is_tools"] is tools
        with Session(engine) as reader:
            persisted = reader.get(TenantModel, records[instance])
            assert persisted is not None and persisted.model_types == ["chat"] and persisted.extra["is_tools"] is tools
            assert persisted.extra["max_tokens"] == limit
            actual = get_model_config_by_id(reader, records[instance], tenant_id=owner, model_type="chat")
            assert actual["max_tokens"] == limit and actual["is_tools"] is tools
            with pytest.raises(LookupError):
                get_model_config_by_id(reader, records[instance], tenant_id=other, model_type="chat")


@pytest.mark.parametrize(
    ("provider", "name", "region", "version"),
    [
        ("HuaweiCloud", "DeepSeek-V3", "cn-southwest-2", "v1"),
        ("HuaweiCloud", "deepseek-v4-pro", "ap-southeast-1", "v2"),
        ("Qiniu", "deepseek/deepseek-v4-flash", "", "v1"),
        ("Jina", "jina-vlm", "", "v1"),
        ("SILICONFLOW", "Qwen/Qwen3-8B", "cn", "v1"),
        ("Tongyi-Qianwen", "qwen3-vl-plus", "intl", "v1"),
    ],
)
async def test_registered_chat_tool_adapter_uses_declaration_and_owned_endpoint(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, provider: str, name: str, region: str, version: str) -> None:
    import httpx

    from api.db.services.tenant_llm_service import TenantLLMService
    from common.app_config import get_factory_llm_infos
    from tests.support.openai_http import finish_test_logging, intercept_chat

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    base = "https://fixture.invalid" + ("" if provider == "HuaweiCloud" else "/v1")
    path = f"/api/v1/providers/{provider}/instances"
    response = client.post(path, json={"instance_name": "owned", "region": region, "base_url": base, "api_key": "fixture-registered", "model_ids": [name]})
    assert response.status_code == 200 and "fixture-registered" not in response.text, response.text
    (saved,) = client.get(path + "/owned/models").json()["data"]["items"]
    assert saved["name"] == name and saved["is_tools"] is True and "chat" in saved["model_types"]
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"https://fixture.invalid/{version}/chat/completions"
        assert request.headers["authorization"] == "Bearer fixture-registered"
        body = json.loads(request.content)
        assert body["model"] == ("deepseek-v3" if name == "DeepSeek-V3" else name)
        assert "tools" not in body
        if provider == "Tongyi-Qianwen":
            assert body["enable_thinking"] is False
        calls.append(body["model"])
        return httpx.Response(
            200,
            json={
                "id": "fixture",
                "object": "chat.completion",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            },
        )

    with Session(engine) as db:
        stored = db.get(TenantModel, saved["id"])
        assert stored is not None and stored.extra["is_tools"] is True
        config = get_model_config_by_id(db, saved["id"], tenant_id=owner, model_type="chat")
        assert config["region"] == region and config["api_base"] == base and config["is_tools"] is True
        with pytest.raises(LookupError):
            get_model_config_by_id(db, saved["id"], tenant_id=uuid4().hex, model_type="chat")
        intercept_chat(monkeypatch, respond)
        model = TenantLLMService.model_instance(db, owner, config, max_retries=0)
        try:
            answer, tokens = await model.async_chat("", [{"role": "user", "content": "check"}], {})
            assert answer == "OK" and int(tokens) == 3 and len(calls) == 1
        finally:
            if hasattr(model, "client"):
                model.client.close()
                await model.async_client.close()
            await finish_test_logging()


def test_hunyuan_probes_use_the_selected_instance_without_inventory(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from common.app_config import get_factory_llm_infos

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("hunyuan-model-probe"))
    calls: list[tuple[str, str]] = []
    failures: list[str] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            failures.append("unexpected inventory")
            self.send_error(403)

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name = body["model"]
            calls.append((self.path, name))
            if self.headers.get("Authorization") != "Bearer fixture-hunyuan":
                failures.append("wrong key")
            if self.path == "/edge/v1/chat/completions" and name == "hy3":
                reply: dict[str, Any] = {
                    "id": "probe",
                    "object": "chat.completion",
                    "created": 1,
                    "model": name,
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                }
            elif self.path == "/edge/v1/embeddings/multimodal" and name == "kinfra-vl-embedding-2b":
                if len(body["input"]) != 1 or body["input"][0]["type"] != "text":
                    failures.append("invalid embedding input")
                reply = {"data": [{"index": 0, "embedding": [0.1] * 2048}], "usage": {"total_tokens": 2}}
            else:
                failures.append("unknown model or endpoint")
                self.send_error(400)
                return
            encoded = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    endpoint = "/api/v1/providers/Tencent%20Hunyuan"
    with registered_provider(Provider, "hunyuan-owned-probe") as base:
        url = base + "/edge/v1"
        payload = {"api_key": "fixture-hunyuan", "base_url": url, "region": "intl", "model_ids": ["hy3"]}
        for path, fields in [("/connection", {}), ("/instances", {"instance_name": "bad"})]:
            denied = client.post(endpoint + path, json={**payload, **fields, "region": "unknown"})
            assert 400 <= denied.status_code < 500 and "fixture-hunyuan" not in denied.text
        assert not calls and not failures
        drafted = client.post(endpoint + "/connection", json=payload)
        assert drafted.status_code == 200 and drafted.json()["data"]["verified"] is True, drafted.text
        assert calls == [("/edge/v1/chat/completions", "hy3")] and not failures
        with Session(engine) as db:
            assert db.scalar(select(TenantModelInstance)) is None
        for name, route in (("hy3", "/chat/completions"), ("kinfra-vl-embedding-2b", "/embeddings/multimodal")):
            created = client.post(endpoint + "/instances", json={**payload, "instance_name": name, "model_ids": [name]})
            assert created.status_code == 200 and "fixture-hunyuan" not in created.text, created.text
            with Session(engine) as db:
                row = db.scalars(select(TenantModel).where(TenantModel.model_name == name)).one()
                instance = db.get(TenantModelInstance, row.instance_id)
                assert instance is not None and instance.base_url == url and instance.region == "intl" and row.extra["verify"] == "success"
                assert db.get(TenantModelProvider, row.provider_id).tenant_id == owner
                reference = row.id
            saved = client.get(endpoint + f"/instances/{name}/connection", params={"model_id": reference})
            assert saved.status_code == 200 and saved.json()["data"]["verified"] is True, saved.text
            assert calls[-2:] == [("/edge/v1" + route, name)] * 2 and not failures
        assert len(calls) == 5


@pytest.mark.parametrize(("provider", "name"), [("TokenHub", "gpt-4o-mini"), ("OrcaRouter", "orcarouter/auto"), ("XunFei Spark", "spark-x2.5-1.7b"), ("Tencent Hunyuan", "hy3")])
def test_tool_provider_instances_keep_endpoint_and_model_identity(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, provider: str, name: str) -> None:
    from urllib.parse import quote

    from api.utils.api_utils import async_current_user
    from common.app_config import get_factory_llm_infos

    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("tool-model-probe"))
    calls: list[tuple[str, str, bool]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, payload["model"], self.headers.get("Authorization") == "Bearer fixture-model" and not payload.get("tools")))
            reply = {
                "id": "probe",
                "object": "chat.completion",
                "created": 1,
                "model": name,
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
            }
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    other = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(other))
        db.commit()
    endpoint = f"/api/v1/providers/{quote(provider)}/instances"
    with registered_provider(Provider, "chat-tool-identity") as base:
        if provider == "XunFei Spark":
            for invalid, code in (({"spark_api_password": "private"}, 422), (["private"], 422), ('{"spark_api_password":"private"}', 400), ('["private"]', 400)):
                result = client.post(endpoint, json={"api_key": invalid, "base_url": f"{base}/rejected/v2", "instance_name": "rejected", "model_ids": [name]})
                assert result.status_code == code and "private" not in result.text, result.text
                assert client.get(endpoint + "/rejected/models").status_code == 404
                assert not calls
        ids: list[str] = []
        for instance_name in ("primary", "secondary"):
            url = f"{base}/{instance_name}/v1"
            credential = (
                json.dumps({"spark_app_id": "fixture", "spark_api_key": "not-for-chat", "spark_api_password": "fixture-model", "spark_api_secret": "not-for-chat"})
                if provider == "XunFei Spark" and instance_name == "secondary"
                else "fixture-model"
            )
            payload = {"api_key": credential, "base_url": url, "instance_name": instance_name, "model_ids": [name]}
            created = client.post(endpoint, json=payload)
            assert created.status_code == 200 and "fixture-model" not in created.text and "not-for-chat" not in created.text, created.text
            path = f"{endpoint}/{instance_name}"
            listing = client.get(path + "/models")
            assert listing.status_code == 200 and "fixture-model" not in listing.text
            (model,) = listing.json()["data"]["items"]
            assert model["name"] == name and model["is_tools"] is True
            ref = model["id"]
            assert ref not in ids
            ids.append(ref)
            with Session(engine) as db:
                config = get_model_config_by_id(db, ref, tenant_id=owner, model_type="chat")
                assert config["is_tools"] is True and config["llm_name"] == name and config["llm_factory"] == provider and config["api_base"] == url
                saved = db.get(TenantModel, ref)
                assert saved is not None and saved.extra["verify"] == "success"
                instance = db.get(TenantModelInstance, saved.instance_id)
                assert instance is not None and instance.base_url == url and instance.instance_name == instance_name
                with pytest.raises(LookupError):
                    get_model_config_by_id(db, ref, tenant_id=other, model_type="chat")
            with monkeypatch.context() as denied:
                denied.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=other))
                assert client.get(path + "/connection", params={"model_id": ref}).status_code == 404
            assert len(calls) == len(ids) * 2 - 1
            result = client.get(path + "/connection", params={"model_id": ref})
            assert result.status_code == 200 and result.json()["data"]["verified"] is True, result.text
            assert calls[-2:] == [(f"/{instance_name}/v1/chat/completions", name, True)] * 2
        assert len(calls) == 4
        assert client.get(endpoint + "/primary/connection", params={"model_id": ids[1]}).status_code >= 400
        assert len(calls) == 4


def test_mistral_ocr_uses_one_authenticated_check_per_operation(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from common.app_config import get_factory_llm_infos

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("mistral-ocr-probe"))
    calls: list[tuple[str, bool]] = []
    blocked = False
    active_token = "fixture-ocr"

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            calls.append(("unexpected billed OCR", False))
            self.send_error(403)

        def do_GET(self) -> None:
            calls.append((self.path, self.headers.get("Authorization") == f"Bearer {active_token}"))
            self.send_response(401 if blocked else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"private supplier fixture-ocr"}' if blocked else b'{"data":[]}')

    endpoint = "/api/v1/providers/Mistral%20OCR"
    model = "mistral-ocr-latest"
    with registered_provider(Provider, "mistral-ocr-auth") as target:
        url = target + "/private/v1"
        monkeypatch.setenv("MISTRAL_OCR_BASE_URL", url)
        key = json.dumps({"api_key": "fixture-ocr", "mistral_ocr_table_format": "html", "mistral_ocr_keep_header_footer": False})
        payload = {"api_key": key, "base_url": url, "model_ids": [model]}
        draft = client.post(endpoint + "/connection", json=payload)
        assert draft.status_code == 200 and draft.json()["data"]["verified"] is True and "fixture-ocr" not in draft.text
        assert calls == [("/private/v1/models", True)]
        with Session(engine) as db:
            assert db.scalar(select(TenantModelInstance)) is None
        created = client.post(endpoint + "/instances", json={**payload, "instance_name": "saved"})
        assert created.status_code == 200 and "fixture-ocr" not in created.text
        with Session(engine) as db:
            row = db.scalars(select(TenantModel).where(TenantModel.model_name == model)).one()
            assert row.model_types == ["ocr"] and row.max_tokens == 8192 and row.extra["verify"] == "success"
            assert db.get(TenantModelProvider, row.provider_id).tenant_id == owner
            instance = db.get(TenantModelInstance, row.instance_id)
            assert instance.base_url == url and json.loads(instance.api_key) == json.loads(key)
            reference = row.id
        saved = endpoint + "/instances/saved/connection"
        for replacement, expected in [
            ("fixture-ocr-temp", "fixture-ocr-temp"),
            (json.dumps({"api_key": "fixture-ocr-rotated"}), "fixture-ocr-rotated"),
            ("", "fixture-ocr-rotated"),
        ]:
            rotated = client.put(endpoint + "/instances/saved", json={"api_key": replacement})
            assert rotated.status_code == 200 and "fixture-ocr" not in rotated.text
            active_token = expected
            with Session(engine) as db:
                updated = db.scalars(select(TenantModelInstance)).one()
                assert json.loads(updated.api_key) == {**json.loads(key), "api_key": active_token}
            assert calls == [("/private/v1/models", True)] * 2
        checked = client.get(saved, params={"model_id": reference})
        assert checked.status_code == 200 and checked.json()["data"]["verified"] is True
        assert calls == [("/private/v1/models", True)] * 3
        blocked = True
        failed = client.get(saved, params={"model_id": reference})
        assert failed.status_code == 400 and "fixture-ocr" not in failed.text and "private supplier" not in failed.text
        assert calls == [("/private/v1/models", True)] * 4
        with Session(engine) as db:
            assert db.get(TenantModel, reference).extra["verify"] == "fail"


def test_remote_probe_uses_one_supported_model_and_leaves_no_inventory(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, engine, _ = http
    provider = "OpenAI-API-Compatible"
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": provider, "llm": []}])
    use_owned_provider_probe(monkeypatch, ResourceJournal("remote-fallback"))
    endpoint = "/api/v1/providers/" + provider
    entries = [{"id": ""}, {"id": "unknown", "model_types": ["unsupported"]}, {"id": " bge-small "}, {"id": "paid-chat"}]
    calls: list[tuple[str, str, bool]] = []
    denied = False

    class Remote(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def reply(self, body: dict[str, Any], code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self) -> None:
            calls.append((self.path, "", self.headers.get("Authorization") == "Bearer fixture-remote"))
            self.reply({"data": entries})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body.get("model", ""), self.headers.get("Authorization") == "Bearer fixture-remote"))
            if denied or self.path != "/edge/v1/embeddings":
                self.reply({"error": "fixture-remote provider response"}, 403)
                return
            self.reply({"object": "list", "data": [{"embedding": [0.5, 0.6], "index": 0, "object": "embedding"}], "model": "bge-small", "usage": {"prompt_tokens": 1, "total_tokens": 1}})

    with registered_provider(Remote, "probe-fallback") as target:
        payload = {"base_url": target + "/edge/v1", "api_key": "fixture-remote"}
        assert client.post(endpoint + "/connection", json={**payload, "model_ids": []}).status_code == 400
        assert calls == []
        response = client.post(endpoint + "/connection", json=payload)
        assert response.status_code == 200
        assert response.json()["data"]["model_name"] == "bge-small"
        expected = [("/edge/v1/models", "", True), ("/edge/v1/embeddings", "bge-small", True)]
        assert calls == expected
        assert client.post(endpoint + "/connection?connection_only=true", json=payload).status_code == 400
        assert calls == expected + expected[:1]
        calls.clear()
        denied = True
        failure = client.post(endpoint + "/connection", json=payload)
        assert failure.status_code == 400 and "fixture-remote" not in failure.text and "provider response" not in failure.text
        assert calls == expected
        calls.clear()
        entries.clear()
        assert client.post(endpoint + "/connection", json=payload).status_code == 400
        assert calls == expected[:1]
        with Session(engine) as db:
            assert db.scalar(select(TenantModelInstance)) is None and db.scalar(select(TenantModel)) is None


def test_supported_nvidia_models_are_current_owned_and_read_only(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils.api_utils import async_current_user
    from common.app_config import get_factory_llm_infos

    client, _, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    calls: list[tuple[str, bool]] = []
    rotate = False
    unavailable = False

    class Vendor(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            calls.append((self.path, self.headers.get("Authorization") == "Bearer nim-fixture"))
            if rotate:
                with engine.begin() as db:
                    db.execute(update(TenantModelInstance).where(TenantModelInstance.id == instance_id).values(api_key="replacement-fixture"))
            if unavailable:
                self.send_error(401, "private-vendor-body")
                return
            payload = json.dumps({"object": "list", "data": [{"id": "meta/llama-3.1-8b-instruct"}, {"id": "private/nim-embed"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with registered_provider(Vendor, "nvidia-owned-list") as base:
        prefix = "/api/v1/providers/NVIDIA/instances"
        created = client.post(prefix, json={"instance_name": "hosted", "api_key": "nim-fixture", "base_url": base + "/v1"})
        assert created.status_code == 200, created.text
        instance_id = created.json()["data"]["id"]
        url = f"{prefix}/{instance_id}/models"
        saved = client.get(url).json()["data"]
        assert saved["total"] == 51
        inventory = select(TenantModel.id, TenantModel.model_name).where(TenantModel.instance_id == instance_id).order_by(TenantModel.id)
        with Session(engine) as db:
            before = db.execute(inventory).all()
            assert len(before) == saved["total"] and "private/nim-embed" not in dict(before).values()
        assert client.get(url + "?supported=true&page=0").status_code == 422
        with monkeypatch.context() as override:
            override.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=uuid4().hex))
            assert client.get(url + "?supported=true").status_code == 404
        assert client.get(url + "?supported=true&base_url=https://override.invalid").status_code == 422
        assert not calls
        for path in (url, prefix + "/hosted/models"):
            response = client.get(path + "?supported=true")
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store", response.text
            assert "nim-fixture" not in response.text
            body = response.json()["data"]
            assert {x["model_name"] for x in body["items"]} == {"meta/llama-3.1-8b-instruct", "private/nim-embed"}
            assert body["total"] == 2 and all(isinstance(row["rank"], int) for row in body["items"])
        assert client.get(url + "?supported=true&page=2&page_size=1").json()["data"]["items"] == body["items"][1:]
        assert calls == [("/v1/models", True)] * 3
        unavailable = True
        failed = client.get(url + "?supported=true")
        assert failed.status_code == 502 and "private-vendor-body" not in failed.text and "nim-fixture" not in failed.text
        unavailable = False
        rotate = True
        assert client.get(url + "?supported=true").status_code == 409
        assert client.get(url).json()["data"] == saved
        with Session(engine) as db:
            assert db.execute(inventory).all() == before
            assert db.get(TenantModelInstance, instance_id).api_key == "replacement-fixture"


def test_stepfun_region_selection_and_credential_scope(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from common.app_config import get_factory_llm_infos

    client, owner, engine, _module = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("stepfun-model-probe"))
    calls: list[tuple[str, bool]] = []
    model = "step-3.5-flash"

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            expected = "fixture-plan" if self.path.startswith("/step_plan/") else ("fixture-cn" if len(calls) < 2 else "fixture-global")
            calls.append((self.path, self.headers.get("Authorization") == "Bearer " + expected and body["model"] == model))
            content = {
                "id": "probe",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
            }
            encoded = json.dumps(content).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    endpoint = "/api/v1/providers/StepFun"
    with registered_provider(Provider, "stepfun-owned-probe") as base:
        url = base + "/edge/v1"
        payload = {"api_key": "fixture-cn", "base_url": url, "region": "china", "model_ids": [model]}
        for region, target in (
            ("unknown", url),
            ("china", "https://api.stepfun.ai/v1"),
            ("china", "https://api.stepfun.com/step_plan/v1"),
            ("plan", "https://api.stepfun.com/v1"),
        ):
            denied = client.post(endpoint + "/connection", json={**payload, "region": region, "base_url": target})
            assert 400 <= denied.status_code < 500 and "fixture-cn" not in denied.text
        assert not calls
        drafted = client.post(endpoint + "/connection", json=payload)
        assert drafted.status_code == 200 and drafted.json()["data"]["verified"] is True, drafted.text
        with Session(engine) as db:
            assert db.scalar(select(TenantModelInstance)) is None
        created = client.post(endpoint + "/instances", json={**payload, "instance_name": "lab"})
        assert created.status_code == 200 and "fixture-cn" not in created.text, created.text
        path = endpoint + "/instances/lab"
        for patch in ({"region": "default"}, {"base_url": base + "/other/v1"}, {"region": "bad", "api_key": "fixture-global"}):
            denied = client.put(path, json=patch)
            assert 400 <= denied.status_code < 500 and "fixture-" not in denied.text
        with Session(engine) as db:
            row = db.scalars(select(TenantModel).where(TenantModel.model_name == model)).one()
            item = db.get(TenantModelInstance, row.instance_id)
            assert item and item.base_url == url and item.region == "china" and item.api_key == "fixture-cn" and row.extra["verify"] == "success"
            assert db.get(TenantModelProvider, row.provider_id).tenant_id == owner
            ref = row.id
        assert len(calls) == 2
        updated = client.put(path, json={"region": "default", "api_key": "fixture-global"})
        assert updated.status_code == 200 and "fixture-" not in updated.text, updated.text
        with Session(engine) as db:
            item = db.scalars(select(TenantModelInstance)).one()
            assert item.api_key == "fixture-global" and item.base_url == url and item.region == "default"
        listing = client.get(endpoint + "/instances")
        assert listing.status_code == 200 and "fixture-" not in listing.text and listing.json()["data"]["items"][0]["region"] == "default"
        saved = client.get(path + "/connection", params={"model_id": ref})
        assert saved.status_code == 200 and saved.json()["data"]["verified"] is True, saved.text
        assert calls == [("/edge/v1/chat/completions", True)] * 3
        for patch in ({"region": "plan"}, {"region": "plan", "api_key": "fixture-plan", "base_url": "https://api.stepfun.com/v1"}):
            denied = client.put(path, json=patch)
            assert 400 <= denied.status_code < 500 and "fixture-" not in denied.text
        with Session(engine) as db:
            item = db.scalars(select(TenantModelInstance)).one()
            assert item.api_key == "fixture-global" and item.base_url == url and item.region == "default"

        plan = {"region": "plan", "api_key": "fixture-plan", "base_url": base + "/step_plan/v1"}
        drafted = client.post(endpoint + "/connection", json={**plan, "model_ids": [model]})
        assert drafted.status_code == 200 and drafted.json()["data"]["verified"] is True and "fixture-" not in drafted.text
        updated = client.put(path, json=plan)
        assert updated.status_code == 200 and "fixture-" not in updated.text
        saved = client.get(path + "/connection", params={"model_id": ref})
        assert saved.status_code == 200 and saved.json()["data"]["verified"] is True and "fixture-" not in saved.text
        assert calls == [("/edge/v1/chat/completions", True)] * 3 + [("/step_plan/v1/chat/completions", True)] * 2

        async def check_target(expected_base: str) -> None:
            from api.model_gateway.catalog import resolve_upstream

            async_engine = create_async_engine(engine.url)
            try:
                async with AsyncSession(async_engine) as db:
                    target = await resolve_upstream(db, owner, ref, "chat")
                    assert target.endpoint_url("chat") == expected_base + "/chat/completions"
                    assert target.api_key == "fixture-plan"
            finally:
                await async_engine.dispose()

        asyncio.run(check_target(plan["base_url"]))
        # Exercise the actual catalog default without contacting a hosted provider.
        updated = client.put(path, json={**plan, "base_url": ""})
        assert updated.status_code == 200 and "fixture-" not in updated.text
        with Session(engine) as db:
            item = db.scalars(select(TenantModelInstance)).one()
            assert item.region == "plan" and not item.base_url
            config = get_model_config_by_id(db, ref, tenant_id=owner, model_type="chat")
            assert config["api_base"] == "https://api.stepfun.com/step_plan/v1" and config["api_key"] == "fixture-plan"
        asyncio.run(check_target("https://api.stepfun.com/step_plan/v1"))
        assert len(calls) == 5


def test_huggingface_inference_discovery_and_scoped_import(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils.api_utils import async_current_user
    from common.app_config import get_factory_llm_infos

    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("huggingface-model-probe"))
    calls: list[tuple[str, bool]] = []
    model_types = {"embedding": {"embedding": {}}, "rerank": {"reranker": {}}, "chat": "text-generation"}
    secret = "owned-token-fixture"
    name = "embedding"

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def reply(self, data: Any) -> None:
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            kind = self.path.split("/")[1]
            public = kind == "public"
            calls.append((self.path, self.headers.get("Authorization") == (None if public else "Bearer " + secret)))
            self.reply({"model_id": "org/" + (name if kind == "embedding" else kind), "model_type": model_types.get(kind, "text-generation"), "max_input_length": 512})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get("Authorization") == "Bearer " + secret))
            if self.path == "/embedding/embed":
                self.reply([[1.0, 2.0] for _ in body["inputs"]])
            elif self.path == "/rerank":
                self.reply([{"index": i, "score": 0.9} for i in range(len(body["texts"]))])
            elif self.path == "/chat/v1/chat/completions" and body["model"] == "org/chat":
                self.reply(
                    {
                        "id": "probe",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "org/chat",
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                    }
                )
            else:
                self.send_error(400)

    endpoint = "/api/v1/providers/HuggingFace"
    with registered_provider(Provider, "huggingface-inference-probe") as root:
        discover = endpoint + "/models/discovery"
        for invalid in ({}, {"region": "invalid", "base_url": root}):
            denied = client.post(discover, json=invalid)
            assert 400 <= denied.status_code < 500
        assert not calls
        public = client.post(discover, json={"base_url": root + "/public"})
        assert public.status_code == 200 and public.json()["data"]["items"][0]["model_name"] == "org/public", public.text
        assert calls == [("/public/info", True)]
        for kind, route in (("chat", "v1/chat/completions"), ("rerank", ""), ("embedding", "embed")):
            target = root + "/" + kind + "/"
            body = {"api_key": secret, "base_url": target}
            calls.clear()
            found = client.post(discover, json=body)
            assert found.status_code == 200 and secret not in found.text, found.text
            [item] = found.json()["data"]["items"]
            model = "org/" + kind
            assert (item["model_name"], item["model_types"], item["max_tokens"], item["source"]) == (model, [kind], 512, "remote")
            assert calls == [(f"/{kind}/info", True)]
            candidate = {**body, "model_ids": [], "custom_models": [{k: item[k] for k in ("model_name", "model_types", "max_tokens", "is_tools")}]}
            created = client.post(endpoint + "/instances", json={**candidate, "instance_name": "hf-" + kind})
            assert created.status_code == 200 and secret not in created.text, (kind, calls, created.text)
            iid = created.json()["data"]["id"]
            path = endpoint + "/instances/" + iid
            denied = client.put(path, json={"base_url": root + "/attacker", "verify": False})
            assert 400 <= denied.status_code < 500
            with Session(engine) as db:
                row = db.scalars(select(TenantModel).where(TenantModel.instance_id == iid)).one()
                instance = db.get(TenantModelInstance, iid)
                assert instance and instance.base_url.rstrip("/") == target.rstrip("/") and instance.api_key == secret
                assert db.get(TenantModelProvider, row.provider_id).tenant_id == owner
                assert (row.model_name, row.model_types, row.max_tokens, row.extra["verify"]) == (model, [kind], 512, "success")
                ref = row.id
            verified = client.get(path + "/connection", params={"model_id": ref})
            assert verified.status_code == 200 and verified.json()["data"]["verified"] is True, verified.text
            inference_path = f"/{kind}/{route}".rstrip("/")
            assert calls == [(f"/{kind}/info", True), (inference_path, True), (inference_path, True)]
        calls.clear()
        catalog = path + "/model-catalog"
        assert client.get(catalog).json()["data"]["supports_remote"] is True
        assert client.post(catalog, json={"base_url": root + "/attacker"}).status_code == 422
        assert not calls
        name = "other"
        inventory = client.post(catalog, json={})
        assert inventory.status_code == 200 and secret not in inventory.text and inventory.headers["cache-control"] == "no-store"
        entry = inventory.json()["data"]
        assert [model["model_name"] for model in entry["items"]] == ["org/other"]
        selection = {"remote": True, "version": entry["version"], "models": [{"model_name": "org/other", "model_types": ["embedding"], "max_tokens": 512}]}
        with monkeypatch.context() as override:
            override.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=uuid4().hex))
            assert client.post(catalog, json={}).status_code == 404
            assert client.post(path + "/model-imports", json=selection).status_code == 404
        name = "changed"
        assert client.post(path + "/model-imports", json=selection).status_code == 409
        with Session(engine) as db:
            assert list(db.scalars(select(TenantModel.model_name).where(TenantModel.instance_id == iid))) == ["org/embedding"]
        name = "other"
        assert client.post(path + "/model-imports", json=selection).status_code == 200
        with Session(engine) as db:
            assert set(db.scalars(select(TenantModel.model_name).where(TenantModel.instance_id == iid))) == {"org/embedding", "org/other"}
            db.get(TenantModelInstance, iid).status = "inactive"
            db.commit()
        assert client.get(catalog).json()["data"]["supports_remote"] is False
        assert 400 <= client.post(catalog, json={}).status_code < 500
        assert calls == [("/embedding/info", True)] * 3


@pytest.mark.parametrize("provider", ["Jina", "Tongyi-Qianwen"])
def test_native_discovery_import_keeps_exact_model_id(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    client, _, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": provider, "llm": [{"llm_name": "known", "mdl_type": "chat", "max_tokens": 2048}]}])
    calls: list[tuple[str, str | None]] = []
    model_id = "org/embed@release"
    secret = "discovery-secret-fixture"

    class Catalog(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            calls.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"data": [{"name": "Wrong", "owned_by": "Owner", "id": model_id, "context_length": 3000}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with registered_provider(Catalog, "native-model-discovery") as base:
        prefix = f"/api/v1/providers/{provider}/instances"
        endpoint = "/compatible-mode/v1" if provider == "Tongyi-Qianwen" else "/v1"
        created = client.post(prefix, json={"instance_name": "local", "api_key": secret, "base_url": base + endpoint})
        assert created.status_code == 200, created.text
        iid = created.json()["data"]["id"]
        path = prefix + "/" + iid
        response = client.post(path + "/model-catalog", json={})
        assert response.status_code == 200 and secret not in response.text, response.text
        catalog = response.json()["data"]
        assert [(entry["model_name"], entry["model_types"]) for entry in catalog["items"]] == [(model_id, ["embedding"])]
        imported = client.post(path + "/model-imports", json={"version": catalog["version"], "remote": True, "models": [{"model_name": model_id, "model_types": ["rerank"], "max_tokens": 2000}]})
        assert imported.status_code == 200 and secret not in imported.text, imported.text
        with Session(engine) as db:
            rows = list(db.scalars(select(TenantModel).where(TenantModel.instance_id == iid)))
            assert {row.model_name for row in rows} == {"known", model_id}
            assert [(row.model_types, row.max_tokens) for row in rows if row.model_name == model_id] == [(["rerank"], 2000)]
        assert calls == [(endpoint + "/models", "Bearer " + secret)] * 2


def test_perplexity_sonar_and_native_vectors_share_an_owned_connection(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from core.llm import EmbeddingModel

    client, owner, engine, _ = http
    factories = json.loads((Path(__file__).resolve().parents[2] / "configs" / "llm_factories.json").read_text(encoding="utf-8"))["factory_llm_infos"]
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [item for item in factories if item["name"] == "Perplexity"])
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    wire: list[tuple[str, str]] = []
    secret = "sonar-fixture-key"
    model = "sonar-pro"
    embed = "pplx-embed-v1-0.6b"

    class Sonar(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.headers.get("Authorization") == "Bearer " + secret
            wire.append((self.path, payload["model"]))
            if self.path == "/private/v1/sonar":
                assert payload["model"] == model and payload["messages"][-1]["content"] == "Reply OK"
                response: dict[str, Any] = {
                    "id": "owned-sonar",
                    "object": "chat.completion",
                    "created": 1,
                    "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                }
            else:
                assert self.path == "/private/v1/embeddings" and payload["encoding_format"] == "base64_int8"
                response = {"data": [{"index": 0, "embedding": "Af8="}], "usage": {"total_tokens": 3}}
            encoded = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    with registered_provider(Sonar, "sonar-and-vectors") as base:
        candidate = {"api_key": secret, "base_url": base + "/private/v1", "model_ids": [model, embed]}
        prefix = "/api/v1/providers/Perplexity"
        checked = client.post(prefix + "/connection", json=candidate)
        assert checked.status_code == 200 and checked.json()["data"]["verified"] and secret not in checked.text, checked.text
        with Session(engine) as db:
            assert not db.scalar(select(TenantModel))
        created = client.post(prefix + "/instances", json={**candidate, "instance_name": "Shared"})
        assert created.status_code == 200 and secret not in created.text, created.text
        instance_id = created.json()["data"]["id"]
        with Session(engine) as db:
            rows = {row.model_name: row for row in db.scalars(select(TenantModel).where(TenantModel.instance_id == instance_id))}
            assert set(rows) == {model, embed}
            assert rows[model].model_types == ["chat"] and rows[model].max_tokens == 200000
            assert rows[embed].model_types == ["embedding"] and rows[embed].max_tokens == 32000
            assert db.get(TenantModelProvider, rows[model].provider_id).tenant_id == owner
            connection = db.get(TenantModelInstance, instance_id)
            client_model = EmbeddingModel["Perplexity"](connection.api_key, embed, connection.base_url)
            vectors, tokens = client_model.encode(["one"])
            assert vectors.tolist() == [[1.0, -1.0]] and tokens == 3
        assert wire.count(("/private/v1/sonar", model)) >= 1 and wire[-1] == ("/private/v1/embeddings", embed)


def test_gemini_saved_discovery_uses_live_ids_and_instance_version(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils.api_utils import async_current_user

    client, _, engine, _ = http
    monkeypatch.setattr(
        settings,
        "FACTORY_LLM_INFOS",
        [{"name": "Gemini", "llm": [{"llm_name": "offline", "mdl_type": "chat", "max_tokens": 4096}, {"llm_name": "known", "mdl_type": "chat", "max_tokens": 8192, "is_tools": True}]}],
    )
    calls: list[str] = []
    data = [
        {"name": "models/known", "displayName": "Same", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/embed-b", "displayName": "Same", "supportedGenerationMethods": ["embedContent"], "inputTokenLimit": 1024},
        {"name": "models/not-available", "supportedGenerationMethods": ["predict"]},
    ]

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            calls.append(self.path)
            assert self.headers.get("x-goog-api-key") == "owned-provider-fixture"
            assert not self.headers.get("Authorization")
            body = json.dumps({"models": data}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with registered_provider(Provider, "gemini-saved-remote-catalog") as base:
        prefix = "/api/v1/providers/Gemini/instances"

        def create_saved(name: str) -> str:
            response = client.post(prefix, json={"instance_name": name, "api_key": "owned-provider-fixture", "base_url": base + "/api", "model_ids": ["known"]})
            assert response.status_code == 200, response.text
            return prefix + "/" + response.json()["data"]["id"]

        path = create_saved("first")
        second = create_saved("second")
        url = path + "/model-catalog"
        inventory = client.get(url).json()["data"]
        assert inventory["supports_remote"] is True and not calls
        assert {item["model_name"] for item in inventory["items"]} == {"known", "offline"}
        response = client.post(url, json={})
        assert response.status_code == 200 and "owned-provider-fixture" not in response.text
        catalog = response.json()["data"]
        assert [(item["model_name"], item["display_name"], item["model_types"], item["max_tokens"], item["is_tools"]) for item in catalog["items"]] == [
            ("embed-b", "Same", ["embedding"], 1024, False),
            ("known", "Same", ["chat"], 8192, True),
        ]
        imports = path + "/model-imports"
        selection = {"remote": True, "version": catalog["version"], "models": [{"model_name": "embed-b", "model_types": ["embedding"], "max_tokens": 500}]}
        assert client.post(second + "/model-imports", json=selection).status_code == 409
        assert client.post(imports, json={**selection, "models": [{"model_name": "offline", "model_types": ["chat"], "max_tokens": 0}]}).status_code == 400
        data.pop(0)
        assert client.post(imports, json=selection).status_code == 409
        with Session(engine) as db:
            assert list(db.scalars(select(TenantModel.model_name))) == ["known", "known"]
        with monkeypatch.context() as override:
            override.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=uuid4().hex))
            assert client.post(url, json={}).status_code == 404
            assert client.post(imports, json=selection).status_code == 404
        assert len(calls) == 4
        selection["version"] = client.post(url, json={}).json()["data"]["version"]
        result = client.post(imports, json=selection)
        assert result.status_code == 200, result.text
        with Session(engine) as db:
            row = db.scalars(select(TenantModel).where(TenantModel.model_name == "embed-b")).one()
            assert path.endswith("/" + row.instance_id)
            assert row.model_name == "embed-b" and row.model_types == ["embedding"] and row.max_tokens == 500
            assert row.id == result.json()["data"]["added"][0]["id"]
        assert calls == ["/api/v1beta/models"] * 6


def test_single_registration_preserves_unclassified_owner_rows_until_corrected(http: tuple[Any, ...]) -> None:
    client, owner, engine, _ = http
    first = create(client, models=[])
    second = create(client, "other", models=[])
    prefix = "/api/v1/providers/OpenAI/instances/"
    path = prefix + first["id"]
    url = path + "/models"
    peer = prefix + second["id"] + "/models"
    assert client.post(peer, json={"model_name": "unclassified", "model_type": ["chat"], "max_tokens": 0}).status_code == 200
    pending = []
    for name, fields in (("unclassified", {}), ("empty", {"model_type": []}), ("future", {"model_type": ["unsupported", "  "]})):
        response = client.post(url, json={"model_name": name, "max_tokens": 0, **fields})
        assert response.status_code == 200, response.text
        row = response.json()["data"]
        assert row["model_types"] == [] and row["status"] == "active" and row["effective_status"] == "inactive"
        assert parse_model_id(row["id"]) and row["instance_id"] == first["id"]
        pending.append(row["id"])
    assert client.post(url, json={"model_name": "unclassified", "max_tokens": 0}).status_code == 409
    assert client.get(path + "/connection", params={"model_id": pending[0]}).status_code in (400, 404)
    assert client.post(url + "/unclassified", json={"message": "no inference"}).status_code == 404
    defaults = "/api/v1/models/default"
    assert client.patch(defaults, json={"model_type": "chat", "model_id": pending[0]}).status_code == 400
    assert client.patch(url + "/unclassified", json={"model_id": pending[0], "model_type": []}).status_code == 422
    assert client.patch(peer + "/unclassified", json={"model_id": pending[0], "model_type": ["embedding"]}).status_code == 404
    for model_type in (None, [None], ["chat", 3], ["chat", "chat"], ["asr", "speech2text"], "chat"):
        assert client.post(url, json={"model_name": "bad", "model_type": model_type, "max_tokens": 1}).status_code == 422
    for fields in ({"model_name": " bad"}, {"max_tokens": -1}, {"model_types": ["chat"]}, {"instance_name": "other"}):
        assert client.post(url, json={"model_name": "bad", "max_tokens": 1, **fields}).status_code == 422
    for model_type in ([], ["chat", "future"]):
        assert client.put(path, json={"model_info": [{"model_name": "bad", "model_type": model_type, "max_tokens": 0}]}).status_code == 422
    response = client.post(url, json={"model_name": "mixed", "model_type": ["chat", "", "future", "embedding"], "max_tokens": 15})
    assert response.status_code == 200, response.text
    mixed = response.json()["data"]
    assert mixed["model_types"] == ["chat", "embedding"] and mixed["effective_status"] == "active"
    inherited = client.post(url, json={"model_name": "catalog-chat", "max_tokens": 0}).json()["data"]
    assert inherited["model_types"] == ["chat", "image2text"]
    assert client.get(path + "/connection").status_code == 200
    for listing in (url, "/api/v1/models"):
        inventory = client.get(listing).json()["data"]
        rows = {row["id"]: row for row in inventory["items"]}
        assert all(rows[identifier]["model_types"] == [] and rows[identifier]["effective_status"] == "inactive" for identifier in pending)
        assert rows[mixed["id"]]["effective_status"] == "active"
    assert not set(pending) & {row["id"] for row in client.get("/api/v1/models?active=true").json()["data"]["items"]}
    with Session(engine) as db:
        assert not db.scalar(select(TenantModel.id).where(TenantModel.model_name == "bad"))
        assert all(db.get_one(TenantModel, identifier).model_type == 0 for identifier in pending)
        assert db.get_one(TenantModel, mixed["id"]).model_type == 3
        with pytest.raises(LookupError):
            get_model_config_by_id(db, pending[0], tenant_id=owner, model_type="chat")
    result = client.patch(url + "/unclassified", json={"model_id": pending[0], "model_type": ["chat"], "max_tokens": 41})
    assert result.status_code == 200, result.text
    assert result.json()["data"]["id"] == pending[0] and result.json()["data"]["effective_status"] == "active"
    assert client.patch(defaults, json={"model_type": "chat", "model_id": pending[0]}).status_code == 200
    assert client.patch(defaults, json={"model_type": "embedding", "model_id": mixed["id"]}).status_code == 200
    ocr = client.post(url, json={"model_name": "ocr", "model_type": ["ocr"], "max_tokens": 0}).json()["data"]
    assert client.patch(defaults, json={"model_type": "ocr", "model_id": ocr["id"]}).status_code == 200
    expected = {"chat": pending[0], "embedding": mixed["id"], "ocr": ocr["id"]}
    for kind in ("chat", "ocr", "embedding"):
        assert client.patch(defaults, json={"model_type": kind, "model_id": ""}).status_code == 200
        identifier = expected.pop(kind)
        assert {row["model_type"]: row["model_id"] for row in client.get(defaults).json()["data"]["models"]} == expected
        with Session(engine) as db:
            assert db.get_one(TenantModel, identifier).status == "active"
            assert get_model_config_by_id(db, identifier, tenant_id=owner, model_type=kind)["id"] == identifier
            assert db.get_one(TenantModel, pending[0]).max_tokens == 41
