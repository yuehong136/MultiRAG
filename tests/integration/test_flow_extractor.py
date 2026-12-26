"""Ingestion resolves saved extractor names against active tenant registrations."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from agent.component import llm
from api.db.db_models import TenantModel, TenantModelInstance
from api.db.services.provider_model_resolution import extractor_model_id
from core.flow.extractor.extractor import Extractor, ExtractorParam
from core.flow.pipeline import Pipeline
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import tenant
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
