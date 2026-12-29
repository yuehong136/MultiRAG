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
import json
import logging
import os
import re
import threading
import time
from abc import ABC
from collections.abc import Iterable, Mapping
from http import HTTPStatus
from numbers import Real
from typing import Any
from urllib.parse import urlsplit

import httpx
import numpy as np
import requests
from huggingface_hub import snapshot_download

from api.utils.file_utils import get_home_cache_dir
from common import model_http, settings
from common.log_utils import log_exception
from common.token_utils import chat_tokens_from_response, cohere_meta_tokens, num_tokens_from_string, total_token_count_from_response, truncate
from common.url_utils import append_path_segment, ensure_api_version, strip_trailing_segment
from core.llm import greenpt_endpoint
from core.llm.dashscope_transport import native_http_api_url


def _valid_url(url: str | None, *, allow_bare_host: bool = False) -> str:
    endpoint = (url or "").strip()
    if not endpoint:
        raise ValueError("Rerank base_url must be a non-empty HTTP URL")
    if allow_bare_host and "://" not in endpoint:
        endpoint = f"http://{endpoint}"
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Rerank base_url must be a valid HTTP URL")
    return endpoint


def _post_json(url: str, *, allow_private: bool = False, headers: dict[str, str], json: dict[str, Any]) -> Any:
    response = model_http.post(_valid_url(url), allow_private=allow_private, headers=headers, json=json, timeout=30)
    try:
        response.raise_for_status()
        return response.json()
    finally:
        response.close()


def _field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


def _rank_from_results(results: Any, size: int, score_field: str = "relevance_score") -> np.ndarray:
    if not isinstance(results, (list, tuple)) or len(results) != size:
        raise ValueError("Rerank response must contain one result per input")
    rank = np.empty(size, dtype=float)
    seen: set[int] = set()
    for result in results:
        index = _field(result, "index")
        score = _field(result, score_field)
        if type(index) is not int or not 0 <= index < size or index in seen:
            raise ValueError("Rerank response contains an invalid or duplicate index")
        if isinstance(score, bool) or not isinstance(score, Real) or not np.isfinite(score):
            raise ValueError("Rerank response contains a missing or non-finite score")
        seen.add(index)
        rank[index] = score
    return rank


def _validate_cohere_response(response: httpx.Response) -> None:
    # The SDK coerces bool/string indices and scores into numbers. Validate the
    # wire response before that conversion erases malformed provider values.
    if response.is_success:
        response.read()
        documents = json.loads(response.request.content)["documents"]
        _rank_from_results(_field(response.json(), "results"), len(documents))


