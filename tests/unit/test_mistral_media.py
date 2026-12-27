import base64
import json
from typing import Any

import pytest

from common.speech_audio import SoundEncoder
from core.llm import ChatModel, EmbeddingModel, Seq2txtModel, TTSModel
from core.llm.mistral_auth import mistral_credentials
from core.llm.tts import MistralTTS


@pytest.mark.parametrize(
    "key", ["", "{}", "[]", '{"api_key":"x","api_key":"invalid"}', '{"api_key":"secret","voice_id":"bad voice"}', '{"api_key":"secret","voice_id":null}', '{"api_key":"secret","unknown":1}']
)
def test_mistral_rejects_invalid_credentials_without_echo(key: str) -> None:
    with pytest.raises(ValueError, match="Mistral") as error:
        mistral_credentials(key)
    assert "secret" not in str(error.value)


def test_mistral_voice_is_optional_for_other_capabilities() -> None:
    assert mistral_credentials("raw") == ("raw", None)
    assert mistral_credentials('{"api_key":"raw","voice_id":"speaker-1"}') == ("raw", "speaker-1")
    with pytest.raises(ValueError, match="voice ID"):
        list(TTSModel["Mistral"]("raw", "voxtral-mini-tts-2603", "http://127.0.0.1:1/v1").tts("hello"))
    with pytest.raises(ValueError, match="file transcription"):
        Seq2txtModel["Mistral"]("raw", "voxtral-mini-transcribe-realtime-2602", "http://127.0.0.1:1/v1")


@pytest.mark.parametrize(
    "result", [{}, [], {"audio_data": None}, {"audio_data": "not-base64"}, {"audio_data": "SUQz"}, {"audio_data": ""}, {"audio_data": "ZmFrZQ=="}, {"audio_data": "e30=", "error": "secret"}]
)
def test_mistral_rejects_invalid_audio(result: Any) -> None:
    with pytest.raises(ValueError, match="Invalid Mistral speech audio"):
        MistralTTS._decode(json.dumps(result).encode())


def test_mistral_speech_mp3() -> None:
    encoder = SoundEncoder("mp3")
    sound = encoder.feed(bytes(9600)) + encoder.finish()
    assert MistralTTS._decode(json.dumps({"audio_data": base64.b64encode(sound).decode()}).encode()) == sound


async def test_mistral_compatible_and_native_endpoints() -> None:
    key = json.dumps({"api_key": "credential-token", "voice_id": "speaker-1"})
    base = "http://127.0.0.1:1/custom/v1"
    chat = ChatModel["Mistral"](key, "mistral-small-latest", base, provider="Mistral")
    try:
        assert chat.async_client.api_key == "credential-token" and str(chat.async_client.base_url).rstrip("/") == base
        embedding = EmbeddingModel["Mistral"](key, "mistral-embed", base)
        for client in (embedding.client, chat.client):
            assert client._api_key == "credential-token"
            assert client._endpoint.rstrip("/") == base.removesuffix("/v1")
    finally:
        await chat.async_client.close()
