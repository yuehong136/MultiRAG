#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import asyncio
import base64
import json
import logging
import os
import re
import threading
import time
from abc import ABC
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from contextlib import closing
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import dashscope
import httpx
import numpy as np
import requests
from huggingface_hub import snapshot_download
from ollama import Client
from openai import APIConnectionError, OpenAI
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator, model_validator

from api.utils.file_utils import get_home_cache_dir
from common import model_http, settings
from common.aimlapi_utils import model_client_options
from common.exceptions import ModelException
from common.token_utils import chat_tokens_from_response, cohere_meta_tokens, num_tokens_from_string, total_token_count_from_response, truncate, truncate_embedding_input
from common.url_utils import append_path_segment, ensure_api_version
from common.volc_auth import decode_volc_key
from core.llm import HUNYUAN_URLS, aimlapi_endpoint, greenpt_endpoint
from core.llm.async_stream import iterate_owned_stream
from core.llm.azure_auth import resolve_azure_credentials
from core.llm.dashscope_transport import native_http_api_url
from core.llm.gemini import gemini_client
from core.llm.openrouter_auth import decode_openrouter_key
from core.llm.replicate_auth import normalize_replicate_key, replicate_session


def _model_request(call: Callable[..., Any], **kwargs: Any) -> Any:
    """Classify SDK/HTTP transport errors without exposing provider diagnostics."""
    try:
        return call(**kwargs)
    except ModelException:
        raise
    except Exception as exc:
        response = getattr(exc, "response", None)
        metadata = response.get("ResponseMetadata") if isinstance(response, Mapping) else None
        candidates = (
            getattr(exc, "status_code", None),
            getattr(exc, "http_status", None),
            getattr(exc, "code", None),
            metadata.get("HTTPStatusCode") if isinstance(metadata, Mapping) else None,
            getattr(response, "status_code", None),
        )
        status = next((value for value in candidates if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599), None)
        retryable = status in {408, 429} or (status is not None and status >= 500)
        if status is None:
            retryable = isinstance(
                exc, (requests.Timeout, requests.ConnectionError, httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, APIConnectionError, TimeoutError, ConnectionError)
            )
            # These installed SDKs use dedicated transport exceptions rather than
            # HTTP status objects. Import only the SDK that raised the error.
            modules = {base.__module__ for base in type(exc).__mro__}
            if "mistralai.exceptions" in modules:
                from mistralai.exceptions import MistralAPIStatusException, MistralConnectionException

                retryable = isinstance(exc, (MistralAPIStatusException, MistralConnectionException))
            elif "voyageai.error" in modules:
                from voyageai.error import APIConnectionError as VoyageConnectionError
                from voyageai.error import RateLimitError, ServiceUnavailableError, TryAgain
                from voyageai.error import Timeout as VoyageTimeout

                retryable = isinstance(exc, (VoyageConnectionError, VoyageTimeout, RateLimitError, ServiceUnavailableError, TryAgain))
        suffix = f" (HTTP {status})" if status is not None else ""
        raise ModelException(f"Embedding provider request failed{suffix}", status_code=status, retryable=retryable) from None


def _raise_model_exception_if_failed(response: requests.Response) -> None:
    status = response.status_code
    if not isinstance(status, int) or isinstance(status, bool) or not 200 <= status < 300:
        valid_status = status if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599 else None
        retryable = valid_status in {408, 429} or (valid_status is not None and valid_status >= 500)
        suffix = f" (HTTP {valid_status})" if valid_status is not None else ""
        raise ModelException(f"Embedding provider request failed{suffix}", status_code=valid_status, retryable=retryable)


def _post_embedding(url: str, **kwargs: Any) -> requests.Response:
    kwargs.setdefault("timeout", 30)
    response = _model_request(model_http.post, url=url, **kwargs)
    try:
        _raise_model_exception_if_failed(response)
    except ModelException:
        response.close()
        raise
    return response


def _ordered_embedding_entries(entries: Any, count: int) -> list[Any]:
    if not isinstance(entries, list) or len(entries) != count:
        raise ModelException("Invalid embedding provider response: count mismatch")
    ordered: list[Any] = [None] * count
    for entry in entries:
        index = entry.get("index") if isinstance(entry, Mapping) else getattr(entry, "index", None)
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < count or ordered[index] is not None:
            raise ModelException("Invalid embedding provider response: invalid or duplicate index")
        ordered[index] = entry
    return ordered


def _validated_embedding_vectors(vectors: Any, count: int) -> np.ndarray:
    try:
        array = np.asarray(vectors)
        if count == 0 and array.size == 0:
            return array
        if array.ndim != 2 or array.shape[0] != count or not array.shape[1] or array.dtype.kind not in "fiu" or not np.isfinite(array).all():
            raise ValueError
        return array
    except (ValueError, TypeError, OverflowError):
        raise ModelException("Invalid embedding provider response: malformed vectors") from None


class Base(ABC):
    _supports_multimodal: bool = False  # Override to True in models that support multimodal input

    def __init__(self, key, model_name, **kwargs):
        """
        Constructor for abstract base class.
        Parameters are accepted for interface consistency but are not stored.
        Subclasses should implement their own initialization as needed.
        """
        pass

    def encode(self, texts: list):
        raise NotImplementedError("Please implement encode method!")

    def encode_queries(self, text: str):
        raise NotImplementedError("Please implement encode method!")

    def _batched_encode(self, texts: list[Any], call_fn: Callable[..., tuple[Any, int]], *, batch_size: int = 16, truncate_to: int | None = None) -> tuple[np.ndarray, int]:
        """Validate every batch and final dimensions before returning any vectors."""
        if truncate_to is not None:
            texts = [truncate(text, truncate_to) for text in texts]
        vectors: list[Any] = []
        tokens = 0
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            values, used = _model_request(call_fn, batch=batch)
            vectors.extend(_validated_embedding_vectors(values, len(batch)))
            if not isinstance(used, int) or isinstance(used, bool) or used < 0:
                raise ModelException("Invalid embedding provider response: token usage")
            tokens += used
        return _validated_embedding_vectors(vectors, len(texts)), tokens

    @staticmethod
    def _openai_http_embeddings(response: requests.Response, count: int, *, check_code: bool = False) -> tuple[list[Any], int]:
        try:
            _raise_model_exception_if_failed(response)
            res = response.json()
            if check_code and (res.get("error") or res.get("code") not in (None, 0, "0")):
                raise ModelException("Embedding provider returned an error")
            usage = chat_tokens_from_response(res)
            return [item["embedding"] for item in _ordered_embedding_entries(res["data"], count)], int(usage) if usage.calls else total_token_count_from_response(res)
        except ModelException:
            raise
        except Exception:
            raise ModelException("Invalid embedding provider response") from None
        finally:
            response.close()


