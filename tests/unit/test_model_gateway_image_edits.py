"""Image edits on the data plane: OpenAI's SDK on one side, a controlled ``images/edits`` service on the other."""

import asyncio
import dataclasses
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import httpx
import openai
import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers, UploadFile
from starlette.formparsers import MultiPartParser

from api.model_gateway import relay
from api.model_gateway.catalog import UpstreamTarget
from api.model_gateway.multipart import Form, read_form
from api.model_gateway.store import PublicModel, ResolvedModel
from tests.support.model_gateway import _InProcess
from tests.unit.test_model_gateway_relay import _IMAGE_PRICE, _SSE, AUTH, IMAGE_ID, Chunks, Gateway, _image_gateway

EDITS = "/v1/images/edits"
BACKUP_ID = "e" * 32
SEEDREAM_ID = "f" * 32
# Every byte value, line ends and something that looks like a boundary: what a picture may hold.
_CAT = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) + b"\r\n--not-a-boundary\r\n"
_HAT = b"\xff\xd8\xff\xe0" + bytes(reversed(range(256)))
_MASK = b"\x89PNG\r\n\x1a\nmask"
_USAGE = {
    "input_tokens": 350,
    "input_tokens_details": {"text_tokens": 30, "image_tokens": 320},
    "output_tokens": 272,
    "output_tokens_details": {"image_tokens": 272, "text_tokens": 0},
    "total_tokens": 622,
}
_ANSWER = {"created": 1, "data": [{"b64_json": "aGk="}], "size": "1024x1024", "quality": "low", "output_format": "png", "usage": _USAGE}
# The text read at the text rate, the images read and the image made at the image rates.
_COST = 30 * Decimal("0.000005") + 320 * Decimal("0.000008") + 272 * Decimal("0.00003")

Part = tuple[str, str | tuple[str | None, str | None, bytes]]


async def _parts(content_type: str, body: bytes) -> list[Part]:
    """A form's parts as Starlette's own parser reads them: a field's text, or a file's name, type and bytes."""

    async def sent() -> Any:
        yield body

    form = await MultiPartParser(Headers({"content-type": content_type}), sent(), max_part_size=1 << 30).parse()
    return [(name, value if isinstance(value, str) else (value.filename, value.content_type, value.file.read())) for name, value in form.multi_items()]


def _answer(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=_ANSWER)


class Service:
    """An ``images/edits`` service that keeps the parts of every form it is sent."""

    def __init__(self, answer: Callable[[httpx.Request], httpx.Response] = _answer) -> None:
        self.requests: list[httpx.Request] = []
        self.forms: list[list[Part]] = []
        self._answer = answer

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.forms.append(await _parts(request.headers["content-type"], await request.aread()))
        return self._answer(request)


def _gateway(service: Service, **settings: Any) -> Gateway:
    """A gateway whose image model is at a service that has the edits endpoint, as a registered OpenAI model is."""
    gateway = _image_gateway(service, **settings)
    model = gateway.store.models["image-default"]
    gateway.store.models["image-default"] = dataclasses.replace(model, upstream=dataclasses.replace(model.upstream, image_edits=True))
    return gateway


class _Caller(_InProcess):
    """Carries the SDK's requests into the gateway and keeps them, to compare with what the service was sent."""

    def __init__(self, client: TestClient) -> None:
        super().__init__(client)
        self.sent: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return super().handle_request(request)

    def form(self) -> list[Part]:
        request = self.sent[-1]
        return asyncio.run(_parts(request.headers["content-type"], request.content))


@contextmanager
def _sdk(gateway: Gateway) -> Iterator[tuple[openai.OpenAI, _Caller]]:
    with TestClient(gateway.app) as client:
        caller = _Caller(client)
        yield openai.OpenAI(api_key="caller-key", base_url="http://testserver/v1", http_client=httpx.Client(transport=caller), max_retries=0), caller


def _with_model(form: list[Part], model: str) -> list[Part]:
    return [(name, model if name == "model" else value) for name, value in form]


def _files(form: list[Part]) -> list[Part]:
    return [part for part in form if not isinstance(part[1], str)]


def _raw(gateway: Gateway, *, data: dict[str, str], files: list[tuple[str, tuple[str, bytes, str]]]) -> httpx.Response:
    return gateway.call("POST", EDITS, headers=AUTH, data=data, files=files)


