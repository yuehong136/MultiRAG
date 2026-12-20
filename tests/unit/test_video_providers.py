"""Video request contracts at the HTTP boundary, including cancellation and signed downloads."""

import base64
import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth.transport.requests import Request
from PIL import Image

from common import video_providers
from common.video_protocol import VIDEO_MODELS, FirstFrame, VideoError, VideoProgress, VideoSpec, VideoTarget
from common.video_providers import get_client

_KLING = "https://api-beijing.klingai.com"
_KLING_LINK = "https://v1-kling.klingai.com/test.mp4?sig=private%2Ftest"
_KLING_TARGET = VideoTarget("Kling", "kling-4.0", "kling-test-key")
_ARK = "https://ark.cn-beijing.volces.com/api/v3"
_TASKS = _ARK + "/contents/generations/tasks"
_LINK = "https://ark-content-generation-cn-beijing.tos-cn-beijing.volces.com/test.mp4?signature=private%2Ftest"
_MP4 = b"\0\0\0\x18ftypmp42" + b"\0" * 150000
_OMNI = "https://aiplatform.googleapis.com/v1beta1/projects/test-project/locations/global/interactions"
_CONTROL = _OMNI.replace("v1beta1", "v1")
_FRAME = FirstFrame(b"frame", "image/png")
_TARGET = VideoTarget("VolcEngine", VIDEO_MODELS["VolcEngine"][0], "ark-test-key")


class _Response:
    def __init__(self, data: dict[str, Any] | bytes, status: int = 200, *, encoding: str = "identity", length: int | None = None) -> None:
        self.content_type = "video/mp4" if isinstance(data, bytes) else "application/json"
        self.data = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.status = status
        self.content_length = length
        self.headers = {"Content-Encoding": encoding}
        self.content = self
        self.closed = False

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        for start in range(0, len(self.data), size):
            yield self.data[start : start + size]

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.closed = True


class _Wire:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.responses: list[_Response | Exception] = []
        self.oauth_calls = 0


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> _Wire:
    wire = _Wire()

    async def send(session: aiohttp.ClientSession, method: str, url: Any, **kwargs: Any) -> _Response:
        assert kwargs.get("allow_redirects") is False
        assert session.trust_env is False and isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        assert session.timeout.total and session.timeout.sock_read
        auth = kwargs.get("headers", {}).get("Authorization")
        if str(url).startswith(_ARK):
            assert auth == "Bearer ark-test-key"
        elif str(url).startswith(_KLING + "/"):
            assert auth == "Bearer kling-test-key"
        elif str(url).startswith("https://aiplatform.googleapis.com/"):
            assert auth == "Bearer google-test-token"
        else:
            assert str(url) in (_LINK, _KLING_LINK) and auth is None
        wire.requests.append((method, str(url), kwargs.get("json")))
        response = wire.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def oauth(_self: Request, **kwargs: Any) -> Any:
        wire.oauth_calls += 1
        assert kwargs["url"] == "https://oauth2.googleapis.com/token" and kwargs["method"] == "POST"
        assert kwargs["allow_redirects"] is False and kwargs["timeout"]
        assert b"assertion=" in kwargs["body"]
        return SimpleNamespace(status=200, data=b'{"access_token":"google-test-token","expires_in":3600}')

    monkeypatch.setattr(aiohttp.ClientSession, "_request", send)
    monkeypatch.setattr(Request, "__call__", oauth)
    return wire


@pytest.fixture(scope="module")
def service_account() -> str:
    # Exercise actual Google credential parsing and grant signing without a real account.
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return json.dumps(
        {"type": "service_account", "project_id": "test-project", "client_email": "test@example.invalid", "private_key": pem.decode(), "token_uri": "https://oauth2.googleapis.com/token"}
    )


def _google(key: str) -> VideoTarget:
    return VideoTarget("Google Cloud", "gemini-omni-1.2-flash", key)


async def _read(progress: VideoProgress) -> bytes:
    assert progress.stream
    return b"".join([part async for part in progress.stream()])


