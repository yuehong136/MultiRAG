"""Selected GreenPT capabilities use the same authorized instance after reload."""

import json
import socket
from http.server import BaseHTTPRequestHandler
from pathlib import Path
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
from tests.support.provider_instances import REAL_VERIFY_MODEL, registered_provider
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine

pytestmark = pytest.mark.integration


def test_greenpt_discovery_registration_and_reloaded_models(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    provider = "GreenPT"
    root = "/api/v1/providers/" + provider
    discover = root + "/models/discovery"
    selected = {"glm-5.2": "chat", "green-s": "speech2text", "green-rerank": "rerank", "qwen3-embedding-8b": "embedding"}
    calls: list[tuple[str, bool]] = []
    denied = False

    class Vendor(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def reply(self, data: Any) -> None:
            self.send_response(401 if denied else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "private fixture-key"} if denied else data).encode())

        def do_GET(self) -> None:
            calls.append((self.path, self.headers.get("Authorization") == "Bearer fixture-key"))
            self.reply({"data": [{"id": name} for name in selected]})

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.startswith("/private/v1/listen"):
                calls.append((self.path, self.headers.get("Authorization") == "Token fixture-key" and self.headers["Content-Type"] == "audio/wav" and raw.startswith(b"RIFF")))
                self.reply({"results": {"channels": [{"alternatives": [{"transcript": " captured "}]}]}})
                return
            body = json.loads(raw)
            name = body["model"]
            calls.append((self.path, self.headers.get("Authorization") == "Bearer fixture-key" and name in selected))
            if self.path.endswith("/embeddings"):
                vectors = [{"index": i, "object": "embedding", "embedding": [float(i), 2.0]} for i in reversed(range(len(body["input"])))]
                self.reply({"object": "list", "data": vectors, "model": name, "usage": {"prompt_tokens": 2, "total_tokens": 2}})
            elif self.path.endswith("/rerank"):
                self.reply({"results": [{"index": i, "relevance_score": 0.25 / (1 + i)} for i in reversed(range(len(body["documents"])))], "usage": {"total_tokens": 3}})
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

    with registered_provider(Vendor, "greenpt-private-api") as target:
        address = socket.getaddrinfo

        def local(host: Any, *args: Any, **kwargs: Any) -> Any:
            if host not in ("127.0.0.1", b"127.0.0.1", "localhost", None):
                raise OSError("external requests prohibited")
            return address(host, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", local)
        payload = {"api_key": "fixture-key", "base_url": target + "/private/v1"}
        assert client.post(discover, json={**payload, "api_key": ""}).status_code >= 400
        assert not calls
        pages = [client.post(discover, params={"page": i, "page_size": 4}, json=payload) for i in (1, 2)]
        assert all(p.status_code == 200 and "fixture-key" not in p.text and p.json()["data"]["total"] == 7 for p in pages)
        remote = [m for p in pages for m in p.json()["data"]["items"] if m["source"] == "remote"]
        assert {m["model_name"]: m["model_types"][0] for m in remote} == selected
        assert [m["model_name"] for m in remote if m["is_tools"]] == ["glm-5.2"]
        assert calls == [("/private/v1/models", True)] * 2
        candidate = {**payload, "model_ids": [], "custom_models": [{k: v for k, v in m.items() if k in ("model_name", "model_types", "max_tokens", "is_tools")} for m in remote]}
        paths = sorted([("/private/v1/" + suffix, True) for suffix in ("chat/completions", "listen?model=green-s", "embeddings", "rerank")])
        probe = client.post(root + "/connection", json=candidate)
        assert probe.status_code == 200 and probe.json()["data"]["verified"], (probe.status_code, calls)
        assert sorted(calls[2:]) == paths
        created = client.post(root + "/instances", json={**candidate, "instance_name": "office"})
        assert created.status_code == 200 and "fixture-key" not in created.text
        assert sorted(calls[6:]) == paths
        with Session(engine) as db:
            records = db.scalars(select(TenantModel)).all()
            assert sorted(row.model_name for row in records) == sorted(selected)
            assert all(row.extra["verify"] == "success" for row in records)
            instance = db.scalars(select(TenantModelInstance)).one()
            assert instance.api_key == payload["api_key"] and instance.base_url == payload["base_url"]
            assert db.get(TenantModelProvider, instance.provider_id).tenant_id == owner
            for record in records:
                kind = selected[record.model_name]
                with pytest.raises(LookupError):
                    get_model_config_by_id(db, record.id, tenant_id=uuid4().hex, model_type=kind)
                config = get_model_config_by_id(db, record.id, tenant_id=owner, model_type=kind)
                if kind == "chat":
                    assert config["is_tools"] is True
                    continue
                model = TenantLLMService.model_instance(db, owner, config)
                if kind == "embedding":
                    try:
                        vectors, tokens = model.encode(["a", "b"])
                        assert vectors.tolist() == [[0.0, 2.0], [1.0, 2.0]] and tokens == 2
                    finally:
                        model.client.close()
                elif kind == "rerank":
                    rank, tokens = model.similarity("q", ["a", "b"])
                    assert rank.tolist() == [0.25, 0.125] and tokens == 3
                else:
                    fixture = tmp_path / "input.wav"
                    fixture.write_bytes(b"RIFF-test-recording")
                    assert model.transcription(fixture)[0] == "captured"
                    speech_id = record.id
            assert sorted(calls[10:]) == [p for p in paths if not p[0].endswith("completions")]
        denied = True
        blocked = client.post(root + "/instances", json={**candidate, "instance_name": "blocked"})
        assert blocked.status_code == 400 and "fixture-key" not in blocked.text and "private" not in blocked.text
        assert client.put(root + "/instances/office", json={"status": "inactive"}).status_code == 200
        with Session(engine) as db:
            assert db.scalars(select(TenantModelInstance)).one().status == "inactive"
            assert len(db.scalars(select(TenantModel)).all()) == 4
            with pytest.raises(LookupError):
                get_model_config_by_id(db, speech_id, tenant_id=owner, model_type="speech2text")
