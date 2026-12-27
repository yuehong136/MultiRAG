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
from api.db.db_models import TenantModel, TenantModelInstance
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


async def test_extractor_instance_endpoint_and_revocation(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, key = uuid4().hex, uuid4().hex
    calls: list[tuple[str, str, bool]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body["model"], self.headers.get("Authorization") == f"Bearer {key}"))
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
                db.get(TenantModelInstance, instance_id).status = "inactive"
                db.commit()
            with pytest.raises(LookupError):
                await node._invoke(chunks=original)
            assert len(calls) == 1
            with Session(owned_engine) as db:
                assert db.get(TenantModel, identifier).used_tokens == 3
                assert db.get(TenantModelInstance, instance_id).status == "inactive"
        finally:
            if node.chat_mdl is not None:
                await node.chat_mdl.aclose()
            graph._thread_pool.shutdown(wait=True)
            await usage_engine.dispose()
