"""Transcriptions of recordings: OpenAI's SDK on one side, a controlled ``audio/transcriptions`` service on the other.

The answers are the ones OpenAI's service gave on 2026-12-24, shortened.
"""

import dataclasses
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import openai
import pytest

from api.model_gateway.catalog import UpstreamTarget
from api.model_gateway.pricing import ModelPrice, Rates, default_table
from api.model_gateway.store import PublicModel, ResolvedModel
from api.model_gateway.usage import UNAVAILABLE
from tests.unit.test_model_gateway_image_edits import Service, _files, _sdk, _with_model
from tests.unit.test_model_gateway_relay import AUTH, Chunks, Gateway

URL = "/v1/audio/transcriptions"
SPEECH_ID, BACKUP_ID = "5" * 32, "6" * 32
# Every byte value, line ends and something that looks like a boundary: what a recording may hold.
_WAV = b"RIFF\x24\x08\x00\x00WAVEfmt " + bytes(range(256)) + b"\r\n--not-a-boundary\r\n"
_TEXT = "Please ship the order on Tuesday."
_ANSWER = {"text": _TEXT, "languages": [{"code": "en"}], "usage": {"type": "duration", "seconds": 8}}
_PER_SECOND = Decimal("0.000075")
_BY_TIME = ModelPrice(base=Rates(input=Decimal(0)), per_second=_PER_SECOND)
_EVENTS = (
    b'data: {"type":"transcript.text.delta","delta":"Please ship"}\r\n\r\n'
    b'data: {"type":"transcript.text.delta","delta":" the order on Tuesday."}\r\n\r\n'
    b'data: {"type":"transcript.text.done","text":"Please ship the order on Tuesday.","usage":{"type":"duration","seconds":8}}\r\n\r\n'
)