def test_an_edit_reaches_the_service_part_for_part_under_the_upstream_model_name():
    service = Service()
    gateway = _gateway(service)

    with _sdk(gateway) as (client, caller):
        made = client.images.edit(
            model="image-default",
            image=[("cat.png", _CAT, "image/png"), ('帽子 "red".jpg', _HAT, "image/jpeg")],
            mask=("mask.png", _MASK, "image/png"),
            prompt="put the hat on the cat",
            size="1024x1024",
            quality="low",
            input_fidelity="high",
            user="u-1",
            extra_body={"a_field_of_next_year": "kept"},
        )
        asked = caller.form()

    # The answer is the service's own, image included; nothing of it is kept here.
    assert (made.data[0].b64_json, made.size, made.usage.total_tokens, made.usage.input_tokens_details.image_tokens) == ("aGk=", "1024x1024", 622, 320)
    sent = service.requests[0]
    assert str(sent.url) == "http://upstream.test/v1/images/edits"
    assert sent.headers["authorization"] == "Bearer upstream-key"
    # The body's length is declared: not every server takes one sent in chunks.
    assert sent.headers["content-length"] == str(len(sent.content)) and "transfer-encoding" not in sent.headers
    # Names, order, file names, content types and bytes as the SDK sent them, the field nobody here knows included.
    assert service.forms == [_with_model(asked, "gpt-image-upstream")]
    assert [name for name, value in asked if not isinstance(value, str)] == ["image[]", "image[]", "mask"]
    assert _files(service.forms[0])[0] == ("image[]", ("cat.png", "image/png", _CAT))
    assert ("a_field_of_next_year", "kept") in service.forms[0]
    record = gateway.only_record()
    assert (record.endpoint, record.model, record.upstream_model_name, record.status_code, record.stream, record.end_user) == ("images.edits", "image-default", "gpt-image-upstream", 200, False, "u-1")
    assert (record.usage.prompt_tokens, record.usage.completion_tokens, record.usage.input_image_tokens, record.usage.output_image_tokens) == (350, 272, 320, 272)
    # The images it was given are counted from the form: the service's usage has their tokens, not their number.
    assert (record.usage.details["input_images"], record.usage.details["mask"], record.usage.details["generated_images"]) == (2, True, 1)
    assert record.cost == _COST


def test_a_streamed_edit_is_passed_on_as_it_comes_and_its_usage_is_logged():
    partial = b'event: image_edit.partial_image\ndata: {"type":"image_edit.partial_image","partial_image_index":0,"b64_json":"QUFB"}\n\n'
    completed = (
        b'event: image_edit.completed\ndata: {"type":"image_edit.completed","b64_json":"'
        + b"QUFB" * (1 << 18)
        + b'","size":"1024x1024","quality":"low","output_format":"png","usage":'
        + json.dumps(_USAGE).encode()
        + b"}\n\n"
    )
    body = partial + completed
    service = Service(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks([body[index : index + 65536] for index in range(0, len(body), 65536)])))
    gateway = _gateway(service)

    with _sdk(gateway) as (client, caller):
        events = list(client.images.edit(model="image-default", image=("cat.png", _CAT, "image/png"), prompt="a hat", stream=True, partial_images=1))
        asked = caller.form()

    assert [event.type for event in events] == ["image_edit.partial_image", "image_edit.completed"]
    assert (len(events[1].b64_json), events[1].usage.total_tokens) == (1 << 20, 622)
    # A form says ``stream`` in a field; it goes on as it came, with the number of previews asked for.
    assert service.forms == [_with_model(asked, "gpt-image-upstream")]
    assert {"stream": "true", "partial_images": "1"}.items() <= {name: value for name, value in asked if isinstance(value, str)}.items()
    record = gateway.only_record()
    assert (record.endpoint, record.stream, record.status_code, record.usage.total_tokens, record.usage.input_image_tokens) == ("images.edits", True, 200, 622, 320)
    assert (record.usage.details["input_images"], record.usage.details["generated_images"], "mask" in record.usage.details) == (1, 1, False)
    assert record.cost == _COST


def test_a_file_field_nobody_here_knows_goes_on_as_a_file():
    service = Service()
    gateway = _gateway(service)

    response = _raw(gateway, data={"prompt": "follow the notes", "model": "image-default"}, files=[("image", ("cat.png", _CAT, "image/png")), ("markup", ("notes.png", _MASK, "image/png"))])

    assert response.status_code == 200 and response.json() == _ANSWER
    # ``image`` is not turned into ``image[]``, ``markup`` is not turned into text, and ``model`` stays where it was.
    assert service.forms == [[("prompt", "follow the notes"), ("model", "gpt-image-upstream"), ("image", ("cat.png", "image/png", _CAT)), ("markup", ("notes.png", "image/png", _MASK))]]
    assert gateway.only_record().usage.details["input_images"] == 1


