"""HTTP relay for upstreams that speak the same protocol as the caller.

The request body is forwarded with three changes: the public model name
becomes the upstream model name, the caller's credential is replaced by the
upstream credential, and streaming chat requests ask the upstream to report
usage. The response is passed through as received; it is never re-serialised.
The one exception is the Responses API's response object, which is given the
fields its specification requires where a service left them out (see
``open_responses``).

An image edit and a transcription are the requests that are not JSON: their
images and their recording come as files of a multipart form, which is sent
on part by part with the same single change, the model name (see
``multipart``). A transcription asked for as plain text is the exception on
its way back: OpenAI reports no usage with plain text, so the service is
asked for JSON and the caller is given the text in it.

Speech is the answer that is not text: a sound file, handed on as it is made.
Its caller cannot be told of a failure in words, so the answer is broken off,
which every HTTP client reports. A model that speaks only in a session of the
Realtime API is read to there (see ``speech``).

A caller may also speak another protocol than the model's service: a Messages
request for a service without the Messages API, or a Responses request for one
without the Responses API, goes out as a chat completion and its answer is
turned back (see ``anthropic`` and ``responses_bridge``).

A public name may have several deployments. The router orders them; a failed
call moves on to the next one while nothing has been sent to the caller, up
to ``num_retries`` times. The answer of the last deployment tried is the
answer of the request, relayed exactly as a single deployment's would be.
"""

import asyncio
import contextlib
import dataclasses
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import Request, WebSocket
from fastapi.responses import Response, StreamingResponse
from starlette.types import Send
from websockets.asyncio.client import ClientConnection

from api.model_gateway import anthropic, anthropic_stream, clients, errors, loops, native_images, open_responses, realtime, rerank, responses_bridge, speech, web_search
from api.model_gateway.affinity import Affinity, conversation_key
from api.model_gateway.anthropic import Translation
from api.model_gateway.catalog import ANTHROPIC, ANTHROPIC_VERSION, IMAGE_EDITS, IMAGE_GENERATION, REALTIME, SPEECH, SPEECH_TO_TEXT, TRANSCRIPTIONS
from api.model_gateway.directory import transcription_endpoints
from api.model_gateway.errors import GatewayError
from api.model_gateway.hosted_images import HostedImages, declares_images, image_model, requires_images
from api.model_gateway.limits import IMAGE_USD, Limiter, QuotaSpent, QuotaUse, Subject, nano_usd
from api.model_gateway.multipart import Form, read_form
from api.model_gateway.redis_state import RedisCooldowns
from api.model_gateway.responses_bridge import Bridge
from api.model_gateway.router import STATUS_TIMEOUT, STATUS_UNREACHABLE, Router, is_retryable
from api.model_gateway.store import Attempt, Caller, GatewayStore, RequestLogEntry, ResolvedModel
from api.model_gateway.usage import (
    AUDIO_BYTES,
    BY_GATEWAY,
    INPUT_CHARACTERS,
    INPUT_IMAGES,
    UNAVAILABLE,
    WEB_SEARCHES,
    WEB_SEARCHES_BY,
    AnthropicUsageTap,
    ImageUsageTap,
    ResponsesUsageTap,
    SpeechUsageTap,
    SSEUsageTap,
    TranscriptionUsageTap,
    Usage,
    anthropic_usage,
    anthropic_usage_from_payload,
    event_payload,
    image_usage_from_payload,
    responses_usage_from_payload,
    transcription_usage_from_payload,
    usage_from_payload,
)
from common.app_config import ModelGatewayConfig
from common.image_providers import MODELS as NATIVE_IMAGES

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "x-request-id"
# nginx's convention for "client closed the connection before the response ended".
CLIENT_CLOSED_STATUS = 499
_MAX_NAME_LENGTH = 128
_MAX_END_USER_LENGTH = 255
# Upstream error bodies are relayed, but a broken upstream must not flood memory.
_MAX_ERROR_BODY_BYTES = 1 << 20


async def read_json(request: Request, limit: int) -> dict[str, Any]:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and (len(declared) > 20 or int(declared) > limit):
        raise errors.request_too_large(limit)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise errors.request_too_large(limit)
    try:
        payload = json.loads(bytes(body))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise errors.invalid_request("The request body is not valid JSON.", code="invalid_json") from None
    if not isinstance(payload, dict):
        raise errors.invalid_request("The request body must be a JSON object.", code="invalid_json")
    return payload


def request_id_of(request: Request) -> str:
    """The server-generated id of this request, created on first use."""
    request_id = getattr(request.state, "request_id", None)
    if request_id is None:
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
    return request_id


def caller_credential(request: Request) -> str | None:
    """The caller's key as an ``Authorization`` value; Anthropic SDKs send it as ``x-api-key``."""
    authorization = request.headers.get("authorization")
    if authorization:
        return authorization
    api_key = request.headers.get("x-api-key")
    return f"Bearer {api_key}" if api_key else None


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


RESPONSES = "responses"
# The names image generation calls and image edits are logged under.
IMAGES = "images.generations"
EDITS = "images.edits"
# The fields of an edit that hold the images to work from, as OpenAI's SDK and curl name them, and the one for the
# part of the image to change.
_EDITED_IMAGES = ("image", "image[]")
MASK = "mask"
# How a transcription is asked for as plain text.
_AS_TEXT = "text"
# An answer that is a sound file, among the styles a stream can be written in.
SOUND = "sound"


class _BrokenOff(Exception):
    """A sound file cannot be finished, and there is no way to say so in it."""


class _SoundResponse(StreamingResponse):
    """A sound file sent as it is made. One that fails is left without its end, so that the caller's client reports a broken answer and not a short one."""

    async def stream_response(self, send: Send) -> None:
        with contextlib.suppress(_BrokenOff):
            await super().stream_response(send)


class _Spoken:
    """Stands in for a usage tap where the gateway makes the answer itself: the answer knows its end and what it cost."""

    def __init__(self, answer: speech.SpokenAnswer) -> None:
        self._answer = answer

    def feed(self, chunk: bytes) -> bytes:
        return chunk

    def flush(self) -> bytes:
        return b""

    @property
    def finished(self) -> bool:
        return self._answer.delivered

    @property
    def usage(self) -> Usage:
        return self._answer.usage


def _sse_error(error: GatewayError, *, style: str = "") -> bytes:
    """A failure after the status line went out, as the last event of the stream the caller is reading."""
    if style == SOUND:
        raise _BrokenOff
    if style == ANTHROPIC:
        return anthropic_stream.sse(anthropic.gateway_error_body(error))
    if style == RESPONSES:
        # A Responses stream ends with a response event. Codex ignores a bare ``error`` event it has no code for
        # and reports only "stream closed"; from ``response.failed`` it takes this message. It still reconnects,
        # as it does for every failure whose code it does not know, which suits an upstream that broke off.
        failed: dict[str, Any] = {"id": f"resp_{uuid.uuid4().hex}", "object": "response", "status": "failed", "error": {"code": "server_error", "message": error.message}, "output": [], "usage": None}
        return b"event: response.failed\ndata: " + json.dumps({"type": "response.failed", "response": failed}).encode("utf-8") + b"\n\n"
    return b"data: " + json.dumps(error.body()).encode("utf-8") + b"\n\n"


def _encode_body(payload: dict[str, Any]) -> bytes:
    try:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError:
        # Lone surrogates in the input survive only as escapes.
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _upstream_error_code(raw: bytes) -> str | None:
    try:
        error = json.loads(raw).get("error")
    except (ValueError, UnicodeDecodeError, AttributeError):
        return None
    # Anthropic's errors have a type and no code.
    code = (error.get("code") or error.get("type")) if isinstance(error, dict) else None
    return str(code)[:64] if isinstance(code, (str, int)) and not isinstance(code, bool) else None


# How a chat completion the gateway built from a Messages request is reworded for an upstream that refused it.
COMPLETION_TOKENS = "max_completion_tokens"
NO_REASONING_WITH_TOOLS = "no_reasoning_with_tools"


# How services name the largest output a model takes when they refuse a larger ``max_tokens``:
# "Range of max_tokens should be [1, 65536]", "supports at most 16384 completion tokens",
# "max_tokens: 128000 > 64000, which is the maximum allowed".
_OUTPUT_LIMIT = re.compile(
    r"max(?:_completion|_output)?_tokens.{0,80}?\[\s*\d+\s*,\s*(\d+)\s*\]"
    r"|max(?:_completion|_output)?_tokens.{0,160}?(?:at most|less than or equal to|must not exceed|cannot exceed|no more than|<=)\s*(\d+)"
    r"|max(?:_completion|_output)?_tokens:\s*\d+\s*>\s*(\d+)",
    re.IGNORECASE | re.DOTALL,
)
# How services word "the input does not fit the model" when they do not use OpenAI's code for it: OpenAI-style
# servers, DashScope and llama.cpp's server among them. Codex needs the code; Claude Code 2.1.335 was measured to
# know these wordings itself, so a Messages refusal keeps its words.
_CONTEXT_OVERFLOW = re.compile(
    r"context[ _]length|context window|range of input length|input length should be|prompt is too long|input is too long|too many (?:input )?tokens|exceeds? the (?:maximum|available) (?:context|input)",
    re.IGNORECASE,
)
CONTEXT_LENGTH_EXCEEDED = "context_length_exceeded"
# How a service says it cannot run the Responses API's web search tool for a model. DashScope, measured on
# 2026-12-03: a model outside thinking mode refuses a request that declares the tool next to function tools, which
# is every request of Codex, with "Normal mode does not support web_extractor", as the first thing in the stream.
_HOSTED_SEARCH_REFUSED = re.compile(r"web_search|web_extractor", re.IGNORECASE)
# What a Responses stream opens with before anything is known of the answer.
_RESPONSES_OPENING = frozenset({"response.created", "response.queued", "response.in_progress"})
_EVENT_END = re.compile(rb"\r\n\r\n|\n\n|\r\r")