def _json(answer: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(200, json=answer)


def _model(model_id: str = SPEECH_ID, host: str = "upstream.test", upstream_name: str = "gpt-transcribe", price: ModelPrice | None = _BY_TIME) -> ResolvedModel:
    return ResolvedModel(model_id, "speech", "speech2text", UpstreamTarget(model_id, "OpenAI", upstream_name, f"http://{host}/v1", "upstream-key"), price=price)


def _gateway(service: Service, *models: ResolvedModel, **settings: Any) -> Gateway:
    gateway = Gateway(service, **settings)
    gateway.store.models["speech"] = list(models) if len(models) > 1 else (models or (_model(),))[0]
    gateway.store.caller = dataclasses.replace(gateway.store.caller, allowed_model_ids=gateway.store.caller.allowed_model_ids | {SPEECH_ID, BACKUP_ID})
    return gateway


def _ask(gateway: Gateway, **fields: Any) -> httpx.Response:
    return gateway.call("POST", URL, headers=AUTH, data={"model": "speech", **fields}, files=[("file", ("order.wav", _WAV, "audio/wav"))])


def test_a_recording_reaches_the_service_part_for_part_under_the_upstream_model_name():
    service = Service(_json(_ANSWER))
    gateway = _gateway(service)

    with _sdk(gateway) as (client, caller):
        made = client.audio.transcriptions.create(
            model="speech",
            file=('订单 "a".wav', _WAV, "audio/wav"),
            prompt="orders",
            temperature=0.2,
            include=["logprobs"],
            chunking_strategy="auto",
            extra_body={"languages": ["en", "de"], "keywords": ["Tuesday"], "a_field_of_next_year": "kept"},
        )
        asked = caller.form()

    assert made.text == _TEXT and made.usage.seconds == 8
    sent = service.requests[0]
    assert str(sent.url) == "http://upstream.test/v1/audio/transcriptions"
    assert sent.headers["authorization"] == "Bearer upstream-key" and "transfer-encoding" not in sent.headers
    assert service.forms[0] == _with_model(asked, "gpt-transcribe")
    assert _files(service.forms[0])[0][1][2] == _WAV
    record = gateway.only_record()
    assert (record.endpoint, record.model, record.upstream_model_name, record.status_code, record.stream) == ("audio.transcriptions", "speech", "gpt-transcribe", 200, False)
    # Charged by the time the service reported, with no tokens made up; the size of the recording is kept, nothing it says.
    assert (record.usage.audio_seconds, record.usage.total_tokens, record.cost) == (8, None, 8 * _PER_SECOND)
    assert record.usage.details == {"audio_bytes": len(_WAV), "audio_seconds": 8}


def test_the_answer_is_passed_on_byte_for_byte():
    body = b'{ "text" : "Bestellung f\\u00fcr Dienstag" ,"usage":{"seconds":3,"type":"duration"}}'
    gateway = _gateway(Service(lambda request: httpx.Response(200, headers={"content-type": "application/json"}, content=body)))

    assert _ask(gateway).content == body
    assert gateway.only_record().usage.audio_seconds == 3


def test_plain_text_is_taken_from_an_answer_that_reports_its_usage():
    """OpenAI's plain text comes without usage, which would leave the call without a cost."""
    service = Service(_json(_ANSWER))
    gateway = _gateway(service)

    with _sdk(gateway) as (client, _caller):
        made = client.audio.transcriptions.create(model="speech", file=("order.wav", _WAV, "audio/wav"), response_format="text")
    response = _ask(gateway, response_format="text")

    assert made == _TEXT + "\n"
    assert (response.text, response.headers["content-type"]) == (_TEXT + "\n", "text/plain; charset=utf-8")
    assert dict(part for part in service.forms[0] if isinstance(part[1], str))["response_format"] == "json"
    assert [record.cost for record in gateway.store.records] == [8 * _PER_SECOND] * 2


@pytest.mark.parametrize("ending", [b"data: [DONE]\r\n\r\n", b""], ids=["done", "closed by the service"])
def test_a_streamed_transcription_is_passed_on_as_it_comes_and_its_usage_is_logged(ending: bytes):
    body = _EVENTS + ending
    chunks = [body[index : index + 50] for index in range(0, len(body), 50)]
    gateway = _gateway(Service(lambda request: httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"}, stream=Chunks(chunks))))

    with _sdk(gateway) as (client, _caller):
        with client.audio.transcriptions.create(model="speech", file=("order.wav", _WAV, "audio/wav"), stream=True) as events:
            seen = [event.type for event in events]
    raw = _ask(gateway, stream="true")

    assert seen == ["transcript.text.delta", "transcript.text.delta", "transcript.text.done"]
    assert raw.content == body
    for record in gateway.store.records:
        assert (record.stream, record.status_code, record.error_type, record.usage.audio_seconds, record.cost) == (True, 200, None, 8, 8 * _PER_SECOND)
        assert record.first_token_ms is not None


def test_a_service_that_counts_tokens_is_charged_by_them_with_audio_at_its_own_rate():
    usage = {"type": "tokens", "input_tokens": 114, "input_token_details": {"text_tokens": 14, "audio_tokens": 100}, "output_tokens": 45, "total_tokens": 159}
    price = ModelPrice(base=Rates(input=Decimal("0.0000025"), output=Decimal("0.00001"), input_audio=Decimal("0.000006")), per_second=Decimal("0.0001"))
    gateway = _gateway(Service(_json({"text": _TEXT, "usage": usage})), _model(price=price))

    _ask(gateway)

    record = gateway.only_record()
    assert (record.usage.prompt_tokens, record.usage.completion_tokens, record.usage.total_tokens, record.usage.input_audio_tokens) == (114, 45, 159, 100)
    # The price for time is for answers that report time; nothing is charged twice.
    assert record.cost == 14 * Decimal("0.0000025") + 100 * Decimal("0.000006") + 45 * Decimal("0.00001")


@pytest.mark.parametrize(
    ("answer", "seconds"),
    [
        # Services that follow Whisper's own server report no usage, but the verbose answer says how long the recording was.
        ({"task": "transcribe", "language": "english", "duration": 7.08, "text": _TEXT, "segments": []}, Decimal("7.08")),
        ({"text": _TEXT}, None),
        ({"text": _TEXT, "usage": {"type": "duration", "seconds": True}}, None),
        ({"text": _TEXT, "usage": {"type": "duration", "seconds": -1}}, None),
    ],
)
def test_a_service_that_reports_no_usage_leaves_it_unknown_unless_it_says_how_long_the_recording_was(answer: dict[str, Any], seconds: Decimal | None):
    gateway = _gateway(Service(_json(answer)))

    assert _ask(gateway, response_format="verbose_json").json() == answer

    record = gateway.only_record()
    assert record.usage.audio_seconds == seconds
    assert record.cost == (seconds * _PER_SECOND if seconds is not None else None)
    assert record.usage.source == ("reported" if seconds is not None else "unavailable")


def test_subtitles_are_passed_on_and_their_usage_stays_unknown():
    subtitles = "1\n00:00:00,000 --> 00:00:02,000\nPlease ship the order\n\n"
    service = Service(lambda request: httpx.Response(200, headers={"content-type": "text/plain; charset=utf-8"}, text=subtitles))
    gateway = _gateway(service, _model(upstream_name="whisper-1"))

    response = _ask(gateway, response_format="srt")

    assert (response.text, response.headers["content-type"]) == (subtitles, "text/plain; charset=utf-8")
    assert dict(part for part in service.forms[0] if isinstance(part[1], str))["response_format"] == "srt"
    assert gateway.only_record().usage.source == UNAVAILABLE.source


def test_a_model_for_live_audio_is_refused_with_the_place_to_call_it():
    service = Service(_json(_ANSWER))
    gateway = _gateway(service, _model(upstream_name="gpt-live-transcribe"))

    response = _ask(gateway)

    error = response.json()["error"]
    assert (response.status_code, error["code"], error["param"]) == (400, "model_endpoint_mismatch", "model")
    assert "/v1/realtime?intent=transcription" in error["message"]
    assert service.requests == []
    assert gateway.only_record().error_code == "model_endpoint_mismatch"


def test_a_recording_a_deployment_fails_on_goes_whole_to_the_next_one():
    service = Service(lambda request: httpx.Response(503) if request.url.host == "upstream.test" else httpx.Response(200, json=_ANSWER))
    # The first is tried first; the third takes no recordings and is not asked.
    first, second = dataclasses.replace(_model(), order=1), dataclasses.replace(_model(BACKUP_ID, "backup.test"), order=2)
    gateway = _gateway(service, dataclasses.replace(_model("7" * 32, "live.test", "gpt-live-transcribe"), order=0), first, second)

    assert _ask(gateway).json() == _ANSWER

    assert [request.url.host for request in service.requests] == ["upstream.test", "backup.test"]
    assert service.forms[0] == service.forms[1]
    record = gateway.only_record()
    assert ([attempt.status_code for attempt in record.attempts], record.upstream_model_id) == ([503, 200], BACKUP_ID)


def test_the_services_refusal_is_its_own_and_costs_nothing():
    refusal = {"error": {"message": "Audio file might be corrupted or unsupported", "type": "invalid_request_error", "param": "file", "code": "invalid_value"}}
    gateway = _gateway(Service(lambda request: httpx.Response(400, json=refusal)))

    with _sdk(gateway) as (client, _caller), pytest.raises(openai.BadRequestError) as raised:
        client.audio.transcriptions.create(model="speech", file=("order.wav", b"", "audio/wav"), response_format="text")

    assert raised.value.code == "invalid_value"
    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.error_code, record.cost) == (400, "upstream_rejected", "invalid_value", None)


def test_a_recording_over_its_limit_is_refused_and_a_voice_sample_may_be_large():
    service = Service(_json(_ANSWER))
    gateway = _gateway(service, max_audio_request_bytes=3 << 20, max_image_request_bytes=1024)
    # Samples of the speakers' voices are fields, not files: data URLs of up to ten seconds of audio.
    sample = "data:audio/wav;base64," + "QUJD" * (400 << 10)

    accepted = _ask(gateway, **{"known_speaker_names[]": "agent", "known_speaker_references[]": sample})
    refused = gateway.call("POST", URL, headers=AUTH, data={"model": "speech"}, files={"file": ("long.wav", bytes(3 << 20), "audio/wav")})

    assert accepted.status_code == 200 and ("known_speaker_references[]", sample) in service.forms[0]
    assert (refused.status_code, refused.json()["error"]["code"], len(service.requests)) == (413, "request_too_large", 1)


@pytest.mark.parametrize("name", ["model", "response_format", "stream", "user"])
@pytest.mark.parametrize("filename", ["", "x.txt"])
def test_a_field_the_gateway_acts_on_cannot_be_disguised_as_a_file(name: str, filename: str):
    """A service that takes a part with an empty file name for a field would run a model the key was never checked for."""
    service = Service(_json(_ANSWER))
    gateway = _gateway(service)
    fields = [("model", "speech"), ("file", _WAV)]
    parts = [f'--x\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n\r\nexpensive-upstream\r\n'.encode()]
    parts += [
        f'--x\r\nContent-Disposition: form-data; name="{field}"'.encode()
        + (b'; filename="a.wav"' if field == "file" else b"")
        + b"\r\n\r\n"
        + (value if isinstance(value, bytes) else value.encode())
        + b"\r\n"
        for field, value in fields
    ]

    response = gateway.call("POST", URL, headers={**AUTH, "content-type": "multipart/form-data; boundary=x"}, content=b"".join(parts) + b"--x--\r\n")

    error = response.json()["error"]
    assert (response.status_code, error["code"], error["param"]) == (400, "invalid_multipart", name)
    assert service.requests == []


def test_models_endpoint_says_which_models_take_audio():
    gateway = _gateway(Service())

    async def listed(caller: Any) -> list[PublicModel]:
        return [PublicModel("speech", 1700000000, endpoints=("speech2text",)), PublicModel("omni", 1700000000, endpoints=("chat", "speech2text")), PublicModel("chat", 1700000000)]

    gateway.store.visible_models = listed  # type: ignore[method-assign]

    models = {model["id"]: model["architecture"] for model in gateway.call("GET", "/v1/models", headers=AUTH).json()["data"]}

    # OpenRouter's names for such a model.
    assert models["speech"] == {"modality": "audio->transcription", "input_modalities": ["audio"], "output_modalities": ["transcription"]}
    assert models["omni"]["modality"] == "text+audio->text+transcription"
    assert models["chat"]["modality"] == "text->text"


def test_the_prices_of_openais_current_speech_models_are_known():
    table = default_table()

    for name, per_minute in (("gpt-transcribe", "0.0045"), ("gpt-live-transcribe", "0.017")):
        price = table.lookup("OpenAI", name)
        assert price is not None and price.per_second is not None and price.timed
        assert round(price.per_second * 60, 6) == Decimal(per_minute)
        assert price.cost(None, None, audio_seconds=Decimal(60)) == price.per_second * 60
        # Neither tokens nor time were reported: the cost is unknown, not zero.
        assert price.cost(None, None) is None


def test_a_machines_time_is_not_taken_for_a_price_of_audio():
    from api.model_gateway.pricing import price_from_entry

    hosted = {"mode": "chat", "input_cost_per_second": 0.0095, "output_cost_per_second": 0.0095}
    assert price_from_entry(hosted) is None
    speech = price_from_entry({**hosted, "mode": "audio_transcription", "output_cost_per_second": 0.0})
    assert speech is not None and speech.per_second == Decimal("0.0095")


def test_logged_details_are_plain_json():
    gateway = _gateway(Service(_json({"text": "", "usage": {"type": "duration", "seconds": 1.5}})))
    _ask(gateway)
    assert json.loads(json.dumps(gateway.only_record().usage.details))["audio_seconds"] == 1.5
