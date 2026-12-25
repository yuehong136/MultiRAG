"""ASGI application of the model gateway data plane.

It serves ``/v1``, and the same APIs under ``/claude-code`` (with the model
list Claude Code's picker reads) and ``/codex/v1``; it does not import
``api.apps``. Errors use the OpenAI error envelope, or Anthropic's for a
caller that speaks Messages, and every response carries ``x-request-id``.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.model_gateway import anthropic, clients, codex, errors, installers, overload, responses_bridge, videos, web_search
from api.model_gateway.affinity import Affinity
from api.model_gateway.catalog import IMAGE_GENERATION, SPEECH, SPEECH_TO_TEXT, TEXT_TO_SPEECH, TRANSCRIPTIONS, VIDEO_GENERATION, takes_reference_images
from api.model_gateway.codex import CodexReleases
from api.model_gateway.errors import GatewayError
from api.model_gateway.health import HealthChecker, HealthStore
from api.model_gateway.limits import Limiter, MemoryLimiter
from api.model_gateway.price_refresh import refresher_of
from api.model_gateway.redis_state import RedisAffinity, RedisCooldowns, RedisLimiter, shared_redis
from api.model_gateway.relay import EDITS, IMAGES, REQUEST_ID_HEADER, Relay, caller_credential, request_id_of
from api.model_gateway.retention import LogCleaner, LogPruner
from api.model_gateway.store import GatewayStore, PublicModel, SqlGatewayStore
from common.app_config import ModelGatewayConfig, get_app_config
from common.video_protocol import VideoError

logger = logging.getLogger(__name__)

_MAX_UPSTREAM_CONNECTIONS = 1000
_MAX_KEEPALIVE_CONNECTIONS = 100


def _architecture(model: PublicModel) -> dict[str, Any]:
    """What a model takes and returns, in the shape of OpenRouter's model list.

    OpenAI's model object says nothing about capabilities, so a caller could not
    tell which models read images; clients that know OpenRouter's field can.
    """
    # Images are read on the chat endpoints. An image model is given the images to work from on the edits endpoint,
    # or in the generation request itself, where its service takes them and the gateway carries them there.
    reads = model.vision and "chat" in model.endpoints
    edits = IMAGE_GENERATION in model.endpoints and takes_reference_images(model.provider)
    inputs = ["text", "image"] if reads or edits or VIDEO_GENERATION in model.endpoints else ["text"]
    if SPEECH_TO_TEXT in model.endpoints:
        inputs = ["audio"] if len(model.endpoints) == 1 else [*inputs, "audio"]
    modalities = {"chat": "text", "embedding": "embeddings", IMAGE_GENERATION: "image", VIDEO_GENERATION: "video", "rerank": "scores", SPEECH_TO_TEXT: "transcription", TEXT_TO_SPEECH: "speech"}
    outputs = [name for kind, name in modalities.items() if kind in model.endpoints] or ["scores"]
    return {"modality": f"{'+'.join(inputs)}->{'+'.join(outputs)}", "input_modalities": inputs, "output_modalities": outputs}


def _listed(model: PublicModel) -> dict[str, Any]:
    """OpenAI's model object, ``shutdown_date`` included, with the two fields of OpenRouter's that say what it is for and where to call it."""
    return {
        "id": model.name,
        "object": "model",
        "created": model.created,
        "owned_by": "multirag",
        "shutdown_date": model.shutdown_date,
        "architecture": _architecture(model),
        "endpoints": list(model.paths),
    }


def _speaks_anthropic(request: Request) -> bool:
    """Whether the caller expects Anthropic's shapes: its paths, or the header every Anthropic SDK sends."""
    return request.url.path.startswith(("/v1/messages", "/claude-code/")) or "anthropic-version" in request.headers


def _request_headers(request: Request) -> dict[str, str]:
    request_id = request_id_of(request)
    # ``request-id`` is the name Anthropic's SDKs read.
    return {REQUEST_ID_HEADER: request_id, "request-id": request_id} if _speaks_anthropic(request) else {REQUEST_ID_HEADER: request_id}


def _error_response(request: Request, error: GatewayError) -> JSONResponse:
    content = anthropic.gateway_error_body(error, request_id_of(request)) if _speaks_anthropic(request) else error.body()
    return JSONResponse(status_code=error.status_code, content=content, headers={**error.headers, **_request_headers(request)})


