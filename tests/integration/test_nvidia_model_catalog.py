"""A NIM inventory belongs to its connection and is never a write command."""

import json
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from api.db.db_models import Tenant, TenantModel, TenantModelInstance, TenantModelProvider
from api.utils.api_utils import async_current_user
from common import settings
from common.app_config import get_factory_llm_infos
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import registered_provider

pytestmark = pytest.mark.integration


def test_authorized_nvidia_catalog_and_explicit_import(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    known = "meta/llama-3.1-8b-instruct"
    added = "private/nim-embed"
    rows = [{"id": known}, {"id": added}, {"id": " " + added + " "}]
    mode = "valid"
    requests = []

    class Vendor(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            assert self.headers["Authorization"] == "Bearer nim-test-credential"
            requests.append(self.path)
            if mode == "rotate":
                with engine.begin() as db:
                    db.execute(update(TenantModelInstance).where(TenantModelInstance.id == instance).values(api_key="rotated"))
            self.send_response(401 if mode == "deny" else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": rows if mode != "empty" else []} if mode != "deny" else {"error": "nim-test-credential declined"}).encode())

    def snapshot() -> list[Any]:
        with Session(engine) as db:
            return [db.execute(select(model.__table__).order_by(model.id)).all() for model in (Tenant, TenantModelProvider, TenantModelInstance, TenantModel)]

    with registered_provider(Vendor, "nvidia-nim-inventory") as base:
        root = "/api/v1/providers/NVIDIA"
        credentials = {"api_key": "nim-test-credential", "base_url": base + "/nim/v1"}
        draft = client.post(root + "/models/discovery", json=credentials)
        assert draft.status_code == 200 and "nim-test-credential" not in draft.text
        assert [row["model_name"] for row in draft.json()["data"]["items"]] == [known, added]
        saved = client.post(root + "/instances", json={**credentials, "instance_name": "private", "model_ids": ["deepseek-ai/deepseek-v4-flash"]})
        assert saved.status_code == 200 and "nim-test-credential" not in saved.text
        instance = saved.json()["data"]["id"]
        path = root + "/instances/" + instance
        url = path + "/model-catalog"
        with engine.begin() as tx:
            tx.execute(update(TenantModel).where(TenantModel.instance_id == instance).values(status="inactive"))
        before = snapshot()
        assert len(before[-1]) == 1
        initial = len(requests)
        preset = client.get(url).json()["data"]
        assert preset["supports_remote"] is True and len(preset["items"]) == 51
        assert client.post(url, json={"base_url": "https://other.invalid"}).status_code == 422
        with monkeypatch.context() as override:
            override.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=uuid4().hex))
            assert client.post(url, json={}).status_code == 404
        assert len(requests) == initial
        result = client.post(url, json={})
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        catalog = result.json()["data"]
        assert [(item["model_name"], item["model_types"], item["max_tokens"]) for item in catalog["items"]] == [(known, ["chat"], 131072), (added, ["embedding"], 8192)]
        model = {"model_name": added, "model_types": ["embedding"], "max_tokens": 8192}
        selection = {"remote": True, "version": catalog["version"], "models": [model]}
        for mode in ("empty", "deny"):
            failed = client.post(url, json={})
            assert failed.status_code == 502 and "nim-test-credential" not in failed.text
        mode = "valid"
        rows.append({"id": "external/change"})
        assert client.post(path + "/model-imports", json=selection).status_code == 409
        rows.pop()
        assert client.post(path + "/model-imports", json={**selection, "models": [model, {**model, "model_name": "wrong/id"}]}).status_code == 400
        assert snapshot() == before
        assert client.post(path + "/model-imports", json=selection).status_code == 200
        assert client.post(path + "/model-imports", json=selection).json()["data"]["skipped"] == [added]
        with Session(engine) as db:
            rows_in_db = db.scalars(select(TenantModel).where(TenantModel.instance_id == instance).order_by(TenantModel.model_name))
            observed = [(model.model_name, model.status, model.model_types) for model in rows_in_db]
            assert observed == [("deepseek-ai/deepseek-v4-flash", "inactive", ["chat"]), (added, "active", ["embedding"])]
        mode = "rotate"
        assert client.post(url, json={}).status_code == 409
        assert requests == ["/nim/v1/models"] * len(requests)
        with Session(engine) as db:
            assert db.get(TenantModelInstance, instance).api_key == "rotated"
            assert db.get(Tenant, owner) is not None
