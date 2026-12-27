"""AIMLAPI inventory → selected verification → SQL reload → real SDK requests."""

import asyncio
import json
from http.server import BaseHTTPRequestHandler
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.joint_services.tenant_model_service import get_model_config_by_id
from api.db.services import provider_verification
from api.db.services.tenant_llm_service import TenantLLMService
from common import settings
from common.app_config import get_factory_llm_infos
from core.llm import ChatModel, CvModel
from tests.support.provider_instances import REAL_VERIFY_MODEL, registered_provider
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine

pytestmark = pytest.mark.integration


def test_aimlapi_selected_models_are_tenant_bound_across_pages(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    provider = "aimlapi.com"
    api = "/api/v1/providers/" + provider
    discovery = api + "/models/discovery"
    chat = "openai/gpt-4o"
    embed = "zz-vendor/dense"
    rows = [
        {"id": chat, "type": "openai/chat-completions", "info": {"contextLength": 12000}},
        {"id": chat, "type": "openai/responses/submit"},
        {"id": chat, "type": "anthropic/messages"},
        {"id": "zz-vendor/speech", "type": "internal/text-to-speech"},
        *({"id": f"vendor/{idx:03d}", "type": "openai/chat-completions"} for idx in range(105)),
        {"id": embed, "type": "openai/embeddings", "info": {"contextLength": 9000}},
    ]
    requests: list[tuple[str, str, bool]] = []
    denied = False

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def reply(self, value: dict[str, Any]) -> None:
            self.send_response(401 if denied else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "private fixture-token"} if denied else value).encode())

        def do_GET(self) -> None:
            assert self.headers.get("X-AIMLAPI-Source") == "agent/team"
            assert self.headers.get("X-AIMLAPI-Partner-ID") == "fixture-partner"
            requests.append((self.path, "", self.headers.get("Authorization") == "Bearer fixture-token"))
            self.reply({"data": rows})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name = body["model"]
            assert self.headers.get("X-AIMLAPI-Source") == "agent/team"
            assert self.headers.get("X-AIMLAPI-Partner-ID") == "fixture-partner"
            requests.append((self.path, name, self.headers.get("Authorization") == "Bearer fixture-token"))
            if self.path.endswith("/embeddings"):
                vectors = [{"index": i, "object": "embedding", "embedding": [float(i), 2.0]} for i in reversed(range(len(body["input"])))]
                self.reply({"object": "list", "data": vectors, "model": name, "usage": {"prompt_tokens": 2, "total_tokens": 2}})
            else:
                self.reply(
                    {
                        "id": "chat-owned",
                        "object": "chat.completion",
                        "created": 1,
                        "model": name,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "confirmed"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
                    }
                )

    with registered_provider(Supplier, "aimlapi-model-inventory") as target:
        url = target + "/app/v1"
        monkeypatch.setenv("AIMLAPI_API_URL", url)
        monkeypatch.setenv("AIMLAPI_SOURCE", "agent/team")
        monkeypatch.setenv("AIMLAPI_PARTNER_ID", "fixture-partner")
        payload = {"api_key": "fixture-token", "base_url": url}
        assert client.post(discovery, json={**payload, "api_key": ""}).status_code >= 400
        assert requests == []
        pages = [client.post(discovery, params={"page": number, "page_size": 100}, json=payload) for number in (1, 2)]
        assert all(response.status_code == 200 and response.headers["cache-control"] == "no-store" and "fixture-token" not in response.text for response in pages)
        contents = [r.json()["data"] for r in pages]
        assert [len(page["items"]) for page in contents] == [100, 15]
        selected = []
        for page, name in zip(contents, (chat, embed), strict=True):
            assert page["total"] == 115
            item = next(row for row in page["items"] if row["model_name"] == name)
            assert item["source"] == "remote"
            selected.append({k: item[k] for k in ("model_name", "model_types", "max_tokens", "is_tools")})
        assert selected[0]["model_types"] == ["chat", "image2text"] and selected[0]["max_tokens"] == 128000 and selected[0]["is_tools"] is True
        assert selected[1]["model_types"] == ["embedding"] and selected[1]["max_tokens"] == 9000
        assert requests == [("/app/v1/models", "", True)] * 2
        candidate = {**payload, "model_ids": [], "custom_models": selected}
        assert client.post(api + "/connection", json={**candidate, "custom_models": []}).status_code == 400
        assert len(requests) == 2
        probe = client.post(api + "/connection", json=candidate)
        assert probe.status_code == 200 and probe.json()["data"]["verified"]
        checked = [("/app/v1/chat/completions", chat, True), ("/app/v1/embeddings", embed, True)]
        assert sorted(requests[2:]) == checked
        created = client.post(api + "/instances", json={**candidate, "instance_name": "team"})
        assert created.status_code == 200 and "fixture-token" not in created.text
        assert sorted(requests[4:]) == checked
        with Session(engine) as db:
            records = db.scalars(select(TenantModel).order_by(TenantModel.model_name)).all()
            assert [row.model_name for row in records] == [chat, embed]
            assert all(row.extra["verify"] == "success" for row in records)
            assert records[0].extra["is_tools"] is True
            instance = db.scalars(select(TenantModelInstance)).one()
            assert instance.api_key == payload["api_key"] and instance.base_url == url
            assert db.get(TenantModelProvider, instance.provider_id).tenant_id == owner
            with pytest.raises(LookupError):
                get_model_config_by_id(db, records[1].id, tenant_id=uuid4().hex, model_type="embedding")
            config = get_model_config_by_id(db, records[1].id, tenant_id=owner, model_type="embedding")
            embedding = TenantLLMService.model_instance(db, owner, config)
            try:
                vectors, tokens = embedding.encode(["one", "two"])
                assert vectors.tolist() == [[0.0, 2.0], [1.0, 2.0]] and tokens == 2
            finally:
                embedding.client.close()
            assert len(requests) == 7 and requests[-1] == checked[1]

        async def verify_clients() -> None:
            for registry in (ChatModel, CvModel):
                driver = registry[provider]("fixture-token", chat, base_url=url)
                try:
                    response = await driver.async_client.chat.completions.create(model=chat, messages=[{"role": "user", "content": "test"}])
                    assert response.choices[0].message.content == "confirmed"
                    if registry is CvModel:
                        response = driver.client.chat.completions.create(model=chat, messages=[{"role": "user", "content": "test"}])
                        assert response.choices[0].message.content == "confirmed"
                finally:
                    driver.client.close()
                    await driver.async_client.close()

        asyncio.run(verify_clients())
        assert requests[7:] == [checked[0]] * 3
        denied = True
        failure = client.post(discovery, json=payload)
        assert failure.status_code == 502 and "fixture-token" not in failure.text and "private" not in failure.text
        blocked = client.post(api + "/instances", json={**candidate, "instance_name": "blocked"})
        assert blocked.status_code == 400 and "fixture-token" not in blocked.text
        with Session(engine) as db:
            assert db.scalars(select(TenantModelInstance)).one().instance_name == "team"
            assert len(db.scalars(select(TenantModel)).all()) == 2