@pytest.mark.parametrize("flash", [False, True])
async def test_seedance_submit_once_then_stream_without_credentials(wire: _Wire, flash: bool, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    model = VIDEO_MODELS["VolcEngine"][int(flash)]
    key = json.dumps({"ark_api_key": "ark-test-key", "ep_id": "ignore-chat-endpoint"}) if flash else "ark-test-key"
    target = VideoTarget("VolcEngine", model, key, _ARK + "/")
    wire.responses.extend(
        [
            _Response({"data": []}),
            _Response({"id": "cgt-test"}),
            _Response({"id": "cgt-test", "status": "running"}),
            _Response({"id": "cgt-test", "status": "succeeded", "content": {"video_url": _LINK}, "usage": {"completion_tokens": 123}}),
            _Response(_MP4),
        ]
    )
    spec = VideoSpec("move", 10, "720x1280", _FRAME) if flash else VideoSpec("move")
    content: list[dict[str, Any]] = [{"type": "text", "text": "move"}]
    if flash:
        content.append({"type": "image_url", "role": "first_frame", "image_url": {"url": "data:image/png;base64,ZnJhbWU="}})
    async with aclosing(get_client(target)) as client:
        await client.verify()
        submitted = await client.submit(spec)
        assert submitted.state == "queued" and submitted.operation_id == "cgt-test"
        assert (await client.poll(submitted.operation_id)).state == "running"
        done = await client.poll(submitted.operation_id)
        assert done.state == "succeeded" and done.total_tokens == 123 and done.cost_usd is None
        assert await _read(done) == _MP4
    assert wire.requests == [
        ("GET", _ARK + "/models", None),
        ("POST", _TASKS, {"model": model, "content": content, "resolution": "720p", "ratio": "adaptive" if flash else "16:9", "duration": spec.seconds}),
        ("GET", _TASKS + "/cgt-test", None),
        ("GET", _TASKS + "/cgt-test", None),
        ("GET", _LINK, None),
    ]
    assert "private" not in caplog.text + repr(done) and key not in repr(target)


@pytest.mark.parametrize("initial", ["running", "queued", "succeeded", "failed", "expired", "cancelled"])
async def test_ark_only_deletes_queued_job_then_checks_actual_status(wire: _Wire, initial: str) -> None:
    wire.responses.append(_Response({"id": "id", "status": initial}))
    if initial == "queued":
        wire.responses.extend([_Response({}), _Response({"id": "id", "status": "cancelled"})])
    async with aclosing(get_client(_TARGET)) as client:
        status = await client.cancel("id")
    assert status.state == ("cancelled" if initial == "queued" else initial)
    assert [r[0] for r in wire.requests] == (["GET", "DELETE", "GET"] if initial == "queued" else ["GET"])


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1/a", _LINK.replace(".com/", ".com.evil/"), _LINK.replace(".com/", ".com@other/"), _LINK + "#secret", _LINK + "\n", _LINK.replace(".com/", ".com:8000/")]
)
async def test_reject_other_download_origins_before_connecting(wire: _Wire, url: str) -> None:
    wire.responses.append(_Response({"id": "id", "status": "succeeded", "content": {"video_url": url}}))
    async with aclosing(get_client(_TARGET)) as client:
        with pytest.raises(VideoError, match="video_upstream_invalid_response"):
            await _read(await client.poll("id"))
    assert len(wire.requests) == 1