class Base(ABC):
    def __init__(self, key, model_name, **kwargs):
        """
        Abstract base class constructor.
        Parameters are not stored; initialization is left to subclasses.
        """
        pass

    def similarity(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        """Return one finite score per input on the hybrid blend's [0, 1] scale.

        Normalize once after the provider assembles every batch. Calibrated
        scores retain their absolute values and similarity-threshold semantics.
        Provider failures and cancellation propagate to the caller.
        """
        if not query or not texts:
            return np.zeros(len(texts), dtype=float), 0
        rank, token_count = self._compute_rank(query, texts)
        rank = np.asarray(rank, dtype=float)
        if rank.ndim != 1 or rank.shape[0] != len(texts):
            raise ValueError("Rerank response must contain one score per input in a one-dimensional array")
        return self._normalize_rank(rank), token_count

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        raise NotImplementedError("Please implement _compute_rank method!")

    @staticmethod
    def _normalize_rank(rank: np.ndarray) -> np.ndarray:
        """
        Normalize rank values to the range 0 to 1.
        Avoids division by zero if all ranks are identical.
        """
        if rank.size == 0:
            return rank
        if not np.all(np.isfinite(rank)):
            raise ValueError("Rerank response contains non-finite scores")
        min_rank, max_rank = float(np.min(rank)), float(np.max(rank))
        # Keep calibrated scores (including a lone score and legal zero) intact.
        if 0 <= min_rank <= max_rank <= 1:
            return rank
        span = max_rank - min_rank
        if span < 1e-3:
            return np.clip(rank, 0, 1)
        if not np.isfinite(span):
            # Finite opposite-sign extremes can overflow during subtraction.
            scale = max(abs(min_rank), abs(max_rank))
            scaled = rank / scale
            return (scaled - min_rank / scale) / (max_rank / scale - min_rank / scale)
        return (rank - min_rank) / span


class DefaultRerank(Base):
    _FACTORY_NAME = "BAAI"
    _model = None
    _model_lock = threading.Lock()

    def __init__(self, key, model_name, **kwargs):
        """
        If you have trouble downloading HuggingFace models, -_^ this might help!!

        For Linux:
        export HF_ENDPOINT=https://hf-mirror.com

        For Windows:
        Good luck
        ^_-

        """
        if not settings.LIGHTEN and not DefaultRerank._model:
            import torch
            from FlagEmbedding import FlagReranker

            with DefaultRerank._model_lock:
                if not DefaultRerank._model:
                    try:
                        DefaultRerank._model = FlagReranker(os.path.join(get_home_cache_dir(), re.sub(r"^[a-zA-Z0-9]+/", "", model_name)), use_fp16=torch.cuda.is_available())
                    except Exception:
                        model_dir = snapshot_download(repo_id=model_name, local_dir=os.path.join(get_home_cache_dir(), re.sub(r"^[a-zA-Z0-9]+/", "", model_name)))
                        DefaultRerank._model = FlagReranker(model_dir, use_fp16=torch.cuda.is_available())
        self._model = DefaultRerank._model
        self._dynamic_batch_size = 8
        self._min_batch_size = 1

    def torch_empty_cache(self):
        try:
            import torch

            torch.cuda.empty_cache()
        except Exception as e:
            log_exception(e)

    def _process_batch(self, pairs, max_batch_size=None):
        """template method for subclass call"""
        old_dynamic_batch_size = self._dynamic_batch_size
        if max_batch_size is not None:
            self._dynamic_batch_size = max_batch_size
        res = np.zeros(len(pairs), dtype=float)
        i = 0
        while i < len(pairs):
            cur_i = i
            current_batch = self._dynamic_batch_size
            max_retries = 5
            retry_count = 0
            while retry_count < max_retries:
                try:
                    # call subclass implemented batch processing calculation
                    batch_scores = self._compute_batch_scores(pairs[i : i + current_batch])
                    res[i : i + current_batch] = batch_scores
                    i += current_batch
                    self._dynamic_batch_size = min(self._dynamic_batch_size * 2, 8)
                    break
                except RuntimeError as e:
                    if "CUDA out of memory" in str(e) and current_batch > self._min_batch_size:
                        current_batch = max(current_batch // 2, self._min_batch_size)
                        self.torch_empty_cache()
                        i = cur_i  # reset i to the start of the current batch
                        retry_count += 1
                    else:
                        raise
            if retry_count >= max_retries:
                raise RuntimeError("max retry times, still cannot process batch, please check your GPU memory")

        self.torch_empty_cache()
        self._dynamic_batch_size = old_dynamic_batch_size
        return np.array(res)

    def _compute_batch_scores(self, batch_pairs, max_length=None):
        if max_length is None:
            scores = self._model.compute_score(batch_pairs, normalize=True)
        else:
            scores = self._model.compute_score(batch_pairs, max_length=max_length, normalize=True)
        if not isinstance(scores, Iterable):
            scores = [scores]
        return scores

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        pairs = [(query, truncate(t, 2048)) for t in texts]
        token_count = 0
        for _, t in pairs:
            token_count += num_tokens_from_string(t)
        batch_size = 4096
        res = self._process_batch(pairs, max_batch_size=batch_size)
        return np.array(res), token_count


class JinaRerank(Base):
    _FACTORY_NAME = "Jina"

    def __init__(self, key: str, model_name: str | None = "jina-reranker-v2-base-multilingual", base_url: str | None = "https://api.jina.ai/v1/rerank") -> None:
        self.base_url = _valid_url(base_url or "https://api.jina.ai/v1/rerank")
        self.headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        self.model_name = model_name

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        texts = [truncate(t, 8196) for t in texts]
        data = {"model": self.model_name, "query": query, "documents": texts, "top_n": len(texts)}
        res = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), headers=self.headers, json=data)
        rank = _rank_from_results(_field(res, "results"), len(texts), "relevance_score")
        return rank, total_token_count_from_response(res)


