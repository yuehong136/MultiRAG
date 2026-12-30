"""Resolve a saved OpenRouter embedding from a second SQL transaction."""

import json
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import Tenant, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.joint_services.tenant_model_service import get_model_config_by_id
from api.db.services.tenant_llm_service import TenantLLMService
from api.utils.api_utils import async_current_user
from common import model_http, settings
from common.app_config import get_factory_llm_infos
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import registered_provider, use_owned_provider_probe
from tests.support.resource_journal import ResourceJournal

pytestmark = pytest.mark.integration


def test_openrouter_discovery_probe_save_and_query(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("openrouter-embedding"))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,openrouter.ai")
    paths: list[str] = []
    reject = True
    model = "vendor/encoder"

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def reply(self, payload: dict[str, Any], status: int = 200) -> None:
            assert self.headers["Authorization"] == "Bearer controlled-key"
            paths.append(self.path)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            assert self.path == "/api/v1/models?output_modalities=all"
            self.reply({"data": [{"id": model, "architecture": {"input_modalities": ["text"], "output_modalities": ["embeddings"]}, "context_length": 8192}]})

        def do_POST(self) -> None:
            assert self.path == "/api/v1/embeddings"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request["model"] == model and request["encoding_format"] == "float" and request["drop_params"] is True
            assert request["provider"] == {"order": ["primary", "secondary"], "allow_fallbacks": False}
            if reject:
                self.reply({"error": {"message": "private supplier failure"}}, 401)
                return
            batch = request["input"]
            vectors = [{"index": i, "object": "embedding", "embedding": [float(len(text)), 1.0]} for i, text in reversed(list(enumerate(batch)))]
            self.reply({"object": "list", "model": model, "data": vectors, "usage": {"total_tokens": len(batch), "prompt_tokens": len(batch)}})

    with registered_provider(Supplier, "owned-openrouter") as origin:
        address = urlsplit(origin)
        # Match the official URL before DNS pinning, then exercise the guarded transport on the owned listener.
        discovery, inference = model_http.AsyncModelTransport.handle_async_request, model_http.SDKTransport.handle_request

        async def route_discovery(transport: model_http.AsyncModelTransport, request: httpx.Request) -> httpx.Response:
            assert str(request.url) == "https://openrouter.ai/api/v1/models?output_modalities=all"
            request.url = request.url.copy_with(scheme="http", host=address.hostname, port=address.port)
            return await discovery(transport, request)

        def route_inference(transport: model_http.SDKTransport, request: httpx2.Request) -> httpx2.Response:
            assert str(request.url) == "https://openrouter.ai/api/v1/embeddings"
            request.url = request.url.copy_with(scheme="http", host=address.hostname, port=address.port)
            return inference(transport, request)

        monkeypatch.setattr(model_http.AsyncModelTransport, "handle_async_request", route_discovery)
        monkeypatch.setattr(model_http.SDKTransport, "handle_request", route_inference)
        base = "/api/v1/providers/OpenRouter"
        key = json.dumps({"api_key": "controlled-key", "provider_order": "primary, secondary"})
        connection = {"api_key": key, "base_url": "https://openrouter.ai/api/v1", "region": ""}
        override = client.app.dependency_overrides.pop(async_current_user)
        try:
            assert client.post(base + "/models/discovery", json=connection).status_code == 401 and paths == []
        finally:
            client.app.dependency_overrides[async_current_user] = override
        inventory = client.post(base + "/models/discovery", json=connection)
        assert inventory.status_code == 200 and "controlled-key" not in inventory.text
        (row,) = inventory.json()["data"]["items"]
        assert row["model_name"] == model and row["model_types"] == ["embedding"] and row["max_tokens"] == 8192 and row["is_tools"] is False
        candidate = {**connection, "model_ids": [], "custom_model": {k: row[k] for k in ("model_name", "model_types", "max_tokens", "is_tools")}}
        failed = client.post(base + "/instances", json={**candidate, "instance_name": "rejected"})
        assert failed.status_code == 400 and "private supplier" not in failed.text and "controlled-key" not in failed.text
        reject = False
        verified = client.post(base + "/connection", json=candidate)
        assert verified.status_code == 200 and verified.json()["data"]["verified"]
        with Session(engine) as reader:
            for table in (TenantModelProvider, TenantModelInstance, TenantModel):
                assert reader.scalars(select(table)).first() is None
        saved = client.post(base + "/instances", json={**candidate, "instance_name": "vectors"})
        assert saved.status_code == 200 and saved.json()["data"]["has_api_key"] and "controlled-key" not in saved.text
        choice = {"model_type": "embedding", "model_provider": "OpenRouter", "model_instance": "vectors", "model_name": model}
        defaults = "/api/v1/models/default"
        assert client.patch(defaults, json=choice).status_code == 200
        with Session(engine) as reader:
            identifier = reader.scalars(select(TenantModel.id)).one()
            assert reader.get(Tenant, owner).tenant_embd_id == identifier
            assert json.loads(reader.scalars(select(TenantModelInstance.api_key)).one()) == json.loads(key)
            with pytest.raises(LookupError):
                get_model_config_by_id(reader, identifier, tenant_id=uuid4().hex, model_type="embedding")
            config = get_model_config_by_id(reader, identifier, tenant_id=owner, model_type="embedding")
            adapter = TenantLLMService.model_instance(reader, owner, config)
        try:
            assert {**choice, "model_id": identifier, "enable": True} in client.get(defaults).json()["data"]["models"]
            vectors, used = adapter.encode(["abcd", "b"])
            assert vectors.tolist() == [[4.0, 1.0], [1.0, 1.0]] and used == 2
            vector, used = adapter.encode_queries("query")
            assert vector.tolist() == [5.0, 1.0] and used == 1
        finally:
            adapter.client.close()
        assert paths == ["/api/v1/models?output_modalities=all"] + ["/api/v1/embeddings"] * 5
