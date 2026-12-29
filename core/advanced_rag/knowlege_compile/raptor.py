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
import logging
import re
from collections.abc import Callable
from itertools import pairwise
from typing import Any

import numpy as np

from api.db.services.task_service import has_canceled
from common.connection_utils import timeout
from common.exceptions import TaskCanceledException
from common.misc_utils import thread_pool_exec
from common.raptor_config import DEFAULT_RAPTOR_PROMPT, TreeRaptorSettings
from common.token_utils import num_tokens_from_string, truncate
from core.advanced_rag.knowlege_compile._common import bounded_map, knowledge_compile_gen_conf
from core.graphrag.utils import (
    chat_limiter,
    get_embed_cache,
    get_llm_cache,
    set_embed_cache,
    set_llm_cache,
)


class RecursiveAbstractiveProcessing4TreeOrganizedRetrieval:
    """Build contiguous source trees and bottom-up summary layers."""

    def __init__(
        self,
        llm_model: Any,
        embd_model: Any,
        prompt: str = DEFAULT_RAPTOR_PROMPT,
        max_token: int = 512,
        *,
        clustering_threshold: float | int = 0.3,
        clustering_ratio: float | int = 0.5,
        small_layer_collapse: int = 8,
        max_errors: int = 3,
    ) -> None:
        self._settings = TreeRaptorSettings(prompt=prompt, max_token=max_token, clustering_threshold=clustering_threshold, clustering_ratio=clustering_ratio, max_errors=max_errors)
        self._small_layer_collapse = small_layer_collapse
        self._llm_model = llm_model
        self._embd_model = embd_model
        self._error_count = 0

    def _check_task_canceled(self, task_id: str, message: str = "") -> None:
        """Raise if the current document task was canceled."""
        if task_id and has_canceled(task_id):
            log_msg = f"Task {task_id} cancelled during RAPTOR {message}."
            logging.info(log_msg)
            raise TaskCanceledException(f"Task {task_id} was cancelled")

    @timeout(60 * 20)
    async def _chat(self, system: str, history: list[dict[str, str]], gen_conf: dict[str, Any]) -> str:
        """Call the configured LLM with caching and short retries."""
        cache_system = f"{system}\nRAPTOR:watershed"
        cached = await thread_pool_exec(get_llm_cache, self._llm_model.llm_name, cache_system, history, gen_conf)
        if cached:
            return cached

        last_exc = None
        for attempt in range(3):
            try:
                response = await self._llm_model.async_chat(system, history, gen_conf)
                response = re.sub(r"^.*</think(?::6124c78e)?>", "", response, flags=re.DOTALL)
                if "**ERROR**" in response or not response.strip():
                    raise RuntimeError("RAPTOR model returned no usable summary")
                await thread_pool_exec(set_llm_cache, self._llm_model.llm_name, cache_system, response, history, gen_conf)
                return response
            except TaskCanceledException:
                raise
            except Exception as exc:
                last_exc = exc
                logging.warning("RAPTOR LLM call failed on attempt %d/3 (%s)", attempt + 1, type(exc).__name__)
                if attempt < 2:
                    await asyncio.sleep(1 + attempt)

        raise last_exc if last_exc else Exception("LLM chat failed without exception")

    @timeout(20)
    async def _embedding_encode(self, txt: str) -> np.ndarray:
        """Encode text with the configured embedding model and cache result."""
        response = await thread_pool_exec(get_embed_cache, self._embd_model.llm_name, txt)
        if response is not None:
            return response
        embds, _ = await thread_pool_exec(self._embd_model.encode, [txt])
        if len(embds) < 1 or len(embds[0]) < 1:
            raise Exception("Embedding error: empty embeddings returned")
        embds = embds[0]
        await thread_pool_exec(set_embed_cache, self._embd_model.llm_name, txt, embds)
        return embds

    async def _summarize_texts(self, texts: list[str], callback: Callable[..., Any] | None = None, task_id: str = "") -> tuple[str, np.ndarray] | None:
        """Summarize a cluster and return text plus embedding when successful."""
        self._check_task_canceled(task_id, "summarization")

        window = getattr(self._llm_model, "max_length", 0) or 8192
        target = self._settings.max_token
        system = f"Write a title on the first line, then summarize in the source language in at most {target} tokens."
        prompt = self._settings.prompt
        available = window - target - num_tokens_from_string(system + prompt.replace("{cluster_content}", "")) - 2 * len(texts)
        if not texts or available < len(texts):
            raise ValueError("RAPTOR model context too small for summary")
        cluster_content = "\n".join(truncate(t, available // len(texts)) for t in texts)
        content = prompt.replace("{cluster_content}", cluster_content) if "{cluster_content}" in prompt else f"{prompt}\n{cluster_content}"
        try:
            async with chat_limiter:
                self._check_task_canceled(task_id, "before LLM call")
                cnt = await self._chat(system, [{"role": "user", "content": content}], knowledge_compile_gen_conf(self._llm_model))
                cnt = re.sub(
                    r"(······\n由于长度的原因，回答被截断了，要继续吗？|For the content length reason, it stopped, continue\?)",
                    "",
                    cnt,
                )
                if not cnt.strip():
                    raise RuntimeError("RAPTOR summary is empty")
                cnt = cnt.strip()

                self._check_task_canceled(task_id, "before embedding")

                embds = await self._embedding_encode(cnt)
                return cnt, embds
        except TaskCanceledException:
            raise
        except Exception as exc:
            self._error_count += 1
            warn_msg = f"[RAPTOR] Skip cluster ({len(texts)} chunks) due to error: {exc}"
            logging.warning(warn_msg)
            if callback:
                callback(msg=warn_msg)
            if self._error_count >= self._settings.max_errors:
                raise RuntimeError(f"RAPTOR aborted after {self._error_count} errors. Last error: {exc}") from exc
            return None

    def _watershed(self, embeddings: np.ndarray) -> list[tuple[int, int]]:
        """Select strictly weaker adjacent links. Equal links stay together."""
        if embeddings.ndim != 2 or not embeddings.shape[1] or not np.isfinite(embeddings).all():
            raise ValueError("Invalid tree source vectors")
        n = len(embeddings)
        if n < 3:
            return [(0, n)] if n else []
        # Scale before normalization to avoid overflow for large finite values.
        vectors = np.asarray(embeddings, dtype=np.float64)
        scale = np.max(np.abs(vectors), axis=1, keepdims=True)
        scaled = vectors / np.where(scale == 0, 1, scale)
        norms = np.linalg.norm(scaled, axis=1, keepdims=True)
        normalized = scaled / np.where(norms == 0, 1, norms)
        links = np.einsum("ij,ij->i", normalized[:-1], normalized[1:])
        percentile = min(99, max(1, round(self._settings.clustering_threshold * 100)))
        threshold = np.percentile(links, percentile)
        cap = max(1, round(n * self._settings.clustering_ratio))
        if np.count_nonzero(links < threshold) >= cap:
            threshold = np.partition(links, cap - 1)[cap - 1]
        cuts = [0, *(int(i) + 1 for i in np.flatnonzero(links < threshold)), n]
        return list(pairwise(cuts))

    def clustering(self, embeddings: np.ndarray, task_id: str = "") -> tuple[int, list[int]]:
        self._check_task_canceled(task_id, "clustering")
        groups = self._watershed(embeddings)
        return len(groups), [index for index, (left, right) in enumerate(groups) for _ in range(left, right)]

    async def _build_watershed_tree(self, chunks: list[tuple[Any, ...]], task_id: str, callback: Callable[..., Any] | None) -> dict[str, Any]:
        """Summarize source spans in parallel, preserving document order and provenance."""
        vectors = np.asarray([chunk[1] for chunk in chunks], dtype=np.float64)
        root: dict[str, Any] = {"children": [], "source_chunk_ids": list(dict.fromkeys(cid for chunk in chunks for cid in chunk[2]))}
        # Two direct leaves must remain independently addressable by source ID.
        spans = [(0, 1), (1, 2)] if len(chunks) == 2 else self._watershed(vectors)
        pending = [(lo, hi, root) for lo, hi in spans]

        async def summarize(span: tuple[int, int, dict[str, Any]]) -> dict[str, Any]:
            lo, hi, _ = span
            result = await self._summarize_texts([c[0] for c in chunks[lo:hi]], callback, task_id)
            if not result:
                raise RuntimeError("Tree summary unavailable")
            text = result[0].strip()
            ids = list(dict.fromkeys(cid for chunk in chunks[lo:hi] for cid in chunk[2]))
            return {"title": text.splitlines()[0], "description": text, "source_chunk_ids": ids}

        while pending:
            self._check_task_canceled(task_id, "tree compilation")
            nodes = await bounded_map(pending, 4, summarize)
            following = []
            for (lo, hi, parent), node in zip(pending, nodes, strict=True):
                parent.setdefault("children", []).append(node)
                if hi - lo < 3:
                    continue
                groups = self._watershed(vectors[lo:hi])
                if len(groups) > 1:
                    following.extend((lo + left, lo + right, node) for left, right in groups if right - left > 1)
            pending = following
        result = await self._summarize_texts([child["description"] for child in root["children"]], callback, task_id)
        if not result:
            raise RuntimeError("Tree root summary unavailable")
        root.update(title=result[0].strip().splitlines()[0], description=result[0].strip())
        return root

    async def __call__(
        self,
        chunks: list[tuple[Any, ...]],
        *,
        callback: Callable[..., Any] | None = None,
        task_id: str = "",
        is_tree: bool = False,
    ) -> tuple[list[tuple[Any, ...]], list[tuple[int, int]]] | dict[str, Any] | None:
        """Return independent rows and layer boundaries, or a source hierarchy."""
        if not chunks:
            return None if is_tree else ([], [])
        self._check_task_canceled(task_id, "source validation")
        vectors = np.asarray([row[1] for row in chunks], dtype=np.float64)
        if vectors.ndim != 2 or not vectors.shape[1] or not np.isfinite(vectors).all():
            raise ValueError("Invalid tree source vectors")
        if len(chunks) == 1:
            return None if is_tree else ([], [])
        with_sources = is_tree or any(len(c) > 2 for c in chunks)
        rows: list[tuple[Any, ...]] = []
        for row in chunks:
            if not row[0]:
                raise ValueError("Empty RAPTOR source text")
            ids = row[2] if len(row) > 2 else []
            sources = [s for s in (ids if isinstance(ids, (list, tuple)) else [ids]) if s]
            rows.append((row[0], row[1], sources, "") if with_sources else (row[0], row[1]))
        if is_tree:
            return await self._build_watershed_tree(rows, task_id, callback)

        async def summarize(group: list[int]) -> tuple[Any, ...]:
            result = await self._summarize_texts([rows[i][0] for i in group], callback, task_id)
            if not result:
                raise RuntimeError("RAPTOR tree is incomplete after summary failures")
            text, vector = result
            if not with_sources:
                return result
            ids = list(dict.fromkeys(src for i in group for src in rows[i][2]))
            return text, vector, ids, text.splitlines()[0]

        start, end = 0, len(rows)
        layers = [(start, end)]
        while end - start > 1:
            self._check_task_canceled(task_id, "layer processing")
            size = end - start
            groups = [list(range(start, end))]
            if size > self._small_layer_collapse:
                count, labels = self.clustering(np.asarray([row[1] for row in rows[start:end]]), task_id)
                if count <= 0 or count >= size:
                    raise RuntimeError("RAPTOR clustering did not reduce the layer")
                groups = [[] for _ in range(count)]
                for idx, label in zip(range(start, end), labels, strict=True):
                    groups[label].append(idx)
            summaries = await bounded_map(groups, 4, summarize)
            self._check_task_canceled(task_id, "after layer")
            rows.extend(summaries)
            start, end = end, len(rows)
            layers.append((start, end))
            if callback:
                callback(msg=f"Cluster one layer: {size} -> {end - start}")
        return rows, layers