class GreenPTRerank(JinaRerank):
    _FACTORY_NAME = "GreenPT"

    def __init__(self, key: str, model_name: str = "green-rerank", base_url: str | None = None) -> None:
        root = strip_trailing_segment(base_url, "rerank")
        super().__init__(key, model_name, append_path_segment(greenpt_endpoint(root), "rerank"))


class YoudaoRerank(DefaultRerank):
    _FACTORY_NAME = "Youdao"
    _model = None
    _model_lock = threading.Lock()

    def __init__(self, key=None, model_name="maidalun1020/bce-reranker-base_v1", **kwargs):
        if not settings.LIGHTEN and not YoudaoRerank._model:
            from BCEmbedding import RerankerModel

            with YoudaoRerank._model_lock:
                if not YoudaoRerank._model:
                    try:
                        YoudaoRerank._model = RerankerModel(model_name_or_path=os.path.join(get_home_cache_dir(), re.sub(r"^[a-zA-Z0-9]+/", "", model_name)))
                    except Exception:
                        YoudaoRerank._model = RerankerModel(model_name_or_path=model_name.replace("maidalun1020", "InfiniFlow"))

        self._model = YoudaoRerank._model
        self._dynamic_batch_size = 8
        self._min_batch_size = 1

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        pairs = [(query, truncate(t, self._model.max_length)) for t in texts]
        token_count = 0
        for _, t in pairs:
            token_count += num_tokens_from_string(t)
        batch_size = 8
        res = self._process_batch(pairs, max_batch_size=batch_size)
        return np.array(res), token_count


class XInferenceRerank(Base):
    _FACTORY_NAME = "Xinference"

    def __init__(self, key="x", model_name="", base_url=""):
        self.model_name = model_name
        # 用户可能把完整端点填进来（.../rerank，甚至不带 /v1），先摘端点段再补版本段
        self.base_url = append_path_segment(ensure_api_version(strip_trailing_segment(base_url, "rerank")), "rerank")
        self.headers = {"Content-Type": "application/json", "accept": "application/json"}
        if key and key != "x":
            self.headers["Authorization"] = f"Bearer {key}"

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        pairs = [(query, truncate(t, 4096)) for t in texts]
        token_count = 0
        for _, t in pairs:
            token_count += num_tokens_from_string(t)
        data = {"model": self.model_name, "query": query, "return_documents": "true", "return_len": "true", "documents": texts}
        res = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), headers=self.headers, json=data)
        rank = _rank_from_results(_field(res, "results"), len(texts), "relevance_score")
        return rank, token_count


class LocalAIRerank(Base):
    _FACTORY_NAME = "LocalAI"

    def __init__(self, key, model_name, base_url):
        self.base_url = append_path_segment(base_url, "rerank")
        self.headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        self.model_name = model_name.split("___")[0]

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        # noway to config Ragflow , use fix setting
        texts = [truncate(t, 500) for t in texts]
        data = {
            "model": self.model_name,
            "query": query,
            "documents": texts,
            "top_n": len(texts),
        }
        token_count = 0
        for t in texts:
            token_count += num_tokens_from_string(t)
        res = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), headers=self.headers, json=data)
        rank = _rank_from_results(_field(res, "results"), len(texts), "relevance_score")

        return rank, token_count