class DefaultEmbedding(Base):
    """In-process BAAI embedding with an explicit model identity and local cache."""

    _FACTORY_NAME = "BAAI"
    _model: Any = None
    _model_name = ""
    _model_key: tuple[str, str, str] | None = None
    _model_lock = threading.Lock()

    def __init__(
        self,
        key: str | None,
        model_name: str,
        *,
        model_path: str | None = None,
        cache_dir: str | None = None,
        local_files_only: bool = False,
        query_instruction: str = "为这个句子生成表示以用于检索相关文章：",
        **kwargs: Any,
    ) -> None:
        if settings.LIGHTEN:
            raise RuntimeError("In-process BAAI embedding is disabled by LIGHTEN")
        if not model_name:
            raise ValueError("An explicit embedding model name is required")
        import torch
        from FlagEmbedding import FlagModel

        with DefaultEmbedding._model_lock:
            directory = model_path or os.path.join(cache_dir or get_home_cache_dir(), re.sub(r"^[a-zA-Z0-9]+/", "", model_name))
            if model_path is not None and not os.path.isfile(os.path.join(directory, "config.json")):
                raise FileNotFoundError(f"Local embedding model is incomplete: {directory}")
            if not os.path.isfile(os.path.join(directory, "config.json")):
                directory = snapshot_download(repo_id=model_name, cache_dir=cache_dir, local_files_only=local_files_only)
            model_key = (model_name, os.path.realpath(directory), query_instruction)
            if DefaultEmbedding._model is None or DefaultEmbedding._model_key != model_key:
                # A load failure propagates; never substitute a different model.
                model = FlagModel(directory, query_instruction_for_retrieval=query_instruction, use_fp16=torch.cuda.is_available())
                DefaultEmbedding._model = model
                DefaultEmbedding._model_name = model_name
                DefaultEmbedding._model_key = model_key
            # Bind while holding the lock so concurrent model loads cannot cross-bind.
            self._model = DefaultEmbedding._model
            self._model_name = model_name

    def encode(self, texts: list[str]) -> tuple[np.ndarray | None, int]:
        batch_size = 16
        texts = [truncate(t, 2048) for t in texts]
        token_count = sum(num_tokens_from_string(t) for t in texts)
        batches = [self._model.encode(texts[i : i + batch_size], convert_to_numpy=True) for i in range(0, len(texts), batch_size)]
        vectors = np.concatenate(batches, axis=0) if len(batches) > 1 else (batches[0] if batches else None)
        return vectors, token_count

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors = self._model.encode_queries([text], convert_to_numpy=True)
        if vectors.ndim != 2 or vectors.shape[0] != 1:
            raise ValueError("Embedding query must produce exactly one vector")
        return vectors[0], num_tokens_from_string(text)


class BuiltinEmbed(Base):
    _FACTORY_NAME = "Builtin"
    MAX_TOKENS = {"Qwen/Qwen3-Embedding-0.6B": 30000, "BAAI/bge-m3": 8000, "BAAI/bge-small-en-v1.5": 500}

    def __init__(self, key: str | None, model_name: str, **kwargs: Any) -> None:
        embedding_cfg = settings.EMBEDDING_CFG
        endpoint = settings.builtin_embedding_endpoint(embedding_cfg.get("base_url"))
        self._model_name = settings.builtin_embedding_name(model_name)
        if not self._model_name or not endpoint:
            raise ValueError("Builtin embedding model is not configured")
        self._max_tokens = self.MAX_TOKENS.get(self._model_name, 500)
        # Builtin TEI is anonymous. Only registered Hugging Face instances own inference credentials.
        self._model = HuggingFaceEmbed(None, self._model_name, base_url=endpoint)

    def encode(self, texts: list[str]) -> tuple[np.ndarray | None, int]:
        batch_size = 16
        # TEI is able to auto truncate inputs according to https://github.com/huggingface/text-embeddings-inference.
        token_count = 0
        batches = []
        for i in range(0, len(texts), batch_size):
            embeddings, token_count_delta = self._model.encode(texts[i : i + batch_size])
            token_count += token_count_delta
            batches.append(embeddings)
        ress = np.concatenate(batches, axis=0) if len(batches) > 1 else (batches[0] if batches else None)
        return ress, token_count

    def encode_queries(self, text: str):
        return self._model.encode_queries(text)


class HunyuanEmbed(Base):
    """Kinfra multimodal inputs form one vector per request, even for text."""

    _FACTORY_NAME = "Tencent Hunyuan"
    _TEXT = {"kinfra-text-embedding-0.6b": 1024, "kinfra-text-embedding-4b": 2560}
    _MULTIMODAL = {"kinfra-vl-embedding-2b": 2048, "kinfra-vl-embedding-8b": 4096}

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        if not key.strip():
            raise ValueError("Hunyuan requires an API key")
        self.api_key = key.strip()
        self.model_name = model_name
        self.base_url = (base_url or HUNYUAN_URLS["default"]).rstrip("/")

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        multimodal = self.model_name in self._MULTIMODAL
        dimension = self._MULTIMODAL.get(self.model_name) or self._TEXT.get(self.model_name)
        if self.model_name in self._TEXT and any(len(text) > 2000 for text in texts):
            raise ModelException("Hunyuan embedding text exceeds 2000 characters")
        endpoint = self.base_url + "/embeddings" + ("/multimodal" if multimodal else "")
        complete = True

        def request(batch: list[str]) -> tuple[list[Any], int]:
            nonlocal complete
            payload = {"model": self.model_name, "input": [{"type": "text", "text": batch[0]}] if multimodal else batch}
            with _post_embedding(endpoint, headers={"Authorization": f"Bearer {self.api_key}"}, json=payload, allow_redirects=False) as response:
                data = response.json()
            if data.get("error") is not None or data.get("code") not in {None, 0, "0"}:
                raise ModelException("Invalid Hunyuan embedding response")
            rows = _ordered_embedding_entries(data.get("data"), len(batch))
            vectors = [row["embedding"] for row in rows]
            if dimension and any(len(vector) != dimension for vector in vectors):
                raise ModelException("Invalid Hunyuan embedding dimension")
            total = (data.get("usage") or {}).get("total_tokens")
            if total is None:
                complete = False
                total = 0
            return vectors, total

        vectors, tokens = self._batched_encode(texts, request, batch_size=1 if multimodal else 32)
        return vectors, tokens if complete else 0

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens


class OpenAIEmbed(Base):
    _FACTORY_NAME = "OpenAI"

    def __init__(self, key: str | None, model_name: str = "text-embedding-ada-002", base_url: str | None = "https://api.openai.com/v1") -> None:
        if not base_url:
            base_url = "https://api.openai.com/v1"
        options = model_client_options(base_url) if self._FACTORY_NAME == "aimlapi.com" else {"http_client": model_http.sdk_client(self._FACTORY_NAME, base_url or "")}
        self.client = OpenAI(api_key=key, base_url=ensure_api_version(base_url), **options)
        self.model_name = model_name

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        # OpenAI requires batch size <=16
        batch_size = 16
        texts = [truncate(t, 8191) for t in texts]
        ress = []
        total_tokens = 0
        for i in range(0, len(texts), batch_size):
            res = _model_request(self.client.embeddings.create, input=texts[i : i + batch_size], model=self.model_name, encoding_format="float", extra_body={"drop_params": True})
            try:
                ress.extend([d.embedding for d in _ordered_embedding_entries(res.data, len(texts[i : i + batch_size]))])
                total_tokens += total_token_count_from_response(res)
            except Exception:
                raise ModelException("Invalid embedding provider response") from None
        return _validated_embedding_vectors(ress, len(texts)), total_tokens

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        res = _model_request(self.client.embeddings.create, input=[truncate(text, 8191)], model=self.model_name, encoding_format="float", extra_body={"drop_params": True})
        try:
            return _validated_embedding_vectors([_ordered_embedding_entries(res.data, 1)[0].embedding], 1)[0], total_token_count_from_response(res)
        except Exception:
            raise ModelException("Invalid embedding provider response") from None