@pytest.mark.parametrize("declared", [True, False])
def test_an_edit_over_its_limit_is_refused_before_anything_is_sent(declared: bool):
    service = Service()
    gateway = _gateway(service, max_image_request_bytes=2048)
    request = httpx.Request("POST", "http://testserver/", data={"model": "image-default", "prompt": "a hat"}, files=[("image", ("big.png", b"\0" * 4096, "image/png"))])
    body, headers = request.read(), {**AUTH, "content-type": request.headers["content-type"]}

    # Without a declared length the body is counted as it is read.
    response = gateway.call("POST", EDITS, headers=headers, content=body if declared else iter([body[:1500], body[1500:]]))

    assert (response.status_code, response.json()["error"]["code"], response.headers["x-should-retry"]) == (413, "request_too_large", "false")
    assert service.requests == []
    assert (gateway.only_record().status_code, gateway.only_record().error_code) == (413, "request_too_large")


def test_an_edit_may_be_larger_than_a_json_request_may_be():
    service = Service()
    gateway = _gateway(service, max_request_bytes=64)

    response = _raw(gateway, data={"model": "image-default", "prompt": "a hat"}, files=[("image", ("cat.png", _CAT * 16, "image/png"))])

    assert response.status_code == 200
    assert _files(service.forms[0]) == [("image", ("cat.png", "image/png", _CAT * 16))]


def test_an_edit_a_deployment_fails_goes_whole_to_the_next_one():
    large = _CAT * 8192  # Over two megabytes: kept in a temporary file, and read from its start for each deployment.
    service = Service(lambda request: httpx.Response(503, json={"error": {"message": "busy"}}) if request.url.host == "primary.test" else httpx.Response(200, json=_ANSWER))
    gateway = _gateway(service)
    gateway.store.caller = dataclasses.replace(gateway.store.caller, allowed_model_ids=frozenset({IMAGE_ID, BACKUP_ID}))
    gateway.store.models["image-default"] = [
        ResolvedModel(model_id, "image-default", "image_generation", UpstreamTarget(model_id, "OpenAI", name, f"http://{host}/v1", "upstream-key", image_edits=True), price=_IMAGE_PRICE, order=order)
        for order, (model_id, name, host) in enumerate([(IMAGE_ID, "gpt-image-a", "primary.test"), (BACKUP_ID, "gpt-image-b", "backup.test")], start=1)
    ]

    response = _raw(gateway, data={"model": "image-default", "prompt": "a hat"}, files=[("image[]", ("cat.png", large, "image/png")), ("image[]", ("hat.jpg", _HAT, "image/jpeg"))])

    assert response.status_code == 200
    assert [request.url.host for request in service.requests] == ["primary.test", "backup.test"]
    assert [dict(part for part in form if isinstance(part[1], str))["model"] for form in service.forms] == ["gpt-image-a", "gpt-image-b"]
    assert _files(service.forms[0]) == _files(service.forms[1]) == [("image[]", ("cat.png", "image/png", large)), ("image[]", ("hat.jpg", "image/jpeg", _HAT))]
    record = gateway.only_record()
    assert ([attempt.status_code for attempt in record.attempts], record.upstream_model_name, record.cost) == ([503, 200], "gpt-image-b", _COST)


def _seedream(gateway: Gateway) -> None:
    """Add an image model of a service without an edits endpoint, as Ark's are."""
    gateway.store.models["seedream"] = ResolvedModel(
        SEEDREAM_ID, "seedream", "image_generation", UpstreamTarget(SEEDREAM_ID, "VolcEngine", "doubao-seedream-5-5-261028", "http://ark.test/api/v3", "ark-key")
    )
    gateway.store.caller = dataclasses.replace(gateway.store.caller, allowed_model_ids=gateway.store.caller.allowed_model_ids | {SEEDREAM_ID})


_ONE_IMAGE = [("image", ("cat.png", _CAT, "image/png"))]


