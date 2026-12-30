"""Bounded, no-write probes of one declared model using the active adapters."""

import asyncio
import importlib
import inspect
import io
import logging
import math
import os
import sys
import tempfile
import wave
from collections.abc import Callable
from contextlib import asynccontextmanager, closing
from typing import Any
from uuid import uuid4

from api.db.model_contract import ModelRegistration
from common.asyncio_utils import finish_owned_work

_REGISTRIES = {
    "chat": "ChatModel",
    "embedding": "EmbeddingModel",
    "rerank": "RerankModel",
    "image2text": "CvModel",
    "tts": "TTSModel",
    "ocr": "OcrModel",
    "speech2text": "Seq2txtModel",
    "image_generation": "ImageGenerationModel",
}


def _failure_message(error: BaseException) -> str:
    """Classify SDK failures without echoing exception text, URLs or payloads."""
    import httpx
    import openai
    import requests

    from common.realtime_speech import SpeechRefused

    prefix = "Provider connection verification failed"
    if isinstance(error, (TimeoutError, httpx.TimeoutException, openai.APITimeoutError, requests.Timeout)):
        return "Provider connection verification timed out"
    if isinstance(error, (httpx.NetworkError, openai.APIConnectionError, requests.ConnectionError)):
        return f"{prefix}: could not connect to the provider"
    status: int | None = None
    code: Any = None
    if isinstance(error, (openai.APIStatusError, SpeechRefused)):
        status, code = error.status_code, error.code
    elif isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
    if status == 429 and isinstance(code, str) and code in {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active"}:
        return f"{prefix}: provider quota or billing limit reached (upstream HTTP 429)"
    reasons = {
        400: "provider rejected the model or request parameters",
        401: "provider rejected the API key",
        403: "provider denied access; check project permissions and region",
        404: "selected model or provider endpoint is unavailable",
        422: "provider rejected the request parameters",
        429: "provider rate limit reached",
    }
    if type(status) is int and 100 <= status <= 599:
        reason = reasons.get(status, "provider service error" if status >= 500 else "provider rejected the request")
        return f"{prefix}: {reason} (upstream HTTP {status})"
    return prefix


async def _blocking(call: Callable[[], Any]) -> Any:
    # An executor cancellation cannot stop a synchronous SDK. Drain before
    # releasing its client; SDK/request transport timeouts remain authoritative.
    task = asyncio.create_task(asyncio.to_thread(call))
    try:
        return await asyncio.shield(task)
    except BaseException:
        try:
            await finish_owned_work(task)
        except BaseException:
            pass
        raise


async def _close(model: Any) -> None:
    close = getattr(model, "aclose", None) or getattr(model, "close", None)
    targets = [model] if callable(close) else [getattr(model, "client", None), getattr(model, "async_client", None)]
    targets.extend(getattr(model, "page_images", []))
    seen: set[int] = set()
    errors: list[Exception] = []
    cancelled = False
    for target in targets:
        if target is None or id(target) in seen:
            continue
        seen.add(id(target))
        close = getattr(target, "aclose", None) or getattr(target, "close", None)
        if callable(close):
            try:
                if inspect.iscoroutinefunction(close):
                    await close()
                else:
                    result = await _blocking(close)
                    if inspect.isawaitable(result):
                        await result
            except asyncio.CancelledError:
                cancelled = True
            except Exception as error:
                errors.append(error)
    if cancelled:
        raise asyncio.CancelledError
    if errors:
        raise ExceptionGroup("Failed to close probe resources", errors)


def _valid_text(answer: Any) -> bool:
    return isinstance(answer, str) and bool(answer.strip()) and "**ERROR**" not in answer


def _valid_vector(values: Any, *, matrix: bool) -> bool:
    if hasattr(values, "tolist"):
        values = values.tolist()
    if matrix:
        if not isinstance(values, list) or len(values) != 1:
            return False
        values = values[0]
    return isinstance(values, list) and bool(values) and all(type(value) in {float, int} and math.isfinite(value) for value in values)


def _own_chat_transport(model: Any, seconds: float) -> None:
    """Bypass LiteLLM's global client cache for this short-lived probe."""
    from core.llm.chat import LiteLLMBase

    if not isinstance(model, LiteLLMBase) or model.provider == "MiniMax":
        # MiniMax already owns its explicit SDK client inside _completion.
        return
    import httpx
    from openai import AsyncAzureOpenAI, AsyncOpenAI

    if model.prefix == "azure/":
        client: Any = AsyncAzureOpenAI(api_key=model.api_key, azure_endpoint=model.base_url, api_version=model.api_version, timeout=seconds, max_retries=0)
    elif model.prefix in {"openai/", "together_ai/", "nvidia_nim/", "deepinfra/", "moonshot/"}:
        client = AsyncOpenAI(api_key=model.api_key or "empty", base_url=model.base_url or None, timeout=seconds, max_retries=0)
    else:
        from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

        class OwnedHTTPHandler(AsyncHTTPHandler):
            def create_client(self, timeout: Any, event_hooks: Any, ssl_verify: Any = None, shared_session: Any = None) -> httpx.AsyncClient:
                return httpx.AsyncClient(timeout=timeout, event_hooks=event_hooks, follow_redirects=False)

        client = OwnedHTTPHandler(timeout=seconds)
    model.async_client = client
    original = model._completion

    @asynccontextmanager
    async def completion(options: dict[str, Any]) -> Any:
        async with original({**options, "client": client}) as response:
            yield response

    model._completion = completion


def _probe_budget() -> float:
    try:
        seconds = float(os.environ.get("LLM_PROBE_TIMEOUT_SECONDS", "25"))
    except ValueError:
        raise ValueError("Invalid probe timeout") from None
    if not math.isfinite(seconds) or not 0 < seconds <= 120:
        raise ValueError("Invalid probe timeout")
    return seconds


class _UnavailableAdapter(ValueError):
    """Keep the single-model error generic while identifying missing adapters in batches."""

    def __init__(self) -> None:
        super().__init__("Provider connection verification failed")


class ModelVerificationFailed(ValueError):
    """Public, credential-free outcomes when every selected model failed."""

    def __init__(self, results: list[dict[str, Any]]) -> None:
        self.results = results
        timed_out = all(row.get("reason") == "timeout" for row in results)
        super().__init__("Provider connection verification timed out" if timed_out else "Provider connection verification failed")


def _probe_reason(error: Exception) -> str:
    # Only a fixed category crosses the batch boundary, never SDK text.
    message = str(error) if isinstance(error, ValueError) else _failure_message(error)
    if message == "Provider connection verification timed out":
        return "timeout"
    if "empty or invalid model response" in message:
        return "empty"
    if "could not connect" in message:
        return "network"
    if isinstance(error, _UnavailableAdapter) or "unavailable" in message:
        return "unavailable"
    if "provider rejected" in message or "provider denied" in message:
        return "rejected"
    return "failed"


async def remote_probe_model(provider: str, key: str, base_url: str) -> ModelRegistration:
    """Resolve a single runnable model without probing other rows on failure."""
    from core.llm import ModelMeta
    from core.llm.model_meta import OpenAIAPICompatible

    adapter = ModelMeta.get(provider)
    if adapter is not None:
        try:
            async with asyncio.timeout(30):
                meta = adapter(key, base_url)
                if provider in {"OpenAI-API-Compatible", "VLLM"} and isinstance(meta, OpenAIAPICompatible):
                    models = await meta.get_model_list(probe=True)
                else:
                    models = await meta.get_model_list()
            registry = importlib.import_module("core.llm")
            for model in models:
                name = model.name.strip()
                if not name or "@" in name or len(name) > 128 or not name.isprintable():
                    continue
                for kind in model.model_types:
                    if kind not in _REGISTRIES or kind == "image_generation" or provider not in getattr(registry, _REGISTRIES[kind]):
                        continue
                    return ModelRegistration.model_validate({"model_name": name, "model_types": [kind], "max_tokens": model.max_tokens})
        except Exception as exc:
            # Adapter errors may include credentials, raw response bodies or query strings.
            reason = "timeout" if isinstance(exc, TimeoutError) else "unavailable"
            logging.warning("Provider inventory lookup failed (%s)", reason)
            raise ValueError("Provider inventory unavailable for verification") from None
    raise ValueError("No supported model available for verification")


async def verify_models(provider: str, key: str, base_url: str, declarations: list[ModelRegistration]) -> dict[str, Any]:
    """Validate explicit selections with at most four active probes and one shared deadline."""
    if not declarations:
        raise ValueError("No model selected for verification")
    if len(declarations) == 1:
        expected = declarations[0]
        result = await verify_model(provider, key, base_url, expected)
        if result.get("verified") is not True or result.get("model_name") != expected.model_name or result.get("model_type") not in expected.model_types:
            raise ValueError("Model verification failed")
        return result
    seconds = _probe_budget()
    pending = iter(enumerate(declarations))
    results: list[dict[str, Any]] = [{"model_name": model.model_name, "model_type": model.model_types[0], "verified": False, "reason": "timeout", "attempted": False} for model in declarations]

    async def worker() -> None:
        for index, model in pending:
            row = results[index]
            row["attempted"] = True
            try:
                result = await verify_model(provider, key, base_url, model)
                if result.get("verified") is not True or result.get("model_name") != model.model_name or result.get("model_type") not in model.model_types:
                    raise ValueError("Invalid probe result")
            except Exception as error:
                row["reason"] = _probe_reason(error)
            else:
                results[index] = {"verified": True, "model_name": model.model_name, "model_type": result["model_type"]}

    tasks = [asyncio.create_task(worker()) for _ in range(min(4, len(declarations)))]
    try:
        async with asyncio.timeout(seconds):
            await asyncio.gather(*tasks)
    except TimeoutError:
        # Retain completed outcomes. Pending rows remain timed out, never successful.
        pass
    finally:
        for task in tasks:
            task.cancel()
        await finish_owned_work(asyncio.gather(*tasks, return_exceptions=True))
    selected = next((row for row in results if row["verified"]), None)
    if selected is None:
        raise ModelVerificationFailed(results)
    return {**selected, "results": results}


async def verify_model(provider: str, key: str, base_url: str, declaration: ModelRegistration) -> dict[str, Any]:
    seconds = _probe_budget()
    capability = declaration.model_types[0]
    if len(declaration.model_types) > 1 and capability not in {"image_generation", "video_generation"}:
        # A multimodal record can start with a capability this provider does not
        # implement. Pick its first supported adapter without extra paid calls.
        registry = importlib.import_module("core.llm")
        capability = next((kind for kind in declaration.model_types if kind in _REGISTRIES and kind != "image_generation" and provider in getattr(registry, _REGISTRIES[kind])), capability)
    if provider == "Kling" and capability == "image_generation":
        import httpx

        from common import kling
        from common.image_providers.transport import call

        if declaration.model_name != kling.IMAGE_MODEL:
            raise ValueError("Unsupported Kling image model")
        kling.check_connection(key, base_url)
        try:
            async with asyncio.timeout(seconds), httpx.AsyncClient(trust_env=False, timeout=seconds) as client:
                kling.check_probe(await call(client, kling.probe_url(), {"Authorization": f"Bearer {key}"}))
        except Exception as exc:
            raise ValueError(_failure_message(exc)) from None
        return {"verified": True, "model_name": declaration.model_name, "model_type": capability, "verification": "metadata"}
    if capability == "video_generation":
        # Never buy a video as a connection test. A metadata probe does not guarantee generation entitlement.
        from common.video_protocol import VideoTarget
        from common.video_providers import get_client

        try:
            async with asyncio.timeout(seconds):
                video_client = get_client(VideoTarget(provider, declaration.model_name, key, base_url))
                try:
                    await video_client.verify()
                finally:
                    await finish_owned_work(video_client.aclose())
        except Exception as exc:
            raise ValueError(_failure_message(exc)) from None
        return {"verified": True, "model_name": declaration.model_name, "model_type": capability, "verification": "metadata"}
    if capability not in _REGISTRIES:
        raise ValueError("Connection verification is unavailable for this model capability")
    model: Any = None
    failure_message: str | None = None
    try:
        async with asyncio.timeout(seconds):
            registry = getattr(importlib.import_module("core.llm"), _REGISTRIES[capability])
            cls = registry.get(provider)
            if cls is None:
                raise _UnavailableAdapter()
            # Keep a partially initialized adapter reachable for owned cleanup.
            model = cls.__new__(cls)
            if provider == "SoMark" and capability == "ocr":
                from api.db.services.somark_settings import parser_credential

                key = parser_credential(key, base_url, declaration.extra)
            options = {"key": key, "model_name": declaration.model_name, "base_url": base_url, "provider": provider, "max_retries": 0}
            signature = inspect.signature(cls.__init__)
            if not any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values()):
                options = {name: value for name, value in options.items() if name in signature.parameters}
            await _blocking(lambda: cls.__init__(model, **options))

            async def safe_async_failure(error: BaseException, _attempt: int) -> str:
                nonlocal failure_message
                failure_message = _failure_message(error)
                return "**ERROR** Provider connection failed"

            def safe_failure(error: BaseException, _attempt: int) -> str:
                nonlocal failure_message
                failure_message = _failure_message(error)
                return "**ERROR** Provider connection failed"

            # Adapters normally log diagnostic exception bodies. Probe failures
            # never need those bodies; overrides belong only to this owned object.
            if hasattr(model, "_exceptions_async"):
                model._exceptions_async = safe_async_failure
            if hasattr(model, "_exceptions"):
                model._exceptions = safe_failure
            model.max_retries = 0
            if hasattr(model, "timeout"):
                model.timeout = seconds
            for name in ("client", "async_client"):
                client = getattr(model, name, None)
                if hasattr(client, "timeout"):
                    client.timeout = seconds
                if hasattr(client, "max_retries"):
                    client.max_retries = 0
            if capability == "chat":
                _own_chat_transport(model, seconds)
                generation: dict[str, Any] = {"max_tokens": 16}
                if provider == "Moonshot" and declaration.model_name in {"kimi-k3", "kimi-k2.7-code"}:
                    # LiteLLM drops the ordinary temperature parameter on Kimi
                    # reasoning models. Only these probes require it on the wire.
                    generation["extra_body"] = {"temperature": 1}
                answer, _usage = await model.async_chat("", [{"role": "user", "content": "Reply OK"}], generation)
                valid = _valid_text(answer)
            elif capability == "image2text":
                from core.utils.base64_image import test_image

                # Vision providers implement describe(), including adapters without
                # an OpenAI-compatible asynchronous chat client.
                answer, _usage = await _blocking(lambda: model.describe(test_image))
                valid = _valid_text(answer)
            elif capability == "embedding":
                vectors, _usage = await _blocking(lambda: model.encode(["Connection test"]))
                valid = _valid_vector(vectors, matrix=True)
            elif capability == "rerank":
                scores, _usage = await _blocking(lambda: model.similarity("Connection test", ["Connection test"]))
                valid = _valid_vector(scores, matrix=False) and len(scores) == 1
            elif capability == "ocr":

                def recognize() -> bool:
                    if provider == "Mistral OCR":
                        # This adapter performs one authenticated models request.
                        # A synthetic PDF would start a billable document job.
                        available, _ = model.check_installation()
                        return bool(available)
                    from PIL import Image, ImageDraw

                    data = io.BytesIO()
                    with Image.new("RGB", (240, 80), "white") as image:
                        ImageDraw.Draw(image).text((20, 30), "Connection test", fill="black")
                        image.save(data, format="PDF")
                    binary = data.getvalue()
                    # Configuration-only check_available is not a connection test.
                    result = model.parse_pdf("connection.pdf", binary=binary, request_timeout=max(1, int(seconds)))
                    return bool(result and result[0])

                valid = await _blocking(recognize)
            elif capability == "speech2text":
                from websockets.exceptions import InvalidHandshake

                from core.llm.sequence2txt import RecordingsNotServed, TencentCloudSeq2txt

                def transcribe() -> bool:
                    data = io.BytesIO()
                    with wave.open(data, "wb") as audio:
                        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                        audio.writeframes(b"\0\0" * 16000)
                    if isinstance(model, TencentCloudSeq2txt):
                        # The native API accepts raw audio. Bound polling to the probe budget
                        # so an unfinished task cannot hold the cancellation drain for minutes.
                        answer, _usage = model.transcription(data.getvalue(), max_retries=max(1, int(seconds)), retry_interval=1.0)
                        return isinstance(answer, str) and "**ERROR**" not in answer
                    path = os.path.join(tempfile.gettempdir(), f"multirag-provider-probe-{uuid4().hex}.wav")
                    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    try:
                        with os.fdopen(descriptor, "wb") as output:
                            output.write(data.getvalue())
                        answer, _usage = model.transcription(path)
                        # Silence may correctly transcribe to an empty string.
                        return isinstance(answer, str) and "**ERROR**" not in answer
                    except RecordingsNotServed as refusal:
                        # A model for live audio: that it answers to its name in a live session is the check.
                        try:
                            return bool(model.check_live(seconds))
                        except InvalidHandshake:
                            # No sessions either, so it is not such a model: the address is wrong, as the first answer said.
                            raise (refusal.__cause__ or refusal) from None
                    finally:
                        os.unlink(path)

                valid = await _blocking(transcribe)
            elif capability == "image_generation":
                # There is no free call that proves a model draws. One image at the provider's cheapest
                # settings is the check, as LiteLLM's health check and New API's channel test make it.
                result = await model.async_generate("A plain blue square", **model.PROBE_PARAMS)
                valid = bool(result.images)
            else:

                def synthesize() -> bool:
                    with closing(model.tts("Connection test")) as stream:
                        return any(isinstance(chunk, bytes) and bool(chunk) for chunk in stream)

                valid = await _blocking(synthesize)
            if not valid:
                failure_message = failure_message or "Provider connection verification failed: empty or invalid model response"
                raise ValueError("Invalid provider response")
        return {"verified": True, "model_name": declaration.model_name, "model_type": capability}
    except _UnavailableAdapter:
        logging.warning("Unsupported provider capability")
        raise
    except TimeoutError:
        logging.warning("Provider connection verification timed out")
        raise ValueError("Provider connection verification timed out") from None
    except Exception as error:
        # Constructor, transport and provider diagnostics may all contain keys,
        # request URLs and payloads. Do not echo them or persist usage.
        message = failure_message or _failure_message(error)
        logging.warning("%s", message)
        raise ValueError(message) from None
    finally:
        body_failed = sys.exc_info()[0] is not None
        if model is not None:
            try:
                await finish_owned_work(_close(model))
            except asyncio.CancelledError:
                current = asyncio.current_task()
                # Caller cancellation wins even while reporting a business error.
                # A self-cancelling closer must not mask the original failure.
                if not body_failed or (current and current.cancelling()):
                    raise
            except Exception:
                # Cleanup failure must not turn a failed probe into a success.
                if not body_failed:
                    raise ValueError("Provider connection cleanup failed") from None