class OpenRouterEmbed(Base):
    """OpenRouter routing applies to both document and query requests."""

    _FACTORY_NAME = "OpenRouter"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        credential = decode_openrouter_key(key)
        order = credential["provider_order"]
        providers = order.split(",") if isinstance(order, str) else order
        self.provider_order = [name.strip() for name in providers if name.strip()]
        self.model_name = model_name
        self.base_url = ensure_api_version(base_url or "https://openrouter.ai/api/v1")
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=credential["api_key"], base_url=self.base_url, timeout=30)

    def _call(self, batch: list[str]) -> tuple[list[list[float]], int]:
        body: dict[str, Any] = {"drop_params": True}
        if self.provider_order:
            body["provider"] = {"order": self.provider_order, "allow_fallbacks": False}
        response = self.client.embeddings.create(model=self.model_name, input=batch, encoding_format="float", extra_body=body)
        if getattr(response, "error", None) is not None:
            raise ModelException("Invalid embedding provider response")
        entries = _ordered_embedding_entries(response.data, len(batch))
        return [entry.embedding for entry in entries], total_token_count_from_response(response)

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call, batch_size=16, truncate_to=8191)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens


class LocalAIEmbed(Base):
    _FACTORY_NAME = "LocalAI"

    def __init__(self, key, model_name, base_url):
        if not base_url:
            raise ValueError("Local embedding model url cannot be None")
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key="empty", base_url=base_url)
        self.model_name = model_name.split("___")[0]

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens

    def _call(self, batch: list[str]) -> tuple[list[Any], int]:
        res = _model_request(self.client.embeddings.create, input=batch, model=self.model_name)
        try:
            tokens = total_token_count_from_response(res)
            if getattr(getattr(res, "usage", None), "total_tokens", None) is None:
                tokens = sum(num_tokens_from_string(text) for text in batch)
            return [item.embedding for item in _ordered_embedding_entries(res.data, len(batch))], tokens
        except ModelException:
            raise
        except Exception:
            raise ModelException("Invalid embedding provider response") from None


class AzureEmbed(OpenAIEmbed):
    _FACTORY_NAME = "Azure-OpenAI"

    def __init__(self, key: str | dict[str, Any], model_name: str, **kwargs: Any) -> None:
        from openai.lib.azure import AzureOpenAI

        api_key, api_version = resolve_azure_credentials(key)
        self.client = AzureOpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=api_key, azure_endpoint=kwargs["base_url"], api_version=api_version)
        self.model_name = model_name


class AstraflowEmbed(OpenAIEmbed):
    _FACTORY_NAME = "Astraflow"

    def __init__(self, key, model_name, base_url="https://api-us-ca.umodelverse.ai/v1"):
        if not base_url:
            base_url = "https://api-us-ca.umodelverse.ai/v1"
        super().__init__(key, model_name, base_url)


class AstraflowCNEmbed(OpenAIEmbed):
    _FACTORY_NAME = "Astraflow-CN"

    def __init__(self, key, model_name, base_url="https://api.modelverse.cn/v1"):
        if not base_url:
            base_url = "https://api.modelverse.cn/v1"
        super().__init__(key, model_name, base_url)


class FuturMixEmbed(OpenAIEmbed):
    _FACTORY_NAME = "FuturMix"

    def __init__(self, key: str, model_name: str = "text-embedding-3-small", base_url: str | None = None) -> None:
        super().__init__(key, model_name, base_url or "https://futurmix.ai/v1")


class BaiChuanEmbed(OpenAIEmbed):
    _FACTORY_NAME = "BaiChuan"

    def __init__(self, key, model_name="Baichuan-Text-Embedding", base_url="https://api.baichuan-ai.com/v1"):
        if not base_url:
            base_url = "https://api.baichuan-ai.com/v1"
        super().__init__(key, model_name, base_url)


class QWenEmbed(Base):
    _FACTORY_NAME = "Tongyi-Qianwen"

    def __init__(self, key: str, model_name: str = "text-embedding-v4", base_url: str | None = None, **kwargs: Any) -> None:
        self.key = key
        self.model_name = model_name
        self._dashscope_http_api_url = native_http_api_url(base_url)

    def _request_embeddings(self, texts: str | list[str], text_type: Literal["document", "query"], retries: int = 0) -> Mapping[str, Any]:
        for attempt in range(retries + 1):
            # The pinned SDK consumes base_address per request, without changing
            # dashscope.base_http_api_url for other tenants or default-endpoint users.
            try:
                response = _model_request(dashscope.TextEmbedding.call, model=self.model_name, input=texts, api_key=self.key, text_type=text_type, base_address=self._dashscope_http_api_url)
            except ModelException as exc:
                if exc.retryable and attempt < retries:
                    time.sleep(10)
                    continue
                raise
            if not isinstance(response, Mapping):
                raise ValueError("Invalid Tongyi-Qianwen embedding response")
            status = response.get("status_code")
            if not isinstance(status, int) or isinstance(status, bool):
                raise ValueError("Invalid Tongyi-Qianwen embedding response status")
            if status == 200:
                return response
            if attempt < retries and (status in {408, 429} or 500 <= status < 600):
                time.sleep(10)
                continue
            # Provider messages can echo credentials or input; keep errors bounded.
            raise ModelException(f"Tongyi-Qianwen embedding request failed (HTTP {status})", status_code=status, retryable=status in {408, 429} or 500 <= status < 600)
        raise ModelException("Tongyi-Qianwen embedding retry limit exceeded", retryable=True)

    @staticmethod
    def _parse_embeddings(response: Mapping[str, Any], expected_count: int) -> tuple[np.ndarray, int]:
        error = "Invalid Tongyi-Qianwen embedding response"
        output = response.get("output")
        entries = output.get("embeddings") if isinstance(output, Mapping) else None
        if not isinstance(entries, list) or len(entries) != expected_count:
            raise ValueError(f"{error}: embedding count mismatch")
        ordered: list[list[float] | None] = [None] * expected_count
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise ValueError(f"{error}: malformed embedding entry")
            index = entry.get("text_index")
            if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < expected_count or ordered[index] is not None:
                raise ValueError(f"{error}: invalid or duplicate text_index")
            vector = entry.get("embedding")
            if not isinstance(vector, list) or not vector or any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in vector):
                raise ValueError(f"{error}: malformed vector")
            ordered[index] = vector
        try:
            vectors = np.array(ordered, dtype=float)
        except (ValueError, TypeError, OverflowError):
            raise ValueError(f"{error}: inconsistent vector dimensions") from None
        if not np.isfinite(vectors).all():
            raise ValueError(f"{error}: non-finite vector")
        usage = response.get("usage")
        tokens = usage.get("total_tokens") if isinstance(usage, Mapping) else None
        if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens < 0:
            raise ValueError(f"{error}: invalid total_tokens")
        return vectors, tokens

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        batch_size = 4
        batches: list[np.ndarray] = []
        token_count = 0
        texts = [truncate(t, 2048) for t in texts]
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            response = self._request_embeddings(batch, "document", retries=5)
            vectors, tokens = self._parse_embeddings(response, len(batch))
            if batches and vectors.shape[1] != batches[0].shape[1]:
                raise ValueError("Invalid Tongyi-Qianwen embedding response: inconsistent vector dimensions across batches")
            batches.append(vectors)
            token_count += tokens
        return np.concatenate(batches) if batches else np.array([]), token_count

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        response = self._request_embeddings(text[:2048], "query")
        vectors, tokens = self._parse_embeddings(response, 1)
        return vectors[0], tokens


