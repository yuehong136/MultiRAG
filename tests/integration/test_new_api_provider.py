"""New API registrations and inference over an owned HTTP gateway."""

import json
from http.server import BaseHTTPRequestHandler
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import TenantModel, TenantModelInstance
from api.db.joint_services.tenant_model_service import get_model_config_by_id
from api.db.services.tenant_llm_service import TenantLLMService
from common import settings
from common.app_config import get_factory_llm_infos
from tests.integration.test_provider_instances import registered_provider
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import use_owned_provider_probe
from tests.support.resource_journal import ResourceJournal

TYPES = {"gateway-chat": ["chat"], "gateway-vision": ["chat", "image2text"], "gateway-embed": ["embedding"], "gateway-rerank": ["rerank"], "gateway-whisper": ["speech2text"], "gateway-tts": ["tts"]}


def gateway(calls: list[tuple[str, bool, str]], key: str) -> type[BaseHTTPRequestHandler]:
    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def reply(self, body: dict[str, Any] | bytes, name: str = "") -> None:
            calls.append((self.path, self.headers.get("Authorization") == "Bearer " + key, name))
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg" if isinstance(body, bytes) else "application/json")
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def do_GET(self) -> None:
            self.reply({"data": [{"id": name, "max_tokens": 2048} for name in TYPES]})

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/audio/transcriptions"):
                self.reply({"text": "spoken"}, "gateway-whisper" if b"gateway-whisper\r\n" in raw else "wrong")
                return
            payload = json.loads(raw)
            name = payload["model"]
            if self.path.endswith("/audio/speech"):
                self.reply(b"audio", name)
            elif self.path.endswith("/embeddings"):
                self.reply({"data": [{"index": 0, "embedding": [0.1, 0.9]}], "usage": {"total_tokens": 3}}, name)
            elif self.path.endswith("/rerank"):
                self.reply({"results": [{"index": i, "relevance_score": (i + 1) / 10} for i in reversed(range(payload["top_n"]))]}, name)
            elif self.path.endswith("/chat/completions"):
                self.reply(
                    {
                        "id": "test",
                        "object": "chat.completion",
                        "created": 1,
                        "model": name,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                        "usage": {"total_tokens": 7},
                    },
                    name,
                )
            else:
                self.send_error(404)

    return Supplier


@pytest.mark.asyncio
async def test_new_api_discovery_six_probes_and_saved_routes(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("new-api-six-probes"))
    calls: list[tuple[str, bool, str]] = []
    key = "owned-new-api-key"
    with registered_provider(gateway(calls, key), "new-api-protocols") as origin:
        url = "/api/v1/providers/New%20API"
        body = {"base_url": origin + "/proxy/v1/", "api_key": json.dumps({"api_key": key, "is_tools": True})}
        for data in ({**body, "api_key": ""}, {**body, "base_url": ""}, {**body, "api_key": '{"api_key":1}'}, {**body, "base_url": "http://user:pass@host.invalid"}):
            assert client.post(url + "/models/discovery", json=data).status_code == 400
        assert not calls
        discovered = client.post(url + "/models/discovery", json=body)
        assert discovered.status_code == 200 and key not in discovered.text
        assert {row["model_name"]: row["model_types"] for row in discovered.json()["data"]["items"]} == TYPES
        registrations = []
        for name, kinds in TYPES.items():
            entry = {"model_name": name + "___New API", "model_types": [kinds[-1]], "max_tokens": 2048}
            registrations.append(entry)
            response = client.post(url + "/connection", json={**body, "custom_model": entry})
            assert response.status_code == 200 and response.json()["data"]["verified"], (name, response.text)
        assert len(calls) == 7
        assert [name for _, _, name in calls[1:]] == list(TYPES)
        assert all(authorized and path.startswith("/proxy/v1/") for path, authorized, _ in calls)
        bad = {**registrations[0], "model_types": ["ocr"]}
        assert client.post(url + "/instances", json={**body, "custom_models": [registrations[1], bad], "instance_name": "bad"}).status_code == 400
        assert len(calls) == 7
        created = client.post(url + "/instances", json={**body, "custom_models": registrations, "instance_name": "one"})
        assert created.status_code == 200 and key not in created.text
        iid = created.json()["data"]["id"]
        assert client.put(url + "/instances/" + iid, json={"base_url": ""}).status_code == 400
        with Session(engine) as reader:
            saved = reader.get(TenantModelInstance, iid)
            assert saved and saved.base_url == body["base_url"] and saved.api_key == body["api_key"]
            models = {model.model_name: model.id for model in reader.scalars(select(TenantModel).where(TenantModel.instance_id == iid))}
            assert len(models) == 6
            config = get_model_config_by_id(reader, models["gateway-chat___New API"], tenant_id=owner, model_type="chat")
            chat = TenantLLMService.model_instance(reader, owner, config)
            rerank_config = get_model_config_by_id(reader, models["gateway-rerank___New API"], tenant_id=owner, model_type="rerank")
            rerank = TenantLLMService.model_instance(reader, owner, rerank_config)
        try:
            assert await chat.async_chat("", [{"role": "user", "content": "OK"}]) == ("OK", 7)
            scores, _ = rerank.similarity("q", ["one", "two"])
            assert list(scores) == [0.1, 0.2]
        finally:
            await chat.async_client.close()
            chat.client.close()
        assert calls[-2:] == [("/proxy/v1/chat/completions", True, "gateway-chat"), ("/proxy/v1/rerank", True, "gateway-rerank")]