class NvidiaRerank(Base):
    _FACTORY_NAME = "NVIDIA"

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        self.model_name = model_name
        root = (base_url or "https://integrate.api.nvidia.com/v1").rstrip("/")
        if root in {"https://integrate.api.nvidia.com/v1", "https://integrate.api.nvidia.com", "https://ai.api.nvidia.com/v1/retrieval/nvidia"}:
            root = "https://ai.api.nvidia.com/v1/retrieval/nvidia"
            if model_name in {"nvidia/llama-3.2-nv-rerankqa-1b-v1", "nvidia/llama-3.2-nv-rerankqa-1b-v2", "nvidia/llama-3.2-nemoretriever-500m-rerank-v2"}:
                root = append_path_segment(root, model_name.split("/", 1)[1].replace(".", "_"))
            elif model_name == "nvidia/rerank-qa-mistral-4b":
                self.model_name = "nv-rerank-qa-mistral-4b:1"
            self.base_url = append_path_segment(root, "reranking")
        else:
            self.base_url = root if urlsplit(root).path.endswith(("/ranking", "/reranking")) else append_path_segment(ensure_api_version(root), "ranking")

        self.headers = {
            "accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        token_count = num_tokens_from_string(query) + sum([num_tokens_from_string(t) for t in texts])
        data = {
            "model": self.model_name,
            "query": {"text": query},
            "passages": [{"text": text} for text in texts],
            "truncate": "END",
            "top_n": len(texts),
        }
        res = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), headers=self.headers, json=data)
        rank = _rank_from_results(_field(res, "rankings"), len(texts), "logit")
        return rank, token_count


class LmStudioRerank(Base):
    _FACTORY_NAME = "LM-Studio"

    def __init__(self, key, model_name, base_url, **kwargs):
        pass

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        raise NotImplementedError("The LmStudioRerank has not been implemented")


class OpenAI_APIRerank(Base):
    _FACTORY_NAME = "OpenAI-API-Compatible"

    def __init__(self, key, model_name, base_url):
        self.base_url = append_path_segment(base_url, "rerank")
        self.headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        self.model_name = model_name.split("___")[0]

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        # noway to config MultiRAG , use fix setting
        texts = [truncate(t, 500) for t in texts]
        data = {
            "model": self.model_name,
            "query": query,
            "documents": texts,
            "top_n": len(texts),
        }
        token_count = 0
        for t in texts:
            token_count += num_tokens_from_string(t)
        res = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), headers=self.headers, json=data)
        rank = _rank_from_results(_field(res, "results"), len(texts), "relevance_score")

        return rank, token_count


class NewAPIRerank(OpenAI_APIRerank):
    _FACTORY_NAME = "New API"

    def __init__(self, key: str, model_name: str, base_url: str) -> None:
        from core.llm import new_api

        token, base = new_api.connection(key, base_url, rerank=True)
        super().__init__(token, new_api.wire_name(model_name), base)

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        docs = [truncate(text, 500) for text in texts]
        payload = {"model": self.model_name, "query": query, "documents": docs, "top_n": len(docs)}
        with httpx.Client(timeout=30, follow_redirects=False, trust_env=False, transport=model_http.ModelTransport(allow_private=True)) as client:
            response = client.post(self.base_url, headers=self.headers, json=payload)
            if response.status_code != 200:
                raise ValueError("New API rerank request failed")
            data = response.json()
            if not isinstance(data, dict) or data.get("error") is not None:
                raise ValueError("Invalid New API rerank response")
        return _rank_from_results(data.get("results"), len(docs)), sum(num_tokens_from_string(text) for text in docs)


class FuturMixRerank(OpenAI_APIRerank):
    _FACTORY_NAME = "FuturMix"

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        super().__init__(key, model_name, base_url or "https://futurmix.ai/v1")


