"""Single-submit video adapters. No vendor URLs, keys or response bodies cross the job boundary."""

import asyncio
import base64
import binascii
import json
import re
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
from yarl import URL

from common import kling
from common.vertex_auth import vertex_credentials
from common.video_protocol import (
    MAX_FRAME_BYTES,
    MAX_VIDEO_BYTES,
    VIDEO_MODELS,
    VIDEO_RESOLUTIONS,
    FirstFrame,
    VideoClient,
    VideoError,
    VideoProgress,
    VideoSpec,
    VideoState,
    VideoTarget,
    valid_video_size,
)
from common.volc_auth import decode_volc_key

_ARK = "https://ark.cn-beijing.volces.com/api/v3"
_TASKS = _ARK + "/contents/generations/tasks"
# Exact signed download origin in Ark's GET task response. Never send an API token to TOS.
_ARK_CONTENT = "https://ark-content-generation-cn-beijing.tos-cn-beijing.volces.com/"
_GOOGLE = "https://aiplatform.googleapis.com"
_CHUNK = 64 * 1024
_METADATA_LIMIT = 2 * 1024 * 1024
# Interactions.get can include the original input and returns the entire inline video in a single JSON string.
_INLINE_LIMIT = _METADATA_LIMIT + 4 * ((MAX_VIDEO_BYTES + MAX_FRAME_BYTES + 5) // 3)


def _invalid() -> VideoError:
    return VideoError("video_upstream_invalid_response", 502)


def _operation_id(value: object) -> str:
    if not isinstance(value, str) or value in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._~-]{1,512}", value):
        raise _invalid()
    return value


def _tokens(result: dict[str, Any], *, ark: bool = False) -> int | None:
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None
    total = usage.get("completion_tokens") if ark else None
    if total is None:
        total = usage.get("total_tokens")
    return total if type(total) is int and 0 <= total < 2**63 else None


def _image(frame: FirstFrame) -> str:
    if not frame.data or len(frame.data) > MAX_FRAME_BYTES or frame.mime_type not in ("image/jpeg", "image/png", "image/webp"):
        raise VideoError("invalid_first_frame")
    return base64.b64encode(frame.data).decode("ascii")


def _frame(spec: VideoSpec, *, seedance: bool = False) -> str | None:
    durations = range(4, 31) if seedance else (5, 10)
    if spec.size not in ("1280x720", "720x1280") or type(spec.seconds) is not int or spec.seconds not in durations or not spec.prompt.strip():
        raise VideoError("invalid_video_request")
    if not seedance and (spec.last_frame or spec.references or spec.resolution != "720p" or spec.generate_audio is not None):
        raise VideoError("invalid_video_request")
    if spec.resolution not in ("480p", "720p") or (spec.generate_audio is not None and type(spec.generate_audio) is not bool):
        raise VideoError("invalid_video_request")
    if (spec.last_frame and not spec.first_frame) or (spec.references and spec.first_frame) or len(spec.references) > 4:
        raise VideoError("invalid_video_request")
    return _image(spec.first_frame) if spec.first_frame else None


async def _bounded(response: aiohttp.ClientResponse, limit: int) -> AsyncIterator[bytes]:
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise _invalid()
    if response.content_length is not None and response.content_length > limit:
        raise _invalid()
    received = 0
    async for chunk in response.content.iter_chunked(_CHUNK):
        received += len(chunk)
        if received > limit:
            raise _invalid()
        yield chunk
    if response.content_length is not None and received != response.content_length:
        raise _invalid()