async def _warm_up() -> None:
    """Load what turns a Messages and a Responses request into a chat completion; the second import is the short one."""
    await anthropic.warm_up()
    await responses_bridge.warm_up()


def create_app(
    *,
    store: GatewayStore | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    config: ModelGatewayConfig | None = None,
    limiter: Limiter | None = None,
    searcher: web_search.Searcher | None = None,
) -> FastAPI:
    """Build the data plane. ``store``, ``transport``, ``limiter`` and ``searcher`` are injectable for tests."""
    settings = config or get_app_config().model_gateway
    if store is None:
        from api.db.db_models import async_session_factory

        if async_session_factory is None:
            raise RuntimeError("The model gateway requires the PostgreSQL async engine")
        store = SqlGatewayStore(async_session_factory)
    gateway_store: GatewayStore = store
    # Where the event loop takes only so many sockets, the pools keep to their share (see ``overload``).
    room = overload.capacity(settings.max_connections)
    redis = shared_redis(get_app_config().redis, max_connections=room.redis_connections if room is not None else None) if settings.state_store == "redis" else None
    cooldowns = RedisCooldowns(redis) if redis is not None else None
    gateway_limiter: Limiter
    if limiter is not None:
        gateway_limiter = limiter
    elif redis is not None:
        # A slot nobody gave back is free again once no call could still be running.
        gateway_limiter = RedisLimiter(redis, gateway_store.quota_used_since, slot_ttl_seconds=settings.total_timeout_seconds + 60, window_start=gateway_store.open_quota_window)
    else:
        gateway_limiter = MemoryLimiter(usage_since=gateway_store.quota_used_since, window_start=gateway_store.open_quota_window)
    video_jobs = videos.gateway_video_jobs(gateway_store.sessions, gateway_limiter) if isinstance(gateway_store, SqlGatewayStore) else None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # read/write bound the gap between two pieces of data; the wait for the
        # response head and the whole call have their own limits in the relay.
        timeout = httpx.Timeout(
            connect=settings.connect_timeout_seconds,
            read=settings.stream_idle_timeout_seconds,
            write=settings.stream_idle_timeout_seconds,
            pool=settings.connect_timeout_seconds,
        )
        limits = httpx.Limits(
            max_connections=(room.upstream_connections if room is not None else None) or _MAX_UPSTREAM_CONNECTIONS,
            max_keepalive_connections=(room.upstream_keepalive if room is not None else None) or _MAX_KEEPALIVE_CONNECTIONS,
        )
        async with httpx.AsyncClient(transport=transport, timeout=timeout, limits=limits, follow_redirects=False) as client:
            affinity = Affinity(seconds=settings.session_affinity_seconds, shared=RedisAffinity(redis) if redis is not None else None)
            relay = Relay(client, gateway_store, settings, gateway_limiter, cooldowns=cooldowns, affinity=affinity, searcher=searcher)
            app.state.relay = relay
            app.state.codex_releases = CodexReleases(client, settings.codex_release_files_url)
            cleanup: asyncio.Task[None] | None = None
            if settings.log_retention_days > 0 and isinstance(gateway_store, LogPruner):
                cleaner = LogCleaner(gateway_store, retention_days=settings.log_retention_days, interval_seconds=settings.log_cleanup_interval_seconds)
                cleanup = asyncio.create_task(cleaner.run_forever(), name="model-gateway-log-cleanup")
            checks: asyncio.Task[None] | None = None
            if settings.health_check_interval_seconds > 0 and isinstance(gateway_store, HealthStore):
                checker = HealthChecker(client, gateway_store, relay.router, interval_seconds=settings.health_check_interval_seconds, timeout_seconds=settings.health_check_timeout_seconds)
                checks = asyncio.create_task(checker.run_forever(), name="model-gateway-health-checks")
            # LiteLLM's translations behind /v1/messages and /v1/responses take seconds to import; do it before the first request.
            warm = asyncio.create_task(_warm_up(), name="model-gateway-messages-adapter") if settings.messages_api_warm_up else None
            prices: asyncio.Task[None] | None = None
            refresher = refresher_of(settings)
            if refresher is not None:
                prices = asyncio.create_task(refresher.run_forever(), name="model-gateway-price-map")
            poller = asyncio.create_task(video_jobs.run(), name="model-gateway-video-poll") if video_jobs else None
            try:
                yield
            finally:
                for task in (cleanup, checks, prices, warm, poller):
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                await relay.drain()
                if redis is not None:
                    await redis.aclose()

    app = FastAPI(title="MultiRAG Model Gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    if video_jobs:
        app.state.video_jobs = video_jobs
        videos.mount(app, gateway_store, gateway_limiter, settings, video_jobs)

    @app.exception_handler(VideoError)
    async def video_error_handler(request: Request, error: VideoError) -> JSONResponse:
        kind = "upstream_error" if error.status >= 500 else "rate_limit_error" if error.status == 429 else "invalid_request_error"
        return _error_response(request, GatewayError(error.status, error.code.replace("_", " "), error_type=kind, code=error.code, headers=errors.FINAL))

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(request: Request, error: GatewayError) -> JSONResponse:
        return _error_response(request, error)

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, error: StarletteHTTPException) -> JSONResponse:
        if error.status_code == 404:
            return _error_response(request, errors.not_found())
        if error.status_code == 405:
            return _error_response(request, errors.method_not_allowed())
        return _error_response(request, GatewayError(error.status_code, str(error.detail), error_type="invalid_request_error", code="http_error"))

    @app.exception_handler(Exception)
    async def unexpected_error_handler(request: Request, error: Exception) -> JSONResponse:
        logger.exception("model gateway: unhandled error for request %s", request_id_of(request))
        return _error_response(request, errors.internal_error())

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # One command that sets a coding agent up: scripts for each client and shell (see ``installers``). They hold no
    # secret, so they are served to anyone who can reach the gateway; the key is given to the script, not to the URL.

    def setup_script(client: str, shell: str) -> Callable[..., Awaitable[PlainTextResponse]]:
        async def script(request: Request, model: str = "", fast_model: str = "", name: str = "") -> PlainTextResponse:
            # The address callers are told to use, or else the one this request came in on.
            configured = settings.public_base_url.strip().rstrip("/")
            address = configured.removesuffix("/v1") if configured else str(request.base_url).rstrip("/")
            try:
                text = installers.render(client, shell, gateway_url=address, model=model, fast_model=fast_model, name=name)
            except ValueError as error:
                raise errors.invalid_request(str(error), code="invalid_setup_option") from None
            return PlainTextResponse(text, media_type=installers.SHELLS[shell], headers={"cache-control": "no-store", **_request_headers(request)})

        return script

    for client_name in installers.CLIENTS:
        for shell_name in installers.SHELLS:
            app.get(f"/{client_name}/install.{shell_name}")(setup_script(client_name, shell_name))

    @app.get("/v1/models")
    async def list_models(request: Request) -> JSONResponse:
        caller = await gateway_store.authenticate(caller_credential(request))
        models = await gateway_store.visible_models(caller)
        if _speaks_anthropic(request):
            # Claude Code and Anthropic's SDKs list models with their own page shape.
            return JSONResponse(content=anthropic.models_page([(model.name, model.created) for model in models]), headers=_request_headers(request))
        return JSONResponse(content={"object": "list", "data": [_listed(model) for model in models]}, headers={REQUEST_ID_HEADER: request_id_of(request)})

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint="chat.completions", model_type="chat")

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> Response:
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint="embeddings", model_type="embedding")

    @app.post("/v1/images/generations")
    async def image_generations(request: Request) -> Response:
        """OpenAI's Images API, relayed as it is to the image model's own service; the images are not kept here."""
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint=IMAGES, model_type=IMAGE_GENERATION)

    @app.post("/v1/images/edits")
    async def image_edits(request: Request) -> Response:
        """OpenAI's image edits: a multipart form with the images to work from, relayed part by part to a service that has the endpoint."""
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint=EDITS, model_type=IMAGE_GENERATION, multipart=True)

    @app.post("/v1/audio/transcriptions")
    async def audio_transcriptions(request: Request) -> Response:
        """OpenAI's transcriptions: a multipart form with a recording, relayed part by part; the recording is not kept here."""
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint=TRANSCRIPTIONS, model_type=SPEECH_TO_TEXT, multipart=True)

    @app.post("/v1/audio/speech")
    async def audio_speech(request: Request) -> Response:
        """OpenAI's speech: a text goes in and its sound comes back as it is made, whichever of its APIs the model speaks on; neither is kept here."""
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint=SPEECH, model_type=TEXT_TO_SPEECH)

    @app.websocket("/v1/realtime")
    async def live_transcription(websocket: WebSocket) -> None:
        """A transcription session of OpenAI's Realtime API: audio goes in as it is spoken, and its text comes back."""
        relay: Relay = websocket.app.state.relay
        await relay.live(websocket)

    @app.post("/v1/responses")
    async def responses(request: Request) -> Response:
        """OpenAI's Responses API: relayed to chat models whose service offers it, sent as a chat completion to the others."""
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint="responses", model_type="chat")

    @app.post("/v1/responses/compact")
    async def compact_responses(request: Request) -> Response:
        """The Responses API's request to shorten a conversation, relayed to services that offer it."""
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint="responses", model_type="chat", compact=True)

    @app.post("/v1/rerank")
    async def rerank(request: Request) -> Response:
        """Cohere's and Jina's rerank request, relayed to the model's own rerank service."""
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint="rerank", model_type="rerank")

    @app.post("/v1/messages")
    async def messages(request: Request) -> Response:
        """Anthropic's Messages API, served by the same chat models; errors use Anthropic's envelope."""
        relay: Relay = request.app.state.relay
        response = await relay.handle(request, endpoint="messages", model_type="chat", messages_api=True)
        response.headers["request-id"] = request_id_of(request)
        return response

    @app.post("/v1/messages/count_tokens")
    async def count_message_tokens(request: Request) -> JSONResponse:
        """Anthropic's token counting for a Messages request; nothing is sent upstream."""
        relay: Relay = request.app.state.relay
        return JSONResponse(content={"input_tokens": await relay.count_tokens(request)}, headers=_request_headers(request))

    @app.get("/v1/usage")
    async def own_usage(request: Request) -> JSONResponse:
        """What the calling key has used and may still use: for the holder's own status line or balance display."""
        caller = await gateway_store.authenticate(caller_credential(request))
        now = datetime.now(UTC)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        content = {
            "object": "usage",
            "key": {"name": caller.key_name},
            "limits": {**({"ipm": caller.limits.ipm} if caller.limits.ipm is not None else {}), "rpm": caller.limits.rpm, "tpm": caller.limits.tpm, "max_parallel": caller.limits.max_parallel},
            # Shortest window first. ``resets_at`` is null for a 5-hour window that is not open: it opens with the next call.
            "quotas": [use.view() for use in await gateway_store.quota_uses(caller, now)],
            "today": (await gateway_store.usage_since(caller.key_id, today)).view(),
            "month": (await gateway_store.usage_since(caller.key_id, today.replace(day=1))).view(),
        }
        return JSONResponse(content=content, headers=_request_headers(request))

    # Claude Code's own base URL: the same Messages API, with a model list its picker keeps (see ``clients``).

    @app.get("/claude-code/v1/models")
    async def claude_code_models(request: Request) -> JSONResponse:
        caller = await gateway_store.authenticate(caller_credential(request))
        return JSONResponse(content=clients.claude_code_page(await gateway_store.visible_models(caller)), headers=_request_headers(request))

    @app.post("/claude-code/v1/messages")
    async def claude_code_messages(request: Request) -> Response:
        relay: Relay = request.app.state.relay
        response = await relay.handle(request, endpoint="messages", model_type="chat", messages_api=True, rename=clients.call_name)
        response.headers["request-id"] = request_id_of(request)
        return response

    @app.post("/claude-code/v1/messages/count_tokens")
    async def claude_code_count_tokens(request: Request) -> JSONResponse:
        relay: Relay = request.app.state.relay
        return JSONResponse(content={"input_tokens": await relay.count_tokens(request, rename=clients.call_name)}, headers=_request_headers(request))

    # Codex's own base URL: the same Responses API, and the model catalog Codex asks for at startup (see ``codex``).

    @app.get("/codex/v1/models")
    async def codex_models(request: Request) -> JSONResponse:
        caller = await gateway_store.authenticate(caller_credential(request))
        releases: CodexReleases = request.app.state.codex_releases
        release = await releases.release(request.query_params.get("client_version", ""))
        if release is None:
            # Without that release's own instructions no entry would be accepted; Codex then keeps its defaults.
            raise errors.not_found()
        return JSONResponse(content=codex.catalog(await gateway_store.visible_models(caller), release), headers={REQUEST_ID_HEADER: request_id_of(request)})

    @app.post("/codex/v1/responses")
    async def codex_responses(request: Request) -> Response:
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint="responses", model_type="chat")

    @app.post("/codex/v1/responses/compact")
    async def codex_compact_responses(request: Request) -> Response:
        relay: Relay = request.app.state.relay
        return await relay.handle(request, endpoint="responses", model_type="chat", compact=True)

    return app
