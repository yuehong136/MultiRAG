"""Real HTTP/SQL proof for raw and structured Volc instance credentials."""

import asyncio
import hashlib
import json
import socket
import threading
from collections.abc import Iterator
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from api.db.db_models import TenantModel, TenantModelInstance
from api.db.joint_services.tenant_model_service import get_model_config_by_id
from api.db.model_contract import parse_model_id
from api.db.services import provider_verification
from api.db.services.llm_service import LLMBundle
from common import settings
from common.config_utils import CONFIGS
from tests.support.provider_instances import REAL_VERIFY_MODEL
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.resource_journal import ResourceJournal

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def register_postgresql_endpoint() -> None:
    config = CONFIGS["postgresql"]
    ResourceJournal("volc-postgresql-input").event(
        "borrow-postgresql", endpoint={key: config[key] for key in ("host", "port", "user", "dbname")}, config_sha256=hashlib.sha256(Path("configs/service_conf.yaml").read_bytes()).hexdigest()
    )


@pytest.fixture
def provider_http() -> Iterator[tuple[str, list[tuple[str, str, str]]]]:
    journal = ResourceJournal("volc-http")
    seen: list[tuple[str, str, str]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers["Authorization"], payload["model"]))
            if payload.get("stream") and payload["model"] == "count-chat":
                if payload.get("stream_options", {}).get("include_usage") is not True:
                    self.send_error(400)
                    return
                base = {"model": "count-chat", "object": "chat.completion.chunk", "id": "usage", "created": 1}
                chunks = [
                    {"choices": [{"index": 0, "delta": {"content": "paid answer"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}},
                    {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}},
                ]
                stream = "".join("data: " + json.dumps({**base, **entry}) + "\n\n" for entry in chunks)
                body = (stream + "data: [DONE]\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.endswith("/embeddings/multimodal"):
                data = {"data": {"embedding": [0.25, 0.75]}, "usage": {"total_tokens": 7 if payload["model"] == "count-embedding" else 0}}
            else:
                data = {
                    "id": "fixture",
                    "object": "chat.completion",
                    "created": 1,
                    "model": payload["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "fixture OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                }
            content = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    address = ("127.0.0.1", 30000 + int(uuid4().hex[:4], 16) % 20000)
    journal.event("reserve-listener", address=list(address))
    with ExitStack() as cleanup:
        server = ThreadingHTTPServer(address, Provider, bind_and_activate=False)
        cleanup.callback(server.server_close)
        server.server_bind()
        server.server_activate()
        thread = threading.Thread(target=server.serve_forever, name="volc-fixture")
        thread.start()
        cleanup.callback(thread.join, 5)
        cleanup.callback(server.shutdown)
        yield f"http://127.0.0.1:{address[1]}/custom/v3", seen
    with socket.socket() as reader:
        assert reader.connect_ex(address) != 0
    assert not thread.is_alive()
    journal.event("listener-cleaned", address=list(address), absent=True, thread_stopped=True)


@pytest.mark.parametrize("capability", ["chat", "image2text", "embedding"])
def test_verify_atomic_create_and_registered_bundle_share_key_semantics(http: tuple[Any, ...], provider_http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, capability: str) -> None:
    client, owner, engine, _module = http
    base, seen = provider_http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "VolcEngine", "llm": []}])
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    cases = (
        ("raw", "fixture-raw-ark", "display-model"),
        ("envelope", json.dumps({"ark_api_key": "fixture-envelope-ark", "endpoint_id": "ep-instance"}), "ep-instance"),
        ("canonical", json.dumps({"api_key": "fixture-canonical-ark", "endpoint_id": "ep-canonical"}), "ep-canonical"),
    )
    for index, (name, key, expected) in enumerate(cases):
        if capability == "embedding":
            expected = "display-model"
        candidate = {"api_key": key, "base_url": base, "region": "cn-beijing", "model_ids": [], "custom_model": {"model_name": "display-model", "model_types": [capability], "max_tokens": 0}}
        before = len(seen)
        response = client.post("/api/v1/providers/VolcEngine/connection", json=candidate)
        assert response.status_code == 200 and response.json()["data"]["verified"] is True, response.text
        with Session(engine) as reader:
            assert reader.scalar(select(func.count()).select_from(TenantModelInstance)) == index
        response = client.post("/api/v1/providers/VolcEngine/instances", json={**candidate, "instance_name": name})
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        assert response.json()["data"]["has_api_key"] is True and "ark" not in response.text
        model = client.get(f"/api/v1/providers/VolcEngine/instances/{name}/models").json()["data"]["items"][0]
        identifier = model["id"]
        assert parse_model_id(identifier) == identifier and model["max_tokens"] == 0
        assert client.patch("/api/v1/models/default", json={"model_type": capability, "model_id": identifier}).status_code == 200
        edited_base = base + "/edited"
        patched = client.put(f"/api/v1/providers/VolcEngine/instances/{name}", json={"api_key": "", "base_url": edited_base})
        assert patched.status_code == 200 and patched.json()["data"]["has_api_key"] is True
        assert client.get(f"/api/v1/providers/VolcEngine/instances/{name}/models").json()["data"]["items"][0]["id"] == identifier
        with Session(engine) as reader:
            row = reader.scalar(select(TenantModelInstance).where(TenantModelInstance.instance_name == name))
            assert row.api_key == key and row.region == "cn-beijing" and row.base_url == edited_base
            config = get_model_config_by_id(reader, identifier, tenant_id=owner, model_type=capability)
            with pytest.raises(LookupError, match="not found"):
                get_model_config_by_id(reader, identifier, tenant_id="foreign-owner", model_type=capability)
            bundle = LLMBundle(reader, owner, config, max_retries=0)
            bundle.db = None

        async def infer() -> None:
            try:
                assert bundle.mdl.model_name == expected
                if capability == "embedding":
                    vectors, tokens = bundle.mdl.encode(["hello"])
                    assert vectors.tolist() == [[0.25, 0.75]] and tokens == 0
                else:
                    answer, tokens = await bundle.mdl.async_chat("", [{"role": "user", "content": "hello"}], {})
                    assert answer == "fixture OK" and tokens == 0
            finally:
                await bundle.aclose()

        asyncio.run(infer())
        expected_key = {"raw": "fixture-raw-ark", "envelope": "fixture-envelope-ark", "canonical": "fixture-canonical-ark"}[name]
        assert len(seen) == before + 3
        assert all(auth == "Bearer " + expected_key and model_name == expected for _path, auth, model_name in seen[before:])
    before = len(seen)
    for key in ('{"ark_api_key":"fixture-secret","ep_id":"a","endpoint_id":"b"}', '{"ark_api_key":"fixture-secret"', "[]", '{"ark_api_key":""}', {"ark_api_key": "fixture-secret"}):
        response = client.post("/api/v1/providers/VolcEngine/instances", json={**candidate, "instance_name": "invalid", "api_key": key})
        # Typed request-shape errors use 422; a credential rejected by the
        # provider probe uses the existing business-validation 400 contract.
        assert response.status_code == (422 if isinstance(key, dict) else 400)
        assert "fixture-secret" not in response.text
    assert len(seen) == before
    with Session(engine) as reader:
        assert reader.scalar(select(func.count()).select_from(TenantModelInstance)) == 3
        assert reader.scalar(select(func.count()).select_from(TenantModel)) == 3
        assert reader.scalar(select(func.count()).select_from(TenantModel)) == 3
        assert all(tokens == 0 for tokens in reader.scalars(select(TenantModel.used_tokens)))