class _Provider:
    def __init__(self, model: str) -> None:
        self.model = model
        self._session: aiohttp.ClientSession | None = None

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None:
            # aiohttp does not log signed request URLs at INFO. Preserve signatures and disable ambient auth.
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,
                auto_decompress=False,
                headers={"Accept-Encoding": "identity"},
                timeout=aiohttp.ClientTimeout(total=120, connect=10, sock_read=45),
            )
        return self._session

    async def _token(self) -> str:
        raise NotImplementedError

    async def _call(self, method: str, url: str, body: dict[str, Any] | None = None, *, limit: int = _METADATA_LIMIT) -> dict[str, Any]:
        try:
            headers = {"Authorization": "Bearer " + await self._token()}
            async with self._http().request(method, url, json=body, headers=headers, allow_redirects=False) as response:
                if method == "POST" and response.status == 429 and url.startswith(kling.BASE + "/"):
                    # Only a confirmed quota rejection may be labelled as such. Never expose diagnostics.
                    try:
                        payload = json.loads(b"".join([chunk async for chunk in _bounded(response, 65536)]))
                    except (ValueError, RecursionError, VideoError):
                        payload = None
                    if isinstance(payload, dict) and payload.get("code") in kling.QUOTA_CODES:
                        raise VideoError("provider_quota", 429)
                if response.status == 409:
                    raise VideoError("video_upstream_conflict", 409)
                if 400 <= response.status < 500 and response.status != 408:
                    raise VideoError("video_upstream_rejected", 422)
                if not 200 <= response.status < 300:
                    raise VideoError("video_upstream_unavailable", 502)
                data = bytearray()
                async for chunk in _bounded(response, limit):
                    data.extend(chunk)
            if not data and method == "DELETE":
                return {}
            result = await asyncio.to_thread(json.loads, data)
            if not isinstance(result, dict):
                raise _invalid()
            return result
        except TimeoutError:
            raise VideoError("video_upstream_timeout", 504) from None
        except aiohttp.ClientError:
            raise VideoError("video_upstream_unavailable", 502) from None
        except (ValueError, RecursionError):
            raise _invalid() from None

    async def _download(self, value: object, *, kling_result: bool = False) -> AsyncIterator[bytes]:
        if not isinstance(value, str) or len(value) > 8192 or not value.isascii() or re.search(r"[\x00-\x20\x7f#\\]", value):
            raise _invalid()
        if kling_result:
            origin = value.removeprefix("https://").partition("/")[0]
            if not value.startswith("https://") or not kling.DELIVERY_HOST.fullmatch(origin):
                raise _invalid()
        elif not value.startswith(_ARK_CONTENT):
            raise _invalid()
        try:
            async with self._http().get(URL(value, encoded=True), allow_redirects=False) as response:
                if response.status != 200 or response.content_type not in ("video/mp4", "application/octet-stream"):
                    raise VideoError("video_transfer_failed", 502)
                async for chunk in _bounded(response, MAX_VIDEO_BYTES):
                    yield chunk
        except TimeoutError:
            raise VideoError("video_upstream_timeout", 504) from None
        except (aiohttp.ClientError, ValueError):
            raise VideoError("video_transfer_failed", 502) from None

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()