class ZhipuEmbed(Base):
    _FACTORY_NAME = "ZHIPU-AI"

    def __init__(self, key, model_name="embedding-2", base_url="https://open.bigmodel.cn/api/paas/v4", **kwargs):
        if not base_url:
            base_url = "https://open.bigmodel.cn/api/paas/v4"
        normalized_base_url = base_url.rstrip("/")
        if normalized_base_url.endswith("/embeddings"):
            self.base_url = normalized_base_url
        elif normalized_base_url.endswith("/api"):
            self.base_url = f"{normalized_base_url}/paas/v4/embeddings"
        else:
            self.base_url = f"{normalized_base_url}/embeddings"
        self.headers = {
            "authorization": f"Bearer {key}",
            "content-type": "application/json",
        }
        self.model_name = model_name

    def _request_embeddings(self, input_text: str | list[str]) -> dict[str, Any]:
        response = _post_embedding(self.base_url, json={"model": self.model_name, "input": input_text}, headers=self.headers, timeout=120)
        try:
            return response.json()
        except Exception:
            raise ModelException("Invalid embedding provider response") from None
        finally:
            response.close()

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        limit = {"embedding-2": 512, "embedding-3": 3072}.get(self.model_name.lower(), 8192)
        return self._batched_encode(texts, self._call, truncate_to=limit)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens

    def _call(self, batch: list[str]) -> tuple[list[Any], int]:
        res = self._request_embeddings(batch)
        return [item["embedding"] for item in _ordered_embedding_entries(res["data"], len(batch))], total_token_count_from_response(res)


class OllamaEmbed(Base):
    _FACTORY_NAME = "Ollama"

    _special_tokens = ["<|endoftext|>"]

    def __init__(self, key: str | None, model_name: str, **kwargs: Any) -> None:
        # Ollama resolves /api/embed against its native host, including any reverse proxy mount.
        host = kwargs["base_url"]
        self.base_url = host.rstrip("/") if host else host
        headers = {} if not key or key == "x" else {"Authorization": f"Bearer {key}"}
        self.client = Client(host=self.base_url, headers=headers, transport=model_http.ModelTransport(allow_private=True), follow_redirects=False, trust_env=False)
        self.model_name = model_name
        self.keep_alive = kwargs.get("ollama_keep_alive", int(os.environ.get("OLLAMA_KEEP_ALIVE", -1)))

    def close(self) -> None:
        # The pinned Ollama SDK owns an httpx client without exposing close().
        transport = getattr(getattr(self, "client", None), "_client", None)
        if transport is not None:
            transport.close()

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens

    def _call(self, batch: list[str]) -> tuple[Any, int]:
        cleaned = batch[:]
        for special in self._special_tokens:
            cleaned = [text.replace(special, "") for text in cleaned]
        res = _model_request(self.client.embed, model=self.model_name, input=cleaned, truncate=True, options={"use_mmap": True}, keep_alive=self.keep_alive)
        tokens = res.get("prompt_eval_count")
        return res["embeddings"], tokens if tokens is not None else sum(num_tokens_from_string(text) for text in cleaned)


class XinferenceEmbed(Base):
    _FACTORY_NAME = "Xinference"

    def __init__(self, key, model_name="", base_url=""):
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=base_url)
        self.model_name = model_name

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens

    def _call(self, batch: list[str]) -> tuple[list[Any], int]:
        res = _model_request(self.client.embeddings.create, input=batch, model=self.model_name)
        try:
            tokens = total_token_count_from_response(res)
            if getattr(getattr(res, "usage", None), "total_tokens", None) is None:
                tokens = sum(num_tokens_from_string(text) for text in batch)
            return [item.embedding for item in _ordered_embedding_entries(res.data, len(batch))], tokens
        except ModelException:
            raise
        except Exception:
            raise ModelException("Invalid embedding provider response") from None


class YoudaoEmbed(Base):
    _FACTORY_NAME = "Youdao"
    _client = None

    def __init__(self, key=None, model_name="maidalun1020/bce-embedding-base_v1", **kwargs):
        if not settings.LIGHTEN and not YoudaoEmbed._client:
            from BCEmbedding import EmbeddingModel as qanthing

            try:
                logging.info("LOADING BCE...")
                YoudaoEmbed._client = qanthing(model_name_or_path=os.path.join(get_home_cache_dir(), "bce-embedding-base_v1"))
            except Exception:
                YoudaoEmbed._client = qanthing(model_name_or_path=model_name.replace("maidalun1020", "InfiniFlow"))

    def encode(self, texts: list):
        batch_size = 10
        res = []
        token_count = 0
        for t in texts:
            token_count += num_tokens_from_string(t)
        for i in range(0, len(texts), batch_size):
            embds = YoudaoEmbed._client.encode(texts[i : i + batch_size])
            res.extend(embds)
        return np.array(res), token_count

    def encode_queries(self, text):
        embds = YoudaoEmbed._client.encode([text])
        return np.array(embds[0]), num_tokens_from_string(text)


class JinaMultiVecEmbed(Base):
    _FACTORY_NAME = "Jina"

    def __init__(self, key: str, model_name: str = "jina-embeddings-v4", base_url: str | None = None) -> None:
        endpoint = base_url or "https://api.jina.ai/v1"
        if not urlsplit(endpoint).path.rstrip("/").endswith("/embeddings"):
            endpoint = ensure_api_version(endpoint)
        self.base_url = append_path_segment(endpoint, "embeddings")
        self.headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        self.model_name = model_name

    def encode(self, texts: list[str | bytes], task: str = "retrieval.passage") -> tuple[np.ndarray, int]:
        batch_size = 16
        ress = []
        token_count = 0
        input = []
        for text in texts:
            if isinstance(text, str):
                input.append({"text": text})
            elif isinstance(text, bytes):
                img_b64s = None
                try:
                    base64.b64decode(text, validate=True)
                    img_b64s = text.decode("utf8")
                except Exception:
                    img_b64s = base64.b64encode(text).decode("utf8")
                input.append({"image": img_b64s})  # base64 encoded image
        for i in range(0, len(texts), batch_size):
            data = {"model": self.model_name, "input": input[i : i + batch_size]}
            if "v4" in self.model_name:
                data["return_multivector"] = True

            if "v3" in self.model_name or "v4" in self.model_name:
                data["task"] = task
                data["truncate"] = True

            response = _post_embedding(self.base_url, headers=self.headers, json=data)
            try:
                res = response.json()
                for d in _ordered_embedding_entries(res["data"], len(data["input"])):
                    if not d.get("embedding") and data.get("return_multivector") and d.get("embeddings"):
                        token_embs = _validated_embedding_vectors(d["embeddings"], len(d["embeddings"]))
                        chunk_emb = token_embs.mean(axis=0, dtype=np.float64).astype(np.float32)
                    else:
                        chunk_emb = _validated_embedding_vectors([d["embedding"]], 1)[0].astype(np.float32)

                    ress.append(chunk_emb)

                token_count += total_token_count_from_response(res)
            except Exception:
                raise ModelException("Invalid embedding provider response") from None
            finally:
                response.close()
        return _validated_embedding_vectors(ress, len(texts)), token_count

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        embds, cnt = self.encode([text], task="retrieval.query")
        return np.array(embds[0]), cnt


class MistralEmbed(Base):
    _FACTORY_NAME = "Mistral"

    def __init__(self, key: str, model_name: str = "mistral-embed", base_url: str | None = None) -> None:
        from mistralai.client import MistralClient

        from common.url_utils import strip_trailing_segment
        from core.llm.mistral_auth import mistral_credentials

        token, _ = mistral_credentials(key)
        endpoint = ensure_api_version(base_url) or "https://api.mistral.ai/v1"
        self.client = MistralClient(api_key=token, endpoint=strip_trailing_segment(endpoint, "v1"))
        self.model_name = model_name

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call, truncate_to=8192)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens

    def _call(self, batch: list[str]) -> tuple[list[Any], int]:
        for attempt in range(5):
            try:
                res = _model_request(self.client.embeddings, input=batch, model=self.model_name)
                break
            except ModelException as exc:
                if not exc.retryable or attempt == 4:
                    raise
                time.sleep(20)
        return [item.embedding for item in _ordered_embedding_entries(res.data, len(batch))], total_token_count_from_response(res)


