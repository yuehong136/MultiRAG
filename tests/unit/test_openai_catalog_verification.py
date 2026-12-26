"""Production catalog, probe selection and credential-safe provider failures."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import openai
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession
from websockets.asyncio.server import ServerConnection, serve

from api.db.db_models import get_async_db
from api.db.model_contract import ModelRegistration
from api.db.services import model_provider_service, provider_verification
from common import settings
from common.app_config import get_factory_llm_infos
from core.llm.sequence2txt import GPTSeq2txt, RecordingsNotServed
from tests.support.live_transcription import Service, listening


def test_openai_catalog_lists_current_models_and_excludes_retired_or_incompatible_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = next(item for item in get_factory_llm_infos() if item["name"] == "OpenAI")
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [factory])
    models = {model.model_name: model for model in model_provider_service.catalog("OpenAI")}
    # Responses-only pro models, approval-gated cyber models and IDs OpenAI does not publish stay out.
    excluded = {
        "gpt-3.5-turbo",
        "gpt-3.5-turbo-16k-0613",
        "gpt-4.1-nano",
        "gpt-4.5-preview",
        "gpt-4-32k",
        "o4-mini-high",
        "gpt-5.2-pro",
        "gpt-5.4-pro",
        "gpt-5.5-pro",
        "gpt-6-cyber",
        "gpt-6.2-astra-pro",
        "gpt-5.2",
        "gpt-5",
        "gpt-5.1",
    }
    assert not models.keys() & excluded
    assert factory["default_probe_model"] == "gpt-6-luna"
    assert models[factory["default_probe_model"]].model_types[0] == "chat"
    assert models["gpt-6.1-sol"].max_tokens == models["gpt-5.5"].max_tokens == 1050000
    assert models["gpt-5.4-mini"].max_tokens == 400000
    # Chat Completions tool calling: GPT-6 Astra, 6.1 Sol and 6.1 Terra need the Responses API, GPT-6 Sol / Luna
    # need reasoning_effort=none; the 6.2 and 6.3 model pages list function calling with no such condition.
    tools = {name for name, model in models.items() if name.startswith("gpt-6") and model.is_tools}
    assert tools == {"gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra"}
    # One model for recordings, one for live audio; gpt-realtime-whisper is not recommended for new work.
    assert models["gpt-transcribe"].model_types == models["gpt-live-transcribe"].model_types == ["speech2text"]
    assert not models.keys() & {"gpt-realtime-whisper", "gpt-4o-transcribe", "gpt-4o-mini-transcribe", "gpt-4o-transcribe-diarize"}
    assert models["gpt-transcribe"].max_tokens == models["whisper-1"].max_tokens == 0
    # OpenAI's advice for speech; the models of its Speech API end on 2027-01-06.
    assert models["gpt-realtime-2.1-mini"].model_types == models["gpt-realtime-2.1"].model_types == ["tts"]
    assert not models.keys() & {"tts-1", "tts-1-hd", "gpt-4o-mini-tts", "gpt-realtime", "gpt-realtime-mini"}
    # The Go catalog follows upstream commit by commit and is not compared here.
    for name in ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra"):
        assert models[name].max_tokens == 1050000
        assert models[name].model_types == ["chat", "image2text"]
    # Image generation lists the current models only; gpt-image-2 is deprecated in favour of 2.6.
    images = [name for name, model in models.items() if model.model_types == ["image_generation"]]
    assert images == ["gpt-image-2.5-flare", "gpt-image-2.5-sunburst", "gpt-image-2.6-flare", "gpt-image-2.6-sunburst"]
    assert all(models[name].max_tokens == 0 and not models[name].is_tools for name in images)
    assert len(models) == 26


@pytest.mark.parametrize(
    "selection,expected",
    [
        ({}, "gpt-6-luna"),
        ({"model_ids": ["gpt-5.4-mini"]}, "gpt-5.4-mini"),
        ({"model_ids": [], "custom_model": {"model_name": "custom", "model_types": ["chat"], "max_tokens": 0}}, "custom"),
    ],
)
def test_probe_default_does_not_override_explicit_selection(monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession, client: TestClient, selection: dict[str, Any], expected: str) -> None:
    factory = next(item for item in get_factory_llm_infos() if item["name"] == "OpenAI")
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [factory])
    monkeypatch.setattr(async_db, "get", AsyncMock(return_value=SimpleNamespace(status="1")))
    monkeypatch.setattr(async_db, "scalar", AsyncMock(return_value=None))
    rollback = AsyncMock()
    monkeypatch.setattr(async_db, "rollback", rollback)
    receipt = {"verified": True, "model_name": expected, "model_type": "chat"}
    verify = AsyncMock(return_value=receipt)
    monkeypatch.setattr(provider_verification, "verify_model", verify)
    client.app.dependency_overrides[get_async_db] = lambda: async_db
    response = client.post("/api/v1/providers/OpenAI/connection", json={"api_key": "fixture", **selection})
    assert response.status_code == 200 and response.json()["data"] == receipt
    assert verify.await_args.args[3].model_name == expected
    rollback.assert_awaited_once()


@pytest.mark.parametrize("returned_error", [False, True])
@pytest.mark.parametrize(
    "status,code,reason",
    [
        (400, None, "request parameters"),
        (401, None, "API key"),
        (403, None, "permissions"),
        (404, "model_not_found", "model or provider endpoint"),
        (429, "insufficient_quota", "quota or billing"),
        (429, None, "rate limit"),
        (503, None, "service error"),
    ],
)
async def test_probe_reports_safe_upstream_reason_and_closes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, returned_error: bool, status: int, code: str | None, reason: str
) -> None:
    import core.llm

    secret = "private-fixture-credential"
    error = openai.APIStatusError(secret, response=httpx.Response(status, request=httpx.Request("POST", f"https://fixture.invalid/{secret}")), body={"code": code, "message": secret})
    closed: list[bool] = []

    class Adapter:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def _exceptions_async(self, error: BaseException, attempt: int) -> str:
            raise AssertionError("probe must replace the adapter's diagnostic logger")

        async def async_chat(self, *args: Any) -> tuple[str, int]:
            if returned_error:
                return await self._exceptions_async(error, 0), 0
            raise error

        async def aclose(self) -> None:
            closed.append(True)

    monkeypatch.setattr(core.llm, "ChatModel", {"OpenAI": Adapter})
    with pytest.raises(ValueError, match=reason) as raised:
        await provider_verification.verify_model("OpenAI", secret, "", ModelRegistration(model_name="fixture", model_types=["chat"], max_tokens=0))
    assert str(status) in str(raised.value)
    assert secret not in str(raised.value) + caplog.text
    assert "fixture.invalid" not in str(raised.value) + caplog.text
    assert closed == [True]


@pytest.mark.parametrize(
    "error,reason", [(httpx.ConnectError("private"), "could not connect"), (httpx.ReadTimeout("private"), "timed out"), (ValueError("private"), "Provider connection verification failed")]
)
def test_unknown_or_network_probe_failure_does_not_echo_exception(error: Exception, reason: str) -> None:
    message = provider_verification._failure_message(error)
    assert reason in message and "private" not in message


@pytest.mark.parametrize("model_name", ["gpt-6.1-sol", "gpt-6-luna"])
async def test_gpt6_chat_does_not_send_unsupported_sampling_parameters(monkeypatch: pytest.MonkeyPatch, model_name: str) -> None:
    from core.llm.chat import LiteLLMBase

    model = LiteLLMBase("fixture", model_name, provider="OpenAI", max_retries=0)
    seen: list[dict[str, Any]] = []

    @asynccontextmanager
    async def completion(options: dict[str, Any]) -> Any:
        seen.append(options)
        yield SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="OK"), finish_reason="stop")], usage=SimpleNamespace(total_tokens=0))

    monkeypatch.setattr(model, "_completion", completion)
    config = {"temperature": 0.3, "top_p": 0.8, "logprobs": True, "top_logprobs": 2, "reasoning_effort": "low"}
    answer, _usage = await model.async_chat("", [{"role": "user", "content": "Reply OK"}], config, temperature=0.7)
    assert answer == "OK"
    assert len(seen) == 1 and seen[0]["model"] == f"openai/{model_name}"
    assert not {"temperature", "top_p", "logprobs", "top_logprobs"} & seen[0].keys()
    assert seen[0]["reasoning_effort"] == "low"
    assert config["temperature"] == 0.3 and config["top_logprobs"] == 2


def _without_recordings(monkeypatch: pytest.MonkeyPatch, code: str | None) -> None:
    """OpenAI's answer to a recording for a model that takes none (``code`` is null) or that it does not have."""
    body = {"message": "Invalid URL (POST /v1/audio/transcriptions)", "type": "invalid_request_error", "param": None, "code": code}

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise openai.NotFoundError(body["message"], response=httpx.Response(404, request=httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")), body=body)

    monkeypatch.setattr("openai.resources.audio.transcriptions.Transcriptions.create", refuse)


@pytest.mark.parametrize(
    ("key", "known", "code", "verified"),
    [
        ("upstream-key", ("gpt-live-transcribe",), None, True),
        ("wrong", ("gpt-live-transcribe",), None, False),
        ("upstream-key", (), None, False),
        ("upstream-key", ("gpt-live-transcribe",), "model_not_found", False),
    ],
)
async def test_a_model_that_takes_live_audio_only_is_verified_in_a_session(monkeypatch: pytest.MonkeyPatch, key: str, known: tuple[str, ...], code: str | None, verified: bool) -> None:
    declaration = ModelRegistration(model_name="gpt-live-transcribe", model_types=["speech2text"], max_tokens=0)
    service = Service(known=known)
    async with listening(service) as root:
        _without_recordings(monkeypatch, code)
        if verified:
            assert (await provider_verification.verify_model("OpenAI", key, root, declaration))["verified"] is True
            # No audio was sent, so the check costs nothing.
            assert [event["type"] for event in service.events] == ["session.update"]
        else:
            with pytest.raises(ValueError):
                await provider_verification.verify_model("OpenAI", key, root, declaration)
    assert bool(service.handshakes) == (code is None)


async def test_a_service_that_opens_a_session_and_says_nothing_is_not_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    async def silent(connection: ServerConnection) -> None:
        await connection.send(json.dumps({"type": "session.created", "event_id": "event_1", "session": {"type": "transcription"}}))
        await connection.wait_closed()

    monkeypatch.setenv("LLM_PROBE_TIMEOUT_SECONDS", "1")
    _without_recordings(monkeypatch, None)
    async with listening(silent) as root, asyncio.timeout(10):
        with pytest.raises(ValueError, match="timed out"):
            await provider_verification.verify_model("OpenAI", "key", root, ModelRegistration(model_name="gpt-live-transcribe", model_types=["speech2text"], max_tokens=0))


async def test_an_address_that_serves_neither_recordings_nor_sessions_is_named_as_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_recordings(monkeypatch, None)
    async with serve(Service(), "127.0.0.1", 0, process_request=lambda connection, _request: connection.respond(404, "nothing here")) as server:
        root = f"http://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/v1"
        with pytest.raises(ValueError, match="endpoint is unavailable"):
            await provider_verification.verify_model("OpenAI", "key", root, ModelRegistration(model_name="whisper-1", model_types=["speech2text"], max_tokens=0))


def test_a_recording_for_a_model_that_takes_none_is_refused_with_what_to_do(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    recording = tmp_path / "order.wav"
    recording.write_bytes(b"RIFF")
    _without_recordings(monkeypatch, None)
    with pytest.raises(RecordingsNotServed, match="gpt-transcribe"):
        GPTSeq2txt("key", "gpt-live-transcribe").transcription(str(recording))
    _without_recordings(monkeypatch, "model_not_found")
    with pytest.raises(openai.NotFoundError):
        GPTSeq2txt("key", "no-such-model").transcription(str(recording))
