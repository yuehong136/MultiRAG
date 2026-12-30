import asyncio
import inspect
import json
import logging
import queue
import re
import threading
import time
from collections.abc import AsyncIterator, Generator, Iterator
from contextlib import aclosing, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import LLM, Tenant, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import DEFAULT_MODEL_FIELDS, MODEL_TYPE_BITS
from api.db.services.common_service import CommonService
from api.db.services.image_usage_service import ImageUsageContext, prefetch_image_prices, record_image_usage
from api.db.services.tenant_llm_service import LLM4Tenant, PreparedTenantLLM, TenantLLMService, start_langfuse_observation
from common.asyncio_utils import finish_owned_work
from common.token_utils import ChatStreamFailure, ChatTokens, agent_run_usage, num_tokens_from_string, truncate_embedding_input
from core.llm.image_generation import ImageRefusedError, ImageResult, InputImage
from core.llm.model_policies import without_tool_options

_owned_bundles: ContextVar[list["LLMBundle"] | None] = ContextVar("owned_llm_bundles", default=None)


@dataclass(frozen=True, slots=True)
class _BundleTrace:
    tenant_id: str
    trace_context: tuple[tuple[str, str], ...]
    session_id: str | None
    user_id: str | None


_construction_trace: ContextVar[_BundleTrace | None] = ContextVar("llm_construction_trace", default=None)


@contextmanager
def bundle_trace_scope(tenant_id: str, trace_context: dict[str, str], session_id: str | None, user_id: str | None) -> Iterator[None]:
    """Correlate separately constructed query models without binding their tools.

    This immutable construction context carries no DB session or attached OTel
    span. Callers keep it inside one coroutine, away from streaming yields.
    """
    token = _construction_trace.set(_BundleTrace(tenant_id, tuple(trace_context.items()), session_id, user_id))
    try:
        yield
    finally:
        _construction_trace.reset(token)


async def _close_bundles(bundles: list["LLMBundle"]) -> None:
    errors: list[Exception] = []
    for bundle in reversed(bundles):
        try:
            await bundle.aclose()
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise ExceptionGroup("Failed to close task model bundles", errors)


@asynccontextmanager
async def llm_bundle_scope() -> AsyncIterator[None]:
    """Own newly constructed bundles in this coroutine and its child tasks."""
    bundles: list[LLMBundle] = []
    token = _owned_bundles.set(bundles)
    try:
        yield
    except BaseException:
        try:
            await finish_owned_work(_close_bundles(bundles))
        except asyncio.CancelledError:
            # Owned cleanup has drained. Preserve the exception from the body;
            # cancellation during cleanup must not replace a business failure.
            pass
        except Exception:
            logging.error("Model cleanup failed while handling a task failure")
        raise
    else:
        await finish_owned_work(_close_bundles(bundles))
    finally:
        _owned_bundles.reset(token)


class LLMService(CommonService):
    model = LLM

    def __init__(self):
        super().__init__(LLM)