def test_registered_stream_and_multimodal_embedding_charge_once_per_call(http: tuple[Any, ...], provider_http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _module = http
    base, seen = provider_http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "VolcEngine", "llm": []}])
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    monkeypatch.setattr("api.db.services.tenant_llm_service.db_connection", sessionmaker(bind=engine))
    expected = {}
    for capability in ("chat", "embedding"):
        name = "count-" + capability
        instance = {
            "instance_name": name,
            "api_key": "fixture-ark",
            "base_url": base,
            "region": "cn-beijing",
            "model_ids": [],
            "custom_model": {"model_name": name, "model_types": [capability], "max_tokens": 8192},
        }
        created = client.post("/api/v1/providers/VolcEngine/instances", json=instance)
        assert created.status_code == 200 and created.json()["code"] == 0
        identifier = client.get(f"/api/v1/providers/VolcEngine/instances/{name}/models").json()["data"]["items"][0]["id"]
        with Session(engine) as reader:
            config = get_model_config_by_id(reader, identifier, tenant_id=owner, model_type=capability)
            bundle = LLMBundle(reader, owner, config, max_retries=0)
            bundle.db = None
            assert reader.scalar(select(TenantModel.used_tokens).where(TenantModel.id == identifier)) == 0

        async def infer() -> None:
            usage_engine = create_async_engine(engine.url)
            event.listen(usage_engine.sync_engine, "before_cursor_execute", engine._provider_reserve)
            monkeypatch.setattr("api.db.services.tenant_llm_service.async_session_factory", async_sessionmaker(usage_engine))
            try:
                if capability == "chat":
                    replies = [part async for part in bundle.async_chat_streamly("", [{"role": "user", "content": "hello"}], {})]
                    assert replies[-1] == "paid answer"
                else:
                    vectors, tokens = bundle.encode(["first", "second"])
                    assert vectors.tolist() == [[0.25, 0.75], [0.25, 0.75]] and tokens == 14
            finally:
                await bundle.aclose()
                await usage_engine.dispose()

        before = len(seen)
        asyncio.run(infer())
        assert len(seen) - before == (1 if capability == "chat" else 2)
        expected[identifier] = 8 if capability == "chat" else 14
        with Session(engine) as reader:
            assert dict(reader.execute(select(TenantModel.id, TenantModel.used_tokens)).all()) == expected
