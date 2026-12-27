"""Wire contracts for self-hosted, OpenAI-style audio providers."""

from typing import Any

import pytest
import requests

from core.llm import Seq2txtModel


@pytest.mark.parametrize("temperature", [None, 0.0, 0.5])
def test_xinference_temperature_is_opt_in(monkeypatch: pytest.MonkeyPatch, temperature: float | None) -> None:
    def transcribe(url: str, **options: Any) -> requests.Response:
        assert url == "https://fixture.invalid/gateway/v1/audio/transcriptions"
        assert options["files"] == {"file": ("audio.wav", b"recording", "audio/wav")}
        fields: dict[str, Any] = {"model": "local", "prompt": "hint", "language": "zh", "response_format": "json"}
        if temperature is not None:
            fields["temperature"] = temperature
        assert options["data"] == fields
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"text":" recorded "}'
        return response

    monkeypatch.setattr(requests, "post", transcribe)
    model = Seq2txtModel["Xinference"](key=None, model_name="local", base_url="https://fixture.invalid/gateway/v1")
    options = {} if temperature is None else {"temperature": temperature}
    assert model.transcription(b"recording", prompt="hint", **options)[0] == "recorded"


@pytest.mark.parametrize(
    ("model", "explicit", "expected"),
    [
        ("CosyVoice/v2", None, "CosyVoice/v2:anna"),
        ("FishAudio", None, "alex"),
        ("fish-speech", None, "alex"),
        ("ChatTTS", None, "alex"),
        ("GPT-SoVITS", None, "alex"),
        ("BERT-VITS2", None, "alex"),
        ("custom", None, "alloy"),
        ("CosyVoice", "user-choice", "user-choice"),
    ],
)
def test_compatible_synthesis_voice_and_wire(monkeypatch: pytest.MonkeyPatch, model: str, explicit: str | None, expected: str) -> None:
    import json

    import httpx

    from core.llm import TTSModel

    real_client = httpx.Client

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/proxy/v4/audio/speech" and request.method == "POST" and not request.url.query
        assert request.headers["authorization"] == "Bearer fixture"
        assert json.loads(request.content) == {"model": model, "input": "Punctuation ##1$$ {raw}", "response_format": "mp3", "stream": False, "voice": expected}
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"ID3sample")

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(serve), **kw))
    speech = TTSModel["OpenAI-API-Compatible"]('{"api_key":"fixture","is_tools":false}', model, "https://fixture.invalid/proxy/v4")
    assert list(speech.tts("Punctuation ##1$$ {raw}", explicit)) == [b"ID3sample"]


def test_compatible_synthesis_never_falls_back_or_follows_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from core.llm import TTSModel

    real_client = httpx.Client
    responses = iter(
        [
            httpx.Response(307, headers={"Location": "https://other.invalid"}),
            httpx.Response(200, headers={"content-type": "audio/mpeg"}),
            httpx.Response(200, json={"error": "private"}),
            httpx.Response(500, text="private"),
        ]
    )

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid"
        return next(responses)

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(serve), **kw))
    for adapters in [TTSModel, Seq2txtModel]:
        for invalid in ["", "https://fixture.invalid?q=key", "https://key@fixture.invalid"]:
            with pytest.raises(ValueError):
                adapters["OpenAI-API-Compatible"]("fixture", "voice", invalid)
    speech = TTSModel["OpenAI-API-Compatible"]("fixture", "voice", "https://fixture.invalid")
    for _ in range(4):
        with pytest.raises(ValueError, match="compatible speech response"):
            list(speech.tts("text"))
