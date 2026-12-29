"""Owned provider catalog and registration contract tests."""

from typing import Any

import pytest
from sqlalchemy.orm import Session

from common import settings
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.registered_model import register_model

pytestmark = pytest.mark.integration


def test_unknown_provider_uses_default_rank_before_paging(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(
        settings,
        "FACTORY_LLM_INFOS",
        [{"name": name, "rank": rank, "llm": []} for name, rank in (("First", 900), ("Equal", 500), ("Low", 100), ("AZero", 0))],
    )
    with Session(engine) as db, db.begin():
        for provider in ("Unknown", "Low", "Equal", "First", "AZero"):
            register_model(db, tenant_id=owner, provider_name=provider, model_name="custom")
        register_model(db, tenant_id=owner, provider_name="Unknown", instance_name="another", model_name="custom")
    pages = []
    for page in range(1, 4):
        response = client.get("/api/v1/models", params={"page": page, "page_size": 2, "model_type": "chat"})
        assert response.status_code == 200
        items = response.json()["data"]["items"]
        assert len(items) == 2
        pages.extend((item["provider_name"], item["instance_name"]) for item in items)
    assert pages == [("First", "fixture"), ("Equal", "fixture"), ("Unknown", "another"), ("Unknown", "fixture"), ("Low", "fixture"), ("AZero", "fixture")]
    assert client.get("/api/v1/models", params={"model_type": "embedding"}).json()["data"]["items"] == []