class BedrockEmbed(Base):
    _FACTORY_NAME = "Bedrock"

    def __init__(self, key, model_name, **kwargs):
        import boto3

        # `key` protocol (backend stores as JSON string in `api_key`):
        # - Must decode into a dict.
        # - Required: `auth_mode`, `bedrock_region`.
        # - Supported auth modes:
        #   - "access_key_secret": requires `bedrock_ak` + `bedrock_sk`.
        #   - "iam_role": requires `aws_role_arn` and assumes role via STS.
        #   - else: treated as "assume_role" (default AWS credential chain).
        key = json.loads(key)
        mode = key.get("auth_mode")
        if not mode:
            logging.error("Bedrock auth_mode is not provided in the key")
            raise ValueError("Bedrock auth_mode must be provided in the key")

        self.bedrock_region = key.get("bedrock_region")

        self.model_name = model_name
        self.is_amazon = self.model_name.split(".")[0] == "amazon"
        self.is_cohere = self.model_name.split(".")[0] == "cohere"

        if mode == "access_key_secret":
            self.bedrock_ak = key.get("bedrock_ak")
            self.bedrock_sk = key.get("bedrock_sk")
            self.client = boto3.client(service_name="bedrock-runtime", region_name=self.bedrock_region, aws_access_key_id=self.bedrock_ak, aws_secret_access_key=self.bedrock_sk)
        elif mode == "iam_role":
            self.aws_role_arn = key.get("aws_role_arn")
            sts_client = boto3.client("sts", region_name=self.bedrock_region)
            resp = sts_client.assume_role(RoleArn=self.aws_role_arn, RoleSessionName="BedrockSession")
            creds = resp["Credentials"]

            self.client = boto3.client(
                service_name="bedrock-runtime",
                aws_access_key_id=creds["AccessKeyId"],
                aws_secret_access_key=creds["SecretAccessKey"],
                aws_session_token=creds["SessionToken"],
            )
        else:  # assume_role
            self.client = boto3.client("bedrock-runtime", region_name=self.bedrock_region)

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call, batch_size=1, truncate_to=8192)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self._batched_encode([text], lambda batch: self._call(batch, "search_query"), batch_size=1, truncate_to=8192)
        return vectors[0], tokens

    def _call(self, batch: list[str], input_type: str = "search_document") -> tuple[Any, int]:
        text = batch[0]
        if self.is_amazon:
            body = {"inputText": text}
        elif self.is_cohere:
            body = {"texts": [text], "input_type": input_type, "truncate": "END"}
        else:
            raise ModelException("Unsupported Bedrock embedding model")
        response = _model_request(self.client.invoke_model, modelId=self.model_name, body=json.dumps(body))
        stream = response["body"]
        try:
            result = json.loads(stream.read())
            values = result["embeddings"] if self.is_cohere else [result["embedding"]]
            return values, num_tokens_from_string(text)
        finally:
            stream.close()


class GeminiEmbed(Base):
    _FACTORY_NAME = "Gemini"

    def __init__(self, key: str, model_name: str = "gemini-embedding-001", **kwargs: Any) -> None:
        from google.genai import types

        self.key = key
        self.model_name = model_name[7:] if model_name.startswith("models/") else model_name
        self.client = gemini_client(key, kwargs.get("base_url") or "")
        self.types = types

    @staticmethod
    def _parse_embedding_vector(embedding):
        if isinstance(embedding, dict):
            values = embedding.get("values")
            if values is None:
                values = embedding.get("embedding")
            if values is not None:
                return values

        values = getattr(embedding, "values", None)
        if values is None:
            values = getattr(embedding, "embedding", None)
        if values is not None:
            return values

        raise TypeError(f"Unsupported embedding payload: {type(embedding)}")

    @classmethod
    def _parse_embedding_response(cls, response):
        if response is None:
            raise ValueError("Embedding response is empty")

        embeddings = getattr(response, "embeddings", None)
        if embeddings is None and isinstance(response, dict):
            embeddings = response.get("embeddings")

        if embeddings is None:
            return [cls._parse_embedding_vector(response)]

        return [cls._parse_embedding_vector(item) for item in embeddings]

    def _build_embedding_config(self):
        task_type = "RETRIEVAL_DOCUMENT"
        if hasattr(self.types, "TaskType"):
            task_type = getattr(self.types.TaskType, "RETRIEVAL_DOCUMENT", task_type)
        try:
            return self.types.EmbedContentConfig(task_type=task_type, title="Embedding of single string")
        except TypeError:
            # Compatible with SDK versions that do not accept title in embed config.
            return self.types.EmbedContentConfig(task_type=task_type)

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        config = self._build_embedding_config()

        def call(batch: list[str]) -> tuple[Any, int]:
            result = _model_request(self.client.models.embed_content, model=self.model_name, contents=batch, config=config)
            return self._parse_embedding_response(result), sum(num_tokens_from_string(text) for text in batch)

        return self._batched_encode(texts, call, truncate_to=2048)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        config = self._build_embedding_config()

        def call(batch: list[str]) -> tuple[Any, int]:
            result = _model_request(self.client.models.embed_content, model=self.model_name, contents=batch, config=config)
            return self._parse_embedding_response(result), sum(num_tokens_from_string(value) for value in batch)

        vectors, tokens = self._batched_encode([text], call, truncate_to=2048)
        return vectors[0], tokens


class NvidiaEmbed(Base):
    _FACTORY_NAME = "NVIDIA"

    def __init__(self, key: str | None, model_name: str, base_url: str | None = None) -> None:
        base_url = (base_url or "https://integrate.api.nvidia.com/v1").rstrip("/")
        self.api_key = key
        self.base_url = base_url if urlsplit(base_url).path.endswith("/embeddings") else append_path_segment(ensure_api_version(base_url), "embeddings")
        self.headers = {
            "accept": "application/json",
            "Content-Type": "application/json",
            "authorization": f"Bearer {self.api_key}",
        }
        self.model_name = model_name
        if self.base_url != "https://integrate.api.nvidia.com/v1/embeddings":
            return
        if model_name == "nvidia/embed-qa-4":
            self.base_url = "https://ai.api.nvidia.com/v1/retrieval/nvidia/embeddings"
            self.model_name = "NV-Embed-QA"
        if model_name == "snowflake/arctic-embed-l":
            self.base_url = "https://ai.api.nvidia.com/v1/retrieval/snowflake/arctic-embed-l/embeddings"

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, lambda batch: self._call(batch, "passage"))

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self._batched_encode([text], lambda batch: self._call(batch, "query"))
        return vectors[0], tokens

    def _call(self, batch: list[str], input_type: str) -> tuple[Any, int]:
        response = _post_embedding(self.base_url, headers=self.headers, json={"input": batch, "input_type": input_type, "model": self.model_name, "encoding_format": "float", "truncate": "END"})
        return self._openai_http_embeddings(response, len(batch))


class LmStudioEmbed(LocalAIEmbed):
    _FACTORY_NAME = "LM-Studio"

    def __init__(self, key, model_name, base_url):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key="lm-studio", base_url=base_url)
        self.model_name = model_name