def initialize_tenant_models(db: Session, tenant_id: str) -> None:
    """Register configured defaults in the caller's tenant creation transaction."""
    from api.db.services.model_provider_service import catalog
    from common import settings

    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise LookupError("Tenant not found")
    for capability, config in (
        ("chat", settings.CHAT_CFG),
        ("embedding", settings.EMBEDDING_CFG),
        ("speech2text", settings.ASR_CFG),
        ("image2text", settings.IMAGE2TEXT_CFG),
        ("rerank", settings.RERANK_CFG),
    ):
        reference = config.get("model", "")
        if not reference:
            continue
        field = DEFAULT_MODEL_FIELDS[capability]
        model_name, factory = TenantLLMService.split_model_name_and_factory(reference)
        factory = factory or config.get("factory", "")
        if not factory:
            raise ValueError("Configured default model requires a provider")
        declaration = next((item for item in catalog(factory) if item.model_name == model_name), None)
        if declaration and capability not in declaration.model_types:
            raise ValueError("Configured default model does not support its capability")
        api_key = config.get("api_key") or ""
        if not isinstance(api_key, str):
            api_key = json.dumps(api_key, ensure_ascii=False)
        base_url = config.get("base_url") or ""
        provider = db.scalar(select(TenantModelProvider).where(TenantModelProvider.tenant_id == tenant_id, TenantModelProvider.provider_name == factory))
        if provider is None:
            provider = TenantModelProvider(id=uuid4().hex, tenant_id=tenant_id, provider_name=factory, status="active")
            db.add(provider)
            db.flush()
        instance = db.scalar(
            select(TenantModelInstance)
            .where(TenantModelInstance.provider_id == provider.id, TenantModelInstance.api_key == api_key, TenantModelInstance.base_url == base_url, TenantModelInstance.region == "")
            .order_by(TenantModelInstance.create_time, TenantModelInstance.id)
            .limit(1)
        )
        if instance is None:
            existing = db.scalar(select(TenantModelInstance.id).where(TenantModelInstance.provider_id == provider.id, TenantModelInstance.instance_name == "default"))
            instance_name = f"default-{capability}" if existing else "default"
            instance = TenantModelInstance(id=uuid4().hex, provider_id=provider.id, instance_name=instance_name, api_key=api_key, base_url=base_url, region="", status="active")
            db.add(instance)
            db.flush()
        model = db.scalar(select(TenantModel).where(TenantModel.instance_id == instance.id, TenantModel.model_name == model_name))
        if model is None:
            token_limit = config.get("max_tokens")
            if token_limit is None:
                token_limit = declaration.max_tokens if declaration else 8192
            model = TenantModel(
                provider_id=provider.id,
                instance_id=instance.id,
                model_name=model_name,
                model_type=sum(MODEL_TYPE_BITS[item] for item in declaration.model_types) if declaration else MODEL_TYPE_BITS[capability],
                status="active",
                extra={"max_tokens": token_limit, "is_tools": bool(declaration and declaration.is_tools)},
            )
            db.add(model)
            db.flush()
        elif not model.model_type & MODEL_TYPE_BITS[capability]:
            model.model_type |= MODEL_TYPE_BITS[capability]
        setattr(tenant, field, model.id)
        setattr(tenant, f"tenant_{field}", model.id)
    db.flush()
    TenantLLMService.ensure_ocr_models_from_env(db, tenant_id)


class _TraceObservation:
    """Keep tracing fail-open without swallowing provider/business failures."""

    def __init__(self, observation: Any = None, *, metadata_only: bool = False) -> None:
        self.metadata_only = metadata_only
        self.observation = observation
        self.ended = False

    def update(self, **kwargs: Any) -> None:
        if self.observation is not None and not self.ended:
            try:
                if self.metadata_only and "output" in kwargs:
                    result = kwargs["output"]
                    # All error values here are exception class names, never exception messages.
                    if "error" in result:
                        kwargs["output"] = {"error": result["error"]}
                    elif "images" in result:
                        kwargs["output"] = {"images": result["images"]}
                    else:
                        text = result.get("output") or ""
                        kwargs["output"] = {"characters": len(text), "failed": "**ERROR**" in text}
                self.observation.update(**kwargs)
            except Exception:
                logging.warning("Langfuse model observation update failed")

    def end(self) -> None:
        if self.observation is not None and not self.ended:
            self.ended = True
            try:
                self.observation.end()
            except Exception:
                logging.warning("Langfuse model observation end failed")


def bound_chat_output(gen_conf: dict[str, Any] | None, model_config: dict[str, Any], remaining: int | None = None) -> dict[str, Any]:
    """Clamp a request without forwarding the context size as a generation default."""
    if remaining is not None and remaining <= 0:
        raise ValueError("Chat input exceeds the model context length")
    config = dict(gen_conf or {})
    limit = model_config.get("max_output")
    if type(limit) is not int or limit <= 0:
        limit = None
    requested = config.get("max_tokens")
    if requested is None and limit is None:
        return config
    if requested is not None and (type(requested) is not int or requested < 0):
        raise ValueError("max_tokens must be a non-negative integer")
    config["max_tokens"] = min(value for value in (requested, limit, remaining) if value is not None)
    return config