def _is_hosted_search(tool: Any) -> bool:
    return isinstance(tool, dict) and str(tool.get("type") or "").startswith("web_search")


def _declares_hosted_search(payload: Mapping[str, Any]) -> bool:
    """Whether a Responses request offers the model the API's own web search tool, which the service has to run."""
    tools = payload.get("tools")
    return isinstance(tools, list) and any(_is_hosted_search(tool) for tool in tools)


def _without_hosted_search(body: dict[str, Any]) -> None:
    """Take the web search tool out of a Responses request, for a service that cannot run it."""
    body["tools"] = [tool for tool in body["tools"] if not _is_hosted_search(tool)]
    if _is_hosted_search(body.get("tool_choice")):
        body["tool_choice"] = "auto"
    if not body["tools"]:
        # A request without tools has nothing to choose among.
        del body["tools"]
        body.pop("tool_choice", None)


def _opening(head: bytes) -> tuple[bool, dict[str, Any] | None]:
    """What the start of a Responses stream tells: whether it got past its opening, and the error of a response that failed first."""
    events = _EVENT_END.split(head)
    # The last piece is an event still arriving.
    for event in events[:-1]:
        payload = event_payload(event)
        kind = payload.get("type") if isinstance(payload, dict) else None
        if kind is None or kind in _RESPONSES_OPENING:
            continue
        failed = payload.get("response") if kind == "response.failed" else None
        error = failed.get("error") if isinstance(failed, dict) else None
        return True, error if isinstance(error, dict) else None
    return False, None


