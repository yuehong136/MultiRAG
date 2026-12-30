"""Exercise saved providers through the real SDKs against a process-owned HTTP service."""

import json
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import Tenant, TenantModel, TenantModelInstance
from api.db.joint_services.tenant_model_service import get_model_config_by_id
from api.db.services.tenant_llm_service import TenantLLMService
from common import settings
from common.app_config import get_factory_llm_infos
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import registered_provider, use_owned_provider_probe
from tests.support.resource_journal import ResourceJournal

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("provider", ["FunASR", "RAGcon", "OpenAI-API-Compatible"])
def test_remote_discovery_probe_and_persisted_transcription(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, provider: str, tmp_path: Path) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("owned-speech-provider"))
    calls: list[tuple[str, bool]] = []
    local = provider == "FunASR"
    key = "" if local else "fixture-ragcon"
    asr_id = "custom/sensevoice" if local else "whisper-1"
    identifiers = {asr_id: "speech2text"}
    if not local:
        identifiers.update({"assistant": "chat", "embed-1": "embedding", "rerank-1": "rerank", "tts-1": "tts"})

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def reply(self, body: dict[str, Any] | bytes) -> None:
            calls.append((self.path, self.headers.get("Authorization") == (f"Bearer {key}" if key else None)))
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg" if isinstance(body, bytes) else "application/json")
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def do_GET(self) -> None:
            assert self.path == "/relay/v1/models"
            self.reply({"data": [{"id": name} for name in identifiers]})

        def do_POST(self) -> None:
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/relay/v1/audio/transcriptions":
                assert asr_id.encode() in data and b'name="file"' in data and b"RIFF" in data
                if provider in {"FunASR", "OpenAI-API-Compatible"} and b"RIFFfixture" in data:
                    for field, value in [("language", "zh"), ("timestamps", "false"), ("offset", "0")]:
                        assert f'name="{field}"\r\n\r\n{value}\r\n'.encode() in data
                self.reply({"text": "  Recorded  "})
                return
            payload = json.loads(data)
            match self.path:
                case "/relay/v1/chat/completions":
                    assert payload["model"] == "assistant"
                    self.reply(
                        {
                            "id": "fixture",
                            "created": 1,
                            "object": "chat.completion",
                            "model": "assistant",
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                            "usage": {"total_tokens": 5},
                        }
                    )
                case "/relay/v1/rerank":
                    assert payload["model"] == "rerank-1" and len(payload["documents"]) == 1
                    self.reply({"results": [{"index": 0, "relevance_score": 0.8}]})
                case "/relay/v1/embeddings":
                    assert payload["model"] == "embed-1" and len(payload["input"]) == 1
                    self.reply({"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.5]}], "usage": {"total_tokens": 1}})
                case "/relay/v1/audio/speech":
                    assert payload["model"] == "tts-1" and payload["input"]
                    if provider == "OpenAI-API-Compatible":
                        assert payload["voice"] == "alloy" and payload["stream"] is False
                    self.reply(b"ID3fixture")
                case _:
                    raise AssertionError(self.path)

    with registered_provider(Supplier, "owned-voice-probe") as origin:
        api = f"/api/v1/providers/{provider}"
        connection = {"base_url": origin + "/relay/v1", "api_key": key}
        inventory = client.post(api + "/models/discovery", json=connection)
        assert inventory.status_code == 200, inventory.text
        assert {item["model_name"]: item["model_types"][0] for item in inventory.json()["data"]["items"]} == identifiers
        for name, capability in identifiers.items():
            model = {"model_types": [capability], "model_name": name, "max_tokens": 8192}
            candidate = {**connection, "model_ids": [], "custom_model": model}
            probe = client.post(api + "/connection", json=candidate)
            assert probe.status_code == 200 and probe.json()["data"]["verified"], (name, probe.text, calls)
        if local:
            unsupported = client.post(api + "/instances", json={**candidate, "instance_name": "rejected", "custom_model": {**model, "model_types": ["chat"]}})
            assert unsupported.status_code == 400
        saved = client.post(
            api + "/instances", json={**connection, "model_ids": [], "instance_name": "speech", "custom_model": {"model_types": ["speech2text"], "model_name": asr_id, "max_tokens": 8192}}
        )
        assert saved.status_code == 200 and saved.json()["data"]["has_api_key"] == bool(key), saved.text
        with Session(engine) as reader:
            assert reader.scalars(select(TenantModelInstance.api_key)).one() == key
            model_id = reader.scalars(select(TenantModel.id)).one()
            config = get_model_config_by_id(reader, model_id, tenant_id=owner, model_type="speech2text")
            adapter = TenantLLMService.model_instance(reader, owner, config)
        try:
            assert adapter.model_name == asr_id and str(adapter.client.base_url).endswith("/relay/v1/")
            recording = tmp_path / "test.wav"
            ResourceJournal("owned-speech-provider").event("reserve-file", path=str(recording))
            recording.write_bytes(b"RIFFfixture")
            options = {"params": {"language": "zh", "timestamps": False, "offset": 0}} if provider in {"OpenAI-API-Compatible", "FunASR"} else {}
            assert adapter.transcription(str(recording), **options)[0] == "Recorded"
            if provider in {"OpenAI-API-Compatible", "FunASR"}:
                with pytest.raises(ValueError, match="Reserved"):
                    adapter.transcription(recording, params={"file": "foreign.wav"})
                recording.write_bytes(b"")
                with pytest.raises(ValueError, match="size"):
                    adapter.transcription(recording)
        finally:
            adapter.client.close()
        assert len(calls) == len(identifiers) + 3 and all(ok for _, ok in calls)
        if local:
            assert client.get(api + "/instances/speech/connection?connection_only=true").json() == {"code": 0, "message": "success", "data": None}
            assert len(calls) == len(identifiers) + 4 and calls[-1] == ("/relay/v1/models", True)
            defaults = "/api/v1/models/default"
            choice = {"model_type": "speech2text", "model_provider": provider, "model_name": asr_id, "model_instance": "speech"}
            assert client.patch(defaults, json=choice).status_code == 200
            assert client.patch(defaults, json={**choice, "model_name": "not-registered"}).status_code == 404
            assert {**choice, "model_id": model_id, "enable": True} in client.get(defaults).json()["data"]["models"]
            with Session(engine) as reader:
                tenant = reader.get(Tenant, owner)
                assert tenant is not None and tenant.tenant_asr_id == model_id
                assert reader.scalars(select(TenantModel.model_name)).one() == asr_id


def test_gpustack_speech_roundtrip_uses_the_registered_endpoint(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("owned-gpustack-probe"))
    recordings: list[bytes] = []

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            assert self.path == "/gpu/v1/audio/transcriptions"
            assert self.headers.get("Authorization") == "Bearer fixture"
            data = self.rfile.read(int(self.headers["Content-Length"]))
            assert b"whisper" in data and b"RIFF" in data
            recordings.append(data)
            reply = json.dumps({"text": "**ERROR**: rejected" if len(recordings) == 1 else "Accepted"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    with registered_provider(Supplier, "gpustack-speech") as origin:
        path = "/api/v1/providers/GPUStack/instances"
        payload = {
            "api_key": "fixture",
            "base_url": origin + "/gpu/",
            "model_ids": [],
            "instance_name": "speech",
            "custom_model": {"model_name": "whisper", "model_types": ["speech2text"], "max_tokens": 0},
        }
        assert client.post(path, json=payload).status_code == 400
        with Session(engine) as reader:
            assert reader.scalar(select(TenantModelInstance.id)) is None and reader.scalar(select(TenantModel.id)) is None
        saved = client.post(path, json=payload)
        assert saved.status_code == 200, saved.text
        with Session(engine) as reader:
            model_id = reader.scalars(select(TenantModel.id)).one()
            config = get_model_config_by_id(reader, model_id, tenant_id=owner, model_type="speech2text")
            adapter = TenantLLMService.model_instance(reader, owner, config)
        try:
            sample = tmp_path / "recording.wav"
            ResourceJournal("owned-gpustack-probe").event("reserve-file", path=str(sample))
            sample.write_bytes(b"RIFF-input")
            assert adapter.transcription(str(sample))[0] == "Accepted"
        finally:
            adapter.client.close()
        assert len(recordings) == 3 and b"RIFF-input" in recordings[-1]


def test_xinference_transcription_omits_unspecified_temperature(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("owned-xinference-probe"))

    fields: list[bytes] = []

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            data = self.rfile.read(int(self.headers["Content-Length"]))
            assert self.path == "/gateway/v1/audio/transcriptions" and "multipart/form-data" in self.headers["Content-Type"]
            assert b'name="file"; filename="' in data and b"RIFF" in data
            if fields:
                assert b'name="file"; filename="test.wav"' in data and b"RIFFsample" in data and b'name="prompt"\r\n\r\nhint' in data
            for name, value in [("model", "whisper"), ("language", "zh"), ("response_format", "json")]:
                assert f'name="{name}"\r\n\r\n{value}\r\n'.encode() in data
            if len(fields) < 2 and b'name="temperature"' in data:
                self.send_error(422)
                return
            fields.append(data)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"text":" recorded "}')

    recording = tmp_path / "test.wav"
    ResourceJournal("Xinference transcription").event("reserve-file", path=str(recording))
    recording.write_bytes(b"RIFFsample")
    with registered_provider(Supplier, "xinference-transcription") as origin:
        settings_payload = {
            "api_key": "",
            "base_url": origin + "/gateway",
            "model_ids": [],
            "instance_name": "local-speech",
            "custom_model": {"model_name": "whisper", "model_types": ["speech2text"], "max_tokens": 0},
        }
        saved = client.post("/api/v1/providers/Xinference/instances", json=settings_payload)
        assert saved.status_code == 200, saved.text
        with Session(engine) as reader:
            assert reader.scalars(select(TenantModelInstance.base_url)).one() == origin + "/gateway"
            model_id = reader.scalars(select(TenantModel.id)).one()
            config = get_model_config_by_id(reader, model_id, tenant_id=owner, model_type="speech2text")
            adapter = TenantLLMService.model_instance(reader, owner, config)
            assert adapter.base_url == origin + "/gateway/v1"
        assert adapter.transcription(str(recording), prompt="hint")[0] == "recorded"
        assert adapter.transcription(str(recording), prompt="hint", temperature=0.0)[0] == "recorded"
        assert len(fields) == 3 and all(b'name="temperature"' not in part for part in fields[:2]) and b'name="temperature"\r\n\r\n0.0\r\n' in fields[2]


def test_mistral_voice_rotation_is_bound_to_owner_and_endpoint(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import base64

    from common.speech_audio import SoundEncoder

    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    journal = ResourceJournal("mistral-voice")
    from api.db.services import provider_verification
    from tests.support.provider_instances import REAL_VERIFY_MODEL

    # Both native adapters can be verified concurrently without a LiteLLM reporting worker.
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    encoder = SoundEncoder("mp3")
    sample = encoder.feed(bytes(9600)) + encoder.finish()
    calls: list[tuple[str, bool]] = []
    current = "fixture-token"
    voice = "private-voice"

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            valid = self.headers.get("Authorization") == "Bearer " + current
            if self.path == "/private/v1/audio/transcriptions":
                valid &= b"voxtral-mini-latest" in payload and voice.encode() not in payload and b'name="file"' in payload
                result = {"text": "transcribed"}
            elif self.path == "/private/v1/audio/speech":
                data = json.loads(payload)
                valid &= data["model"] == "voxtral-mini-tts-2603" and data["stream"] is False and data["response_format"] == "mp3" and data["voice_id"] == voice
                result = {"audio_data": base64.b64encode(sample).decode()}
            else:
                valid = False
                result = {"error": "unsupported"}
            calls.append((self.path, valid))
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    with registered_provider(Supplier, "mistral-audio") as endpoint:
        base = endpoint + "/private/v1"
        path = "/api/v1/providers/Mistral"
        asr, tts = "voxtral-mini-latest", "voxtral-mini-tts-2603"
        credentials = json.dumps({"api_key": current, "voice_id": voice})
        candidate = {"base_url": base, "api_key": credentials, "model_ids": [asr, tts]}
        failed = client.post(path + "/connection", json={**candidate, "api_key": current, "model_ids": [tts]})
        assert failed.status_code == 400 and current not in failed.text and not calls
        response = client.post(path + "/instances", json={**candidate, "instance_name": "speech"})
        assert response.status_code == 200 and response.json()["data"]["has_api_key"] is True, response.status_code
        assert current not in response.text and voice not in response.text
        assert sorted(p for p, _ in calls) == ["/private/v1/audio/speech", "/private/v1/audio/transcriptions"]
        instance = path + "/instances/speech"
        assert client.put(instance, json={"api_key": "", "base_url": base + "/elsewhere"}).status_code == 400
        current = "replacement-token"
        updated = client.put(instance, json={"api_key": current})
        assert updated.status_code == 200 and voice not in updated.text and current not in updated.text
        listing = client.get(path + "/instances")
        assert listing.status_code == 200 and current not in listing.text and voice not in listing.text
        with Session(engine) as reader:
            stored = reader.scalars(select(TenantModelInstance)).one()
            assert stored.base_url == base and json.loads(stored.api_key) == {"api_key": current, "voice_id": voice}
            models = {model.model_name: model.id for model in reader.scalars(select(TenantModel))}
            assert set(models) == {asr, tts}
            with pytest.raises(LookupError):
                get_model_config_by_id(reader, models[tts], tenant_id="other", model_type="tts")
            speech = TenantLLMService.model_instance(reader, owner, get_model_config_by_id(reader, models[tts], tenant_id=owner, model_type="tts"))
            transcription = TenantLLMService.model_instance(reader, owner, get_model_config_by_id(reader, models[asr], tenant_id=owner, model_type="speech2text"))

        recording = tmp_path / "test.wav"
        journal.event("reserve-file", path=str(recording))
        try:
            recording.write_bytes(b"RIFFfixture")
            assert transcription.transcription(recording, params={"language": "en", "diarize": True, "timestamp_granularities": ["segment", "word"]})[0] == "transcribed"
            assert b"".join(speech.tts("hello")) == sample
            with pytest.raises(ValueError, match="Reserved"):
                transcription.transcription(recording, params={"file_base64": "other"})
        finally:
            transcription.client.close()
            recording.unlink(missing_ok=True)
        assert len(calls) == 4 and all(ok for _, ok in calls)
        assert client.put(instance, json={"api_key": "alternate-key", "base_url": base + "/alternate"}).status_code == 200
        with Session(engine) as reader:
            assert reader.scalars(select(TenantModelInstance.api_key)).one() == "alternate-key"
        assert len(calls) == 4 and current not in caplog.text and voice not in caplog.text


def test_tongyi_native_speech_probes_and_plays_through_saved_instance(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    import io
    import wave

    import av

    from api.db.services import provider_verification
    from tests.support.provider_instances import REAL_VERIFY_MODEL

    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    output = io.BytesIO()
    with wave.open(output, "wb") as wave_file:
        wave_file.setparams((1, 2, 24000, 0, "NONE", ""))
        wave_file.writeframes(bytes(9600))
    sample = output.getvalue()
    credentials, signature = "controlled-voice-credential", "private-download-signature"
    requests: list[dict[str, Any]] = []
    downloads: list[tuple[str, str | None, str | None]] = []

    class Audio(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            downloads.append((self.path, self.headers.get("Authorization"), self.headers.get("Cookie")))
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.end_headers()
            self.wfile.write(sample)

    class Supplier(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            valid = self.path == "/speech/api/v1/services/aigc/multimodal-generation/generation" and self.headers.get("Authorization") == f"Bearer {credentials}"
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "service=private")
            self.end_headers()
            self.wfile.write(json.dumps({"output": {"audio": {"url": f"{files}/audio.wav?sig={signature}"}}}).encode())

    with registered_provider(Audio, "tongyi-download") as files, registered_provider(Supplier, "tongyi-native") as endpoint:
        base = endpoint + "/speech/api/v1"
        path = "/api/v1/providers/Tongyi-Qianwen"
        name = "qwen3-tts-flash"
        candidate = {"base_url": base, "api_key": credentials, "region": "intl", "model_ids": [name]}
        response = client.post(path + "/instances", json={**candidate, "instance_name": "native"})
        assert response.status_code == 200 and response.json()["data"]["has_api_key"] is True, response.status_code
        assert credentials not in response.text and signature not in response.text
        assert requests == [{"model": name, "input": {"text": "Connection test", "voice": "Cherry"}}]
        with Session(engine) as reader:
            stored = reader.scalars(select(TenantModelInstance)).one()
            assert stored.base_url == base and stored.region == "intl"
            model = reader.scalars(select(TenantModel)).one()
            assert model.model_name == name
            with pytest.raises(LookupError):
                get_model_config_by_id(reader, model.id, tenant_id="other", model_type="tts")
            speech = TenantLLMService.model_instance(reader, owner, get_model_config_by_id(reader, model.id, tenant_id=owner, model_type="tts"))
        audio, tokens = list(speech.tts("Read **this**", voice="Serena", language_type="English"))
        assert isinstance(tokens, int) and tokens > 0
        with av.open(io.BytesIO(audio), format="mp3") as container:
            assert next(container.decode(audio=0)).samples > 0
        assert requests[-1] == {"model": name, "input": {"text": "Read this", "voice": "Serena", "language_type": "English"}}
        assert len(requests) == 2
        assert downloads == [(f"/audio.wav?sig={signature}", None, None)] * 2
        assert credentials not in caplog.text and signature not in caplog.text