class _Seedance(_Provider):
    def __init__(self, target: VideoTarget) -> None:
        super().__init__(target.model)
        if target.base_url and target.base_url.rstrip("/") not in (_ARK, _ARK.removesuffix("/api/v3")):
            raise VideoError("invalid_video_endpoint")
        try:
            self._key, _, _ = decode_volc_key(target.key, target.model, use_endpoint=False)
        except ValueError:
            raise VideoError("invalid_video_credentials") from None

    async def _token(self) -> str:
        return self._key

    async def verify(self) -> None:
        models = await self._call("GET", _ARK + "/models")
        if not isinstance(models.get("data"), list):
            raise _invalid()

    async def submit(self, spec: VideoSpec) -> VideoProgress:
        image = _frame(spec, seedance=True)
        content: list[dict[str, Any]] = [{"type": "text", "text": spec.prompt}]
        if spec.first_frame and image:
            content.append({"type": "image_url", "role": "first_frame", "image_url": {"url": f"data:{spec.first_frame.mime_type};base64,{image}"}})
        if spec.last_frame:
            last = spec.last_frame
            content.append({"type": "image_url", "role": "last_frame", "image_url": {"url": f"data:{last.mime_type};base64,{_image(last)}"}})
        for ref in spec.references:
            content.append({"type": "image_url", "role": "reference_image", "image_url": {"url": f"data:{ref.mime_type};base64,{_image(ref)}"}})
        # The I2V endpoints infer the ratio from the first frame. Omni references
        # have no positional meaning and must never be mixed with keyframes.
        ratio = "adaptive" if image else "16:9" if spec.size == "1280x720" else "9:16"
        body: dict[str, Any] = {"model": self.model, "content": content, "duration": spec.seconds, "resolution": spec.resolution, "ratio": ratio}
        if spec.generate_audio is not None:
            body["generate_audio"] = spec.generate_audio
        result = await self._call("POST", _TASKS, body)
        return VideoProgress(_operation_id(result.get("id")), "queued")

    async def poll(self, operation_id: str) -> VideoProgress:
        result = await self._call("GET", f"{_TASKS}/{_operation_id(operation_id)}")
        state = result.get("status")
        if result.get("id") != operation_id or state not in ("queued", "running", "cancelled", "succeeded", "failed", "expired"):
            raise _invalid()
        content = result.get("content")
        url = content.get("video_url") if isinstance(content, dict) else None
        code = "video_generation_failed" if state == "failed" else None
        return VideoProgress(operation_id, state, stream=(lambda: self._download(url)) if state == "succeeded" else None, total_tokens=_tokens(result, ark=True), error_code=code)

    async def cancel(self, operation_id: str) -> VideoProgress:
        # Ark DELETE cancels queued tasks but *deletes* completed ones. Check immediately before and
        # confirm afterwards, since a 200 alone cannot distinguish those two outcomes.
        current = await self.poll(operation_id)
        if current.state != "queued":
            return current
        try:
            await self._call("DELETE", f"{_TASKS}/{operation_id}")
        except VideoError as error:
            if error.status not in (409, 422):
                raise
            # A queued task can start running between the two requests. Only an observed transition
            # explains a refused DELETE; otherwise keep the cancellation failure visible.
            observed = await self.poll(operation_id)
            if observed.state == "queued":
                raise
            return observed
        return await self.poll(operation_id)


class _Kling(_Provider):
    def __init__(self, target: VideoTarget) -> None:
        super().__init__(target.model)
        try:
            kling.check_connection(target.key, target.base_url)
        except ValueError:
            raise VideoError("invalid_video_credentials") from None
        self._target = target

    async def _token(self) -> str:
        return self._target.key

    async def verify(self) -> None:
        try:
            kling.check_probe(await self._call("GET", kling.probe_url()))
        except ValueError:
            raise _invalid() from None

    async def submit(self, spec: VideoSpec) -> VideoProgress:
        if (
            not valid_video_size(self._target, spec.size)
            or type(spec.seconds) is not int
            or spec.seconds not in (5, 10)
            or not spec.prompt.strip()
            or spec.last_frame
            or spec.references
            or spec.resolution != "720p"
            or spec.generate_audio is not None
        ):
            raise VideoError("invalid_video_request")
        settings = {"resolution": VIDEO_RESOLUTIONS[spec.size], "duration": spec.seconds}
        body: dict[str, Any] = {"settings": settings}
        if spec.first_frame:
            image = _image(spec.first_frame)
            if not await asyncio.to_thread(kling.reference_valid, spec.first_frame.data):
                raise VideoError("invalid_video_frame")
            route = "image-to-video"
            body["contents"] = [{"type": "prompt", "text": spec.prompt}, {"type": "first_frame", "url": image}]
        else:
            route = "text-to-video"
            body["prompt"] = spec.prompt
            settings["aspect_ratio"] = "16:9" if spec.size in ("854x480", "1280x720", "1920x1080", "3840x2160") else "9:16"
        response = await self._call("POST", f"{kling.BASE}/{route}/{self.model}", body)
        try:
            task = kling.task(response)
        except ValueError:
            raise _invalid() from None
        # Creation returns metadata only. Even an immediately finished job needs a GET for its outputs.
        if task["status"] == "failed":
            return VideoProgress(task["id"], "failed", error_code="video_generation_failed")
        return VideoProgress(task["id"], "queued" if task["status"] == "submitted" else "running")

    async def poll(self, operation_id: str) -> VideoProgress:
        response = await self._call("GET", f"{kling.BASE}/tasks?task_ids={_operation_id(operation_id)}")
        try:
            task = kling.task(response, operation_id)
        except ValueError:
            raise _invalid() from None
        status = task["status"]
        if status == "failed":
            return VideoProgress(operation_id, "failed", error_code="video_generation_failed")
        if status != "succeeded":
            return VideoProgress(operation_id, "queued" if status == "submitted" else "running")
        outputs = task.get("outputs")
        urls = [item.get("url") for item in outputs if isinstance(item, dict) and item.get("type") == "video"] if isinstance(outputs, list) else []
        if len(urls) != 1:
            raise _invalid()
        return VideoProgress(operation_id, "succeeded", stream=lambda: self._download(urls[0], kling_result=True))

    async def cancel(self, operation_id: str) -> VideoProgress:
        raise VideoError("video_cancel_unsupported", 409)


