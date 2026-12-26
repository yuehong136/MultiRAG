"""Local OpenAI-compatible ASR and native DashScope are separate protocols."""

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import requests

from api.db.services import model_provider_service
from api.db.services.tenant_llm_service import TenantLLMService
from common import settings
from common.app_config import get_factory_llm_infos
from core.llm import ModelMeta, Seq2txtModel, fun_asr_flash
from core.llm.model_meta import Base, DiscoveryError
from core.llm.sequence2txt import QWenSeq2txt
from tests.support.resource_journal import ResourceJournal

FLASH = "fun-asr-flash-2026-06-15"


def test_tongyi_and_local_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    rows = {model.model_name: model for model in model_provider_service.catalog("Tongyi-Qianwen")}
    for name in ["qwen-asr-flash", "fun-asr", FLASH]:
        assert rows[name].model_types == ["speech2text"] and not rows[name].is_tools
    assert rows["qwen3-vl-plus"].max_tokens == 260096 and rows["qwen3-vl-plus"].model_types == ["image2text"]
    assert rows["qwen-tts-flash"].model_types == ["tts"]
    assert model_provider_service.supported_capabilities("FunASR") == {"speech2text"}
    assert model_provider_service.supported_capabilities("RAGcon") == {"chat", "image2text", "tts", "rerank", "speech2text", "embedding"}
    adapter = Seq2txtModel["FunASR"]("")
    try:
        assert (str(adapter.client.base_url), adapter.model_name, adapter.client.api_key) == ("http://localhost:8000/v1/", "sensevoice", "funasr")
    finally:
        adapter.client.close()


@pytest.mark.parametrize("provider", ["FunASR", "RAGcon"])
async def test_discovery_rejects_malformed_remote_inventories(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    replies = iter([{"data": []}, {"data": [{}]}, {"data": [{"id": "a"}, {"id": "a"}]}, {"data": [{"id": "whisper-1"}]}])

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/gateway/v1/models"
        assert request.headers["Authorization"] == "Bearer local-fixture"
        return httpx.Response(200, json=next(replies))

    monkeypatch.setattr(Base, "_client", lambda self: httpx.AsyncClient(transport=httpx.MockTransport(serve)))
    meta = ModelMeta[provider]("local-fixture", "https://example.invalid/gateway/v1/")
    assert await meta.get_model_list() == []
    for _ in range(2):
        with pytest.raises(DiscoveryError):
            await meta.get_model_list()
    assert (await meta.get_model_list())[0].model_types == ["speech2text"]


def _response(raw: bytes, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.raw = io.BytesIO(raw)
    response.status_code = status
    return response


def test_native_regional_base_and_audio(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    recording = tmp_path / "clip.MP3"
    ResourceJournal("native-speech").event("reserve-file", path=str(recording))
    recording.write_bytes(b"test")
    model = TenantLLMService.model_instance_from_config(
        {"llm_factory": "Tongyi-Qianwen", "llm_name": FLASH, "api_key": "fixture", "api_base": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/", "mdl_type": "speech2text"}
    )
    formats: list[tuple[str, str]] = []

    def post(url: str, **kwargs: Any) -> requests.Response:
        assert url == "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
        assert not kwargs["stream"] and kwargs["headers"]["X-DashScope-SSE"] == "disable" and kwargs["headers"]["Authorization"] == "Bearer fixture"
        payload = kwargs["json"]
        assert payload["model"] == FLASH and set(payload["parameters"]) == {"format"}
        item = payload["input"]["messages"][0]["content"][0]
        assert item["type"] == "input_audio"
        formats.append((payload["parameters"]["format"], item["input_audio"]["data"]))
        return _response(json.dumps({"text": " OK "} if len(formats) == 1 else {"output": {"text": "OK"}}).encode())

    monkeypatch.setattr(requests, "post", post)
    remote = "https://media.invalid/clip.wave?name=audio.mp3"
    data = "data:audio/x-wav;base64,dGVzdA=="
    for source in [str(recording), remote, data]:
        text, tokens = model.transcription(source)
        assert text == "OK" and tokens > 0
    assert formats == [("mp3", "data:audio/mpeg;base64,dGVzdA=="), ("wav", remote), ("wav", data)]
    monkeypatch.setattr(fun_asr_flash, "_MAX_ENCODED", 7)
    for source in [str(recording), data]:
        assert "10 MB" in model.transcription(source)[0]
    for source in ["https://media.invalid/clip?name=audio.wav", "data:text/plain;base64,dGVzdA==", "data:audio/wav;base64,", "data:audio/wav;base64,??"]:
        assert model.transcription(source)[0].startswith("**ERROR**")
    assert len(formats) == 3


@pytest.mark.parametrize("early", [False, True])
def test_stream_cumulative_events_and_cleanup(monkeypatch: pytest.MonkeyPatch, early: bool) -> None:
    response = _response(b':heartbeat\ndata: {"output":{"text":"a"}}\n\ndata: {"text":"ab"}\n\ndata: [DONE]\n\ndata: {}\n')

    def post(url: str, **kwargs: Any) -> requests.Response:
        assert kwargs["stream"] and kwargs["headers"]["X-DashScope-SSE"] == "enable"
        return response

    monkeypatch.setattr(requests, "post", post)
    stream = QWenSeq2txt("fixture", FLASH).stream_transcription("https://example.invalid/demo.wav")
    assert next(stream) == {"event": "delta", "text": "a"}
    if early:
        stream.close()
    else:
        assert list(stream) == [{"event": "delta", "text": "ab"}, {"event": "final", "text": "ab"}]
    assert response.raw.closed


@pytest.mark.parametrize("status,raw", [(401, b"denied"), (200, b"{}"), (200, b'data: {"error":"denied"}\n'), (200, b"data: invalid\n")])
def test_failed_transcription_never_emits_success(monkeypatch: pytest.MonkeyPatch, status: int, raw: bytes) -> None:
    monkeypatch.setattr(requests, "post", lambda *a, **kw: _response(raw, status))
    model = QWenSeq2txt("fixture", FLASH)
    source = "https://media.invalid/clip.wav?signature=sensitive"
    text, tokens = model.transcription(source)
    assert text.startswith("**ERROR**") and tokens == 0 and "sensitive" not in text
    events = list(model.stream_transcription(source))
    assert [e["event"] for e in events] == ["error"] and "sensitive" not in events[0]["text"]
