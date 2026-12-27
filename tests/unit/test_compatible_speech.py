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