def _refresh(credentials: Any) -> str:
    from google.auth.transport.requests import Request

    def oauth(url: str, method: str, **kwargs: Any) -> Any:
        # token_uri comes from the uploaded key file. Do not sign a request to a caller-selected server.
        if url != "https://oauth2.googleapis.com/token" or method != "POST":
            raise ValueError
        return Request()(url=url, method=method, timeout=10, allow_redirects=False, **kwargs)

    if not credentials.valid:
        credentials.refresh(oauth)
    if not credentials.valid or not isinstance(credentials.token, str):
        raise ValueError
    return credentials.token


def _omni_id(value: object, project: str) -> str:
    if isinstance(value, str):
        value = value.removeprefix(f"projects/{project}/locations/global/interactions/")
    return _operation_id(value)


def _video_data(result: dict[str, Any]) -> str | None:
    steps = result.get("steps")
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        content = step.get("content")
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "video" and part.get("mime_type") == "video/mp4":
                data = part.get("data")
                if isinstance(data, str):
                    return data
    return None


async def _inline(data: str | None) -> AsyncIterator[bytes]:
    if not data or len(data) % 4 or len(data) > 4 * ((MAX_VIDEO_BYTES + 2) // 3) or data.find("=", 0, len(data) - 2) != -1:
        raise _invalid()
    size = 0
    try:
        for start in range(0, len(data), _CHUNK):
            chunk = base64.b64decode(data[start : start + _CHUNK], validate=True)
            size += len(chunk)
            if size > MAX_VIDEO_BYTES:
                raise _invalid()
            yield chunk
    except (binascii.Error, ValueError):
        raise _invalid() from None


_OMNI_STATES: dict[str, VideoState] = {
    "queued": "queued",
    "in_progress": "running",
    "completed": "succeeded",
    "failed": "failed",
    "incomplete": "failed",
    "cancelled": "cancelled",
}


class _Omni(_Provider):
    def __init__(self, target: VideoTarget) -> None:
        super().__init__(target.model)
        if target.base_url and target.base_url.rstrip("/") not in (_GOOGLE, _GOOGLE + "/v1", _GOOGLE + "/v1beta1"):
            raise VideoError("invalid_video_endpoint")
        try:
            key = target.key
            config = json.loads(key)
            if isinstance(config, dict) and config.get("type") == "service_account":
                key = json.dumps({"google_project_id": config.get("project_id"), "google_service_account_key": key})
            project, region, credentials = vertex_credentials(key)
            if not re.fullmatch(r"[A-Za-z0-9-]{1,63}", project) or credentials is None or credentials.universe_domain != "googleapis.com":
                raise ValueError
        except (ValueError, RecursionError):
            raise VideoError("invalid_video_credentials") from None
        if region.strip() not in ("", "global"):
            raise VideoError("invalid_video_region")
        self._project, self._credentials = project, credentials
        path = f"/projects/{project}/locations/global/interactions"
        # The Omni video request examples use v1beta1. The list and cancel APIs are documented under v1.
        self._interactions = _GOOGLE + "/v1beta1" + path
        self._control = _GOOGLE + "/v1" + path

    async def _token(self) -> str:
        try:
            async with asyncio.timeout(20):
                return await asyncio.to_thread(_refresh, self._credentials)
        except TimeoutError:
            raise VideoError("video_upstream_timeout", 504) from None
        except Exception:
            # Neither SDK diagnostics nor service account details belong in the job's error/log.
            raise VideoError("invalid_video_credentials") from None

    async def verify(self) -> None:
        # List returns metadata only, even if a previous interaction contains inline video.
        metadata = await self._call("GET", self._control + "?page_size=1")
        if metadata.get("error") or not isinstance(metadata.get("interaction_metadatas", []), list):
            raise _invalid()

    async def submit(self, spec: VideoSpec) -> VideoProgress:
        image = _frame(spec)
        inputs: list[dict[str, Any]] = [{"type": "text", "text": spec.prompt}]
        if spec.first_frame and image:
            inputs.append({"type": "image", "data": image, "mime_type": spec.first_frame.mime_type})
        output = {"type": "video", "delivery": "inline", "resolution": "720p", "aspect_ratio": "16:9" if spec.size == "1280x720" else "9:16", "duration": f"{spec.seconds}s"}
        body = {
            "model": self.model,
            "input": inputs,
            "background": True,
            "store": True,
            "response_format": [output],
            "generation_config": {"video_config": {"task": "image_to_video" if image else "text_to_video"}},
        }
        return self._progress(await self._call("POST", self._interactions, body, limit=_INLINE_LIMIT))

    def _progress(self, result: dict[str, Any], expected: str | None = None) -> VideoProgress:
        identifier = _omni_id(result.get("id"), self._project)
        status = result.get("status")
        if (expected is not None and identifier != expected) or not isinstance(status, str) or status not in _OMNI_STATES:
            raise _invalid()
        state = _OMNI_STATES[status]
        data = _video_data(result) if state == "succeeded" else None
        code = "video_generation_failed" if state == "failed" else None
        return VideoProgress(identifier, state, stream=(lambda: _inline(data)) if state == "succeeded" else None, total_tokens=_tokens(result), error_code=code)

    async def poll(self, operation_id: str) -> VideoProgress:
        result = await self._call("GET", f"{self._interactions}/{_operation_id(operation_id)}", limit=_INLINE_LIMIT)
        return self._progress(result, operation_id)

    async def cancel(self, operation_id: str) -> VideoProgress:
        try:
            result = await self._call("POST", f"{self._control}/{_operation_id(operation_id)}/cancel", {})
        except VideoError as error:
            if error.status != 409:
                raise
            # Completion raced cancellation. Fetch the actual outcome, including usage.
            return await self.poll(operation_id)
        return self._progress(result, operation_id)


def get_client(target: VideoTarget) -> VideoClient:
    if target.model not in VIDEO_MODELS.get(target.provider, ()):
        raise VideoError("unsupported_video_model")
    if target.provider == "Kling":
        return _Kling(target)
    if target.provider == "VolcEngine":
        return _Seedance(target)
    if target.provider == "Google Cloud":
        return _Omni(target)
    raise VideoError("unsupported_video_provider")
