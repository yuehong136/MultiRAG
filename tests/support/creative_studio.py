"""Studio tests use real HTTP, PostgreSQL, a private file bucket and web identities."""

import time
from typing import Any
from uuid import uuid4

import pytest
import requests
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from api.db import db_models
from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import tenant_llm_service
from common import resources
from common.app_config import CreativeStudioConfig, get_app_config

ROOT = "/creative/projects"


def key() -> str:
    return uuid4().hex


class Workbench:
    def __init__(self, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
        self.env = env
        allowed = frozenset([env["ids"]["owner"], env["ids"]["other"]])
        monkeypatch.setattr(get_app_config(), "creative_studio", CreativeStudioConfig(enabled=allowed, planner=allowed))
        sessions = async_sessionmaker(env["async_engine"], expire_on_commit=False)
        monkeypatch.setattr(db_models, "async_session_factory", sessions)
        # Usage accounting imports its own factory binding. Keep both on this HTTP test database.
        monkeypatch.setattr(tenant_llm_service, "async_session_factory", sessions)
        monkeypatch.setattr(resources, "media_storage", lambda: env["storage"])

    def request(self, method: str, path: str, expected: int = 200, actor: str = "owner", **opts: Any) -> requests.Response:
        headers = {"Authorization": "Bearer " + self.env["tokens"][actor], **opts.pop("headers", {})}
        response = requests.request(method, self.env["base"] + "/api/v1" + path, headers=headers, timeout=40, **opts)
        assert response.status_code == expected, (response.status_code, response.text[:180])
        if expected < 400:
            assert "no-store" in response.headers["cache-control"]
        return response

    def data(self, method: str, path: str, expected: int = 200, **opts: Any) -> dict[str, Any]:
        result: dict[str, Any] = self.request(method, path, expected, **opts).json()["data"]
        return result

    def start(self) -> str:
        return ROOT + "/" + self.data("POST", ROOT, 201, json={"title": "A cut"}, headers={"Idempotency-Key": key()})["id"]

    def save(self, path: str, rev: dict[str, Any], label: str = "v2") -> dict[str, Any]:
        base = path + "/branches/" + rev["branch_id"]
        body = {"label": label, "document": rev["document"]}
        headers = {"If-Match": '"' + rev["id"] + '"'}
        plan = self.data("POST", base + "/preview", json=body, headers=headers)
        return self.data("POST", base + "/commits", 201, headers={**headers, "Idempotency-Key": key()}, json={**body, "proof": plan["proof"]})


def registered(s: Workbench, patch: pytest.MonkeyPatch) -> str:
    provider, instance, model = key(), key(), key()
    patch.setattr(tenant_llm_service, "async_session_factory", async_sessionmaker(s.env["async_engine"], expire_on_commit=False))
    with Session(s.env["engine"]) as db:
        db.add(TenantModelProvider(id=provider, tenant_id=s.env["ids"]["owner"], provider_name="OpenAI"))
        db.flush()
        db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="test", api_key="test-only-secret", base_url="https://example.invalid/v1"))
        db.flush()
        db.add(TenantModel(id=model, provider_id=provider, instance_id=instance, model_name="gpt-5.4-mini", model_type=MODEL_TYPE_BITS["chat"]))
        db.commit()
    return model


def wait(s: Workbench, path: str) -> dict[str, Any]:
    for _ in range(100):
        job = s.data("GET", path)
        if job["state"] not in ["queued", "running"]:
            return job
        time.sleep(0.1)
    pytest.fail("no receipt")
