"""Exercise the name-based default model compatibility boundary."""

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import Tenant
from tests.integration.test_provider_instances import create
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine


def test_default_instance_fallback(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils.api_utils import async_current_user

    client, owner, engine, _ = http
    create(client, "first")
    url = "/api/v1/models/default"
    selection = {"model_type": "chat", "model_provider": "OpenAI", "model_instance": "default", "model_name": "catalog-chat"}
    path = "/api/v1/providers/OpenAI/instances/"
    model_id = client.get(path + "first/models").json()["data"]["items"][0]["id"]

    def readback(expected: str | None) -> None:
        with Session(engine) as db:
            tenant = db.get(Tenant, owner)
            assert tenant is not None
            assert tenant.tenant_llm_id == expected and (tenant.llm_id or None) == expected

    with monkeypatch.context() as patch:
        patch.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=uuid4().hex))
        assert client.patch(url, json=selection).status_code == 404
    assert client.patch(url, json={**selection, "model_id": model_id}).status_code == 404
    assert client.patch(url, json={**selection, "model_instance": "unknown"}).status_code == 404
    assert client.patch(url, json={**selection, "model_name": "missing"}).status_code == 404
    assert client.patch(url, json={**selection, "model_type": "embedding"}).status_code == 400
    readback(None)
    assert client.patch(url, json=selection).status_code == 200
    readback(model_id)
    assert client.get(path + "default").status_code == 404
    assert client.patch(url, json={"model_type": "chat"}).status_code == 200
    create(client, "second", models=[])
    assert client.patch(url, json=selection).status_code == 404
    readback(None)
    assert client.put(path + "second", json={"status": "inactive"}).status_code == 200
    assert client.patch(url, json=selection).status_code == 200
    readback(model_id)
    assert client.patch(url, json={"model_type": "chat"}).status_code == 200
    create(client, "default")
    exact_id = client.get(path + "default/models").json()["data"]["items"][0]["id"]
    assert client.put(path + "default", json={"status": "inactive"}).status_code == 200
    assert client.patch(url, json=selection).status_code == 400
    readback(None)
    assert client.put(path + "default", json={"status": "active"}).status_code == 200
    assert client.patch(url, json=selection).status_code == 200
    readback(exact_id)