class CoHereRerank(Base):
    _FACTORY_NAME = "Cohere"

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        from cohere import Client

        # Only pass base_url if it's a non-empty string, otherwise use default Cohere API endpoint
        client_kwargs = {
            "api_key": key,
            "timeout": 30.0,
            "httpx_client": httpx.Client(
                timeout=30.0,
                follow_redirects=False,
                trust_env=False,
                transport=model_http.ModelTransport(allow_private=model_http.local_driver(self._FACTORY_NAME)),
                event_hooks={"response": [_validate_cohere_response]},
            ),
        }
        if base_url and base_url.strip():
            client_kwargs["base_url"] = base_url
        self.client = Client(**client_kwargs)
        self.model_name = model_name.split("___")[0]

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        res = self.client.rerank(
            model=self.model_name,
            query=query,
            documents=texts,
            top_n=len(texts),
            return_documents=False,
        )
        rank = _rank_from_results(res.results, len(texts))
        token_count = cohere_meta_tokens(res)
        if token_count is None:
            token_count = num_tokens_from_string(query) + sum(num_tokens_from_string(t) for t in texts)
        return rank, token_count


class VLLMRerank(CoHereRerank):
    _FACTORY_NAME = "VLLM"


class BedrockRerank(Base):
    """Bedrock Agent Runtime returns scores indexed within each request."""

    _FACTORY_NAME = "Bedrock"
    _MAX_DOC_CHARS = 32000
    _MAX_SOURCES = 1000

    def __init__(self, key: str, model_name: str, **kwargs: Any) -> None:
        from contextlib import closing

        import boto3

        try:
            credentials = json.loads(key)
        except (TypeError, ValueError):
            raise ValueError("Invalid Bedrock credentials") from None
        if not isinstance(credentials, dict) or not credentials.get("auth_mode"):
            raise ValueError("Bedrock auth_mode must be provided in the key")
        mode = credentials["auth_mode"]
        region = credentials.get("bedrock_region") or "us-east-1"
        if not isinstance(region, str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", region):
            raise ValueError("Invalid Bedrock region")
        self.bedrock_region = region
        self.model_name = model_name.removeprefix("bedrock/")
        if not self.model_name:
            raise ValueError("Missing Bedrock model name")
        partition = "aws-cn" if region.startswith("cn-") else "aws-us-gov" if region.startswith("us-gov-") else "aws"
        self.model_arn = f"arn:{partition}:bedrock:{region}::foundation-model/{self.model_name}"
        self.doc_max_tokens = 2048 if self.model_name.startswith("cohere.") else 8192

        options: dict[str, str] = {"region_name": region}
        if mode == "access_key_secret":
            if not all(isinstance(credentials.get(name), str) and credentials[name].strip() for name in ("bedrock_ak", "bedrock_sk")):
                raise ValueError("Bedrock access_key_secret requires bedrock_ak and bedrock_sk")
            options.update(aws_access_key_id=credentials["bedrock_ak"], aws_secret_access_key=credentials["bedrock_sk"])
            if credentials.get("bedrock_session_token"):
                options["aws_session_token"] = credentials["bedrock_session_token"]
        elif mode == "iam_role":
            arn = credentials.get("aws_role_arn")
            if not isinstance(arn, str) or not arn.strip():
                raise ValueError("Bedrock iam_role requires aws_role_arn")
            with closing(boto3.client("sts", region_name=region)) as sts:
                session = sts.assume_role(RoleArn=arn, RoleSessionName="BedrockSession")["Credentials"]
            options.update(aws_access_key_id=session["AccessKeyId"], aws_secret_access_key=session["SecretAccessKey"], aws_session_token=session["SessionToken"])
        elif mode not in ("assume_role", "default"):
            raise ValueError("Unsupported Bedrock auth_mode")
        self.client = boto3.client(service_name="bedrock-agent-runtime", **options)

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        started = time.perf_counter()
        query = query[: self._MAX_DOC_CHARS]
        tokens = num_tokens_from_string(query)
        rank = np.empty(len(texts), dtype=float)
        for offset in range(0, len(texts), self._MAX_SOURCES):
            batch = [truncate(t, self.doc_max_tokens)[: self._MAX_DOC_CHARS] for t in texts[offset : offset + self._MAX_SOURCES]]
            tokens += sum(num_tokens_from_string(t) for t in batch)
            request: dict[str, Any] = {
                "queries": [{"type": "TEXT", "textQuery": {"text": query}}],
                "sources": [{"type": "INLINE", "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": t}}} for t in batch],
                "rerankingConfiguration": {
                    "type": "BEDROCK_RERANKING_MODEL",
                    "bedrockRerankingConfiguration": {"numberOfResults": len(batch), "modelConfiguration": {"modelArn": self.model_arn}},
                },
            }
            results: list[Any] = []
            cursors: set[str] = set()
            while True:
                response = self.client.rerank(**request)
                page = _field(response, "results")
                if not isinstance(page, list) or not page or len(results) + len(page) > len(batch):
                    raise ValueError("Invalid Bedrock rerank results")
                results.extend(page)
                cursor = _field(response, "nextToken")
                if not cursor:
                    break
                if not isinstance(cursor, str) or cursor in cursors or len(results) == len(batch):
                    raise ValueError("Invalid Bedrock rerank pagination")
                cursors.add(cursor)
                request["nextToken"] = cursor
            rank[offset : offset + len(batch)] = _rank_from_results(results, len(batch), "relevanceScore")
        logging.info("Bedrock rerank finished region=%s sources=%d tokens=%d elapsed=%.3fs", self.bedrock_region, len(texts), tokens, time.perf_counter() - started)
        return rank, tokens