@pytest.mark.parametrize("response", [_Response(_MP4, 302), _Response(_MP4, encoding="gzip"), _Response(_MP4, length=4), _Response(_MP4), aiohttp.ClientError(_LINK)])
async def test_download_size_redirect_transport_or_encoding_error(wire: _Wire, monkeypatch: pytest.MonkeyPatch, response: Any, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(video_providers, "MAX_VIDEO_BYTES", 100000)
    wire.responses.extend([_Response({"id": "id", "status": "succeeded", "content": {"video_url": _LINK}}), response])
    async with aclosing(get_client(_TARGET)) as client:
        with pytest.raises(VideoError) as caught:
            await _read(await client.poll("id"))
    assert "private" not in caplog.text + str(caught.value)
    assert len(wire.requests) == 2
    if isinstance(response, _Response):
        assert response.closed


@pytest.mark.parametrize("framed", [False, True])
async def test_omni_stores_background_interaction_and_reads_only_video_output(wire: _Wire, service_account: str, framed: bool) -> None:
    key = json.dumps({"google_service_account_key": service_account, "google_project_id": "test-project", "google_region": "global"}) if framed else service_account
    wire.responses.extend(
        [
            _Response({"interaction_metadatas": []}),
            _Response({"id": "projects/test-project/locations/global/interactions/v1_ID", "status": "in_progress"}),
            _Response(
                {
                    "id": "v1_ID",
                    "status": "completed",
                    "usage": {"total_tokens": 456},
                    "steps": [
                        {"type": "user_input", "content": [{"type": "video", "mime_type": "video/mp4", "data": "ignore"}]},
                        {"type": "model_output", "content": [{"type": "text", "text": "ignore"}, {"type": "video", "mime_type": "video/mp4", "data": base64.b64encode(_MP4).decode()}]},
                    ],
                }
            ),
        ]
    )
    spec = VideoSpec("tide", 10, "720x1280", _FRAME) if framed else VideoSpec("tide")
    async with aclosing(get_client(_google(key))) as client:
        await client.verify()
        job = await client.submit(spec)
        assert job.operation_id == "v1_ID" and job.state == "running"
        done = await client.poll(job.operation_id)
        assert done.state == "succeeded" and done.total_tokens == 456 and await _read(done) == _MP4
    inputs = [{"type": "text", "text": "tide"}]
    if framed:
        inputs.append({"type": "image", "data": "ZnJhbWU=", "mime_type": "image/png"})
    assert wire.oauth_calls == 1
    assert wire.requests == [
        ("GET", _CONTROL + "?page_size=1", None),
        (
            "POST",
            _OMNI,
            {
                "model": "gemini-omni-1.2-flash",
                "background": True,
                "store": True,
                "input": inputs,
                "generation_config": {"video_config": {"task": "image_to_video" if framed else "text_to_video"}},
                "response_format": [{"type": "video", "resolution": "720p", "delivery": "inline", "duration": f"{spec.seconds}s", "aspect_ratio": "9:16" if framed else "16:9"}],
            },
        ),
        ("GET", _OMNI + "/v1_ID", None),
    ]


async def test_seedance_rechecks_cancel_race_without_claiming_success(wire: _Wire) -> None:
    queued = {"id": "id", "status": "queued"}
    wire.responses.extend(
        [
            _Response(queued),
            _Response({}, 400),
            _Response({"id": "id", "status": "running"}),
            _Response(queued),
            _Response({}, 403),
            _Response(queued),
            _Response(queued),
            _Response({}),
            _Response({}, 404),
        ]
    )
    async with aclosing(get_client(_TARGET)) as client:
        assert (await client.cancel("id")).state == "running"
        with pytest.raises(VideoError, match="video_upstream_rejected"):
            await client.cancel("id")
        with pytest.raises(VideoError, match="video_upstream_rejected"):
            await client.cancel("id")
    assert [request[0] for request in wire.requests] == ["GET", "DELETE", "GET"] * 3


async def test_unrecognised_and_cross_project_responses_cannot_replace_a_job(wire: _Wire, service_account: str) -> None:
    wire.responses.extend(
        [
            _Response({"id": "foreign", "status": "succeeded"}),
            _Response({"id": "id", "status": "unknown"}),
            _Response({"id": "projects/other/locations/global/interactions/id", "status": "completed"}),
            _Response({"id": "id", "status": "unknown"}),
        ]
    )
    for target in (_TARGET, _google(service_account)):
        async with aclosing(get_client(target)) as client:
            for _ in range(2):
                with pytest.raises(VideoError, match="video_upstream_invalid_response"):
                    await client.poll("id")
    assert [request[0] for request in wire.requests] == ["GET"] * 4


async def test_omni_cancel_race_and_partial_usage(wire: _Wire, service_account: str) -> None:
    wire.responses.extend(
        [_Response({"id": "id", "status": "cancelled", "usage": {"total_tokens": 20}}), _Response({}, 409), _Response({"id": "other", "status": "failed", "usage": {"total_tokens": False}})]
    )
    async with aclosing(get_client(_google(service_account))) as client:
        job = await client.cancel("id")
        assert job.state == "cancelled" and job.total_tokens == 20
        job = await client.cancel("other")
        assert job.state == "failed" and job.error_code == "video_generation_failed" and job.total_tokens is None
    assert wire.requests == [("POST", _CONTROL + "/id/cancel", {}), ("POST", _CONTROL + "/other/cancel", {}), ("GET", _OMNI + "/other", None)]


@pytest.mark.parametrize("data", ["@bad", "YQ==YQ==", "", base64.b64encode(b"a" * 17).decode()])
async def test_invalid_or_oversized_inline_video(wire: _Wire, service_account: str, monkeypatch: pytest.MonkeyPatch, data: str) -> None:
    monkeypatch.setattr(video_providers, "MAX_VIDEO_BYTES", 16)
    wire.responses.append(_Response({"id": "id", "status": "completed", "steps": [{"type": "model_output", "content": [{"type": "video", "mime_type": "video/mp4", "data": data}]}]}))
    async with aclosing(get_client(_google(service_account))) as client:
        with pytest.raises(VideoError):
            await _read(await client.poll("id"))


async def test_untrusted_project_region_token_uri_or_local_adc_never_get_network_access(wire: _Wire, service_account: str) -> None:
    for key in (
        service_account.replace("oauth2.googleapis.com", "attacker.invalid"),
        service_account.replace("test-project", "../bad"),
        json.dumps({"google_service_account_key": "e30=", "google_project_id": "my-project"}),
        json.dumps({"google_service_account_key": service_account, "google_project_id": "test-project", "google_region": "us-central1"}),
    ):
        with pytest.raises(VideoError):
            async with aclosing(get_client(_google(key))) as client:
                await client.verify()
    assert not wire.requests and not wire.oauth_calls


@pytest.mark.parametrize("response", [_Response({"id": "../bad"}), _Response({"error": "secret"}, 400), _Response({}, 307), _Response({}, 503), TimeoutError("secret")])
async def test_failed_submit_never_reposts(wire: _Wire, response: Any) -> None:
    wire.responses.append(response)
    async with aclosing(get_client(_TARGET)) as client:
        with pytest.raises(VideoError) as caught:
            await client.submit(VideoSpec("secret"))
    assert "secret" not in str(caught.value)
    assert len(wire.requests) == 1


async def test_bad_inputs_are_rejected_locally(wire: _Wire) -> None:
    for target in (VideoTarget("VolcEngine", _TARGET.model, "key", _ARK + ".evil"), _google("broken"), VideoTarget("VolcEngine", "unsupported", "key")):
        with pytest.raises(VideoError):
            get_client(target)
    async with aclosing(get_client(_TARGET)) as client:
        for token in ("..", "bad?x", "a/b", "bad%2fid"):
            with pytest.raises(VideoError):
                await client.poll(token)
        for spec in (VideoSpec(""), VideoSpec("test", 3), VideoSpec("test", first_frame=FirstFrame(b"bad", "image/svg+xml"))):
            with pytest.raises(VideoError):
                await client.submit(spec)
    assert not wire.requests


@pytest.mark.parametrize("roles", [("first_frame", "last_frame"), ("reference_image", "reference_image")])
async def test_seedance_four_second_direction(wire: _Wire, roles: tuple[str, str]) -> None:
    other = FirstFrame(b"two", "image/jpeg")
    refs = roles[0] == "reference_image"
    spec = VideoSpec("move", 4, first_frame=None if refs else _FRAME, last_frame=None if refs else other, references=(_FRAME, other) if refs else (), resolution="480p", generate_audio=False)
    wire.responses.extend([_Response({"id": "cgt-test"}), _Response({"id": "cgt-test", "status": "succeeded", "usage": {"completion_tokens": 12, "total_tokens": 13}})])
    async with aclosing(get_client(_TARGET)) as client:
        start = await client.submit(spec)
        assert (await client.poll(start.operation_id)).total_tokens == 12
    assert wire.requests[0][2] == {
        "model": _TARGET.model,
        "duration": 4,
        "resolution": "480p",
        "ratio": "16:9" if refs else "adaptive",
        "generate_audio": False,
        "content": [
            {"type": "text", "text": "move"},
            {"type": "image_url", "role": roles[0], "image_url": {"url": "data:image/png;base64,ZnJhbWU="}},
            {"type": "image_url", "role": roles[1], "image_url": {"url": "data:image/jpeg;base64,dHdv"}},
        ],
    }


async def test_unsupported_combinations_never_dispatch(wire: _Wire, service_account: str) -> None:
    async with aclosing(get_client(_TARGET)) as client:
        for spec in [VideoSpec("x", last_frame=_FRAME), VideoSpec("x", first_frame=_FRAME, references=(_FRAME,)), VideoSpec("x", references=(_FRAME,) * 5), VideoSpec("x", 31)]:
            with pytest.raises(VideoError, match="invalid_video_request"):
                await client.submit(spec)
    async with aclosing(get_client(_google(service_account))) as client:
        with pytest.raises(VideoError, match="invalid_video_request"):
            await client.submit(VideoSpec("x", first_frame=_FRAME, last_frame=_FRAME))
    assert not wire.requests


async def test_kling_metadata_submit_poll_and_signed_download(wire: _Wire) -> None:
    task = {"id": "clip_1", "status": "submitted"}
    result = {**task, "status": "succeeded", "outputs": [{"type": "video", "url": _KLING_LINK}]}
    wire.responses.extend(
        [
            _Response({"code": 0, "data": []}),
            _Response({"code": 0, "data": task}),
            _Response({"code": 0, "data": [{**task, "status": "processing"}]}),
            _Response({"code": 0, "data": [result]}),
            _Response(_MP4),
        ]
    )
    async with aclosing(get_client(_KLING_TARGET)) as client:
        await client.verify()
        assert await client.submit(VideoSpec("sunrise", 10, "2160x3840")) == VideoProgress("clip_1", "queued")
        assert (await client.poll("clip_1")).state == "running"
        assert await _read(await client.poll("clip_1")) == _MP4
        with pytest.raises(VideoError, match="video_cancel_unsupported"):
            await client.cancel("clip_1")
    assert wire.requests[0][0] == "GET" and wire.requests[0][1].startswith(_KLING + "/tasks?external_task_ids=")
    query = ("GET", _KLING + "/tasks?task_ids=clip_1", None)
    assert wire.requests[1:] == [
        ("POST", _KLING + "/text-to-video/kling-4.0", {"prompt": "sunrise", "settings": {"duration": 10, "resolution": "4k", "aspect_ratio": "9:16"}}),
        query,
        query,
        ("GET", _KLING_LINK, None),
    ]


async def test_kling_flash_frame_follows_image_and_rejects_high_resolution_locally(wire: _Wire) -> None:
    buf = BytesIO()
    Image.new("RGB", (300, 400)).save(buf, "PNG")
    wire.responses.append(_Response({"code": 0, "data": {"id": "clip", "status": "processing"}}))
    async with aclosing(get_client(VideoTarget("Kling", "kling-4.0-flash", "kling-test-key"))) as client:
        with pytest.raises(VideoError, match="invalid_video_request"):
            await client.submit(VideoSpec("move", 5, "1920x1080"))
        with pytest.raises(VideoError, match="invalid_video_frame"):
            await client.submit(VideoSpec("move", first_frame=_FRAME))
        assert (await client.submit(VideoSpec("move", first_frame=FirstFrame(buf.getvalue(), "image/png")))).state == "running"
    assert wire.requests == [
        (
            "POST",
            _KLING + "/image-to-video/kling-4.0-flash",
            {
                "contents": [{"type": "prompt", "text": "move"}, {"type": "first_frame", "url": base64.b64encode(buf.getvalue()).decode()}],
                "settings": {"duration": 5, "resolution": "720p"},
            },
        )
    ]


@pytest.mark.parametrize(("code", "error"), [(1102, "provider_quota"), (1201, "video_upstream_rejected")])
async def test_kling_rejection_is_safe_and_never_retried(wire: _Wire, code: int, error: str) -> None:
    wire.responses.append(_Response({"code": code, "message": "private"}, 429))
    async with aclosing(get_client(_KLING_TARGET)) as client:
        with pytest.raises(VideoError) as exc:
            await client.submit(VideoSpec("sunrise"))
        assert str(exc.value) == error
    assert len(wire.requests) == 1


async def test_kling_rejects_cross_task_and_untrusted_delivery_urls(wire: _Wire) -> None:
    task = {"id": "clip", "status": "succeeded", "outputs": [{"type": "video", "url": "https://v1-kling.klingai.com.attacker.invalid/a.mp4"}]}
    wire.responses.extend([_Response({"code": 0, "data": [task]}) for _ in range(2)])
    async with aclosing(get_client(_KLING_TARGET)) as client:
        with pytest.raises(VideoError, match="video_upstream_invalid_response"):
            await client.poll("other")
        with pytest.raises(VideoError, match="video_upstream_invalid_response"):
            await _read(await client.poll("clip"))
    assert len(wire.requests) == 2


async def test_kling_preview_restricts_resolution_and_routes_text_and_first_frame(wire: _Wire) -> None:
    buf = BytesIO()
    Image.new("RGB", (300, 400)).save(buf, "PNG")
    wire.responses.extend(_Response({"code": 0, "data": {"id": "clip", "status": "submitted"}}) for _ in range(2))
    async with aclosing(get_client(VideoTarget("Kling", "kling-4.5-preview", "kling-test-key"))) as client:
        for invalid in (VideoSpec("move", size="1280x720"), VideoSpec("move", size="3840x2160")):
            with pytest.raises(VideoError, match="invalid_video_request"):
                await client.submit(invalid)
        await client.submit(VideoSpec("move", size="854x480"))
        await client.submit(VideoSpec("move", 10, "1080x1920", FirstFrame(buf.getvalue(), "image/png")))
    assert wire.requests == [
        ("POST", _KLING + "/text-to-video/kling-4.5-preview", {"prompt": "move", "settings": {"resolution": "480p", "duration": 5, "aspect_ratio": "16:9"}}),
        (
            "POST",
            _KLING + "/image-to-video/kling-4.5-preview",
            {"settings": {"resolution": "1080p", "duration": 10}, "contents": [{"type": "prompt", "text": "move"}, {"type": "first_frame", "url": base64.b64encode(buf.getvalue()).decode()}]},
        ),
    ]