class GreenPTEmbed(OpenAIEmbed):
    _FACTORY_NAME = "GreenPT"

    def __init__(self, key: str, model_name: str = "green-embedding", base_url: str | None = None) -> None:
        super().__init__(key, model_name, base_url=greenpt_endpoint(base_url))


class AIMLAPIEmbed(OpenAIEmbed):
    _FACTORY_NAME = "aimlapi.com"

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        super().__init__(key, model_name, base_url=aimlapi_endpoint(base_url))


class OpenAI_APIEmbed(OpenAIEmbed):
    _FACTORY_NAME = "OpenAI-API-Compatible"

    def __init__(self, key, model_name, base_url):
        if not base_url:
            raise ValueError("url cannot be None")
        base_url = ensure_api_version(base_url)
        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=base_url)
        self.model_name = model_name.split("___")[0]


class VLLMEmbed(OpenAI_APIEmbed):
    _FACTORY_NAME = "VLLM"


class NewAPIEmbed(OpenAIEmbed):
    _FACTORY_NAME = "New API"

    def __init__(self, key: str, model_name: str, base_url: str) -> None:
        from core.llm import new_api

        self.model_name = new_api.wire_name(model_name)
        self.client = new_api.sync_client(key, base_url)


class CoHereEmbed(Base):
    _FACTORY_NAME = "Cohere"

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        from cohere import Client

        options: dict[str, Any] = {}
        if base_url and base_url.strip():
            endpoint = base_url.strip()
            parsed = urlsplit(endpoint)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
                raise ValueError("Invalid Cohere embedding endpoint")
            options["base_url"] = endpoint
        self.client = Client(api_key=key, httpx_client=httpx.Client(timeout=30, follow_redirects=False, trust_env=False, transport=model_http.ModelTransport()), **options)
        self.model_name = model_name

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self._batched_encode([text], lambda batch: self._call(batch, "search_query"))
        return vectors[0], tokens

    def _call(self, batch: list[str], input_type: str = "search_document") -> tuple[Any, int]:
        # Batches are already bounded here. The SDK's second merge drops meta.tokens.
        res = _model_request(self.client.embed, texts=batch, model=self.model_name, input_type=input_type, embedding_types=["float"], truncate="END", batching=False)
        count = cohere_meta_tokens(res)
        return res.embeddings.float, total_token_count_from_response(res) if count is None else count


class TogetherAIEmbed(OpenAIEmbed):
    _FACTORY_NAME = "TogetherAI"

    def __init__(self, key, model_name, base_url="https://api.together.xyz/v1"):
        if not base_url:
            base_url = "https://api.together.xyz/v1"
        super().__init__(key, model_name, base_url=base_url)


class PerfXCloudEmbed(OpenAIEmbed):
    _FACTORY_NAME = "PerfXCloud"

    def __init__(self, key, model_name, base_url="https://cloud.perfxlab.cn/v1"):
        if not base_url:
            base_url = "https://cloud.perfxlab.cn/v1"
        super().__init__(key, model_name, base_url)


class UpstageEmbed(OpenAIEmbed):
    _FACTORY_NAME = "Upstage"

    def __init__(self, key, model_name, base_url="https://api.upstage.ai/v1/solar"):
        if not base_url:
            base_url = "https://api.upstage.ai/v1/solar"
        super().__init__(key, model_name, base_url)


class SILICONFLOWEmbed(Base):
    _FACTORY_NAME = "SILICONFLOW"

    def __init__(self, key, model_name, base_url="https://api.siliconflow.cn/v1/embeddings"):
        if not base_url:
            base_url = "https://api.siliconflow.cn/v1/embeddings"
        self.headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "authorization": f"Bearer {key}",
        }
        self.base_url = append_path_segment(base_url, "embeddings") if base_url.rstrip("/").endswith("/v1") else base_url
        self.model_name = model_name

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens

    def _call(self, batch: list[str]) -> tuple[Any, int]:
        limit = None
        if self.model_name in {"BAAI/bge-large-zh-v1.5", "BAAI/bge-large-en-v1.5"}:
            limit = 256
        elif self._FACTORY_NAME == "SILICONFLOW" and self.model_name in {"BAAI/bge-m3", "Pro/BAAI/bge-m3"}:
            limit = 4096
        cleaned = [" " if not text.strip() else text for text in batch]
        if limit is not None:
            cleaned = [truncate_embedding_input(text, limit, model=self.model_name, index=index) for index, text in enumerate(cleaned)]
        response = _post_embedding(self.base_url, headers=self.headers, json={"model": self.model_name, "input": cleaned, "encoding_format": "float"})
        return self._openai_http_embeddings(response, len(batch), check_code=self._FACTORY_NAME == "HuaweiCloud")


class HuaweiCloudEmbed(SILICONFLOWEmbed):
    _FACTORY_NAME = "HuaweiCloud"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        endpoint = ensure_api_version((base_url or "https://api.modelarts-maas.com").rstrip("/").removesuffix("/embeddings"))
        super().__init__(key.strip().removeprefix("Bearer ").strip(), model_name, append_path_segment(endpoint, "embeddings"))


class ReplicateEmbed(Base):
    _FACTORY_NAME = "Replicate"

    def __init__(self, key: str | dict[str, Any], model_name: str, base_url: str | None = None, timeout: float = 30.0) -> None:
        self.api_key = normalize_replicate_key(key)
        self.model_name = model_name
        self.base_url = base_url
        self.timeout = timeout

    async def _encode(self, texts: list[str]) -> np.ndarray:
        vectors: list[Any] = []
        try:
            async with asyncio.timeout(self.timeout), replicate_session(self.api_key, self.base_url, self.timeout) as client:
                for start in range(0, len(texts), 16):
                    batch = texts[start : start + 16]
                    response = await client.async_run(self.model_name, input={"texts": batch})
                    vectors.extend(_validated_embedding_vectors(response, len(batch)).tolist())
        except ModelException:
            raise
        except Exception as error:
            raise ModelException("Replicate embedding request failed", retryable=isinstance(error, TimeoutError)) from None
        return _validated_embedding_vectors(vectors, len(texts))

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        if not texts:
            return np.array([]), 0

        async def result() -> AsyncGenerator[np.ndarray, None]:
            yield await self._encode(texts)

        with closing(iterate_owned_stream(result)) as stream:
            vectors = next(stream)
        return vectors, sum(num_tokens_from_string(text) for text in texts)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self.encode([text])
        return vectors[0], tokens


class VoyageEmbed(Base):
    _FACTORY_NAME = "Voyage AI"

    def __init__(self, key, model_name, base_url=None):
        import voyageai

        self.client = voyageai.Client(api_key=key)
        self.model_name = model_name

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return self._batched_encode(texts, self._call)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        vectors, tokens = self._batched_encode([text], lambda batch: self._call(batch, "query"))
        return vectors[0], tokens

    def _call(self, batch: list[str], input_type: str = "document") -> tuple[Any, int]:
        res = _model_request(self.client.embed, texts=batch, model=self.model_name, input_type=input_type, truncation=True)
        return res.embeddings, res.total_tokens