@pytest.mark.parametrize(
    ("request_options", "status", "code"),
    [
        # A form without a model.
        ({"data": {"prompt": "a hat"}, "files": _ONE_IMAGE}, 400, "missing_model"),
        # The JSON body some gateways take here; OpenAI's SDK sends a form.
        ({"json": {"model": "image-default", "prompt": "a hat", "image": "data:image/png;base64,iVBORw0KGgo="}}, 415, "unsupported_media_type"),
        ({"headers": {"content-type": "multipart/form-data"}, "content": b"--x\r\n"}, 400, "invalid_multipart"),
        # A chat model, and an image model whose service takes the images to work from in the generation request.
        ({"data": {"model": "chat-default", "prompt": "a hat"}, "files": _ONE_IMAGE}, 400, "model_endpoint_mismatch"),
        ({"data": {"model": "seedream", "prompt": "a hat"}, "files": _ONE_IMAGE}, 400, "model_endpoint_mismatch"),
        ({"data": {"model": "nobody-has-this", "prompt": "a hat"}, "files": _ONE_IMAGE}, 404, "model_not_found"),
    ],
)
def test_an_edit_that_cannot_be_relayed_never_reaches_a_service_and_is_logged(request_options: dict[str, Any], status: int, code: str):
    service = Service()
    gateway = _gateway(service)
    _seedream(gateway)
    options = {**request_options, "headers": {**AUTH, **request_options.get("headers", {})}}

    response = gateway.call("POST", EDITS, **options)

    assert (response.status_code, response.json()["error"]["code"], response.headers["x-should-retry"]) == (status, code, "false")
    assert service.requests == []
    assert (gateway.only_record().endpoint, gateway.only_record().status_code, gateway.only_record().error_code) == ("images.edits", status, code)


def test_the_refusal_of_a_model_without_the_endpoint_says_where_its_images_go():
    gateway = _gateway(Service())
    _seedream(gateway)

    response = _raw(gateway, data={"model": "seedream", "prompt": "a hat"}, files=_ONE_IMAGE)

    assert "/v1/images/generations" in response.json()["error"]["message"]


def test_a_refused_edit_is_the_services_verdict_and_costs_nothing():
    refusal = {"error": {"message": "Your request was rejected by the safety system.", "type": "image_generation_user_error", "code": "moderation_blocked"}}
    service = Service(lambda request: httpx.Response(400, json=refusal))
    gateway = _gateway(service)

    response = _raw(gateway, data={"model": "image-default", "prompt": "refused"}, files=_ONE_IMAGE)

    assert (response.status_code, response.json()) == (400, refusal)
    # Asked once: the same form would be refused the same way.
    assert len(service.requests) == 1
    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.error_code, record.cost) == (400, "upstream_rejected", "moderation_blocked", None)
    # What was asked for is still said, with no tokens next to it.
    assert (record.usage.details, record.usage.total_tokens, record.usage.source) == ({"input_images": 1}, None, "unavailable")


@pytest.mark.parametrize("answer", [_answer, lambda request: httpx.Response(500, json={"error": {"message": "broken"}})])
def test_the_files_of_an_edit_are_given_back_however_it_ends(answer: Callable[[httpx.Request], httpx.Response], monkeypatch: pytest.MonkeyPatch):
    forms: list[Form] = []

    async def reading(request: Any, limit: int) -> Form:
        forms.append(await read_form(request, limit))
        return forms[-1]

    monkeypatch.setattr(relay, "read_form", reading)
    gateway = _gateway(Service(answer))

    _raw(gateway, data={"model": "image-default", "prompt": "a hat"}, files=[("image", ("cat.png", _CAT * 8192, "image/png")), ("mask", ("mask.png", _MASK, "image/png"))])

    uploads = [value for _, value in forms[0].parts if isinstance(value, UploadFile)]
    assert len(uploads) == 2 and all(upload.file.closed for upload in uploads)


def test_models_endpoint_says_which_image_models_take_images_to_work_from():
    gateway = _gateway(Service())

    async def listed(caller: Any) -> list[PublicModel]:
        # OpenAI's take them on the edits endpoint, Ark's in the generation request; for another service the gateway carries none.
        return [
            PublicModel(name, 1700000000, endpoints=("image_generation",), provider=provider) for name, provider in [("gpt-image", "OpenAI"), ("seedream", "VolcEngine"), ("elsewhere", "SILICONFLOW")]
        ]

    gateway.store.visible_models = listed  # type: ignore[method-assign]

    modalities = {model["id"]: model["architecture"]["modality"] for model in gateway.call("GET", "/v1/models", headers=AUTH).json()["data"]}

    assert modalities == {"gpt-image": "text+image->image", "seedream": "text+image->image", "elsewhere": "text->image"}