class TogetherAIRerank(Base):
    _FACTORY_NAME = "TogetherAI"

    def __init__(self, key, model_name, base_url, **kwargs):
        pass

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        raise NotImplementedError("The api has not been implemented")


class SILICONFLOWRerank(Base):
    _FACTORY_NAME = "SILICONFLOW"

    def __init__(self, key, model_name, base_url="https://api.siliconflow.cn/v1/rerank"):
        normalized_base_url = (base_url or "").strip()
        if not normalized_base_url:
            normalized_base_url = "https://api.siliconflow.cn/v1/rerank"
        normalized_base_url = append_path_segment(normalized_base_url, "rerank")
        self.model_name = model_name
        self.base_url = normalized_base_url
        self.headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "authorization": f"Bearer {key}",
        }

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        payload = {
            "model": self.model_name,
            "query": query,
            "documents": texts,
            "top_n": len(texts),
            "return_documents": False,
            "max_chunks_per_doc": 1024,
            "overlap_tokens": 80,
        }
        response = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), json=payload, headers=self.headers)
        rank = _rank_from_results(_field(response, "results"), len(texts), "relevance_score")
        return (
            rank,
            total_token_count_from_response(response),
        )


class HuaweiCloudRerank(Base):
    _FACTORY_NAME = "HuaweiCloud"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        root = (base_url or "https://api.modelarts-maas.com").rstrip("/").removesuffix("/rerank")
        self.base_url = append_path_segment(ensure_api_version(root), "rerank")
        self.model_name = model_name
        self.headers = {"Authorization": "Bearer " + key.strip().removeprefix("Bearer ").strip()}

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        result = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), json={"model": self.model_name, "query": query, "documents": texts}, headers=self.headers)
        if _field(result, "error") or _field(result, "code") not in (None, 0, "0"):
            raise ValueError("Rerank provider returned an error")
        rank = _rank_from_results(_field(result, "results"), len(texts))
        return rank, int(chat_tokens_from_response(result))


