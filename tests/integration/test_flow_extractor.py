"""Ingestion resolves saved extractor names against active tenant registrations."""

import json
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from agent.component import llm
from api.db.db_models import Tenant, TenantModel, TenantModelInstance
from api.db.services import tenant_llm_service
from api.db.services.provider_model_resolution import extractor_model_id
from core.flow.extractor.extractor import Extractor, ExtractorParam
from core.flow.pipeline import Pipeline
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import registered_provider, tenant
from tests.support.registered_model import register_model

pytestmark = pytest.mark.integration


def test_extractor_reresolves_only_one_active_instance(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, other = uuid4().hex, uuid4().hex
    provider = "OpenAI"
    with Session(owned_engine) as db:
        db.add_all([tenant(owner), tenant(other)])
        db.flush()
        active = register_model(db, tenant_id=owner, provider_name=provider, model_name="a@b", instance_name="east")
        simple = register_model(db, tenant_id=owner, provider_name=provider, model_name="simple", instance_name="east")
        foreign = register_model(db, tenant_id=other, provider_name=provider, model_name="a@b", instance_name="east")
        first, alias, foreign_id = active.id, simple.id, foreign.id
        db.commit()
    monkeypatch.setattr(llm, "db_connection", lambda: Session(owned_engine))
    monkeypatch.setattr(llm, "LLMBundle", lambda *a, **kw: SimpleNamespace())
    cfg = ExtractorParam()
    cfg.auto_keywords = 1
    cfg.llm_id = "a@b@east@OpenAI"
    node = Extractor(Pipeline({"components": {}}, tenant_id=owner), "Extractor:tenant", cfg)
    _, selection = node._load_chat_model()
    assert selection[:3] == (owner, first, "chat")
    with Session(owned_engine) as db:
        assert extractor_model_id(db, owner, "simple@openai") == alias
        assert extractor_model_id(db, owner, "simple@default@OpenAI") == alias
        second = register_model(db, tenant_id=owner, provider_name=provider, model_name="simple", instance_name="west")
        west = second.instance_id
        db.commit()
    with Session(owned_engine) as db:
        with pytest.raises(LookupError):
            extractor_model_id(db, owner, "simple@OpenAI")
        assert extractor_model_id(db, owner, "simple@east@OpenAI") == alias
        db.get(TenantModelInstance, west).status = "inactive"
        db.get(TenantModel, first).status = "inactive"
        db.commit()
    with pytest.raises(LookupError):
        node._load_chat_model()
    cfg.llm_id = "model:" + foreign_id
    with pytest.raises(LookupError):
        node._load_chat_model()
    with Session(owned_engine) as db:
        assert extractor_model_id(db, owner, "simple@OpenAI") == alias
        assert db.scalar(select(TenantModel.status).where(TenantModel.id == foreign_id)) == "active"
        assert db.get(TenantModel, first).status == "inactive"


@pytest.mark.usefixtures("owned_model_http")
async def test_extractor_instance_endpoint_and_revocation(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, key = uuid4().hex, uuid4().hex
    calls: list[tuple[str, str, bool]] = []
    messages: list[list[dict[str, str]]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body["model"], self.headers.get("Authorization") == f"Bearer {key}"))
            messages.append(body["messages"])
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "id": "owned",
                        "object": "chat.completion",
                        "model": body["model"],
                        "created": 1,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "orchard"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                    }
                ).encode()
            )

    with registered_provider(Provider, "authorized-extractor-model") as origin:
        with Session(owned_engine) as db:
            db.add(tenant(owner))
            db.flush()
            saved = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="local-extractor", api_key=key, base_url=origin + "/east/v1", instance_name="east")
            identifier, instance_id = saved.id, saved.instance_id
            db.commit()

        usage_engine = create_async_engine(owned_engine.url)
        event.listen(usage_engine.sync_engine, "before_cursor_execute", owned_engine._provider_reserve)
        monkeypatch.setattr(llm, "db_connection", lambda: Session(owned_engine))
        monkeypatch.setattr(tenant_llm_service, "db_connection", lambda: Session(owned_engine))
        monkeypatch.setattr(tenant_llm_service, "async_session_factory", async_sessionmaker(usage_engine, expire_on_commit=False))
        cfg = ExtractorParam()
        cfg.llm_id = "local-extractor@east@OpenAI"
        cfg.auto_keywords = 1
        graph = Pipeline({"components": {}}, tenant_id=owner)
        node = Extractor(graph, "Extractor:tenant", cfg)
        try:
            original = [{"text": "Fruit trees grow here"}]
            result = await node.invoke(chunks=original)
            assert "_ERROR" not in result
            assert result["chunks"][0]["important_kwd"] == ["orchard"]
            assert original == [{"text": "Fruit trees grow here"}]
            assert calls == [("/east/v1/chat/completions", "local-extractor", True)]
            with Session(owned_engine) as db:
                assert db.get(TenantModel, identifier).used_tokens == 3

            cfg.update({"auto_keywords": 0, "field_name": "summary", "sys_prompt": "short", "system_prompt": "saved", "prompts": [{"content": "read {chunks}"}]})
            cfg.check()
            result = await node.invoke(chunks=original, sys_prompt="run")
            assert result["chunks"][0]["summary"] == "orchard"
            assert messages[-1] == [{"role": "system", "content": "run"}, {"role": "user", "content": "read Fruit trees grow here"}]
            cfg.llm_id = "model:" + identifier
            await node._invoke(chunks=original)
            assert messages[-1] == [{"role": "system", "content": "saved"}, {"role": "user", "content": "read Fruit trees grow here"}]
            assert calls == [("/east/v1/chat/completions", "local-extractor", True)] * 3
            with Session(owned_engine) as db:
                assert db.get(TenantModel, identifier).used_tokens == 9
                db.get(TenantModelInstance, instance_id).status = "inactive"
                db.commit()
            with pytest.raises(LookupError):
                await node._invoke(chunks=original)
            assert len(calls) == 3
            with Session(owned_engine) as db:
                assert db.get(TenantModel, identifier).used_tokens == 9
                assert db.get(TenantModelInstance, instance_id).status == "inactive"
        finally:
            if node.chat_mdl is not None:
                await node.chat_mdl.aclose()
            graph._thread_pool.shutdown(wait=True)
            await usage_engine.dispose()