async def _resumed(head: bytes, rest: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """A stream that was read ahead: what was read of it, then the rest."""
    if head:
        yield head
    async for chunk in rest:
        yield chunk


def _refusal_object(raw: bytes) -> dict[str, Any] | None:
    """The error a refusal carries, whatever it is wrapped in.

    OpenAI and Anthropic put it under ``error``. DashScope's Messages API
    answers a refused request with HTTP 400 and an SSE ``error`` event whose
    data is a bare ``{"code", "message"}``.
    """
    text = raw.decode("utf-8", "replace").strip()
    for candidate in [text, *(line[5:].strip() for line in text.splitlines() if line.startswith("data:"))]:
        try:
            body = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                return error
            if isinstance(body.get("message"), str):
                return body
    return None


async def _refusal(response: httpx.Response) -> dict[str, Any] | None:
    """The error object of an upstream's refusal. The body is read here and stays on the response for whoever relays it."""
    try:
        return _refusal_object(await response.aread())
    except httpx.HTTPError:
        return None


def _as_anthropic_error(status: int, raw: bytes, request_id: str) -> bytes:
    """A Messages upstream's refusal in Anthropic's envelope; one that already is, as it came."""
    try:
        body = json.loads(raw)
        if isinstance(body, dict) and body.get("type") == "error" and isinstance(body.get("error"), dict):
            return raw
    except (ValueError, UnicodeDecodeError):
        pass
    error = _refusal_object(raw)
    message = str(error.get("message") or "") if error is not None else ""
    return json.dumps(anthropic.error_body(status, message or "The model service rejected the request.", request_id), ensure_ascii=False).encode("utf-8")


def _output_limit(error: dict[str, Any]) -> int | None:
    """The largest output the refusing service says this model takes, when that is what it refused."""
    found = _OUTPUT_LIMIT.search(str(error.get("message") or ""))
    limit = next((int(group) for group in found.groups() if group), 0) if found else 0
    return limit if limit > 0 else None


def _as_context_overflow(raw: bytes) -> bytes | None:
    """An "input too long" refusal under the code Responses clients act on; ``None`` when it is something else or already says so."""
    try:
        body = json.loads(raw)
        error = body.get("error")
    except (ValueError, UnicodeDecodeError, AttributeError):
        return None
    if not isinstance(error, dict) or error.get("code") == CONTEXT_LENGTH_EXCEEDED or not _CONTEXT_OVERFLOW.search(str(error.get("message") or "")):
        return None
    if _OUTPUT_LIMIT.search(str(error.get("message") or "")):
        # A refused output limit names tokens too, and is not about the input.
        return None
    error["code"] = CONTEXT_LENGTH_EXCEEDED
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _rewording(error: dict[str, Any]) -> str | None:
    """What an upstream's refusal asks to be worded differently, if it is something the translation chose."""
    message = str(error.get("message") or "")
    if error.get("param") == "max_tokens" or ("max_tokens" in message and "max_completion_tokens" in message):
        # OpenAI's newer models take the output limit only under its new name.
        return COMPLETION_TOKENS
    if "reasoning_effort" in message and "tools" in message.lower() and "'none'" in message:
        # Some OpenAI models reason with function tools on the Responses API only, and say how to go on without.
        return NO_REASONING_WITH_TOOLS
    return None


def _reword(body: dict[str, Any], rewordings: frozenset[str] | set[str], *, openai: bool) -> None:
    """Apply what is known about a deployment to a translated chat completion, in place."""
    if "max_tokens" in body and (openai or COMPLETION_TOKENS in rewordings):
        # Messages requires ``max_tokens``. OpenAI replaced it with ``max_completion_tokens`` and its newer models refuse the old name.
        body["max_completion_tokens"] = body.pop("max_tokens")
    if NO_REASONING_WITH_TOOLS in rewordings and body.get("tools"):
        # The caller's tools are kept and the thinking is given up: without tools an agent cannot work at all.
        body["reasoning_effort"] = "none"


def _end_user_of(user_id: str) -> str:
    """Who a Messages call is made for, from its ``metadata.user_id``.

    Claude Code packs its installation, the account and the session into one JSON string. The session
    changes with every run, so taken whole it would make each run a user of its own: the account names
    the user, or the installation when there is no account, as there is none behind a gateway.
    """
    if not user_id.lstrip().startswith("{"):
        return user_id
    try:
        packed = json.loads(user_id)
    except ValueError:
        return user_id
    if isinstance(packed, dict):
        for name in ("account_uuid", "device_id"):
            value = packed.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return user_id


def _image_count(value: Any, name: str) -> int:
    if type(value) is not int or not 0 < value <= 2_000_000_000:
        raise errors.invalid_request(f"An image rate limit requires a positive integer {name}.", param=name, code="invalid_image_count")
    return value


def _streamed(endpoint: str, payload: Mapping[str, Any]) -> bool:
    """Whether the caller asked for events. Speech has a word of its own for it; some services take OpenAI's usual one there."""
    return payload.get("stream") is True or (endpoint == SPEECH and payload.get("stream_format") == speech.EVENTS)


def _given(endpoint: str, form: Form) -> dict[str, Any]:
    """What a request's files say of it that its answer does not: the images an edit was given, or the size of a recording."""
    if endpoint == TRANSCRIPTIONS:
        said: dict[str, Any] = {AUDIO_BYTES: form.bytes_of("file")}
    else:
        said = {INPUT_IMAGES: form.files(*_EDITED_IMAGES), MASK: form.files(MASK) > 0}
    return {name: value for name, value in said.items() if value}


def _for_recordings(deployments: list[ResolvedModel], model_name: str) -> list[ResolvedModel]:
    """The deployments whose service takes a whole recording; some models take live audio only."""
    kept = [item for item in deployments if TRANSCRIPTIONS in transcription_endpoints(item.upstream.factory, item.upstream.model_name)]
    if not kept:
        message = f"The model '{model_name}' transcribes live audio only. Open a WebSocket to /v1/realtime?intent=transcription instead."
        raise errors.invalid_request(message, param="model", code="model_endpoint_mismatch")
    return kept


def _for_live_audio(deployments: list[ResolvedModel], model_name: str) -> list[ResolvedModel]:
    """The deployments whose service transcribes this model's audio as it is spoken."""
    kept = [item for item in deployments if REALTIME in transcription_endpoints(item.upstream.factory, item.upstream.model_name)]
    if not kept:
        message = f"The model '{model_name}' transcribes recordings only. Send the file to /v1/audio/transcriptions instead."
        raise errors.invalid_request(message, param="session.audio.input.transcription.model", code="model_endpoint_mismatch")
    return kept


def _not_visited(headers: Mapping[str, str], deployments: list[ResolvedModel], model_name: str) -> list[ResolvedModel]:
    """The deployments this call has not been through. It may already have left this gateway through some; entering one again would nest it without end."""
    seen = loops.visited(headers)
    kept = [item for item in deployments if loops.mark(item.model_id) not in seen] if seen is not None else []
    if not kept:
        raise errors.loop_detected(model_name)
    return kept


def _text_of(answer: Any) -> bytes | None:
    """The transcript in a service's JSON answer as OpenAI sends it when asked for plain text, a line end after it."""
    text = answer.get("text") if isinstance(answer, dict) else None
    return f"{text}\n".encode("utf-8", "surrogatepass") if isinstance(text, str) else None


def _requested_images(endpoint: str, payload: dict[str, Any], form: Form | None) -> int:
    """An upper bound charged once at admission, including on failures and disconnects."""
    if endpoint == RESPONSES:
        # The cap covers all built-in tools. With an image tool, all calls could be images.
        return _image_count(payload.get("max_tool_calls"), "max_tool_calls")
    if form is not None:
        fields = sum(1 for name, _ in form.parts if name == "n")
        if not fields:
            return 1
        raw = form.text("n")
        if fields != 1 or not raw or not raw.isascii() or not raw.isdigit() or len(raw) > 10:
            raise errors.invalid_request("Provide one integer n for the image count.", param="n", code="invalid_image_count")
        return _image_count(int(raw), "n")
    # The API forwards provider-specific JSON fields. Bound each supported multi-image mode separately.
    count = _image_count(payload.get("n", 1), "n")
    if payload.get("layer_decomposition", False) is not False:
        options = payload.get("layer_decomposition_options", {})
        maximum = options.get("max_images", 30) if isinstance(options, dict) else None
        if payload["layer_decomposition"] is not True or count != 1 or type(maximum) is not int or not 2 <= maximum <= 100:
            raise errors.invalid_request("Use layer_decomposition=true with max_images from 2 to 100 and no batch.", code="invalid_image_count")
        count = maximum
    if payload.get("sequential_image_generation", "disabled") != "disabled":
        raise errors.invalid_request("Sequential image generation has no supported rate bound for this key.", code="invalid_image_count")
    return count


async def key_subject(store: GatewayStore, caller: Caller, entry: RequestLogEntry, payload: dict[str, Any], form: Form | None) -> Subject | None:
    """Only requests capable of generating images are subject to image controls."""
    quotas = tuple(q for q in caller.quotas if q.unit != IMAGE_USD)
    if caller.async_ledger and quotas:
        uses = await store.quota_uses(dataclasses.replace(caller, quotas=quotas), entry.started_at)
        for used_quota in uses:
            if used_quota.spent:
                raise QuotaSpent(used_quota, uses, entry.started_at)
    budget = next((q for q in caller.quotas if q.unit == IMAGE_USD), None)
    images = entry.endpoint in (IMAGES, EDITS) or (entry.endpoint == RESPONSES and declares_images(payload))
    requested = 0
    limits = caller.limits
    if images:
        if budget is not None:
            # Read settled daily totals directly. This avoids a second spend counter drifting across
            # key policy changes, Redis failover, log pruning or a request that spans UTC midnight.
            now = entry.started_at
            used = await store.quota_used_since(caller.key_id, IMAGE_USD, budget.period_start(now))
            use = QuotaUse(budget, used, budget.period_end(now))
            if use.spent:
                raise QuotaSpent(use, [use], now)
        if limits.ipm is not None:
            requested = _requested_images(entry.endpoint, payload, form)
    elif limits.ipm is not None:
        limits = dataclasses.replace(limits, ipm=None)
    if limits or quotas:
        return Subject(kind="key", id=caller.key_id, label="this API key", limits=limits, quotas=quotas, requested_images=requested)
    return None


def model_subject(resolved: ResolvedModel) -> Subject | None:
    if resolved.limits:
        return Subject(kind="model", id=str(resolved.model_id), label=f"the model '{resolved.name}'", limits=resolved.limits)
    return None


def _attempt(resolved: ResolvedModel, status_code: int, error_code: str | None, since: float) -> Attempt:
    upstream = resolved.upstream
    return Attempt(
        model_id=upstream.model_id,
        model_name=upstream.model_name[:_MAX_END_USER_LENGTH],
        provider=upstream.factory,
        instance_name=resolved.instance_name,
        status_code=status_code,
        error_code=error_code,
        duration_ms=_elapsed_ms(since),
    )


@dataclass(frozen=True, slots=True)
class _Opened:
    """A deployment's answer once its status line is in, and how it has to be read back."""

    response: httpx.Response
    caller_asked_for_usage: bool
    # What the answer has to be turned back from, when the request was a Messages or a Responses request sent as a chat completion.
    translation: Translation | Bridge | None
    dialect: str
    # A stream that was read ahead: what was read, and where to read on.
    head: bytes = b""
    rest: AsyncIterator[bytes] | None = None

    @property
    def refused(self) -> bool:
        return self.response.status_code >= 400


def _search_usage(turn: web_search.Turn) -> Usage:
    """What a turn with searches used: the tokens of all its upstream answers, and how many searches were run."""
    if not any(turn.counts.values()):
        return UNAVAILABLE
    usage = anthropic_usage(turn.counts)
    return dataclasses.replace(usage, details={**(usage.details or {}), WEB_SEARCHES: turn.searches, WEB_SEARCHES_BY: BY_GATEWAY}) if turn.searches else usage


class Relay:
    def __init__(
        self,
        client: httpx.AsyncClient,
        store: GatewayStore,
        settings: ModelGatewayConfig,
        limiter: Limiter,
        router: Router | None = None,
        cooldowns: RedisCooldowns | None = None,
        affinity: Affinity | None = None,
        searcher: web_search.Searcher | None = None,
    ) -> None:
        # Runs a web search for a caller's tool at the owner's search service.
        self._searcher = searcher or web_search.search
        self._router = router or Router(cooldown_seconds=settings.cooldown_time_seconds)
        # Cooldowns seen by other data plane processes; ``None`` keeps them to this one.
        self._cooldowns = cooldowns
        # Which deployment each conversation stays with, for the sake of the upstream's prompt cache.
        self._affinity = affinity or Affinity(seconds=settings.session_affinity_seconds)
        self._client = client
        self._store = store
        self._settings = settings
        self._limiter = limiter
        self._background: set[asyncio.Task[None]] = set()
        # Requests that passed admission and still hold slots, by request id.
        self._admitted: dict[str, list[Subject]] = {}
        # What each deployment's refusals have taught about wording translated requests for it.
        self._rewordings: dict[str, set[str]] = {}
        # The largest output each deployment said its model takes; larger requests are cut to it.
        self._output_limits: dict[str, int] = {}
        # Deployments whose service turned out to have no Messages API for them; they are asked over chat completions.
        self._without_messages: set[str] = set()
        # Whether each deployment's service runs the Responses API's web search tool for it, once an answer has shown.
        self._hosted_search: dict[str, bool] = {}
        # Deployments whose service turned out to have no Responses API for them; they are asked over chat completions.
        self._without_responses: set[str] = set()

    async def handle(
        self, request: Request, *, endpoint: str, model_type: str, messages_api: bool = False, rename: Callable[[str], str] | None = None, compact: bool = False, multipart: bool = False
    ) -> Response:
        """Relay one call. ``messages_api`` takes an Anthropic Messages request and answers in that format.

        ``rename`` turns a client's own spelling of a model name, as its model list gave it, into the call name.
        ``compact`` marks the Responses API's request to shorten a conversation, ``POST /responses/compact``.
        ``multipart`` marks a request whose body is a form with files, as an image edit's and a transcription's is.
        """
        request_id = request_id_of(request)
        started_at, started = datetime.now(UTC), time.monotonic()
        # Unauthenticated requests are rejected here and leave no request log.
        caller = await self._store.authenticate(caller_credential(request))
        entry = RequestLogEntry(
            id=request_id,
            tenant_id=caller.tenant_id,
            key_id=caller.key_id,
            key_name=caller.key_name,
            tags=caller.tags,
            endpoint=endpoint,
            started_at=started_at,
            client_ip=request.client.host if request.client else None,
        )
        entry.client, entry.client_version, entry.session_id = clients.identify(request.headers)
        # Where the key's quotas stand, for a client that shows its user their limits.
        usage_headers: dict[str, str] = {}
        form: Form | None = None
        try:
            if multipart:
                if endpoint == TRANSCRIPTIONS:
                    # Samples of the speakers' voices come as fields, each a data URL of several seconds of audio.
                    form = await read_form(request, self._settings.max_audio_request_bytes, field_limit=self._settings.max_request_bytes)
                else:
                    form = await read_form(request, self._settings.max_image_request_bytes)
                # What the routing below reads of a request, said by the form's fields.
                payload: dict[str, Any] = {"stream": (form.text("stream") or "").strip().lower() == "true"}
                payload.update({name: said for name in ("model", "user") if (said := form.text(name)) is not None})
                entry.given = _given(endpoint, form)
            else:
                payload = await self._read_json(request)
                if endpoint == SPEECH and isinstance(payload.get("input"), str):
                    entry.given = {INPUT_CHARACTERS: len(payload["input"])}
            model_name = payload.get("model")
            if not isinstance(model_name, str) or not model_name.strip():
                raise errors.invalid_request("You must provide a model parameter.", param="model", code="missing_model")
            if rename is not None:
                model_name = rename(model_name)
                payload["model"] = model_name
            entry.model = model_name[:_MAX_NAME_LENGTH]
            entry.stream = _streamed(endpoint, payload) and not compact
            end_user = payload.get("user")
            entry.end_user = end_user[:_MAX_END_USER_LENGTH] if isinstance(end_user, str) and end_user else None
            deployments = await self._store.resolve_deployments(caller, model_name, model_type)
            if entry.endpoint == TRANSCRIPTIONS:
                deployments = _for_recordings(deployments, model_name)
            if entry.endpoint == EDITS:
                # The form goes to a service that has OpenAI's edits endpoint. Others take the images to work from
                # in the generation request itself, in fields of their own, and nothing here turns a form into those.
                deployments = [item for item in deployments if item.upstream.image_edits]
                if not deployments:
                    message = f"The service of the model '{model_name}' has no image edits endpoint. Send the images to work from to /v1/images/generations, in the fields that service documents."
                    raise errors.invalid_request(message, param="model", code="model_endpoint_mismatch")
            if entry.endpoint == RESPONSES:
                # A Responses request is relayed to a service that has the API and sent as a chat completion to one
                # that has not (see ``responses_bridge``). Nothing here turns it into a Messages request.
                deployments = [item for item in deployments if item.upstream.dialect != ANTHROPIC]
                if not deployments:
                    raise errors.invalid_request(f"The model '{model_name}' speaks the Anthropic protocol. Call it on /v1/messages.", param="model", code="model_endpoint_mismatch")
                kept = None if compact else responses_bridge.stored_state(payload)
                if compact or kept is not None:
                    # Shortening a conversation, and whatever a request refers to by an id, is the service's own:
                    # only a deployment that has the API can answer.
                    deployments = [item for item in deployments if self._has_responses(item)]
                if not deployments and kept is not None:
                    raise errors.invalid_request(responses_bridge.stateless_only(model_name, kept), param=kept.partition("[")[0], code="stored_responses_unavailable")
                if not deployments:
                    raise errors.compaction_unavailable(model_name)
                if requires_images(payload):
                    deployments = [item for item in deployments if self._has_responses(item)]
                    if not deployments:
                        raise errors.invalid_request("Image generation requires a native Responses deployment.", param="tool_choice", code="image_tool_unavailable")
            elif not messages_api and model_type == "chat":
                # An Anthropic-protocol model takes Messages requests only; nothing here turns a chat completion into one.
                deployments = [item for item in deployments if item.upstream.dialect != ANTHROPIC]
                if not deployments:
                    raise errors.invalid_request(f"The model '{model_name}' speaks the Anthropic protocol. Call it on /v1/messages.", param="model", code="model_endpoint_mismatch")
            deployments = _not_visited(request.headers, deployments, model_name)
            # A call refused before any deployment was tried is logged under the first one.
            entry.upstream_model_id = deployments[0].upstream.model_id
            entry.upstream_model_name = deployments[0].upstream.model_name[:_MAX_END_USER_LENGTH]
            key_limit = await key_subject(self._store, caller, entry, payload, form)
            if key_limit is not None:
                usage_headers = clients.usage_headers(entry.client, await self._limiter.admit(request_id, [key_limit]) or ())
                self._admitted[request_id] = [key_limit]
            if messages_api:
                metadata = payload.get("metadata")
                user_id = metadata.get("user_id") if isinstance(metadata, dict) else None
                if entry.end_user is None and isinstance(user_id, str) and user_id:
                    # Anthropic names the end user in ``metadata.user_id``.
                    entry.end_user = _end_user_of(user_id)[:_MAX_END_USER_LENGTH]
            tool = web_search.declared(payload) if messages_api else None
            if tool is not None and any(item.upstream.dialect != ANTHROPIC for item in deployments):
                # Anthropic runs its web search tool itself; for any other service the gateway does.
                response = await self._search_turn(request, payload, tool, caller, deployments, entry, started)
            else:
                response = await self._route(request, payload, deployments, entry, started, messages_api=messages_api, compact=compact, form=form)
            response.headers.update(usage_headers)
            return response
        except GatewayError as error:
            if isinstance(error, QuotaSpent):
                error.headers.update(clients.usage_headers(entry.client, error.uses))
            entry.status_code, entry.error_type, entry.error_code = error.status_code, error.error_type, error.code
            await self._finish(entry, started)
            raise
        finally:
            if form is not None:
                # A request body is sent whole before its answer is read, so nothing reads the files after this.
                await form.close()

    async def live(self, websocket: WebSocket) -> None:
        """Relay one live transcription session (see ``realtime``). It is one call: admitted once, logged once, when it ends."""
        request_id = uuid.uuid4().hex
        started_at, started = datetime.now(UTC), time.monotonic()
        caller_side = realtime.CallerSocket(websocket)
        try:
            await caller_side.accept({REQUEST_ID_HEADER: request_id})
            caller = await self._store.authenticate(caller_side.credential)
        except realtime.CallerGone:
            return
        except GatewayError as error:
            # As on every endpoint, a call without a valid key leaves no request log.
            await caller_side.refuse(error)
            return
        except Exception:
            logger.exception("model gateway: could not check the key of live session %s", request_id)
            await caller_side.refuse(errors.internal_error())
            return
        entry = RequestLogEntry(
            id=request_id,
            tenant_id=caller.tenant_id,
            key_id=caller.key_id,
            key_name=caller.key_name,
            tags=caller.tags,
            endpoint=REALTIME,
            started_at=started_at,
            client_ip=caller_side.address,
            stream=True,
        )
        entry.client, entry.client_version, entry.session_id = clients.identify(caller_side.headers)
        # What the log says when the session is cut off with this process.
        entry.status_code, entry.error_type = CLIENT_CLOSED_STATUS, "client_closed"
        try:
            ending = await self._live(caller_side, caller, entry, started)
            entry.status_code, entry.error_type, entry.error_code = 200, ending.error_type, ending.error_code
        except realtime.CallerGone:
            # The caller left before a service had taken the session.
            pass
        except GatewayError as error:
            entry.status_code, entry.error_type, entry.error_code = error.status_code, error.error_type, error.code
            await caller_side.refuse(error)
        except Exception:
            logger.exception("model gateway: unhandled error in live session %s", request_id)
            failure = errors.internal_error()
            entry.status_code, entry.error_type, entry.error_code = failure.status_code, failure.error_type, failure.code
            await caller_side.refuse(failure)
        finally:
            # In a task of its own: a server that shuts down cancels this one.
            self._spawn(self._finish(entry, started))

    async def _live(self, caller_side: realtime.CallerSocket, caller: Caller, entry: RequestLogEntry, started: float) -> realtime.Ending:
        """Find out which model the caller wants, open a session at a deployment of it, and relay until it ends."""
        intent, addressed = caller_side.query.get("intent"), caller_side.query.get("model")
        if intent != realtime.TRANSCRIPTION and (intent is not None or not addressed):
            raise errors.invalid_request("This gateway serves transcription sessions only. Connect to /v1/realtime?intent=transcription.", param="intent", code="unsupported_session")
        held: list[realtime.Event] = []
        if addressed:
            model_name = addressed
        else:
            await caller_side.send(realtime.greeting())
            model_name, held = await realtime.naming(caller_side)
        entry.model = model_name[:_MAX_NAME_LENGTH]
        deployments = _for_live_audio(await self._store.resolve_deployments(caller, model_name, SPEECH_TO_TEXT), model_name)
        deployments = _not_visited(caller_side.headers, deployments, model_name)
        entry.upstream_model_id = deployments[0].upstream.model_id
        entry.upstream_model_name = deployments[0].upstream.model_name[:_MAX_END_USER_LENGTH]
        key_limit = await key_subject(self._store, caller, entry, {}, None)
        if key_limit is not None:
            await self._limiter.admit(entry.id, [key_limit])
            self._admitted[entry.id] = [key_limit]
        resolved, service, first = await self._while_listening(caller_side, held, self._open_live(caller_side, deployments, entry, started))
        session = realtime.LiveSession(caller_side, service, model=model_name, upstream_name=resolved.upstream.model_name, patience=self._settings.stream_idle_timeout_seconds)
        try:
            if addressed:
                await caller_side.send(first)
            # Without a name in the address the caller was greeted already, and does not expect a second beginning.
            return await session.run(held, started + self._settings.total_timeout_seconds)
        finally:
            entry.usage = session.ledger.account
            await realtime.hang_up(service)

    async def _while_listening(
        self, caller_side: realtime.CallerSocket, held: list[realtime.Event], opens: Coroutine[Any, Any, tuple[ResolvedModel, ClientConnection, str]]
    ) -> tuple[ResolvedModel, ClientConnection, str]:
        """Open a session while listening to the caller: what it says is held for the service, and when it gives up the opening is dropped."""
        opening = asyncio.create_task(opens)
        listening = asyncio.create_task(realtime.listening(caller_side, held))
        try:
            await asyncio.wait({opening, listening}, return_when=asyncio.FIRST_COMPLETED)
            if not opening.done():
                gave_up = listening.exception()
                if gave_up is not None:
                    raise gave_up
            return await opening
        finally:
            for task in (opening, listening):
                task.cancel()
            await asyncio.gather(opening, listening, return_exceptions=True)

    async def _open_live(self, caller_side: realtime.CallerSocket, deployments: list[ResolvedModel], entry: RequestLogEntry, started: float) -> tuple[ResolvedModel, ClientConnection, str]:
        """Try the deployments in the router's order until one opens a session; returns it with the connection and its first event."""
        await self._mark_resting(deployments)
        plan = self._router.plan(deployments)
        deadline = started + self._settings.total_timeout_seconds
        calls_left = 1 + self._settings.num_retries
        refusal: GatewayError | None = None
        for index, resolved in enumerate(plan):
            attempt_started = time.monotonic()
            subject, at_limit = await self._admit_deployment(entry, resolved, attempt_started)
            if at_limit is not None:
                refusal = at_limit
                continue
            calls_left -= 1
            headers = {**resolved.upstream.credential_headers(), REQUEST_ID_HEADER: entry.id, loops.VISITED_HEADER: loops.visiting(caller_side.headers, resolved.model_id)}
            try:
                service, first = await realtime.open_session(
                    resolved.upstream.realtime_url(), headers, connect_seconds=self._settings.connect_timeout_seconds, answer_seconds=self._settings.stream_idle_timeout_seconds
                )
            except realtime.ServiceRefused as refused:
                status, failure = refused.status_code, refused.as_error()
            except GatewayError as error:
                status, failure = STATUS_TIMEOUT if error.code == "upstream_timeout" else STATUS_UNREACHABLE, error
            else:
                self._router.succeeded(resolved.model_id)
                entry.attempts.append(_attempt(resolved, 200, None, attempt_started))
                return resolved, service, first
            await self._failed(resolved, status, len(plan))
            entry.attempts.append(_attempt(resolved, failure.status_code, failure.code, attempt_started))
            if not (calls_left > 0 and index < len(plan) - 1 and time.monotonic() < deadline and is_retryable(status)):
                raise failure
            refusal = failure
            await self._release(entry.id, subject)
        assert refusal is not None
        raise refusal

    async def count_tokens(self, request: Request, *, rename: Callable[[str], str] | None = None) -> int:
        """Input tokens of a Messages request the caller could send. Counted locally and not logged."""
        caller = await self._store.authenticate(caller_credential(request))
        payload = await self._read_json(request)
        model_name = payload.get("model")
        if not isinstance(model_name, str) or not model_name.strip():
            raise errors.invalid_request("You must provide a model parameter.", param="model", code="missing_model")
        if rename is not None:
            model_name = rename(model_name)
            payload["model"] = model_name
        await self._store.resolve_deployments(caller, model_name, "chat")
        try:
            return await anthropic.count_tokens(payload)
        except ValueError as error:
            raise errors.invalid_request(str(error), code="invalid_messages_request") from None

    @property
    def router(self) -> Router:
        return self._router

    async def drain(self) -> None:
        """Wait for request logs of streams that ended just before shutdown."""
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)

    async def _read_json(self, request: Request) -> dict[str, Any]:
        return await read_json(request, self._settings.max_request_bytes)

    async def _route(
        self,
        request: Request,
        payload: dict[str, Any],
        deployments: list[ResolvedModel],
        entry: RequestLogEntry,
        started: float,
        *,
        messages_api: bool = False,
        compact: bool = False,
        form: Form | None = None,
    ) -> Response:
        """Relay one request: the answer of the deployment that took it, or its refusal."""
        opened = await self._open(request, payload, deployments, entry, started, messages_api=messages_api, compact=compact, form=form)
        if compact and opened.refused and opened.response.status_code in (404, 405):
            # The service has the Responses API without this part of it, and says so in words of its own.
            await opened.response.aclose()
            raise errors.compaction_unavailable(entry.model or "")
        if opened.refused:
            return await self._relay_failure(opened.response, opened.response.headers.get("content-type", "application/json"), entry, started, opened.translation, opened.dialect)
        # The Messages format reports usage in its last events, so the usage chunk is always needed.
        asked_for_usage = opened.caller_asked_for_usage or opened.translation is not None
        # A response object is completed from the request it answers; a compacted conversation is not one, and an
        # answer the bridge builds is complete as it is built.
        complete: Callable[[dict[str, Any]], bool] | None = None
        if entry.endpoint == RESPONSES and not compact and opened.translation is None:

            def complete(response: dict[str, Any]) -> bool:
                return open_responses.complete(response, payload)

        deadline = started + self._settings.total_timeout_seconds
        images = HostedImages(image_model(payload), entry.attempts[-1].provider) if complete is not None else None
        as_text = entry.endpoint == TRANSCRIPTIONS and form is not None and form.text("response_format") == _AS_TEXT
        return await self._deliver(opened.response, asked_for_usage, entry, started, deadline, opened.translation, opened.dialect, complete, opened.head, opened.rest, images, as_text=as_text)

    async def _open(
        self,
        request: Request,
        payload: dict[str, Any],
        deployments: list[ResolvedModel],
        entry: RequestLogEntry,
        started: float,
        *,
        messages_api: bool = False,
        compact: bool = False,
        form: Form | None = None,
    ) -> _Opened:
        """Try the deployments in the router's order until one answers or none may be tried.

        ``payload`` is the request as the caller sent it; ``form`` is its body when that is a multipart form,
        which is sent to each deployment tried from the files it was read into. A Messages request
        goes to a deployment's own Messages API when its service has one, as
        it is; only a deployment without one is sent the request's
        chat-completion form, which is built when the first such deployment is tried.
        A Responses request is handled the same way, and its deployments
        that have the Responses API are tried before the others.

        The answer comes back with its status line in and its body unread; a
        refusal no other deployment may be tried after comes back the same way.
        """
        translation: Translation | None = None
        bridge: Bridge | None = None
        responses_api = entry.endpoint == RESPONSES and not compact
        await self._mark_resting(deployments)
        # Only a name with a choice of deployments has a conversation to keep in one place.
        conversation = (
            conversation_key(tenant_id=entry.tenant_id, key_id=entry.key_id, model=entry.model or "", session_id=entry.session_id, payload=payload)
            if len(deployments) > 1 and self._affinity.enabled
            else None
        )
        plan = self._router.plan(deployments, preferred=await self._affinity.preferred(conversation) if conversation is not None else None)
        if responses_api:
            # The API itself before its translation: hosted tools, stored responses and the service's own reasoning
            # items exist only there. Among deployments of one kind the router's order stands.
            plan = sorted(plan, key=lambda item: not self._has_responses(item))
        deadline = started + self._settings.total_timeout_seconds
        calls_left = 1 + self._settings.num_retries
        refusal: GatewayError | None = None
        for index, resolved in enumerate(plan):
            attempt_started = time.monotonic()
            subject, at_limit = await self._admit_deployment(entry, resolved, attempt_started)
            if at_limit is not None:
                refusal = at_limit
                continue
            calls_left -= 1
            may_retry = calls_left > 0 and index < len(plan) - 1 and time.monotonic() < deadline
            if resolved.model_type == IMAGE_GENERATION and resolved.upstream.factory in NATIVE_IMAGES:
                # A native request includes paid submission, polling and result download. A late failure
                # cannot safely be retried against another deployment.
                may_retry = False
            surface = resolved.upstream.messages_surface() if messages_api and resolved.model_id not in self._without_messages else None
            # Whether the Responses request goes out as a chat completion, and whether that is being found out now.
            bridging, probing = responses_api and not self._has_responses(resolved), False
            failure: GatewayError | None = None
            # At most twice: on the service's own API for the caller's protocol, then over chat completions when it has none for this model.
            while True:
                target = replace(resolved, upstream=surface) if surface is not None else resolved
                dialect = target.upstream.dialect
                # What this deployment's answer has to be turned back from, if anything.
                translating: Translation | Bridge | None = None
                if messages_api and dialect != ANTHROPIC:
                    if translation is None:
                        try:
                            translation = await anthropic.translate_request(payload)
                        except ValueError as error:
                            raise errors.invalid_request(str(error), code="invalid_messages_request") from None
                    translating = translation
                elif bridging:
                    if bridge is None:
                        try:
                            bridge = await responses_bridge.translate_request(payload)
                        except ValueError as error:
                            raise errors.invalid_request(str(error), code="invalid_responses_request") from None
                    translating = bridge
                body = translating.body if translating is not None else payload
                # OpenAI runs the Responses API's web search tool; whether another service does shows in its answer.
                searching = responses_api and not bridging and resolved.upstream.factory != "OpenAI" and _declares_hosted_search(payload)
                head, rest = b"", None
                try:
                    response, caller_asked_for_usage = await self._send(request, body, target, entry, translated=translating is not None, compact=compact, form=form, deadline=deadline)
                    while response.status_code in (400, 422) and await self._learn(response, resolved.model_id, translated=translating is not None, searching=searching):
                        # The refused wording or limit was the gateway's to choose, so the gateway chooses again; each lesson is tried once.
                        await response.aclose()
                        response, caller_asked_for_usage = await self._send(request, body, target, entry, translated=translating is not None, compact=compact, form=form)
                    if searching and response.status_code == 200 and resolved.model_id not in self._hosted_search:
                        if "text/event-stream" not in response.headers.get("content-type", ""):
                            self._hosted_search[resolved.model_id] = True
                        else:
                            head, rest, begun, failed = await self._read_ahead(response, deadline)
                            if failed is not None and _HOSTED_SEARCH_REFUSED.search(str(failed.get("message") or "")):
                                # Nothing of this answer went to the caller: the service is asked again, without the tool.
                                await response.aclose()
                                self._hosted_search[resolved.model_id] = False
                                head, rest = b"", None
                                response, caller_asked_for_usage = await self._send(request, body, target, entry, translated=translating is not None, compact=compact, form=form)
                            elif begun and failed is None:
                                self._hosted_search[resolved.model_id] = True
                except GatewayError as error:
                    failure = error
                    break
                if surface is not None and response.status_code in (404, 405):
                    await response.aclose()
                    self._without_messages.add(resolved.model_id)
                    surface = None
                    continue
                if responses_api and not bridging and response.status_code in (404, 405) and responses_bridge.stored_state(payload) is None and not requires_images(payload):
                    # The service has no Responses API after all: the same deployment is asked over chat completions.
                    await response.aclose()
                    bridging = probing = True
                    continue
                if probing and response.status_code < 400:
                    # Its chat completions answered where its Responses API was missing; that is how it is asked from now on.
                    self._without_responses.add(resolved.model_id)
                break
            if failure is not None:
                if failure.status_code >= 500:
                    status = STATUS_TIMEOUT if failure.code == "upstream_timeout" else STATUS_UNREACHABLE
                    await self._failed(resolved, status, len(plan))
                entry.attempts.append(_attempt(resolved, failure.status_code, failure.code, attempt_started))
                if not may_retry:
                    raise failure
                await self._release(entry.id, subject)
                continue
            if response.status_code >= 400:
                # A server without the Responses API says so with 404 or 405; that is no fault of the deployment.
                if not (entry.endpoint == RESPONSES and translating is None and response.status_code in (404, 405)):
                    await self._failed(resolved, response.status_code, len(plan))
                entry.attempts.append(_attempt(resolved, response.status_code, None, attempt_started))
                if may_retry and is_retryable(response.status_code):
                    await response.aclose()
                    await self._release(entry.id, subject)
                    continue
                return _Opened(response, caller_asked_for_usage, translating, dialect)
            self._router.succeeded(resolved.model_id)
            if conversation is not None:
                await self._affinity.remember(conversation, resolved.model_id)
            # A turn with web searches asks its deployment several times. Its earlier answers are not deployments
            # the request moved on from, which is what the attempts tell: the failures stay, and the last answer.
            entry.attempts[:] = [attempt for attempt in entry.attempts if attempt.status_code >= 400]
            entry.attempts.append(_attempt(resolved, response.status_code, None, attempt_started))
            return _Opened(response, caller_asked_for_usage, translating, dialect, head, rest)
        # Only deployments at their limit were left.
        assert refusal is not None
        raise refusal

    def _has_responses(self, resolved: ResolvedModel) -> bool:
        """Whether a deployment's service takes Responses requests for it, as far as is known."""
        return resolved.upstream.responses and resolved.model_id not in self._without_responses

    # -- a turn with web searches run here ---------------------------------------------------------------------------

    async def _search_turn(
        self, request: Request, payload: dict[str, Any], tool: web_search.SearchTool, caller: Caller, deployments: list[ResolvedModel], entry: RequestLogEntry, started: float
    ) -> Response:
        """Answer a Messages request that declares web search, running the model's searches here (see ``web_search``).

        The caller gets one message. It is built from as many upstream answers
        as the model's searches take; the request is logged and settled once,
        with the tokens of all of them.
        """
        settings = await self._store.search_settings(caller)
        deadline = started + self._settings.total_timeout_seconds

        async def search(query: str) -> list[web_search.Hit]:
            if settings is None:
                # Nobody set a search service up: the model is told so, and says so instead of making results up.
                raise web_search.SearchFailed(web_search.UNAVAILABLE)
            return await self._searcher(settings, query, tool)

        turn = web_search.Turn(payload, tool, search)
        opened = await self._open(request, turn.request, deployments, entry, started, messages_api=True)
        if opened.refused:
            return await self._relay_failure(opened.response, opened.response.headers.get("content-type", "application/json"), entry, started, opened.translation, opened.dialect)

        async def following(leg: dict[str, Any]) -> AsyncIterator[bytes]:
            if time.monotonic() > deadline:
                raise web_search.LegFailed(errors.upstream_timeout().message)
            try:
                answer = await self._open(request, leg, deployments, entry, started, messages_api=True)
            except GatewayError as error:
                raise web_search.LegFailed(error.message) from None
            if answer.refused:
                # The caller's status line went out with the first answer; this one's refusal can only be reported in the stream.
                status = answer.response.status_code
                await answer.response.aclose()
                raise web_search.LegFailed(errors.upstream_error(status).message)
            return self._leg(answer, entry, started, deadline)

        first = self._leg(opened, entry, started, deadline)
        if entry.stream:
            headers = {REQUEST_ID_HEADER: entry.id, "cache-control": "no-cache", "x-accel-buffering": "no"}
            return StreamingResponse(self._search_stream(turn, first, following, entry, started), status_code=200, media_type="text/event-stream", headers=headers)
        async with contextlib.aclosing(turn.run(first, following)) as running:
            events = [event async for event in running]
        entry.usage = _search_usage(turn)
        if turn.failed:
            # Nothing was sent yet, so the failure of a later answer is still this request's own.
            reported: dict[str, Any] = next((event["error"] for event in events if event.get("type") == "error" and isinstance(event.get("error"), dict)), {})
            raise GatewayError(502, str(reported.get("message") or errors.upstream_error(502).message), error_type="upstream_error", code="upstream_error")
        entry.status_code = 200
        await self._finish(entry, started)
        return Response(content=json.dumps(web_search.assemble(events), ensure_ascii=False).encode("utf-8"), status_code=200, media_type="application/json", headers={REQUEST_ID_HEADER: entry.id})

    def _leg(self, opened: _Opened, entry: RequestLogEntry, started: float, deadline: float) -> AsyncIterator[bytes]:
        """One upstream answer of a turn built here, as Messages events. The turn ends the request; this only reads."""
        response = opened.response
        if "text/event-stream" not in response.headers.get("content-type", ""):
            return self._whole_leg(opened, deadline)
        native = opened.dialect == ANTHROPIC
        tap = AnthropicUsageTap() if native else SSEUsageTap(hide_usage_only_chunk=False)
        events = self._stream(response, tap, entry, started, deadline, style=ANTHROPIC if native else "", leg=True)
        return opened.translation.stream(events) if opened.translation is not None else events

    async def _whole_leg(self, opened: _Opened, deadline: float) -> AsyncIterator[bytes]:
        """An upstream that answered a streamed request in one piece: the events its message stands for."""
        response = opened.response
        try:
            async with asyncio.timeout(max(deadline - time.monotonic(), 0.001)):
                raw = await response.aread()
            message = json.loads(opened.translation.response(bytes(raw)) if opened.translation is not None else raw)
            if not isinstance(message, dict):
                raise ValueError("not a message")
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
            yield anthropic_stream.sse(anthropic.gateway_error_body(errors.upstream_error(response.status_code)))
            return
        finally:
            await response.aclose()
        for event in web_search.message_events(message):
            yield anthropic_stream.sse(event)

    async def _search_stream(
        self, turn: web_search.Turn, first: AsyncIterator[bytes], following: Callable[[dict[str, Any]], Coroutine[Any, Any, AsyncIterator[bytes]]], entry: RequestLogEntry, started: float
    ) -> AsyncIterator[bytes]:
        outcome = "client_closed"
        try:
            async with contextlib.aclosing(turn.run(first, following)) as events:
                async for event in events:
                    yield anthropic_stream.sse(event)
            outcome = "upstream_stream_error" if turn.failed else "completed"
        finally:
            # As in ``_stream``: a caller that hangs up cancels this generator, so the log is written in a task of its own.
            self._spawn(self._finish_search(turn, entry, started, outcome))

    async def _finish_search(self, turn: web_search.Turn, entry: RequestLogEntry, started: float, outcome: str) -> None:
        entry.usage = _search_usage(turn)
        entry.status_code = 200
        if outcome == "client_closed":
            entry.status_code, entry.error_type, entry.error_code = CLIENT_CLOSED_STATUS, "client_closed", None
        elif outcome != "completed":
            entry.error_type, entry.error_code = "upstream_error", outcome
        await self._finish(entry, started)

    async def _close(self, response: httpx.Response) -> None:
        try:
            await response.aclose()
        except httpx.HTTPError:
            logger.debug("model gateway: closing the upstream stream failed", exc_info=True)

    async def _read_ahead(self, response: httpx.Response, deadline: float) -> tuple[bytes, AsyncIterator[bytes], bool, dict[str, Any] | None]:
        """Read a Responses stream up to its first event that says more than that the response has begun.

        Returns what was read, the stream to read on from, whether it got that far, and the error of a response
        that failed before it produced anything. The caller has seen nothing of the stream yet, so such a
        failure can still be answered by asking the service again.
        """
        stream = response.aiter_raw()
        head = bytearray()
        try:
            async with asyncio.timeout(max(deadline - time.monotonic(), 0.001)):
                async for chunk in stream:
                    head += chunk
                    begun, error = _opening(bytes(head))
                    if begun:
                        return bytes(head), stream, True, error
        except (TimeoutError, httpx.TimeoutException):
            await self._close(response)
            raise errors.upstream_timeout() from None
        except httpx.HTTPError:
            await self._close(response)
            raise errors.upstream_unreachable() from None
        # The stream ended in its opening; what there is of it is the answer.
        return bytes(head), stream, False, None

    async def _learn(self, response: httpx.Response, model_id: str, *, translated: bool, searching: bool = False) -> bool:
        """Take from a refusal what the next attempt can do differently; ``False`` when it teaches nothing new.

        ``searching`` marks a Responses request that declares the web search tool to a service not known to run it.
        """
        error = await _refusal(response)
        if error is None:
            return False
        if searching and self._hosted_search.get(model_id) is not False and _HOSTED_SEARCH_REFUSED.search(str(error.get("message") or "")):
            self._hosted_search[model_id] = False
            return True
        limit = _output_limit(error)
        if limit is not None:
            # Clients ask for their own default output size, whatever the model; the service says what it takes.
            if self._output_limits.get(model_id) == limit:
                return False
            self._output_limits[model_id] = limit
            return True
        rewording = _rewording(error) if translated else None
        known = self._rewordings.setdefault(model_id, set())
        if rewording is None or rewording in known:
            return False
        known.add(rewording)
        return True

    async def _mark_resting(self, deployments: list[ResolvedModel]) -> None:
        """Take over the cooldowns other processes gave these deployments."""
        if self._cooldowns is not None and len(deployments) > 1:
            for model_id in await self._cooldowns.resting([item.model_id for item in deployments]):
                self._router.rest(model_id)

    async def _admit_deployment(self, entry: RequestLogEntry, resolved: ResolvedModel, since: float) -> tuple[Subject | None, GatewayError | None]:
        """Turn the request to a deployment: what its own limit holds a slot for, or the refusal of a deployment at its limit."""
        entry.upstream_model_id = resolved.upstream.model_id
        entry.upstream_model_name = resolved.upstream.model_name[:_MAX_END_USER_LENGTH]
        entry.price = resolved.price
        subject = model_subject(resolved)
        if subject is not None:
            try:
                await self._limiter.admit(entry.id, [subject])
            except GatewayError as error:
                # A deployment at its own limit is passed over without an upstream call.
                entry.attempts.append(_attempt(resolved, error.status_code, error.code, since))
                return subject, error
            admitted = self._admitted.setdefault(entry.id, [])
            if subject not in admitted:
                # A request that calls its deployment more than once is settled against it once.
                admitted.append(subject)
        return subject, None

    async def _failed(self, resolved: ResolvedModel, status_code: int, deployments: int) -> None:
        """Count a failed call and, when it rests the deployment, tell the other processes."""
        if self._router.failed(resolved.model_id, status_code, deployments=deployments) and self._cooldowns is not None:
            await self._cooldowns.mark(resolved.model_id, self._router.cooldown_seconds)

    async def _release(self, request_id: str, subject: Subject | None) -> None:
        """Give back the slot of a deployment the request moved on from."""
        if subject is None:
            return
        admitted = self._admitted.get(request_id)
        if admitted is not None and subject in admitted:
            admitted.remove(subject)
        await self._limiter.settle(request_id, [subject], None)

    async def _send(
        self,
        request: Request,
        payload: dict[str, Any],
        resolved: ResolvedModel,
        entry: RequestLogEntry,
        *,
        translated: bool = False,
        compact: bool = False,
        form: Form | None = None,
        deadline: float | None = None,
    ) -> tuple[httpx.Response, bool]:
        """Call one deployment and return its response once the status line is in.

        ``translated`` marks a chat completion the gateway built from a Messages or a Responses request,
        ``compact`` a request for the Responses API's ``/compact``. ``form`` is the body of a multipart request,
        which goes out in place of ``payload``.
        """
        upstream = resolved.upstream
        if resolved.model_type == IMAGE_GENERATION and upstream.factory in NATIVE_IMAGES:
            timeout = self._settings.total_timeout_seconds if deadline is None else deadline - time.monotonic()
            if timeout <= 0:
                raise errors.upstream_timeout()
            return await native_images.generate(self._client, upstream, entry, payload, form, timeout), True
        if upstream.speaks_in_session:
            headers = {**upstream.credential_headers(), REQUEST_ID_HEADER: entry.id, loops.VISITED_HEADER: loops.visiting(request.headers, resolved.model_id)}
            settings = self._settings
            answer = await speech.read_aloud(
                upstream,
                payload,
                headers,
                connect_seconds=settings.connect_timeout_seconds,
                silence_seconds=settings.stream_idle_timeout_seconds,
                first_seconds=settings.first_response_timeout_seconds,
            )
            return answer, True
        if form is not None:
            replacing = {"model": upstream.model_name}
            if entry.endpoint == TRANSCRIPTIONS and form.text("response_format") == _AS_TEXT:
                # Plain text comes without usage; the text is taken out of the JSON answer (see ``_deliver``).
                replacing["response_format"] = "json"
            # The length is known, so the body is not sent in chunks, which not every server takes.
            content_type, length, parts = form.encoded(replacing)
            url = upstream.endpoint_url(IMAGE_EDITS if entry.endpoint == EDITS else resolved.model_type)
            return await self._post(request, url, parts, {"content-type": content_type, "content-length": str(length)}, resolved, entry), True
        body = dict(payload)
        body["model"] = upstream.model_name
        # What goes out is a Responses request only when it was not rebuilt.
        responses = entry.endpoint == RESPONSES and not translated
        if responses and self._hosted_search.get(resolved.model_id) is False and _declares_hosted_search(body):
            # The service said it cannot run the tool for this model; the model answers without searching.
            _without_hosted_search(body)
        if translated:
            _reword(body, self._rewordings.get(resolved.model_id, frozenset()), openai=upstream.factory == "OpenAI")
        limit = self._output_limits.get(resolved.model_id)
        for name in ("max_tokens", "max_completion_tokens", "max_output_tokens") if limit is not None else ():
            if type(body.get(name)) is int and body[name] > limit:
                body[name] = limit
        caller_asked_for_usage = True
        native = upstream.dialect == ANTHROPIC
        # A Responses stream always ends with the usage; only chat completions have to be asked for it.
        if resolved.model_type == "chat" and entry.stream and not native and not responses:
            options = body.get("stream_options")
            options = dict(options) if isinstance(options, dict) else {}
            caller_asked_for_usage = options.get("include_usage") is True
            options["include_usage"] = True
            body["stream_options"] = options
        if upstream.dialect:
            body = rerank.to_upstream(upstream.dialect, body)
        headers = {"content-type": "application/json"}
        if native:
            # The caller's protocol version and beta features decide what the request body may contain.
            headers["anthropic-version"] = request.headers.get("anthropic-version") or ANTHROPIC_VERSION
            if "anthropic-beta" in request.headers:
                headers["anthropic-beta"] = request.headers["anthropic-beta"]
        url = upstream.endpoint_url(RESPONSES if responses else resolved.model_type) + ("/compact" if compact else "")
        return await self._post(request, url, _encode_body(body), headers, resolved, entry), caller_asked_for_usage

    async def _post(self, request: Request, url: str, content: bytes | AsyncIterator[bytes], content_headers: dict[str, str], resolved: ResolvedModel, entry: RequestLogEntry) -> httpx.Response:
        """Send a request body to a deployment under its own credential; the response comes back with its status line in."""
        # Compression would make the relayed bytes depend on content-encoding handling.
        headers = {**content_headers, "accept": request.headers.get("accept") or "application/json", "accept-encoding": "identity", REQUEST_ID_HEADER: entry.id}
        headers.update(resolved.upstream.credential_headers())
        # Should this upstream be the gateway itself, the call is not routed to this deployment a second time.
        headers[loops.VISITED_HEADER] = loops.visiting(request.headers, resolved.model_id)
        upstream_request = self._client.build_request("POST", url, content=content, headers=headers)
        # The client's read timeout is for the gaps within an answer. An answer that is not streamed starts when it is
        # finished, so its first byte is given longer; the transport reads this value again for the body.
        timeouts = upstream_request.extensions["timeout"]
        gap, timeouts["read"] = timeouts["read"], self._settings.first_response_timeout_seconds
        try:
            async with asyncio.timeout(self._settings.first_response_timeout_seconds):
                return await self._client.send(upstream_request, stream=True)
        except (TimeoutError, httpx.TimeoutException):
            raise errors.upstream_timeout() from None
        except httpx.HTTPError:
            raise errors.upstream_unreachable() from None
        finally:
            timeouts["read"] = gap

    async def _deliver(
        self,
        response: httpx.Response,
        caller_asked_for_usage: bool,
        entry: RequestLogEntry,
        started: float,
        deadline: float,
        translation: Translation | Bridge | None = None,
        dialect: str = "",
        complete: Callable[[dict[str, Any]], bool] | None = None,
        head: bytes = b"",
        rest: AsyncIterator[bytes] | None = None,
        hosted_images: HostedImages | None = None,
        *,
        as_text: bool = False,
    ) -> Response:
        """Hand the caller a deployment's answer.

        ``complete`` fills in a Responses API response object (see ``open_responses``); ``head`` and ``rest`` are a
        stream that was read ahead. ``as_text`` gives the caller the transcript in a JSON answer as plain text.
        """
        content_type = response.headers.get("content-type", "application/json")
        # What the upstream speaks: a rebuilt request is answered by a chat completion, whatever the caller's endpoint.
        responses = entry.endpoint == RESPONSES and translation is None
        images = entry.endpoint in (IMAGES, EDITS)
        if entry.endpoint == SPEECH:
            return self._speech(response, content_type, entry, started, deadline)
        if "text/event-stream" in content_type:
            style = ANTHROPIC if dialect == ANTHROPIC else RESPONSES if responses else ""
            tap = (
                AnthropicUsageTap()
                if style == ANTHROPIC
                else ResponsesUsageTap(complete, hosted_images)
                if style == RESPONSES
                else ImageUsageTap()
                if images
                else TranscriptionUsageTap()
                if entry.endpoint == TRANSCRIPTIONS
                else SSEUsageTap(hide_usage_only_chunk=not caller_asked_for_usage)
            )
            events = self._stream(response, tap, entry, started, deadline, style=style, head=head, following=rest)
            return StreamingResponse(
                translation.stream(events) if translation is not None else events,
                status_code=response.status_code,
                media_type=content_type,
                headers={REQUEST_ID_HEADER: entry.id, "cache-control": "no-cache", "x-accel-buffering": "no"},
            )
        try:
            async with asyncio.timeout(max(deadline - time.monotonic(), 0.001)):
                raw = await response.aread()
        except (TimeoutError, httpx.TimeoutException):
            raise errors.upstream_timeout() from None
        except httpx.HTTPError:
            raise errors.upstream_unreachable() from None
        finally:
            await response.aclose()
        body = bytes(raw)
        try:
            answer = json.loads(raw)
            if images:
                entry.usage = image_usage_from_payload(answer)
            elif entry.endpoint == TRANSCRIPTIONS:
                entry.usage = transcription_usage_from_payload(answer)
                transcript = _text_of(answer) if as_text else None
                if transcript is not None:
                    body, content_type = transcript, "text/plain; charset=utf-8"
            else:
                entry.usage = anthropic_usage_from_payload(answer) if dialect == ANTHROPIC else responses_usage_from_payload(answer, hosted_images) if responses else usage_from_payload(answer)
            if complete is not None and isinstance(answer, dict) and answer.get("object", "response") == "response" and complete(answer):
                body = json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (ValueError, UnicodeDecodeError):
            pass
        try:
            if translation is not None:
                body = translation.response(body)
            elif dialect:
                body = rerank.from_upstream(dialect, body)
        except (ValueError, KeyError, TypeError):
            raise errors.upstream_error(response.status_code) from None
        entry.status_code = response.status_code
        await self._finish(entry, started)
        return Response(content=body, status_code=response.status_code, media_type=content_type, headers={REQUEST_ID_HEADER: entry.id})

    def _speech(self, response: httpx.Response, content_type: str, entry: RequestLogEntry, started: float, deadline: float) -> Response:
        """Hand on speech as it is made: a sound file, or events with the sound in them."""
        events = "text/event-stream" in content_type
        spoken = response.stream if isinstance(response.stream, speech.SpokenAnswer) else None
        tap = _Spoken(spoken) if spoken is not None else SpeechUsageTap((entry.given or {}).get(INPUT_CHARACTERS), events=events)
        return (StreamingResponse if events else _SoundResponse)(
            # ``httpx`` would close the session before it says that the body has ended, and the caller would wait for the farewell.
            self._stream(response, tap, entry, started, deadline, style="" if events else SOUND, following=aiter(spoken) if spoken is not None else None),
            status_code=response.status_code,
            # As it came: Starlette adds a charset to text alone.
            media_type=content_type,
            headers={REQUEST_ID_HEADER: entry.id, "cache-control": "no-cache", "x-accel-buffering": "no"},
        )

    async def _relay_failure(self, response: httpx.Response, content_type: str, entry: RequestLogEntry, started: float, translation: Translation | Bridge | None = None, dialect: str = "") -> Response:
        status = response.status_code
        try:
            raw = bytearray()
            if response.is_stream_consumed:
                # A transport that buffers the body hands it over already read.
                raw += response.content
            else:
                async for chunk in response.aiter_raw():
                    raw += chunk
                    if len(raw) > _MAX_ERROR_BODY_BYTES:
                        break
        except httpx.HTTPError:
            raise errors.upstream_unreachable() from None
        finally:
            await response.aclose()
        if status in (401, 403):
            raise errors.upstream_auth_error()
        if status >= 500 or len(raw) > _MAX_ERROR_BODY_BYTES:
            raise errors.upstream_error(status)
        # Other client errors are the upstream's verdict on the request itself.
        if dialect:
            raw = bytearray(rerank.error_from_upstream(dialect, bytes(raw)))
        if dialect == ANTHROPIC and translation is None:
            # Not every Messages service words its refusals the way Anthropic does; the caller's SDK reads only that shape.
            raw, content_type = bytearray(_as_anthropic_error(status, bytes(raw), entry.id)), "application/json"
        if entry.endpoint == RESPONSES and status in (400, 413, 422):
            # Codex compacts and goes on only when the refusal carries OpenAI's code for it.
            raw = bytearray(_as_context_overflow(bytes(raw)) or raw)
        entry.status_code, entry.error_type, entry.error_code = status, "upstream_rejected", _upstream_error_code(bytes(raw))
        await self._finish(entry, started)
        headers = {REQUEST_ID_HEADER: entry.id}
        if "retry-after" in response.headers:
            headers["retry-after"] = response.headers["retry-after"]
        if isinstance(translation, Translation):
            return Response(content=anthropic.upstream_error_body(status, bytes(raw), entry.id), status_code=status, media_type="application/json", headers=headers)
        # A chat-completions service words its refusals in the envelope a Responses caller reads as well.
        return Response(content=bytes(raw), status_code=status, media_type=content_type, headers=headers)

    async def _stream(
        self,
        response: httpx.Response,
        tap: SSEUsageTap | _Spoken,
        entry: RequestLogEntry,
        started: float,
        deadline: float,
        *,
        style: str = "",
        leg: bool = False,
        head: bytes = b"",
        following: AsyncIterator[bytes] | None = None,
    ) -> AsyncIterator[bytes]:
        # The status line is already sent, so failures are reported as a final
        # SSE error event. "client_closed" stands until the stream ends itself.
        # ``leg`` marks one of several upstream answers of a turn built here: its end is not the request's.
        # ``head`` and ``following`` are a stream that was read ahead: what was read of it, and where to read on.
        outcome = "client_closed"
        try:
            async for chunk in _resumed(head, following) if following is not None else response.aiter_raw():
                if time.monotonic() > deadline:
                    outcome = "upstream_timeout"
                    yield _sse_error(errors.upstream_timeout(), style=style)
                    break
                forwarded = tap.feed(chunk)
                if forwarded:
                    if entry.first_token_ms is None:
                        entry.first_token_ms = _elapsed_ms(started)
                    yield forwarded
                if tap.finished:
                    # The terminator is delivered. SDKs hang up on it at once and
                    # some upstreams keep the connection open, so stop here.
                    outcome = "completed"
                    break
            else:
                rest = tap.flush()
                if rest:
                    yield rest
                outcome = "completed"
        except httpx.TimeoutException:
            outcome = "upstream_timeout"
            yield _sse_error(errors.upstream_timeout(), style=style)
        except httpx.HTTPError:
            outcome = "upstream_stream_error"
            yield _sse_error(errors.upstream_unreachable(), style=style)
        finally:
            # A caller that hangs up right after the terminator received everything.
            if outcome == "client_closed" and tap.finished:
                outcome = "completed"
            # A disconnecting client cancels this generator; awaits here would be
            # cancelled with it, so cleanup and the log write run in their own task.
            self._spawn(self._close(response) if leg else self._finish_stream(response, tap, entry, started, outcome))

    async def _finish_stream(self, response: httpx.Response, tap: SSEUsageTap | _Spoken, entry: RequestLogEntry, started: float, outcome: str) -> None:
        # The caller has its answer, or has left; a service may take seconds to say goodbye.
        took = _elapsed_ms(started)
        try:
            await response.aclose()
        except httpx.HTTPError:
            logger.debug("model gateway: closing the upstream stream failed", exc_info=True)
        entry.usage = tap.usage
        entry.status_code = response.status_code
        if outcome == "client_closed":
            entry.status_code, entry.error_type, entry.error_code = CLIENT_CLOSED_STATUS, "client_closed", None
        elif outcome != "completed":
            entry.error_type, entry.error_code = "upstream_error", outcome
        await self._finish(entry, started, took)

    async def _finish(self, entry: RequestLogEntry, started: float, took: int | None = None) -> None:
        entry.duration_ms = _elapsed_ms(started) if took is None else took
        if entry.given:
            # Kept with the usage, where the log shows them; what the answer itself reports stands.
            entry.usage = dataclasses.replace(entry.usage, details={**entry.given, **(entry.usage.details or {})})
        subjects = self._admitted.pop(entry.id, None)
        if subjects:
            # Settle before the log write so a slow database does not hold a slot.
            try:
                await self._limiter.settle(entry.id, subjects, entry.usage.total_tokens, nano_usd(entry.cost))
            except Exception:
                logger.exception("model gateway: failed to settle limits for request %s", entry.id)
        try:
            await self._store.record(entry)
        except Exception:
            # The response is already decided; losing a log row must not change it.
            logger.exception("model gateway: failed to write request log %s", entry.id)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