class VoyageRerank(Base):
    _FACTORY_NAME = "Voyage AI"

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        import voyageai

        self.client = voyageai.Client(api_key=key, timeout=30.0)
        self.model_name = model_name

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        res = self.client.rerank(query=query, documents=texts, model=self.model_name, top_k=len(texts))
        rank = _rank_from_results(res.results, len(texts))
        return rank, res.total_tokens


class QWenRerank(Base):
    _FACTORY_NAME = "Tongyi-Qianwen"

    def __init__(self, key: str, model_name: str | None = "gte-rerank-v2", base_url: str | None = None, **kwargs: Any) -> None:
        self.api_key = key
        self._dashscope_http_api_url = native_http_api_url(base_url)
        self.model_name = model_name or "gte-rerank-v2"
        self.request_timeout = 30.0

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        import dashscope

        # qwen3-rerank does not support return_documents parameter
        if self.model_name.startswith("qwen3-rerank"):
            resp = dashscope.TextReRank.call(
                api_key=self.api_key, model=self.model_name, query=query, documents=texts, top_n=len(texts), request_timeout=self.request_timeout, base_address=self._dashscope_http_api_url
            )
        else:
            resp = dashscope.TextReRank.call(
                api_key=self.api_key,
                model=self.model_name,
                query=query,
                documents=texts,
                top_n=len(texts),
                return_documents=False,
                request_timeout=self.request_timeout,
                base_address=self._dashscope_http_api_url,
            )

        status = _field(resp, "status_code")
        if status == HTTPStatus.OK:
            rank = _rank_from_results(_field(_field(resp, "output"), "results"), len(texts))
            return rank, total_token_count_from_response(resp)
        detail = next((value for field in ("text", "message", "code") if isinstance(value := _field(resp, field), str) and value), "Provider request failed")
        if self.api_key:
            detail = detail.replace(self.api_key, "[redacted]")
        raise ValueError(f"Error calling QWenRerank model {self.model_name}: {status} - {detail[:512]}")


class HuggingfaceRerank(Base):
    _FACTORY_NAME = "HuggingFace"

    @staticmethod
    def post(query: str, texts: list[str], url: str = "127.0.0.1", *, key: str = "") -> np.ndarray:
        if not query or not texts:
            return np.zeros(len(texts), dtype=float)
        endpoint = append_path_segment(_valid_url(url, allow_bare_host=True), "rerank")
        from core.llm.model_meta import huggingface_inference_headers

        headers = huggingface_inference_headers(key, endpoint)
        batches = []
        for i in range(0, len(texts), 8):
            batch = texts[i : i + 8]
            response = model_http.post(
                endpoint,
                allow_private=model_http.local_driver("HuggingFace", url),
                headers=headers,
                json={"query": query, "texts": batch, "raw_scores": False, "truncate": True},
                timeout=30,
                allow_redirects=False,
            )
            try:
                status = response.status_code
                if type(status) not in (int, HTTPStatus) or not 100 <= status < 600:
                    raise ValueError("HuggingFace rerank request failed")
                if status != HTTPStatus.OK:
                    raise ValueError(f"HuggingFace rerank request failed (HTTP {int(status)})")
                results = response.json()
            finally:
                response.close()
            batches.append(_rank_from_results(results, len(batch), "score"))
        return np.concatenate(batches)

    def __init__(self, key: str | None, model_name: str = "BAAI/bge-reranker-v2-m3", base_url: str = "http://127.0.0.1") -> None:
        self.key = key or ""
        self.model_name = model_name.split("___")[0]
        self.base_url = base_url

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        token_count = 0
        for t in texts:
            token_count += num_tokens_from_string(t)
        return HuggingfaceRerank.post(query, texts, self.base_url, key=self.key), token_count