@pytest.mark.usefixtures("owned_model_http")
async def test_extractor_file_registry_match_and_model_cache(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Recheck the file and model before cache hits; use real SQL, object storage and Redis."""
    import copy

    from minio import Minio

    from api.db.db_models import File
    from common import resources, settings
    from common.bootstrap import ensure_initialized
    from common.config_utils import CONFIGS
    from core.flow.extractor import extractor_tag as tags
    from core.flow.tokenizer.tokenizer import Tokenizer, TokenizerParam
    from core.utils.encrypted_storage import EncryptedStorageWrapper
    from tests.support.resource_journal import ResourceJournal

    ensure_initialized()
    owner, other, source, folder, key = (uuid4().hex for _ in range(5))
    journal = ResourceJournal("extractor-file-cache")
    bucket = f"extractor-{uuid4().hex}"
    location = "examples.csv"
    original = b'"RAGFlow, the guide","RAG,ops.example"'
    cfg = CONFIGS["minio"]
    client = Minio(cfg["host"], access_key=cfg["user"], secret_key=cfg["password"], secure=str(cfg.get("secure", False)).lower() in {"true", "1", "yes"})
    journal.event("reserve-tag-source", bucket=bucket, folder=folder, source=source)
    assert not client.bucket_exists(bucket)
    storage = copy.copy(settings.STORAGE_IMPL)
    if isinstance(storage, EncryptedStorageWrapper):
        storage.storage_impl = copy.copy(storage.storage_impl)
        adapter = storage.storage_impl
    else:
        adapter = storage
    adapter.conn, adapter.bucket, adapter.prefix_path = client, bucket, None
    monkeypatch.setitem(resources._state, "storage", storage)
    monkeypatch.setattr(tags, "db_connection", lambda: Session(owned_engine))
    monkeypatch.setattr(llm, "db_connection", lambda: Session(owned_engine))
    monkeypatch.setattr(tenant_llm_service, "db_connection", lambda: Session(owned_engine))
    redis = tags.REDIS_CONN
    keys: set[str] = set()
    calls: list[str] = []

    def write_cache(name: str, value: str, ttl: int) -> bool:
        journal.event("reserve-tag-cache", key=name)
        assert not redis.REDIS.exists(name) and key not in name and owner not in name and "orchard" not in name
        keys.add(name)
        return bool(redis.set(name, value, ttl))

    monkeypatch.setattr(tags, "REDIS_CONN", SimpleNamespace(get=redis.get, set=write_cache))

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/chat/completions" and self.headers.get("Authorization") == f"Bearer {key}"
            calls.append(body["messages"][-1]["content"])
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "id": "owned",
                        "object": "chat.completion",
                        "created": 1,
                        "model": body["model"],
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"RAG":7,"unknown":10}'}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                    }
                ).encode()
            )

    usage_engine = create_async_engine(owned_engine.url)
    event.listen(usage_engine.sync_engine, "before_cursor_execute", owned_engine._provider_reserve)
    monkeypatch.setattr(tenant_llm_service, "async_session_factory", async_sessionmaker(usage_engine, expire_on_commit=False))
    graph = Pipeline({"components": {}}, tenant_id=owner, language="Dutch")
    graph.callback = lambda *args, **kwargs: None
    params = ExtractorParam()
    params.llm_id = "tag-predict@east@OpenAI"
    params.auto_tags = 2
    params.tag_file_id = source
    params.check()
    node = Extractor(graph, "Extractor:tags", params)
    rows = [{"content_with_weight": "RAGFlow, the guide", "text": "unrelated"}, {"text": "orchard"}]
    try:
        with registered_provider(Provider, "authorized-tag-model") as origin:
            with Session(owned_engine) as db:
                db.add_all([tenant(owner), tenant(other)])
                db.flush()
                model = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="tag-predict", api_key=key, base_url=origin + "/v1", instance_name="east")
                identifier, instance_id = model.id, model.instance_id
                db.add_all(
                    [
                        File(id=folder, parent_id=folder, tenant_id=owner, created_by=owner, name="files", type="folder", source_type=""),
                        File(id=source, parent_id=folder, tenant_id=owner, created_by=owner, name=location, location=location, type="doc", source_type="", size=len(original)),
                    ]
                )
                db.commit()
            client.make_bucket(bucket)
            storage.put(folder, location, original)
            assert storage.get_bytes(folder, location) == original
            index = tags.resolve_index(owner, source, "Dutch")
            assert index is not None and index is tags.resolve_index(owner, source, "Dutch")
            assert index is not tags.resolve_index(owner, source, "English") and tags.resolve_index(other, source, "Dutch") is None
            for _ in range(2):
                result = await node.invoke(chunks=rows)
                assert "_ERROR" not in result
                tagged = result["chunks"]
                assert tagged[0]["tag_feas"] == {"RAG": 1, "ops_example": 1}
                assert tagged[1]["tag_feas"] == {"RAG": 7}
                assert calls == ["orchard"] and len(keys) == 1
            config = TokenizerParam()
            config.search_method = ["full_text"]
            tokenized = await Tokenizer(graph, "Tokenizer:tags", config).invoke(chunks=tagged)
            assert tokenized["chunks"][0]["tag_feas"] == {"RAG": 1, "ops_example": 1}
            cache_key = next(iter(keys))
            assert json.loads(redis.REDIS.get(cache_key)) == {"RAG": 7} and 86340 <= redis.REDIS.ttl(cache_key) <= 86400
            with Session(owned_engine) as db:
                assert db.get(TenantModel, identifier).used_tokens == 3
                db.get(TenantModelInstance, instance_id).status = "inactive"
                db.commit()
            denied = await node.invoke(chunks=rows)
            assert denied["chunks"][1] == rows[1] and calls == ["orchard"]
            # The disabled explicit selection must not fall back to another
            # active instance. Only a missing selector uses the current default.
            with Session(owned_engine) as db:
                alternate = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="tag-predict", api_key=key, base_url=origin + "/v1", instance_name="west")
                alternate_id = alternate.id
                db.get(Tenant, owner).tenant_llm_id = alternate_id
                db.commit()
            assert (await node.invoke(chunks=rows))["chunks"][1] == rows[1]
            assert calls == ["orchard"]
            params.llm_id = ""
            for _ in range(2):
                assert (await node.invoke(chunks=rows))["chunks"][1]["tag_feas"] == {"RAG": 7}
            assert calls == ["orchard"] * 2 and len(keys) == 2
            with Session(owned_engine) as db:
                assert db.get(TenantModel, alternate_id).used_tokens == 3
                db.get(Tenant, owner).tenant_llm_id = identifier
                db.commit()
            assert (await node.invoke(chunks=rows))["chunks"][1] == rows[1]
            assert calls == ["orchard"] * 2
            params.llm_id = "tag-predict@east@OpenAI"
            replacement = b'"RAGFlow, the guide",replaced'
            storage.put(folder, location, replacement)
            with Session(owned_engine) as db:
                db.get(File, source).size = len(replacement)
                db.commit()
            assert (await node.invoke(chunks=rows))["chunks"][0]["tag_feas"] == {"replaced": 1}
            with Session(owned_engine) as db:
                db.get(File, source).tenant_id = other
                db.commit()
            assert (await node.invoke(chunks=rows))["chunks"] == rows
            with Session(owned_engine) as db:
                db.delete(db.get(File, source))
                db.commit()
            assert (await node.invoke(chunks=rows))["chunks"] == rows and calls == ["orchard"] * 2
            with Session(owned_engine) as db:
                assert db.get(File, source) is None and db.get(TenantModel, identifier).used_tokens == 3

            # Reuse the controlled provider and database for the fixed metadata
            # prompt. A retired registration cannot be revived by Redis.
            from core.flow.extractor import extractor

            monkeypatch.setattr(extractor, "REDIS_CONN", SimpleNamespace(get=redis.get, set=write_cache))
            params.auto_tags = 0
            params.llm_id = "model:" + alternate_id
            params.enable_metadata = 1
            params.metadata = [{"key": "RAG", "type": "number"}]
            params.check()
            for _ in range(2):
                result = await node.invoke(chunks=rows[1:])
                assert "_ERROR" not in result and result["chunks"][0]["metadata"] == {"RAG": 7}
            assert calls[:2] == ["orchard"] * 2 and len(calls) == 3
            (metadata_key,) = [name for name in keys if name.startswith("extractor:metadata:")]
            assert json.loads(redis.REDIS.get(metadata_key)) == {"RAG": 7}
            assert 86340 <= redis.REDIS.ttl(metadata_key) <= 86400
            with Session(owned_engine) as db:
                alternate = db.get(TenantModel, alternate_id)
                assert alternate.used_tokens == 6
                db.get(TenantModelInstance, alternate.instance_id).status = "inactive"
                db.commit()
            with pytest.raises(LookupError):
                await node._invoke(chunks=rows[1:])
            assert len(calls) == 3
            with Session(owned_engine) as db:
                assert db.get(TenantModel, alternate_id).used_tokens == 6
    finally:
        if node.chat_mdl is not None:
            await node.chat_mdl.aclose()
        graph._thread_pool.shutdown(wait=True)
        await usage_engine.dispose()
        if keys:
            redis.REDIS.delete(*keys)
            assert not any(redis.REDIS.exists(name) for name in keys)
        if client.bucket_exists(bucket):
            for item in client.list_objects(bucket, recursive=True):
                client.remove_object(bucket, item.object_name)
            client.remove_bucket(bucket)
        assert not client.bucket_exists(bucket)
        journal.event("tag-cache-and-storage-absent", bucket=bucket, keys=len(keys))