class LLMBundle(LLM4Tenant):
    # The home-page Agent uses CanvasMock without entering a Canvas run.
    agent_component: bool = False

    def __init__(self, db: Session | None, tenant_id: str, model_config: dict[str, Any], lang: str = "Chinese", **kwargs: Any) -> None:
        inherit_trace = self._register_construction(tenant_id, kwargs)
        super().__init__(db, tenant_id, model_config, lang, **kwargs)
        if inherit_trace:
            # Query helpers construct inside their own short sync DB context.
            self.db = None

    def _register_construction(self, tenant_id: str, kwargs: dict[str, Any]) -> bool:
        bundles = _owned_bundles.get()
        if bundles is not None:
            bundles.append(self)
        trace = _construction_trace.get()
        inherit_trace = trace is not None and trace.tenant_id == tenant_id
        if trace is not None and inherit_trace:
            kwargs.setdefault("trace_context", dict(trace.trace_context))
            kwargs.setdefault("langfuse_session_id", trace.session_id)
            kwargs.setdefault("langfuse_user_id", trace.user_id)
        return inherit_trace

    @classmethod
    def from_prepared(cls, prepared: PreparedTenantLLM, lang: str = "Chinese", **kwargs: Any) -> "LLMBundle":
        """Construct a server-prepared provider with no database lookup or session.

        Register ownership before construction so cancellation can drain its
        worker and the surrounding scope can close the returned provider. A
        provider constructor remains responsible for private resources it
        allocates and then raises before returning.
        """
        if not isinstance(prepared, PreparedTenantLLM):
            raise TypeError("A server-prepared tenant model is required")
        bundle = cls.__new__(cls)
        bundle._register_construction(prepared.tenant_id, kwargs)
        bundle._initialize_prepared(prepared, lang, **kwargs)
        return bundle

    def clone(self) -> "LLMBundle":
        """Build a fresh provider from this turn's resolution without copying clients, tools or a session."""
        with self._using_provider():
            options: dict[str, Any] = {
                "trace_context": dict(self.trace_context),
                "langfuse_session_id": self.langfuse_session_id,
                "langfuse_user_id": self.langfuse_user_id,
                "langfuse_trace_tenant_id": self.langfuse_trace_tenant_id,
                "verbose_tool_use": self.verbose_tool_use,
            }
            for attribute, option in (("max_retries", "max_retries"), ("base_delay", "retry_interval"), ("max_rounds", "max_rounds")):
                value = getattr(self.mdl, attribute, None)
                if value is not None:
                    options[option] = value
            return LLMBundle.from_prepared(self._prepared, lang=self.lang, **options)

    @asynccontextmanager
    async def isolated(self) -> AsyncIterator["LLMBundle"]:
        """Own the clone even when the caller cancels during construction."""
        async with llm_bundle_scope():
            yield await finish_owned_work(asyncio.to_thread(self.clone))

    def _start_langfuse_observation(self, **kwargs: Any) -> _TraceObservation:
        try:
            run = agent_run_usage.get()
            # Decide privacy before dropping a foreign run's identity. A bundle
            # with tool bindings can also run outside the Canvas context.
            metadata_only = run is not None or self.agent_component or bool(getattr(getattr(self, "mdl", None), "is_tools", False))
            if metadata_only:
                if "input" in kwargs:
                    payload = kwargs["input"]
                    kwargs["input"] = {"messages": len(payload["history"])} if "history" in payload else {"fields": len(payload)}
                if "metadata" in kwargs:
                    kwargs["metadata"] = {"model": self.llm_name}
            tenant_id = getattr(self, "langfuse_trace_tenant_id", self.tenant_id)
            if run is not None and run.tenant_id != tenant_id:
                run = None
            observation = start_langfuse_observation(
                self.langfuse,
                tenant_id=tenant_id,
                session_id=getattr(self, "langfuse_session_id", None) or (run.session_id if run else None),
                user_id=getattr(self, "langfuse_user_id", None) or (run.user_id if run else None),
                **kwargs,
            )
            return _TraceObservation(observation, metadata_only=metadata_only)
        except Exception:
            logging.warning("Langfuse model observation start failed")
            return _TraceObservation()

    @staticmethod
    def _report_chat_usage(tokens: int) -> dict[str, int]:
        prompt = tokens.prompt if isinstance(tokens, ChatTokens) else 0
        completion = tokens.completion if isinstance(tokens, ChatTokens) else 0
        total = int(tokens or 0)
        if (run := agent_run_usage.get()) is not None:
            run.record(prompt, completion, total, calls=tokens.calls if isinstance(tokens, ChatTokens) else int(total > 0))
        return {"input": prompt, "output": completion, "total": total}

    def bind_tools(self, toolcall_session: Any = None, tools: list[Any] | None = None) -> None:
        if not self.is_tools:
            logging.warning("Tools were assigned to a model without tool-call support")
            return
        self.mdl.bind_tools(toolcall_session, tools)

    def _record_usage(self, used_tokens: int) -> bool:
        if not isinstance(used_tokens, int) or used_tokens <= 0:
            return True
        if self.model_config.get("llm_factory") == "Builtin":
            return True
        model_id = self.model_config.get("id")
        if model_id is None:
            raise ValueError(f"Model config for {self.model_config.get('llm_name')} is missing tenant model id")
        return bool(TenantLLMService.increase_usage_by_id(model_id, used_tokens))

    async def _record_usage_async(self, used_tokens: int) -> bool:
        """_record_usage 的异步版:async 调用链(SSE 流式等)内记账不阻塞事件循环。"""
        if not isinstance(used_tokens, int) or used_tokens <= 0:
            return True
        if self.model_config.get("llm_factory") == "Builtin":
            return True
        model_id = self.model_config.get("id")
        if model_id is None:
            raise ValueError(f"Model config for {self.model_config.get('llm_name')} is missing tenant model id")
        return bool(await TenantLLMService.increase_usage_by_id_async(model_id, used_tokens))

    def encode(self, texts: list[str | None]) -> tuple[Any, int]:
        with self._using_provider():
            return self._encode(texts)

    def _encode(self, texts: list[str | None]) -> tuple[Any, int]:
        if self.langfuse:
            generation = self._start_langfuse_observation(as_type="generation", trace_context=self.trace_context, name="encode", model=self.llm_name, input={"texts": texts})

        try:
            safe_texts: list[str] = []
            budget = max(1, self.max_length * 95 // 100)
            for index, text in enumerate(texts):
                # Keep one embedding per input even when parsing produced a blank chunk.
                if text is None or not text.strip():
                    marker = "None" if text is None else "whitespace-only"
                    logging.warning(
                        "LLMBundle.encode: empty input at index %d (%s) coerced to placeholder 'None'",
                        index,
                        marker,
                    )
                    safe_texts.append("None")
                    continue
                safe_texts.append(truncate_embedding_input(text, budget, model=self.llm_name, index=index))

            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            embeddings, used_tokens = self.mdl.encode(safe_texts)

            if not self._record_usage(used_tokens):
                logging.error("Could not record EMBEDDING usage for %d tokens", used_tokens)

            if self.langfuse:
                generation.update(usage_details={"total_tokens": used_tokens})

            return embeddings, used_tokens
        finally:
            if self.langfuse:
                generation.end()

    def encode_queries(self, query: str | None) -> tuple[Any, int]:
        if self.langfuse:
            generation = self._start_langfuse_observation(as_type="generation", trace_context=self.trace_context, name="encode_queries", model=self.llm_name, input={"query": query})

        try:
            if query is None or not query.strip():
                marker = "None" if query is None else "whitespace-only"
                logging.warning(
                    "LLMBundle.encode_queries: empty query (%s) coerced to placeholder 'None'",
                    marker,
                )
                query = "None"

            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            emd, used_tokens = self.mdl.encode_queries(query)
            if not self._record_usage(used_tokens):
                logging.error("Could not record EMBEDDING usage for %d tokens", used_tokens)

            if self.langfuse:
                generation.update(usage_details={"total_tokens": used_tokens})

            return emd, used_tokens
        finally:
            if self.langfuse:
                generation.end()

    def similarity(self, query: str, texts: list[str]) -> tuple[Any, int]:
        if self.langfuse:
            generation = self._start_langfuse_observation(as_type="generation", trace_context=self.trace_context, name="similarity", model=self.llm_name, input={"query": query, "texts": texts})

        try:
            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            sim, used_tokens = self.mdl.similarity(query, texts)
            if not self._record_usage(used_tokens):
                logging.error("Could not record RERANK usage for %d tokens", used_tokens)

            if self.langfuse:
                generation.update(usage_details={"total_tokens": used_tokens})

            return sim, used_tokens
        finally:
            if self.langfuse:
                generation.end()

    def describe(self, image: Any, max_tokens: int = 300) -> str:
        if self.langfuse:
            generation = self._start_langfuse_observation(as_type="generation", trace_context=self.trace_context, name="describe", metadata={"model": self.llm_name})

        try:
            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            txt, used_tokens = self.mdl.describe(image)
            if not self._record_usage(used_tokens):
                logging.error("Could not record IMAGE2TEXT usage for %d tokens", used_tokens)

            if self.langfuse:
                generation.update(output={"output": txt}, usage_details={"total_tokens": used_tokens})

            return txt
        finally:
            if self.langfuse:
                generation.end()

    def describe_with_prompt(self, image: Any, prompt: str) -> str:
        if self.langfuse:
            generation = self._start_langfuse_observation(as_type="generation", trace_context=self.trace_context, name="describe_with_prompt", metadata={"model": self.llm_name, "prompt": prompt})

        try:
            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            txt, used_tokens = self.mdl.describe_with_prompt(image, prompt)
            if not self._record_usage(used_tokens):
                logging.error("Could not record IMAGE2TEXT usage for %d tokens", used_tokens)

            if self.langfuse:
                generation.update(output={"output": txt}, usage_details={"total_tokens": used_tokens})

            return txt
        finally:
            if self.langfuse:
                generation.end()

    def transcription(self, audio: Any) -> str:
        if self.langfuse:
            generation = self._start_langfuse_observation(as_type="generation", trace_context=self.trace_context, name="transcription", metadata={"model": self.llm_name})

        try:
            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            txt, used_tokens = self.mdl.transcription(audio)
            if not self._record_usage(used_tokens):
                logging.error("Could not record SEQUENCE2TXT usage for %d tokens", used_tokens)

            if self.langfuse:
                generation.update(output={"output": txt}, usage_details={"total_tokens": used_tokens})

            return txt
        finally:
            if self.langfuse:
                generation.end()

    def stream_transcription(self, audio: Any) -> Generator[dict[str, Any]]:
        """
        流式语音转文字。
        如果底层模型支持 stream_transcription，则使用流式模式；否则回退到非流式模式。
        """
        mdl = self.mdl
        supports_stream = hasattr(mdl, "stream_transcription") and callable(mdl.stream_transcription)

        if supports_stream:
            if self.langfuse:
                generation = self._start_langfuse_observation(
                    as_type="generation",
                    trace_context=self.trace_context,
                    name="stream_transcription",
                    metadata={"model": self.llm_name},
                )
            final_text = ""
            used_tokens = 0

            try:
                # 避免在外部模型调用期间持有 idle-in-transaction
                self._release_db_before_long_io()
                for evt in mdl.stream_transcription(audio):
                    if evt.get("event") == "final":
                        final_text = evt.get("text", "")
                    yield evt

            except Exception as e:
                err = {"event": "error", "text": str(e)}
                yield err
                final_text = final_text or ""
            finally:
                if final_text:
                    used_tokens = num_tokens_from_string(final_text)
                    self._record_usage(used_tokens)

                if self.langfuse:
                    generation.update(
                        output={"output": final_text},
                        usage_details={"total_tokens": used_tokens},
                    )
                    generation.end()

            return

        # 回退到非流式模式
        if self.langfuse:
            generation = self._start_langfuse_observation(
                as_type="generation",
                trace_context=self.trace_context,
                name="stream_transcription",
                metadata={"model": self.llm_name},
            )

        try:
            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            full_text, used_tokens = mdl.transcription(audio)
            if not self._record_usage(used_tokens):
                logging.error("Could not record SEQUENCE2TXT usage for %d tokens", used_tokens)

            if self.langfuse:
                generation.update(
                    output={"output": full_text},
                    usage_details={"total_tokens": used_tokens},
                )

            yield {
                "event": "final",
                "text": full_text,
                "streaming": False,
            }
        finally:
            if self.langfuse:
                generation.end()

    def speech_parts(self, text: str) -> list[str]:
        """What of a text to give ``tts`` in one call, in order: all of it where the model reads a whole text, else a clause at a time."""
        parts = [text] if getattr(self.mdl, "reads_whole_text", False) else re.split(r"[，。/《》？；：！\n\r:;]+", text)
        return [part for part in parts if part.strip()]

    def tts(self, text: str) -> Generator[bytes]:
        if self.langfuse:
            generation = self._start_langfuse_observation(as_type="generation", trace_context=self.trace_context, name="tts", input={"text": text})

        try:
            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            for chunk in self.mdl.tts(text):
                if isinstance(chunk, int):
                    if not self._record_usage(chunk):
                        logging.error("Could not record TTS usage")
                    return
                yield chunk

        finally:
            if self.langfuse:
                generation.end()

    async def async_generate_image(self, prompt: str, images: list[InputImage] | None = None, *, usage_context: ImageUsageContext | None = None, **params: Any) -> ImageResult:
        """Images for a prompt; with ``images``, edits of them. Other parameters are the provider's own."""
        if usage_context is not None and not isinstance(usage_context, ImageUsageContext):
            raise TypeError("Image usage attribution requires server-side context")
        masked = params.get("mask") is not None
        operation = "layers" if params.get("layer_decomposition") is True else "mask" if masked else "edit" if images else "generate"
        generation = None
        if self.langfuse:
            generation = self._start_langfuse_observation(
                as_type="generation",
                trace_context=self.trace_context,
                name="image_generation",
                model=self.llm_name,
                input={"images": len(images or []), "operation": operation, "mask": masked},
            )
        try:
            # 避免在外部模型调用期间持有 idle-in-transaction
            self._release_db_before_long_io()
            if self.model_config["llm_factory"] == "VolcEngine":
                prefetch_image_prices()
            attempt_id = uuid4().hex
            started_at, started = datetime.now(UTC), time.monotonic()
            result: ImageResult | None = None
            outcome = "failed"
            try:
                result = await self.mdl.async_generate(prompt, images, **params)
                outcome = "success"
            except (Exception, asyncio.CancelledError) as e:
                if isinstance(e, asyncio.CancelledError):
                    outcome = "cancelled"
                elif isinstance(e, ImageRefusedError):
                    outcome = "refused"
                if generation:
                    generation.update(output={"error": type(e).__name__})
                raise
            finally:
                try:
                    await finish_owned_work(
                        record_image_usage(
                            attempt_id=attempt_id,
                            tenant_id=self.tenant_id,
                            model_id=self.model_config.get("id"),
                            model_name=self.llm_name,
                            provider=self.model_config["llm_factory"],
                            base_url=self.model_config.get("api_base"),
                            context=usage_context or ImageUsageContext(actor_id=None, source="other"),
                            started_at=started_at,
                            duration_ms=int((time.monotonic() - started) * 1000),
                            operation=operation,
                            input_images=len(images or []),
                            outcome=outcome,
                            result=result,
                        )
                    )
                except Exception as exc:
                    # Never trigger a second paid generation after a logging failure, or expose a SQL payload in logs.
                    logging.error("Image usage write failed attempt=%s error=%s", attempt_id, type(exc).__name__)
            assert result is not None
            if not await self._record_usage_async(result.total_tokens):
                logging.error("Could not record IMAGE_GENERATION usage for %d tokens", result.total_tokens)
            if generation:
                generation.update(output={"images": len(result.images)}, usage_details={"total_tokens": result.total_tokens} if result.total_tokens else {})
            return result
        finally:
            if generation:
                generation.end()

    def _remove_reasoning_content(self, txt: str) -> str:
        if txt is None:
            return None
        first_think_start = txt.find("<think>")
        if first_think_start == -1:
            return txt

        last_think_end = txt.rfind("</think>")
        if last_think_end == -1:
            return txt

        if last_think_end < first_think_start:
            return txt

        return txt[last_think_end + len("</think>") :]

    @staticmethod
    def _clean_param(chat_partial, **kwargs):
        func = chat_partial.func
        sig = inspect.signature(func)
        support_var_args = False
        allowed_params = set()

        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD:
                support_var_args = True
            elif param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
                allowed_params.add(param.name)
        if support_var_args:
            return kwargs
        else:
            return {k: v for k, v in kwargs.items() if k in allowed_params}

    def _run_coroutine_sync(self, coro: Any) -> Any:
        """在同步上下文中运行协程"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)  # noqa: TID251 -- only where no loop is running

        result_queue: queue.Queue = queue.Queue()

        def runner() -> None:
            try:
                result_queue.put((True, asyncio.run(coro)))  # noqa: TID251 -- the thread owns its loop
            except Exception as e:
                result_queue.put((False, e))

        thread = threading.Thread(target=copy_context().run, args=(runner,), daemon=True)
        thread.start()
        thread.join()

        success, value = result_queue.get_nowait()
        if success:
            return value
        raise value

    def _sync_from_async_stream(self, async_gen_fn: Any, *args: Any, **kwargs: Any) -> Iterator[Any]:
        """Bridge async responses and finish pending stream finalizers before returning."""
        result_queue: queue.Queue[Any] = queue.Queue()

        def runner() -> None:
            async def consume() -> None:
                async for item in async_gen_fn(*args, **kwargs):
                    result_queue.put(item)

            try:
                with asyncio.Runner() as loop:
                    loop.run(consume())
            except Exception as error:
                result_queue.put(error)
            finally:
                result_queue.put(StopIteration)

        threading.Thread(target=copy_context().run, args=(runner,), daemon=True).start()

        while True:
            item = result_queue.get()
            if item is StopIteration:
                break
            if isinstance(item, Exception):
                raise item
            yield item

    def chat(self, system: str, history: list, gen_conf: dict[str, Any] | None = None, **kwargs) -> str:
        """
        同步 chat 方法，内部调用异步版本
        2026.01.15 已弃用
        """
        if gen_conf is None:
            gen_conf = {}
        return self._run_coroutine_sync(self.async_chat(system, history, gen_conf, **kwargs))

    def chat_streamly(self, system: str, history: list, gen_conf: dict[str, Any] | None = None, **kwargs):
        """
        同步 chat_streamly 方法，内部调用异步版本
        2026.01.15 已弃用
        """
        if gen_conf is None:
            gen_conf = {}
        ans = ""
        for txt in self._sync_from_async_stream(self.async_chat_streamly, system, history, gen_conf, **kwargs):
            if isinstance(txt, int):
                break

            if txt.endswith("</think>"):
                ans = txt[: -len("</think>")]
                continue

            if not self.verbose_tool_use:
                txt = re.sub(r"<tool_call>.*?</tool_call>", "", txt, flags=re.DOTALL)

            # concatenation has been done in async_chat_streamly
            ans = txt
            yield ans

    def _bridge_sync_stream(self, gen):
        """Bridge a synchronous generator to an async queue for async iteration."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()

        def worker():
            try:
                for item in gen:
                    loop.call_soon_threadsafe(queue.put_nowait, item)
            except Exception as e:
                loop.call_soon_threadsafe(queue.put_nowait, e)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, StopAsyncIteration)

        threading.Thread(target=worker, daemon=True).start()
        return queue

    def _chat_request(self, gen_conf: dict[str, Any] | None, kwargs: dict[str, Any]) -> tuple[bool, dict[str, Any], dict[str, Any]]:
        """Tool use is a per-request choice. Never unbind a shared provider for a helper call."""
        generation = bound_chat_output(gen_conf, getattr(self, "model_config", {}))
        if not kwargs.pop("allow_tools", True):
            return False, without_tool_options(generation), without_tool_options(kwargs)
        return self.is_tools and getattr(self.mdl, "is_tools", False), generation, kwargs

    async def async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> str:
        with self._using_provider():
            return await self._async_chat(system, history, gen_conf, **kwargs)

    async def _async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> str:
        """异步 chat 方法"""
        use_tools, gen_conf, kwargs = self._chat_request(gen_conf, kwargs)

        # 优先使用原生异步方法
        if use_tools and hasattr(self.mdl, "async_chat_with_tools"):
            base_fn = self.mdl.async_chat_with_tools
        elif hasattr(self.mdl, "async_chat"):
            base_fn = self.mdl.async_chat
        else:
            raise RuntimeError(f"Model {self.mdl} does not implement async_chat or async_chat_with_tools")

        generation = None
        if self.langfuse:
            generation = self._start_langfuse_observation(as_type="generation", trace_context=self.trace_context, name="chat", model=self.llm_name, input={"system": system, "history": history})

        try:
            chat_partial = partial(base_fn, system, history, gen_conf)
            use_kwargs = self._clean_param(chat_partial, **kwargs)

            try:
                txt, used_tokens = await chat_partial(**use_kwargs)
            except Exception as e:
                if generation:
                    generation.update(output={"error": type(e).__name__})
                raise

            txt = self._remove_reasoning_content(txt)
            if not self.verbose_tool_use:
                txt = re.sub(r"<tool_call>.*?</tool_call>", "", txt, flags=re.DOTALL)

            if self.is_tools and getattr(self.mdl, "is_tools", False) and not txt.strip():
                txt = "**ERROR**: MODEL_ERROR - Model returned an empty final answer without visible content."

            usage = self._report_chat_usage(used_tokens)
            if used_tokens and not await self._record_usage_async(int(used_tokens)):
                logging.error("Could not record CHAT usage for %d tokens", used_tokens)

            if generation:
                generation.update(output={"output": txt}, usage_details=usage)

            return txt
        finally:
            if self.langfuse:
                generation.end()

    async def async_chat_streamly(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> AsyncIterator[str]:
        """异步流式 chat 方法"""
        use_tools, gen_conf, kwargs = self._chat_request(gen_conf, kwargs)

        total_tokens = 0
        failure: ChatStreamFailure | None = None
        ans = ""

        # 优先使用原生异步流式方法
        if use_tools and hasattr(self.mdl, "async_chat_streamly_with_tools"):
            stream_fn = getattr(self.mdl, "async_chat_streamly_with_tools", None)
        elif hasattr(self.mdl, "async_chat_streamly"):
            stream_fn = getattr(self.mdl, "async_chat_streamly", None)
        else:
            raise RuntimeError(f"Model {self.mdl} does not implement async_chat_streamly or async_chat_streamly_with_tools")

        generation = None
        if self.langfuse:
            generation = self._start_langfuse_observation(
                as_type="generation", trace_context=self.trace_context, name="chat_streamly", model=self.llm_name, input={"system": system, "history": history}
            )

        try:
            if stream_fn:
                chat_partial = partial(stream_fn, system, history, gen_conf)
                use_kwargs = self._clean_param(chat_partial, **kwargs)
                try:
                    async for txt in chat_partial(**use_kwargs):
                        if isinstance(txt, ChatStreamFailure):
                            total_tokens, failure = txt.tokens, txt
                            break
                        if isinstance(txt, int):
                            total_tokens = txt
                            break

                        if txt.endswith("</think>") and ans.endswith("</think>"):
                            ans = ans[: -len("</think>")]

                        if not self.verbose_tool_use:
                            txt = re.sub(r"<tool_call>.*?</tool_call>", "", txt, flags=re.DOTALL)

                        ans += txt
                        yield ans
                except Exception as e:
                    if generation:
                        generation.update(output={"error": type(e).__name__})
                    raise

                usage = self._report_chat_usage(total_tokens)
                if total_tokens and not await self._record_usage_async(int(total_tokens)):
                    logging.error("Could not record CHAT usage for %d tokens", total_tokens)

                if generation:
                    generation.update(output={"error": "ModelError"} if failure else {"output": ans}, usage_details=usage)
                if failure:
                    yield ans + failure
                return
        finally:
            if self.langfuse:
                generation.end()

    async def async_chat_streamly_delta(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> AsyncIterator[str]:
        """异步流式 chat 方法（增量输出）- 每次 yield 增量 txt，而非累积文本"""
        use_tools, gen_conf, kwargs = self._chat_request(gen_conf, kwargs)

        total_tokens = 0
        failure: ChatStreamFailure | None = None
        ans = ""

        if use_tools and hasattr(self.mdl, "async_chat_streamly_with_tools"):
            stream_fn = getattr(self.mdl, "async_chat_streamly_with_tools", None)
        elif hasattr(self.mdl, "async_chat_streamly"):
            stream_fn = getattr(self.mdl, "async_chat_streamly", None)
        else:
            raise RuntimeError(f"Model {self.mdl} does not implement async_chat_streamly or async_chat_streamly_with_tools")

        generation = None
        if self.langfuse:
            generation = self._start_langfuse_observation(
                as_type="generation", trace_context=self.trace_context, name="chat_streamly", model=self.llm_name, input={"system": system, "history": history}
            )

        try:
            if stream_fn:
                chat_partial = partial(stream_fn, system, history, gen_conf)
                use_kwargs = self._clean_param(chat_partial, **kwargs)
                try:
                    # The consumer may stop at a provider error or a token
                    # count. Close the provider here, in the task that opened it.
                    stream = chat_partial(**use_kwargs)
                    async with aclosing(stream) if hasattr(stream, "aclose") else nullcontext():
                        async for txt in stream:
                            if isinstance(txt, ChatStreamFailure):
                                total_tokens, failure = txt.tokens, txt
                                break
                            if isinstance(txt, int):
                                total_tokens = txt
                                break

                            if txt.endswith("</think>") and ans.endswith("</think>"):
                                ans = ans[: -len("</think>")]

                            if not self.verbose_tool_use:
                                txt = re.sub(r"<tool_call>.*?</tool_call>", "", txt, flags=re.DOTALL)

                            ans += txt
                            yield txt
                except Exception as e:
                    if generation:
                        generation.update(output={"error": type(e).__name__})
                    raise

                usage = self._report_chat_usage(total_tokens)
                if total_tokens and not await self._record_usage_async(int(total_tokens)):
                    logging.error("Could not record CHAT usage for %d tokens", total_tokens)

                if generation:
                    generation.update(output={"error": "ModelError"} if failure else {"output": ans}, usage_details=usage)
                if failure:
                    yield str(failure)
                return
        finally:
            if self.langfuse:
                generation.end()