class GPUStackRerank(Base):
    _FACTORY_NAME = "GPUStack"

    def __init__(self, key: str, model_name: str, base_url: str | None) -> None:
        if not base_url:
            raise ValueError("url cannot be None")

        self.model_name = model_name
        self.base_url = append_path_segment(ensure_api_version(strip_trailing_segment(_valid_url(base_url), "rerank")), "rerank")
        self.headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "authorization": f"Bearer {key}",
        }

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        payload = {
            "model": self.model_name,
            "query": query,
            "documents": texts,
            "top_n": len(texts),
        }

        try:
            response_json = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), json=payload, headers=self.headers)
        except requests.exceptions.RequestException as exc:
            raise ValueError(f"Error calling GPUStackRerank model {self.model_name}: {exc}") from exc
        rank = _rank_from_results(_field(response_json, "results"), len(texts))
        return rank, sum(num_tokens_from_string(t) for t in texts)


class PPIORerank(JinaRerank):
    _FACTORY_NAME = "PPIO"

    def __init__(self, key: str, model_name: str, base_url: str | None = None) -> None:
        super().__init__(key, model_name, append_path_segment(base_url or "https://api.ppinfra.com/v3/openai", "rerank"))


class NovitaRerank(JinaRerank):
    _FACTORY_NAME = "NovitaAI"

    def __init__(self, key: str, model_name: str, base_url: str | None = "https://api.novita.ai/v3/openai/rerank") -> None:
        if not base_url:
            base_url = "https://api.novita.ai/v3/openai/rerank"
        if urlsplit(base_url).path.rstrip("/").endswith(("/openai", "/v1")):
            base_url = append_path_segment(base_url, "rerank")
        super().__init__(key, model_name, base_url)


class GiteeRerank(JinaRerank):
    _FACTORY_NAME = "GiteeAI"

    def __init__(self, key, model_name, base_url="https://ai.gitee.com/v1/rerank"):
        if not base_url:
            base_url = "https://ai.gitee.com/v1/rerank"
        super().__init__(key, model_name, base_url)


class Ai302Rerank(JinaRerank):
    _FACTORY_NAME = "302.AI"

    def __init__(self, key: str, model_name: str, base_url: str | None = "https://api.302.ai/v1/rerank") -> None:
        super().__init__(key, model_name, base_url or "https://api.302.ai/v1/rerank")

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        texts = [truncate(t, 500) for t in texts]
        data = {"model": self.model_name, "query": query, "documents": texts, "top_n": len(texts)}
        response = _post_json(self.base_url, allow_private=model_http.local_driver(self._FACTORY_NAME), headers=self.headers, json=data)
        return _rank_from_results(_field(response, "results"), len(texts)), total_token_count_from_response(response)


class JiekouAIRerank(JinaRerank):
    _FACTORY_NAME = "Jiekou.AI"

    def __init__(self, key, model_name, base_url="https://api.jiekou.ai/openai/v1/rerank"):
        if not base_url:
            base_url = "https://api.jiekou.ai/openai/v1/rerank"
        super().__init__(key, model_name, base_url)


class RAGconRerank(Base):
    """
    RAGcon Rerank Provider - routes through LiteLLM proxy

    Assumes LiteLLM proxy supports /rerank endpoint.
    Default Base URL: https://connect.ragcon.ai/v1
    """

    _FACTORY_NAME = "RAGcon"

    def __init__(self, key, model_name, base_url=None, **kwargs):
        if not base_url:
            base_url = "https://connect.ragcon.com/v1"

        self._api_key = key
        self._base_url = base_url

        self.headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        self.model_name = model_name

    def _compute_rank(self, query: str, texts: list[str]) -> tuple[np.ndarray, int]:
        # noway to config Ragflow , use fix setting
        texts = [truncate(t, 500) for t in texts]
        data = {
            "model": self.model_name,
            "query": query,
            "documents": texts,
            "top_n": len(texts),
        }
        token_count = 0
        for t in texts:
            token_count += num_tokens_from_string(t)
        res = _post_json(append_path_segment(self._base_url, "rerank"), headers=self.headers, json=data)
        rank = _rank_from_results(_field(res, "results"), len(texts), "relevance_score")

        return rank, token_count
