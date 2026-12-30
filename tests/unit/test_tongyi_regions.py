"""Region selection reaches real registered adapters without SDK global mutation."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import dashscope
import pytest

from api.db.provider_catalog import TONGYI_URLS, normalize_model_transport, provider_transport
from core.llm import ChatModel
from core.llm.cv import QWenCV
from core.llm.rerank import QWenRerank
from core.llm.sequence2txt import QWenSeq2txt
from core.llm.tts import QwenTTS


@pytest.mark.parametrize("region", ["", "default", "cn", "intl"])
def test_region_and_explicit_url_survive_runtime_resolution(region: str) -> None:
    expected = TONGYI_URLS["intl" if region == "intl" else "cn"]
    config = normalize_model_transport({"llm_factory": "Tongyi-Qianwen", "api_key": "fixture", "region": region})
    assert config["api_base"] == expected
    assert provider_transport("Tongyi-Qianwen", "fixture", "https://custom.invalid/mount/v1", region) == ("fixture", "https://custom.invalid/mount/v1", region)
    model = ChatModel["Tongyi-Qianwen"]("fixture", "qwen-plus", expected, provider="Tongyi-Qianwen")
    assert model.model_name == "openai/qwen-plus" and model.base_url == expected


@pytest.mark.parametrize("region", ["Intl", "us", "cn-beijing", " intl"])
def test_unknown_region_fails_closed_even_with_explicit_url(region: str) -> None:
    with pytest.raises(ValueError, match="Unsupported Tongyi"):
        provider_transport("Tongyi-Qianwen", "fixture", "https://custom.invalid/v1", region)


@pytest.mark.parametrize("region", ["cn", "intl"])
def test_native_rerank_and_audio_keep_endpoint_and_key_request_local(monkeypatch: pytest.MonkeyPatch, region: str) -> None:
    calls: list[dict[str, Any]] = []
    original = (dashscope.api_key, dashscope.base_http_api_url, dashscope.base_websocket_api_url)
    base = TONGYI_URLS[region]
    native = base.replace("/compatible-mode/v1", "/api/v1")

    def rerank(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(status_code=200, output={"results": [{"index": 0, "relevance_score": 0.5}]}, usage={"total_tokens": 0})

    def transcribe(**kwargs: Any) -> Any:
        calls.append(kwargs)
        result = {"output": {"choices": [{"message": SimpleNamespace(content=[{"text": "OK"}])}]}}
        return iter([result]) if kwargs.get("stream") else result

    from dashscope.audio.tts import SpeechSynthesisResult, SpeechSynthesizer

    def synthesize(**kwargs: Any) -> None:
        calls.append(kwargs)
        kwargs["callback"].on_event(SpeechSynthesisResult(b"audio", None, None, None, None))
        kwargs["callback"].on_complete()

    monkeypatch.setattr(dashscope.TextReRank, "call", rerank)
    monkeypatch.setattr(dashscope.MultiModalConversation, "call", transcribe)
    monkeypatch.setattr(SpeechSynthesizer, "call", synthesize)
    assert QWenRerank("fixture", "qwen3-rerank", base).similarity("q", ["doc"])[0].tolist() == [0.5]
    asr = QWenSeq2txt("fixture", base_url=base)
    assert asr.transcription("https://fixture.invalid/audio")[0] == "OK"
    assert list(asr.stream_transcription("https://fixture.invalid/audio"))[-1] == {"event": "final", "text": "OK"}
    audio = list(QwenTTS("fixture", "sambert-zhide-v1", base).tts("hello"))
    assert audio[0] == b"audio" and type(audio[-1]) is int
    assert all(call["api_key"] == "fixture" for call in calls)
    assert [call["base_address"] for call in calls] == [native] * 3 + [native.replace("https://", "wss://").replace("/api/v1", "/api-ws/v1/inference")]
    assert (dashscope.api_key, dashscope.base_http_api_url, dashscope.base_websocket_api_url) == original


async def test_video_provider_failure_does_not_switch_region_or_mutate_sdk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from contextlib import contextmanager

    from tests.support.resource_journal import ResourceJournal

    path = tmp_path / "video.mp4"
    ResourceJournal("tongyi-video-region").event("reserve-file", path=str(path))

    @contextmanager
    def temporary(**_kwargs: Any) -> Any:
        with path.open("xb") as stream:
            yield stream

    seen: list[str] = []
    original = dashscope.base_http_api_url

    def failed(**kwargs: Any) -> Any:
        seen.append(kwargs["base_address"])
        raise RuntimeError("controlled provider failure")

    monkeypatch.setattr("core.llm.cv.tempfile.NamedTemporaryFile", temporary)
    monkeypatch.setattr(dashscope.MultiModalConversation, "call", failed)
    model = QWenCV("fixture", "qwen-vl", base_url=TONGYI_URLS["intl"])
    try:
        with pytest.raises(RuntimeError, match="controlled provider failure"):
            model._process_video(b"video", "video.mp4", "summarize")
        assert seen == ["https://dashscope-intl.aliyuncs.com/api/v1"]
        assert dashscope.base_http_api_url == original and not path.exists()
    finally:
        model.client.close()
        await model.async_client.close()


async def test_ocr_probe_cancellation_drains_blocking_parse_before_closing(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import threading

    import core.llm
    from api.db.model_contract import ModelRegistration
    from api.db.services.provider_verification import verify_model

    entered, release = threading.Event(), threading.Event()
    events: list[str] = []

    class OCR:
        def __init__(self, **_kwargs: Any) -> None:
            return

        def parse_pdf(self, _name: str, **kwargs: Any) -> tuple[list[str], list[Any]]:
            assert kwargs["binary"].startswith(b"%PDF")
            entered.set()
            assert release.wait(5)
            events.append("parsed")
            return ["text"], []

        def close(self) -> None:
            events.append("closed")

    monkeypatch.setitem(core.llm.OcrModel, "fixture", OCR)
    task = asyncio.create_task(verify_model("fixture", "", "", ModelRegistration(model_name="ocr", model_types=["ocr"], max_tokens=0)))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not events
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["parsed", "closed"]


def _voice_sample(rate: int = 24000) -> bytes:
    import io
    import wave

    audio = io.BytesIO()
    with wave.open(audio, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", ""))
        stream.writeframes(bytes(rate // 2))
    return audio.getvalue()


def _voice_response(data: bytes, status: int = 200) -> Any:
    import io

    import requests

    response = requests.Response()
    response.status_code = status
    response.raw = io.BytesIO(data)
    response.headers["Content-Type"] = "audio/wav"
    return response


@pytest.mark.parametrize("region,rate", [("cn", 24000), ("intl", 16000)])
def test_native_speech_uses_its_region_and_separate_download(monkeypatch: pytest.MonkeyPatch, region: str, rate: int) -> None:
    import io

    import av

    from common import model_http
    from core.llm import TTSModel

    def post(url: str, **options: Any) -> Any:
        assert url == TONGYI_URLS[region].removesuffix("/compatible-mode/v1") + "/api/v1/services/aigc/multimodal-generation/generation"
        assert options["headers"]["Authorization"] == "Bearer controlled"
        assert options["json"] == {"model": "qwen3-tts-instruct-flash", "input": {"voice": "Cherry", "text": "Hello"}}
        return _voice_response(b'{"output":{"audio":{"url":"https://file.invalid/audio?sig=private"}}}')

    def get(url: str, **options: Any) -> Any:
        assert url == "https://file.invalid/audio?sig=private" and "headers" not in options and "auth" not in options
        return _voice_response(_voice_sample(rate))

    monkeypatch.setattr(model_http, "post", post)
    monkeypatch.setattr(model_http, "get", get)
    model = TTSModel["Tongyi-Qianwen"]("controlled", "qwen3-tts-instruct-flash", TONGYI_URLS[region])
    speech, tokens = list(model.tts("Hello"))
    assert type(tokens) is int and tokens > 0
    with av.open(io.BytesIO(speech), format="mp3") as playable:
        assert next(playable.decode(audio=0)).sample_rate == 24000


@pytest.mark.parametrize("scenario", ["upstream", "envelope", "invalid", "missing", "redirect", "download", "empty", "truncated", "oversized", "timeout", "mime"])
def test_qwen_speech_never_emits_error_pages_or_url_details(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    import requests

    from common import model_http

    def post(_url: str, **_options: Any) -> Any:
        if scenario == "upstream":
            return _voice_response(b"controlled", 403)
        if scenario == "envelope":
            return _voice_response(b'{"code":"private","message":"controlled"}')
        if scenario == "invalid":
            return _voice_response(b"private")
        if scenario == "missing":
            return _voice_response(b'{"output":{"audio":{}}}')
        return _voice_response(b'{"output":{"audio":{"url":"https://file.invalid/audio?sig=private"}}}')

    def get(_url: str, **_options: Any) -> Any:
        assert scenario not in {"upstream", "envelope", "invalid", "missing"}
        if scenario == "timeout":
            raise requests.Timeout("https://file.invalid/audio?sig=private")
        data = {"empty": b"", "truncated": _voice_sample()[:-1]}.get(scenario, _voice_sample())
        response = _voice_response(data, {"redirect": 302, "download": 503}.get(scenario, 200))
        if scenario == "oversized":
            response.headers["Content-Length"] = str(20 * 1024 * 1024 + 1)
        if scenario == "mime":
            response.headers["Content-Type"] = "text/html"
        return response

    monkeypatch.setattr(model_http, "post", post)
    monkeypatch.setattr(model_http, "get", get)
    model = QwenTTS("controlled", "qwen3-tts-flash", TONGYI_URLS["cn"])
    with pytest.raises(ValueError, match="Qwen speech") as raised:
        next(model.tts("Hello"))
    assert all(part not in str(raised.value) for part in ("controlled", "private", "file.invalid"))


@pytest.mark.parametrize("model", ["qwen-tts-flash", "qwen3-tts-flash-realtime", "qwen3-tts-vc-2026-01-22", "qwen3-tts-vd-2026-01-26"])
def test_incompatible_speech_requires_an_explicit_new_model(model: str) -> None:
    with pytest.raises(ValueError, match="Select a supported"):
        next(QwenTTS("controlled", model).tts("Hello"))