class HuggingFaceEmbed(Base):
    _FACTORY_NAME = "HuggingFace"

    def __init__(self, key: str | None, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        from core.llm.model_meta import huggingface_inference_headers

        if not model_name:
            raise ValueError("Model name cannot be None")
        self.model_name = model_name.split("___")[0]
        self.base_url = base_url or "http://127.0.0.1:8080"
        self.endpoint = append_path_segment(self.base_url, "embed")
        self.headers = huggingface_inference_headers(key, self.base_url)

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        if not texts:
            return np.array([]), 0
        response = _post_embedding(self.endpoint, allow_private=model_http.local_driver(self._FACTORY_NAME, self.base_url), json={"inputs": texts}, headers=self.headers, allow_redirects=False)
        try:
            embeddings = response.json()
            return _validated_embedding_vectors(embeddings, len(texts)), sum(num_tokens_from_string(text) for text in texts)
        except Exception:
            raise ModelException("Invalid embedding provider response") from None
        finally:
            response.close()

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        response = _post_embedding(self.endpoint, allow_private=model_http.local_driver(self._FACTORY_NAME, self.base_url), json={"inputs": text}, headers=self.headers, allow_redirects=False)
        try:
            return _validated_embedding_vectors(response.json(), 1)[0], num_tokens_from_string(text)
        except Exception:
            raise ModelException("Invalid embedding provider response") from None
        finally:
            response.close()


# class VolcEngineEmbed(OpenAIEmbed):
#     _FACTORY_NAME = "VolcEngine"
#
#     def __init__(self, key, model_name, base_url="https://ark.cn-beijing.volces.com/api/v3"):
#         if not base_url:
#             base_url = "https://ark.cn-beijing.volces.com/api/v3"
#         ark_api_key = json.loads(key).get("ark_api_key", "")
#         model_name = json.loads(key).get("ep_id", "") + json.loads(key).get("endpoint_id", "")
#         super().__init__(ark_api_key, model_name, base_url)


class _VolcEngineImageURL(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def _not_empty(cls, value: str) -> str:
        if not value:
            raise ValueError("image_url.url 不能为空")
        return value


class _VolcEngineVideoURL(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def _not_empty(cls, value: str) -> str:
        if not value:
            raise ValueError("video_url.url 不能为空")
        return value


class _VolcEngineTextContent(BaseModel):
    type: Literal["text"] = "text"
    text: str

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        if not value:
            raise ValueError("文本内容不能为空")
        return value


class _VolcEngineImageContent(BaseModel):
    type: Literal["image_url"] = "image_url"
    image_url: _VolcEngineImageURL


class _VolcEngineVideoContent(BaseModel):
    type: Literal["video_url"] = "video_url"
    video_url: _VolcEngineVideoURL


VolcEngineContent = Annotated[
    _VolcEngineTextContent | _VolcEngineImageContent | _VolcEngineVideoContent,
    Field(discriminator="type"),
]

VOLC_ENGINE_CONTENT_ADAPTER = TypeAdapter(VolcEngineContent)


class VolcEngineEmbeddingRequest(BaseModel):
    model: str
    input: list[VolcEngineContent]
    encoding_format: str = "float"
    dimensions: int | None = None

    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="after")
    def _validate_input(self):  # type: ignore[override]
        if not self.input:
            raise ValueError("input 内容不能为空")
        return self


class VolcEngineEmbed(Base):
    _FACTORY_NAME = "VolcEngine"
    _supports_multimodal = True  # VolcEngine supports multimodal embeddings (images, videos)

    def __init__(self, key: str | dict[str, Any], model_name: str, base_url: str | None = "https://ark.cn-beijing.volces.com/api/v3", **kwargs: Any) -> None:
        base_url = base_url or "https://ark.cn-beijing.volces.com/api/v3"
        # Embedding model IDs are explicit; a stored chat endpoint is unrelated.
        self.api_key, self.model_name, key_payload = decode_volc_key(key, model_name, use_endpoint=False)

        self.base_url = base_url.rstrip("/")
        self.multimodal_endpoint = append_path_segment(self.base_url, "embeddings/multimodal")
        self.timeout = kwargs.get("timeout")
        if self.timeout is None:
            self.timeout = 30
        if isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float)) or not np.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("VolcEngine timeout must be a finite positive number")
        self.default_dimensions = kwargs.get("dimensions") or key_payload.get("dimensions")
        self.default_encoding_format = kwargs.get("encoding_format") or key_payload.get("encoding_format") or "float"
        self.session = model_http.ModelSession()

    def close(self) -> None:
        """Release the HTTP pool owned by this adapter, including failed probes."""
        session = getattr(self, "session", None)
        if session is not None:
            session.close()

    def encode(self, texts: list):
        if not texts:
            return np.array([]), 0
        embeddings = []
        total_tokens = 0
        for item in texts:
            payload = self._prepare_multimodal_request(item)
            embedding, tokens = self._request_multimodal_embedding(payload)
            embeddings.append(embedding)
            total_tokens += tokens
        return np.array(embeddings), total_tokens

    def encode_queries(self, text):
        payload = self._prepare_multimodal_request(text)
        embedding, tokens = self._request_multimodal_embedding(payload)
        return np.array(embedding), tokens

    def _prepare_multimodal_request(self, item) -> VolcEngineEmbeddingRequest:
        if isinstance(item, VolcEngineEmbeddingRequest):
            return item

        encoding_format = self.default_encoding_format
        dimensions = self.default_dimensions
        model_name = self.model_name

        if isinstance(item, BaseModel):
            item = item.model_dump(by_alias=True)

        normalized_input: list[VolcEngineContent] = []

        if isinstance(item, Mapping) and ("input" in item or "media" in item):
            model_name = item.get("model", model_name)
            encoding_format = item.get("encoding_format", encoding_format)
            dimensions = item.get("dimensions", dimensions)
            raw_input = item.get("input", [])
            raw_media = item.get("media", [])
            normalized_input.extend(self._normalize_contents(self._coerce_to_sequence(raw_input)))
            normalized_input.extend(self._normalize_contents(self._coerce_to_sequence(raw_media)))
        elif isinstance(item, Mapping):
            normalized_input = self._normalize_contents([item])
        elif isinstance(item, str):
            normalized_input = self._normalize_contents([item])
        elif isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray, str)):
            normalized_input = self._normalize_contents(list(item))
        else:
            raise TypeError("不支持的 VolcEngine 输入类型")

        normalized_input = [content for content in normalized_input if content]

        payload_dict = {
            "model": model_name,
            "input": normalized_input,
        }

        if dimensions is not None:
            payload_dict["dimensions"] = dimensions
        if encoding_format is not None:
            payload_dict["encoding_format"] = encoding_format

        try:
            return VolcEngineEmbeddingRequest.model_validate(payload_dict)
        except ValidationError as exc:
            raise ValueError(f"VolcEngine 输入参数校验失败: {exc}") from exc

    def _normalize_contents(self, items: Iterable[Any]) -> list[VolcEngineContent]:
        normalized: list[VolcEngineContent] = []
        for element in items:
            if element is None:
                continue
            if isinstance(element, BaseModel):
                element = element.model_dump(by_alias=True)
            if isinstance(element, str):
                normalized.append(VOLC_ENGINE_CONTENT_ADAPTER.validate_python({"type": "text", "text": element}))
            else:
                try:
                    normalized.append(VOLC_ENGINE_CONTENT_ADAPTER.validate_python(element))
                except ValidationError as exc:
                    raise ValueError(f"无法解析的 VolcEngine input 元素: {exc}") from exc
        return normalized

    def _coerce_to_sequence(self, value: Any) -> list[Any]:
        if value is None:
            return []
        if isinstance(value, (str, bytes, bytearray)):
            return [value]
        if isinstance(value, Sequence):
            return list(value)
        return [value]

    def _request_multimodal_embedding(self, payload: VolcEngineEmbeddingRequest) -> tuple[list[float], int]:
        data = self._post(self.multimodal_endpoint, payload.model_dump(by_alias=True, exclude_none=True))
        embedding = self._extract_multimodal_embedding(data)
        usage_tokens = total_token_count_from_response(data)
        return embedding, usage_tokens

    def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = _model_request(
            self.session.post,
            url=endpoint,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=self.timeout,
        )
        try:
            _raise_model_exception_if_failed(response)
            return response.json()
        except ModelException:
            raise
        except Exception:
            raise ModelException("VolcEngine returned invalid embedding JSON", retryable=False) from None
        finally:
            response.close()

    def _extract_multimodal_embedding(self, data: dict[str, Any]) -> list[float]:
        container = data.get("data")
        if isinstance(container, list):
            if not container:
                raise ValueError("VolcEngine 多模态响应 data 为空列表")
            raw_embedding = container[0].get("embedding")
        elif isinstance(container, dict):
            raw_embedding = container.get("embedding")
        else:
            raise ValueError("VolcEngine 多模态响应格式异常")

        return self._decode_embedding(raw_embedding)

    def _decode_embedding(self, raw_embedding: Any) -> list[float]:
        if isinstance(raw_embedding, list):
            values = raw_embedding
        elif isinstance(raw_embedding, str):
            try:
                decoded = base64.b64decode(raw_embedding, validate=True)
                values = np.frombuffer(decoded, dtype="float32").tolist()
            except Exception:
                raise ModelException("Invalid VolcEngine embedding encoding", retryable=False) from None
        else:
            raise ModelException("Invalid VolcEngine embedding type", retryable=False)
        return _validated_embedding_vectors([values], 1)[0].tolist()


class GPUStackEmbed(OpenAIEmbed):
    _FACTORY_NAME = "GPUStack"

    def __init__(self, key, model_name, base_url):
        if not base_url:
            raise ValueError("url cannot be None")
        base_url = ensure_api_version(base_url)

        self.client = OpenAI(http_client=model_http.sdk_client(self._FACTORY_NAME), api_key=key, base_url=base_url)
        self.model_name = model_name


class PPIOEmbed(SILICONFLOWEmbed):
    _FACTORY_NAME = "PPIO"

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        super().__init__(key, model_name, append_path_segment(base_url or "https://api.ppinfra.com/v3/openai", "embeddings"))


class NovitaEmbed(SILICONFLOWEmbed):
    _FACTORY_NAME = "NovitaAI"

    def __init__(self, key: str, model_name: str, base_url: str | None = "https://api.novita.ai/v3/openai/embeddings") -> None:
        if not base_url:
            base_url = "https://api.novita.ai/v3/openai/embeddings"
        if urlsplit(base_url).path.rstrip("/").endswith(("/openai", "/v1")):
            base_url = append_path_segment(base_url, "embeddings")
        super().__init__(key, model_name, base_url)


class GiteeEmbed(SILICONFLOWEmbed):
    _FACTORY_NAME = "GiteeAI"

    def __init__(self, key, model_name, base_url="https://ai.gitee.com/v1/embeddings"):
        if not base_url:
            base_url = "https://ai.gitee.com/v1/embeddings"
        super().__init__(key, model_name, base_url)


class DeepInfraEmbed(OpenAIEmbed):
    _FACTORY_NAME = "DeepInfra"

    def __init__(self, key, model_name, base_url="https://api.deepinfra.com/v1/openai"):
        if not base_url:
            base_url = "https://api.deepinfra.com/v1/openai"
        super().__init__(key, model_name, base_url)


class Ai302Embed(Base):
    _FACTORY_NAME = "302.AI"

    def __init__(self, key, model_name, base_url="https://api.302.ai/v1/embeddings"):
        if not base_url:
            base_url = "https://api.302.ai/v1/embeddings"
        super().__init__(key, model_name, base_url)


class CometAPIEmbed(OpenAIEmbed):
    _FACTORY_NAME = "CometAPI"

    def __init__(self, key, model_name, base_url="https://api.cometapi.com/v1"):
        if not base_url:
            base_url = "https://api.cometapi.com/v1"
        super().__init__(key, model_name, base_url)


class DeerAPIEmbed(OpenAIEmbed):
    _FACTORY_NAME = "DeerAPI"

    def __init__(self, key, model_name, base_url="https://api.deerapi.com/v1"):
        if not base_url:
            base_url = "https://api.deerapi.com/v1"
        super().__init__(key, model_name, base_url)


class JiekouAIEmbed(OpenAIEmbed):
    _FACTORY_NAME = "Jiekou.AI"

    def __init__(self, key, model_name, base_url="https://api.jiekou.ai/openai/v1/embeddings"):
        if not base_url:
            base_url = "https://api.jiekou.ai/openai/v1/embeddings"
        super().__init__(key, model_name, base_url)


class RAGconEmbed(OpenAIEmbed):
    """
    RAGcon Embedding Provider - routes through LiteLLM proxy

    Default Base URL: https://connect.ragcon.ai/v1
    """

    _FACTORY_NAME = "RAGcon"

    def __init__(self, key, model_name="text-embedding-3-small", base_url=None):
        if not base_url:
            base_url = "https://connect.ragcon.com/v1"

        super().__init__(key, model_name, base_url)


class PerplexityEmbed(Base):
    _FACTORY_NAME = "Perplexity"

    def __init__(self, key, model_name="pplx-embed-v1-0.6b", base_url="https://api.perplexity.ai"):
        if not base_url:
            base_url = "https://api.perplexity.ai"
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self.api_key = key
        self.model_name = model_name
        self.headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    @staticmethod
    def _decode_base64_int8(b64_str: str) -> np.ndarray:
        raw = base64.b64decode(b64_str, validate=True)
        return np.frombuffer(raw, dtype=np.int8).astype(np.float32)

    def _is_contextualized(self):
        return "context" in self.model_name

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        batch_size = 512
        ress = []
        token_count = 0

        if self._is_contextualized():
            url = f"{self.base_url}/v1/contextualizedembeddings"
            for i in range(0, len(texts), batch_size):
                batch = texts[i : i + batch_size]
                payload = {
                    "model": self.model_name,
                    "input": [[chunk] for chunk in batch],
                    "encoding_format": "base64_int8",
                }
                response = _post_embedding(url, headers=self.headers, json=payload)
                try:
                    res = response.json()
                    for doc in _ordered_embedding_entries(res["data"], len(batch)):
                        for chunk_emb in _ordered_embedding_entries(doc["data"], 1):
                            ress.append(self._decode_base64_int8(chunk_emb["embedding"]))
                    token_count += res.get("usage", {}).get("total_tokens", 0)
                except Exception:
                    raise ModelException("Invalid embedding provider response") from None
                finally:
                    response.close()
        else:
            url = f"{self.base_url}/v1/embeddings"
            for i in range(0, len(texts), batch_size):
                batch = texts[i : i + batch_size]
                payload = {
                    "model": self.model_name,
                    "input": batch,
                    "encoding_format": "base64_int8",
                }
                response = _post_embedding(url, headers=self.headers, json=payload)
                try:
                    res = response.json()
                    for d in _ordered_embedding_entries(res["data"], len(batch)):
                        ress.append(self._decode_base64_int8(d["embedding"]))
                    token_count += res.get("usage", {}).get("total_tokens", 0)
                except Exception:
                    raise ModelException("Invalid embedding provider response") from None
                finally:
                    response.close()

        return _validated_embedding_vectors(ress, len(texts)), token_count

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        embds, cnt = self.encode([text])
        return np.array(embds[0]), cnt
