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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

import numpy as np
import umap
from sklearn.mixture import GaussianMixture

from api.db.services.task_service import has_canceled
from common.connection_utils import timeout
from common.exceptions import TaskCanceledException
from common.misc_utils import thread_pool_exec
from common.token_utils import truncate
from core.advanced_rag.knowlege_compile._common import bounded_map
from core.graphrag.utils import (
    chat_limiter,
    get_embed_cache,
    get_llm_cache,
    set_embed_cache,
    set_llm_cache,
)
from core.utils.raptor_utils import (
    AHC_CLUSTERING_METHOD,
    GMM_CLUSTERING_METHOD,
    PSI_TREE_BUILDER,
    RAPTOR_TREE_BUILDER,
    SUPPORTED_CLUSTERING_METHODS,
    SUPPORTED_TREE_BUILDERS,
)

# Keep singleton and near-identical reduced points from collapsing a covariance.
_GMM_REG_COVAR = 1e-4


@dataclass
class _PsiTreeNode:
    """Node used to represent the in-memory Psi merge tree."""

    index: int
    text: str = ""
    embedding: np.ndarray | None = None
    children: list["_PsiTreeNode"] = field(default_factory=list)
    parent: "_PsiTreeNode | None" = None


class _PsiUnionFind:
    """Build parent links for the Psi merge tree from ranked leaf pairs."""

    def __init__(self, n: int) -> None:
        """Initialize the union-find state for n leaf nodes."""
        self._rank = [0 for _ in range(n)]
        self._parent_chains = [[] for _ in range(n)]
        self._node_ids = [[i] for i in range(n)]
        self._tree = [-1 for _ in range(max(1, 2 * n - 1))]
        self._next_id = n

    @staticmethod
    def _ordered_extend(target: list[int], values: list[int]) -> None:
        """Append unseen values while preserving their original order."""
        for value in values:
            if value not in target:
                target.append(value)

    def _find(self, i: int) -> list[int]:
        """Return the parent chain for a leaf, extending it lazily."""
        chain = self._parent_chains[i]
        if not chain or (len(chain) == 1 and chain[0] == i):
            return [i]
        if chain[0] == i:
            self._ordered_extend(chain, self._find(chain[1]))
        else:
            self._ordered_extend(chain, self._find(chain[0]))
        return chain

    def _rank_bisect_right(self, chain: list[int], rank: int) -> int:
        """Return the first chain index whose rank is greater than rank."""
        idx = 0
        while idx < len(chain) and self._rank[chain[idx]] <= rank:
            idx += 1
        return idx

    def _build(self, i: int, j: int, insert_point: int | None = None) -> None:
        """Record a merge edge in the compact parent array."""
        if insert_point is not None:
            parent_ids = self._node_ids[insert_point]
            parent_rank_idx = self._rank[i] + 1
            if parent_rank_idx >= len(parent_ids):
                logging.warning(
                    "RAPTOR Psi union fallback: rank index %d is out of bounds for node %d with %d parent ids",
                    parent_rank_idx,
                    insert_point,
                    len(parent_ids),
                )
                parent_rank_idx = len(parent_ids) - 1
            self._tree[self._node_ids[i][-1]] = parent_ids[parent_rank_idx]
            return
        self._tree[self._node_ids[i][-1]] = self._next_id
        self._tree[self._node_ids[j][-1]] = self._next_id
        self._node_ids[i].append(self._next_id)
        self._next_id += 1

    def union(self, i: int, j: int) -> bool:
        """Merge two ranked leaves and return whether a new edge was added."""
        root_i = self._find(i)[-1]
        root_j = self._find(j)[-1]
        if root_i == root_j:
            return False

        if self._rank[root_i] < self._rank[root_j]:
            if not self._parent_chains[root_j]:
                self._parent_chains[root_j].append(root_j)
            chain = self._parent_chains[j]
            higher_rank_idx = self._rank_bisect_right(chain, self._rank[root_i])
            if higher_rank_idx >= len(chain):
                higher_rank_idx = len(chain) - 1
            insert_point = chain[higher_rank_idx]
            self._ordered_extend(self._parent_chains[root_i], chain[higher_rank_idx:])
            self._build(root_i, root_j, insert_point=insert_point)
        elif self._rank[root_i] > self._rank[root_j]:
            if not self._parent_chains[root_i]:
                self._parent_chains[root_i].append(root_i)
            chain = self._parent_chains[i]
            higher_rank_idx = self._rank_bisect_right(chain, self._rank[root_j])
            if higher_rank_idx >= len(chain):
                higher_rank_idx = len(chain) - 1
            insert_point = chain[higher_rank_idx]
            self._ordered_extend(self._parent_chains[root_j], chain[higher_rank_idx:])
            self._build(root_j, root_i, insert_point=insert_point)
        else:
            if not self._parent_chains[root_i]:
                self._parent_chains[root_i].append(root_i)
            self._ordered_extend(self._parent_chains[root_j], self._parent_chains[i][-1:])
            self._rank[root_i] += 1
            self._build(root_i, root_j)
        return True

    @property
    def tree(self) -> list[int]:
        """Return the compact child-to-parent array for constructed nodes."""
        return self._tree[: self._next_id]


class RecursiveAbstractiveProcessing4TreeOrganizedRetrieval:
    """Build RAPTOR summary layers with the classic or Psi tree strategy."""

    def __init__(
        self,
        max_cluster: int,
        llm_model: Any,
        embd_model: Any,
        prompt: str,
        max_token: int = 512,
        threshold: float = 0.1,
        small_layer_collapse: int = 8,
        max_errors: int = 3,
        tree_builder: str = RAPTOR_TREE_BUILDER,
        clustering_method: str = GMM_CLUSTERING_METHOD,
        psi_exact_max_leaves: int = 4096,
        psi_bucket_size: int = 1024,
        cluster_percentile: float | int = 30.0,
        tree_order: int | None = None,
    ) -> None:
        """Configure RAPTOR summarization, clustering, and Psi limits."""
        if not 0 <= cluster_percentile <= 100:
            raise ValueError("cluster_percentile must be between 0 and 100")
        if tree_order is not None and (type(tree_order) is not int or not 2 <= tree_order <= 16):
            raise ValueError("tree_order must be an integer between 2 and 16")
        self._tree_order = tree_order
        self._cluster_percentile = cluster_percentile
        self._max_cluster = max_cluster
        self._small_layer_collapse = small_layer_collapse
        self._llm_model = llm_model
        self._embd_model = embd_model
        self._threshold = threshold
        self._prompt = prompt
        self._max_token = max(max_token, 512) if tree_order is not None else max_token
        self._max_errors = max(1, max_errors)
        self._error_count = 0
        self._tree_builder = tree_builder or RAPTOR_TREE_BUILDER
        if self._tree_builder not in SUPPORTED_TREE_BUILDERS:
            raise ValueError(f"Unsupported RAPTOR tree builder: {self._tree_builder}")
        self._clustering_method = clustering_method or GMM_CLUSTERING_METHOD
        if self._clustering_method not in SUPPORTED_CLUSTERING_METHODS:
            raise ValueError(f"Unsupported RAPTOR clustering method: {self._clustering_method}")
        self._psi_exact_max_leaves = min(4096, max(2, int(psi_exact_max_leaves or 4096)))
        self._psi_bucket_size = min(max(2, int(psi_bucket_size or 1024)), self._psi_exact_max_leaves)

    def _check_task_canceled(self, task_id: str, message: str = "") -> None:
        """Raise if the current document task was canceled."""
        if task_id and has_canceled(task_id):
            log_msg = f"Task {task_id} cancelled during RAPTOR {message}."
            logging.info(log_msg)
            raise TaskCanceledException(f"Task {task_id} was cancelled")

    @timeout(60 * 20)
    async def _chat(self, system: str, history: list[dict[str, str]], gen_conf: dict[str, Any]) -> str:
        """Call the configured LLM with caching and short retries."""
        cache_system = f"{system}\nRAPTOR:{self._tree_builder}:{self._clustering_method}"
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

    def _get_optimal_clusters(self, embeddings: np.ndarray, random_state: int, task_id: str = "") -> int:
        """Choose the GMM cluster count with the lowest BIC score."""
        max_clusters = min(self._max_cluster, len(embeddings))
        if max_clusters <= 1:
            logging.info("RAPTOR GMM: returning 1 (max_clusters=%s, embeddings=%d)", max_clusters, len(embeddings))
            return 1
        n_clusters = np.arange(1, max_clusters + 1)
        bics = []
        for n in n_clusters:
            self._check_task_canceled(task_id, "get optimal clusters")

            gm = GaussianMixture(n_components=n, random_state=random_state, covariance_type="diag", reg_covar=_GMM_REG_COVAR)
            gm.fit(embeddings)
            bics.append(gm.bic(embeddings))
        optimal_clusters = n_clusters[np.argmin(bics)]
        return int(optimal_clusters)

    def _get_clusters_ahc(self, embeddings: np.ndarray, task_id: str = "") -> np.ndarray:
        """Cut a document at weak adjacent cosine links, without reordering chunks."""
        self._check_task_canceled(task_id, "_get_clusters_ahc")
        labels = np.zeros(len(embeddings), dtype=int)
        if len(embeddings) < 3 or self._max_cluster <= 1:
            return labels
        normalized = self._normalize_embeddings(embeddings)
        adjacent = np.einsum("ij,ij->i", normalized[:-1], normalized[1:])
        cuts = np.flatnonzero(adjacent < np.percentile(adjacent, self._cluster_percentile))
        limit = self._max_cluster - 1
        if len(cuts) > limit:
            # Keep the weakest boundaries in linear time. Prefer earlier cuts on ties.
            scores = adjacent[cuts]
            cutoff = np.partition(scores, limit - 1)[limit - 1]
            weak = cuts[scores < cutoff]
            ties = cuts[scores == cutoff][: limit - len(weak)]
            cuts = np.concatenate((weak, ties))
        labels[cuts + 1] = 1
        return labels.cumsum()

    @timeout(60 * 20)
    async def _summarize_texts(self, texts: list[str], callback: Callable[..., Any] | None = None, task_id: str = "") -> tuple[str, np.ndarray] | None:
        """Summarize a cluster and return text plus embedding when successful."""
        self._check_task_canceled(task_id, "summarization")

        window = getattr(self._llm_model, "max_length", 0) or 8192
        len_per_chunk = int((window - self._max_token) / len(texts))
        cluster_content = "\n".join([truncate(t, max(1, len_per_chunk)) for t in texts])
        try:
            async with chat_limiter:
                self._check_task_canceled(task_id, "before LLM call")

                cnt = await self._chat(
                    "You're a helpful assistant. Give the summary a title on its first line in the language of the source.",
                    [
                        {
                            "role": "user",
                            "content": self._prompt.format(cluster_content=cluster_content),
                        }
                    ],
                    {"max_tokens": max(self._max_token, 512)},  # fix issue:  #10235
                )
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
            if self._error_count >= self._max_errors:
                raise RuntimeError(f"RAPTOR aborted after {self._error_count} errors. Last error: {exc}") from exc
            return None

    @staticmethod
    def _root(node: _PsiTreeNode) -> _PsiTreeNode:
        """Return the current root for a Psi tree node."""
        while node.parent is not None:
            node = node.parent
        return node

    def _rank_leaf_pairs(self, leaves: list[_PsiTreeNode]) -> np.ndarray:
        """Rank all leaf pairs by original embedding-space cosine similarity."""
        node_embeddings = np.asarray([leaf.embedding for leaf in leaves], dtype=np.float64)
        node_embeddings = self._normalize_embeddings(node_embeddings)
        similarities = node_embeddings @ node_embeddings.T
        lower = np.tril_indices(len(leaves), -1)
        ordered = np.argsort(similarities[lower], axis=0)[::-1]
        return np.stack([lower[0][ordered], lower[1][ordered]], axis=-1)

    @staticmethod
    def _normalize_embeddings(node_embeddings: np.ndarray) -> np.ndarray:
        """Normalize embeddings for cosine operations while tolerating zero vectors."""
        node_embeddings = np.asarray(node_embeddings, dtype=np.float64)
        norms = np.linalg.norm(node_embeddings, axis=1, keepdims=True)
        return node_embeddings / np.maximum(norms, 1e-12)

    def _split_psi_buckets(self, nodes: list[_PsiTreeNode]) -> list[list[_PsiTreeNode]]:
        """Split large Psi inputs so exact pair ranking is bounded per bucket."""
        if len(nodes) <= self._psi_bucket_size:
            return [nodes]

        node_embeddings = self._normalize_embeddings(np.asarray([node.embedding for node in nodes], dtype=np.float64))
        groups = [np.arange(len(nodes), dtype=int)]
        buckets = []

        while groups:
            group = np.asarray(groups.pop(), dtype=int)
            if len(group) <= self._psi_bucket_size:
                buckets.append(group.tolist())
                continue

            fanout = min(max(2, int(np.ceil(len(group) / self._psi_bucket_size))), len(group), 32)
            group_embeddings = node_embeddings[group]
            center_idx = np.linspace(0, len(group_embeddings) - 1, num=fanout, dtype=int)
            centers = group_embeddings[center_idx].copy()

            for _ in range(5):
                labels = np.argmax(group_embeddings @ centers.T, axis=1)
                for center_id in range(fanout):
                    mask = labels == center_id
                    if not np.any(mask):
                        continue
                    center = group_embeddings[mask].mean(axis=0)
                    norm = np.linalg.norm(center)
                    centers[center_id] = center / norm if norm > 0 else center

            labels = np.argmax(group_embeddings @ centers.T, axis=1)
            split_groups = [group[labels == center_id].tolist() for center_id in range(fanout)]
            split_groups = [bucket for bucket in split_groups if bucket]
            if len(split_groups) <= 1:
                split_groups = [group[start : start + self._psi_bucket_size].tolist() for start in range(0, len(group), self._psi_bucket_size)]
            groups.extend(split_groups)

        buckets = [bucket for bucket in buckets if bucket]
        buckets.sort(key=lambda bucket: (len(bucket), bucket[0]))
        return [[nodes[idx] for idx in bucket] for bucket in buckets]

    def _assign_prototype_embeddings(self, node: _PsiTreeNode) -> np.ndarray:
        """Assign mean child embeddings to internal Psi nodes for bucket-level ranking."""
        if not node.children:
            return np.asarray(node.embedding, dtype=np.float64)
        embeddings = np.asarray([self._assign_prototype_embeddings(child) for child in node.children], dtype=np.float64)
        node.embedding = embeddings.mean(axis=0)
        return node.embedding

    @staticmethod
    def _iter_nodes(root: _PsiTreeNode) -> Iterator[_PsiTreeNode]:
        """Yield nodes in a Psi tree using a stack traversal."""
        stack = [root]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(node.children)

    def _create_psi_parent(self, index: int, children: list[_PsiTreeNode]) -> _PsiTreeNode:
        """Create a parent node and attach the provided children to it."""
        parent = _PsiTreeNode(index=index, children=children)
        for child in children:
            child.parent = parent
        return parent

    def _rebalance_psi_tree(self, root: _PsiTreeNode, next_index: int) -> tuple[_PsiTreeNode, int]:
        """Group oversized Psi tree nodes so fanout stays within max_cluster."""
        max_children = max(2, int(self._max_cluster or 2))

        def rebalance(node: _PsiTreeNode) -> None:
            """Recursively group children when a Psi node exceeds fanout."""
            nonlocal next_index

            for child in list(node.children):
                rebalance(child)

            while len(node.children) > max_children:
                original_children = len(node.children)
                grouped_children = []
                for start in range(0, len(node.children), max_children):
                    batch = node.children[start : start + max_children]
                    if len(batch) == 1:
                        grouped_children.append(batch[0])
                        batch[0].parent = node
                    else:
                        grouped_children.append(self._create_psi_parent(next_index, batch))
                        grouped_children[-1].parent = node
                        next_index += 1
                node.children = grouped_children
                logging.info(
                    "RAPTOR Psi rebalance: node=%s children=%d grouped_to=%d max_cluster=%d",
                    node.index,
                    original_children,
                    len(grouped_children),
                    max_children,
                )

        rebalance(root)
        return self._root(root), next_index

    def _build_exact_psi_structure(
        self,
        nodes: list[_PsiTreeNode],
        next_index: int,
        task_id: str = "",
    ) -> tuple[_PsiTreeNode, int, int]:
        """Build an exact Psi subtree for a bounded node set."""
        if len(nodes) == 1:
            return nodes[0], next_index, 0

        ranked_pairs = self._rank_leaf_pairs(nodes)
        union_find = _PsiUnionFind(len(nodes))
        merges = 0
        for left_idx, right_idx in ranked_pairs:
            self._check_task_canceled(task_id, "Psi tree construction")
            if union_find.union(int(left_idx), int(right_idx)):
                merges += 1
            if merges == len(nodes) - 1:
                break

        local_nodes = dict(enumerate(nodes))
        tree = union_find.tree
        children_by_parent = {}
        for child_idx, parent_idx in enumerate(tree):
            if child_idx not in local_nodes:
                local_nodes[child_idx] = _PsiTreeNode(index=next_index)
                next_index += 1
            if parent_idx == -1:
                continue
            children_by_parent.setdefault(parent_idx, []).append(child_idx)
            if parent_idx not in local_nodes:
                local_nodes[parent_idx] = _PsiTreeNode(index=next_index)
                next_index += 1

        for parent_idx, child_indices in children_by_parent.items():
            parent = local_nodes[parent_idx]
            parent.children = [local_nodes[child_idx] for child_idx in child_indices]
            for child in parent.children:
                child.parent = parent

        roots = [local_nodes[idx] for idx, parent_idx in enumerate(tree) if parent_idx == -1 and idx in local_nodes]
        root = max(roots, key=lambda node: node.index)
        return root, next_index, merges

    def _build_bucketed_psi_structure(
        self,
        nodes: list[_PsiTreeNode],
        next_index: int,
        task_id: str = "",
    ) -> tuple[_PsiTreeNode, int, int]:
        """Build large Psi trees by exact-ranking bounded buckets, then bucket roots."""
        buckets = self._split_psi_buckets(nodes)
        logging.info(
            "RAPTOR Psi bucketed build: nodes=%d buckets=%d bucket_size=%d exact_max_leaves=%d",
            len(nodes),
            len(buckets),
            self._psi_bucket_size,
            self._psi_exact_max_leaves,
        )

        bucket_roots = []
        merges = 0
        for bucket in buckets:
            bucket_root, next_index, bucket_merges = self._build_psi_structure_from_nodes(bucket, next_index, task_id)
            self._assign_prototype_embeddings(bucket_root)
            bucket_roots.append(bucket_root)
            merges += bucket_merges

        if len(bucket_roots) == 1:
            return bucket_roots[0], next_index, merges

        root, next_index, root_merges = self._build_psi_structure_from_nodes(bucket_roots, next_index, task_id)
        return root, next_index, merges + root_merges

    def _build_psi_structure_from_nodes(
        self,
        nodes: list[_PsiTreeNode],
        next_index: int,
        task_id: str = "",
    ) -> tuple[_PsiTreeNode, int, int]:
        """Build Psi structure exactly for small sets and bucket large sets."""
        if len(nodes) <= self._psi_exact_max_leaves:
            return self._build_exact_psi_structure(nodes, next_index, task_id)
        return self._build_bucketed_psi_structure(nodes, next_index, task_id)

    def _build_psi_structure(self, chunks: list[tuple[str, Any]], task_id: str = "") -> tuple[_PsiTreeNode, list[_PsiTreeNode]]:
        """Build the Psi merge tree from original chunk embeddings."""
        leaves = [_PsiTreeNode(index=i, text=text, embedding=np.asarray(embd)) for i, (text, embd) in enumerate(chunks)]
        if len(leaves) == 1:
            return leaves[0], leaves

        root, next_index, merges = self._build_psi_structure_from_nodes(leaves, len(leaves), task_id)
        root, _ = self._rebalance_psi_tree(root, next_index)
        logging.info(
            "RAPTOR Psi tree built: leaves=%d merges=%d root_fanout=%d",
            len(leaves),
            merges,
            len(root.children),
        )
        return root, leaves

    @staticmethod
    def _psi_layers(root: _PsiTreeNode) -> dict[int, list[_PsiTreeNode]]:
        """Collect non-leaf Psi nodes by height for bottom-up summarization."""
        layers = {}

        def height(node: _PsiTreeNode) -> int:
            """Return node height while collecting internal nodes by layer."""
            if not node.children:
                return 0
            node_height = max(height(child) for child in node.children) + 1
            layers.setdefault(node_height, []).append(node)
            return node_height

        height(root)
        return layers

    async def _build_psi_layers(
        self, chunks: list[tuple[str, Any]], children: dict[int, list[int]], callback: Callable[..., Any] | None = None, task_id: str = ""
    ) -> tuple[list[tuple[str, Any]], list[tuple[int, int]]]:
        """Materialize Psi tree layers as summary chunks."""
        layers = [(0, len(chunks))]
        root, _ = self._build_psi_structure(chunks, task_id=task_id)

        positions = {i: i for i in range(len(chunks))}
        for layer_idx, (_, nodes) in enumerate(sorted(self._psi_layers(root).items()), start=1):
            layer_start = len(chunks)

            async def summarize_node(node: _PsiTreeNode) -> _PsiTreeNode | None:
                """Summarize one Psi internal node if its children have text."""
                texts = [child.text for child in node.children if child.text]
                if not texts:
                    logging.warning("RAPTOR Psi node %s skipped because it has no child text to summarize", node.index)
                    return None
                result = await self._summarize_texts(texts, callback, task_id)
                if result is None:
                    logging.warning("RAPTOR Psi node %s skipped because summarization failed", node.index)
                    return None
                node.text, node.embedding = result
                return node

            tasks = [asyncio.create_task(summarize_node(node)) for node in nodes]
            try:
                summarized_nodes = await asyncio.gather(*tasks, return_exceptions=False)
            except BaseException as e:
                logging.error(f"Error in RAPTOR Psi tree processing: {e}")
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            summarized_nodes = [node for node in summarized_nodes if node is not None]
            for node in summarized_nodes:
                positions[node.index] = len(chunks)
                children[len(chunks)] = [positions[c.index] for c in node.children]
                chunks.append((node.text, node.embedding))

            if len(chunks) > layer_start:
                layers.append((layer_start, len(chunks)))
                logging.info(
                    "RAPTOR Psi layer materialized: layer=%d nodes=%d summaries=%d",
                    layer_idx,
                    len(nodes),
                    len(chunks) - layer_start,
                )
                if callback:
                    callback(msg=f"Build one Psi-RAG layer: {len(nodes)} -> {len(chunks) - layer_start}")
            else:
                logging.warning("RAPTOR Psi layer %d produced no summaries; stopping materialization", layer_idx)
                break

        return chunks, layers

    def clustering(self, embeddings: np.ndarray, random_state: int, task_id: str = "") -> tuple[int, list[int]]:
        """Run one bounded clustering step for both retrieval and skill trees."""
        if len(embeddings) < 3:
            return int(bool(len(embeddings))), [0] * len(embeddings)
        if self._clustering_method == AHC_CLUSTERING_METHOD:
            labels = self._get_clusters_ahc(np.asarray(embeddings, dtype=np.float64), task_id=task_id)
            return int(labels[-1] + 1), labels.tolist()
        n_neighbors = min(int((len(embeddings) - 1) ** 0.8), 100)
        reduced_embeddings = umap.UMAP(
            n_neighbors=max(2, n_neighbors),
            n_components=min(12, len(embeddings) - 2),
            metric="cosine",
            random_state=random_state,
            init="random" if len(embeddings) < 4 else "spectral",
        ).fit_transform(embeddings)
        n_clusters = self._get_optimal_clusters(reduced_embeddings, random_state, task_id=task_id)
        # A singleton per input cannot shrink the tree. Collapse before
        # fitting the final model or scheduling any summaries for this layer.
        if n_clusters >= len(embeddings):
            logging.warning("RAPTOR: collapsing %d clusters for %d inputs into one summary", n_clusters, len(embeddings))
            n_clusters = 1

        if n_clusters == 1:
            lbls = [0] * len(embeddings)
        else:
            gm = GaussianMixture(n_components=n_clusters, random_state=random_state, covariance_type="diag", reg_covar=_GMM_REG_COVAR)
            gm.fit(reduced_embeddings)
            probs = gm.predict_proba(reduced_embeddings)
            lbls = [int(np.flatnonzero(prob > self._threshold)[0]) if np.any(prob > self._threshold) else int(np.argmax(prob)) for prob in probs]

        return int(n_clusters), lbls

    @staticmethod
    def _watershed(embeddings: np.ndarray, order: int) -> list[tuple[int, int]]:
        """Return contiguous spans, retaining the order of source chunks."""
        if embeddings.ndim != 2 or embeddings.shape[1] == 0 or not np.isfinite(embeddings).all():
            raise ValueError("Invalid tree source vectors")
        n = len(embeddings)
        if n <= 2:
            return [(i, i + 1) for i in range(n)]
        normalized = RecursiveAbstractiveProcessing4TreeOrganizedRetrieval._normalize_embeddings(embeddings)
        links = np.einsum("ij,ij->i", normalized[:-1], normalized[1:])
        cuts = [0, *(int(i) + 1 for i in np.flatnonzero(links < np.percentile(links, 100.0 / order))), n]
        return list(pairwise(cuts))

    async def _build_watershed_tree(self, chunks: list[tuple[Any, ...]], order: int, task_id: str, callback: Callable[..., Any] | None) -> dict[str, Any]:
        """Summarize source spans in parallel, preserving document order and provenance."""
        vectors = np.asarray([chunk[1] for chunk in chunks], dtype=np.float64)
        root: dict[str, Any] = {"children": []}
        pending = [(lo, hi, root) for lo, hi in self._watershed(vectors, order)]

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
                groups = self._watershed(vectors[lo:hi], order)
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
        random_state: int,
        callback: Callable[..., Any] | None = None,
        task_id: str = "",
        is_tree: bool = False,
    ) -> tuple[list[tuple[Any, ...]], list[tuple[int, int]]] | dict[str, Any] | None:
        """Preserve flat pairs for ingestion and carry source ids for compilation."""
        if len(chunks) <= 1:
            return None if is_tree else ([], [])
        if self._tree_order is not None and is_tree:
            return await self._build_watershed_tree(chunks, self._tree_order, task_id, callback)
        with_sources = is_tree or any(len(c) > 2 for c in chunks)
        originals = [c for c in chunks if c[0] and c[1] is not None and len(c[1]) > 0]
        sources = []
        for c in originals:
            ids = c[2] if len(c) > 2 else []
            sources.append([s for s in (ids if isinstance(ids, (list, tuple)) else [ids]) if s])
        chunks = [(c[0], c[1]) for c in originals]
        children: dict[int, list[int]] = {}

        def materialize(layers: list[tuple[int, int]]) -> tuple[list[tuple[Any, ...]], list[tuple[int, int]]] | dict[str, Any] | None:
            if not with_sources:
                return chunks, layers
            rows = []
            for i, (text, vec) in enumerate(chunks):
                if i >= len(originals):
                    sources.append(list(dict.fromkeys(src for j in children[i] for src in sources[j])))
                rows.append((text, vec, sources[i], text.partition("\n")[0] if i >= len(originals) else ""))
            if is_tree:
                return self._materialize_tree(rows, layers, children, len(originals)) if children else None
            return rows, layers

        if len(chunks) <= 1:
            return materialize([(0, len(chunks))])
        if self._tree_builder == PSI_TREE_BUILDER:
            logging.info("RAPTOR: using %s tree builder for %d chunks", self._tree_builder, len(chunks))
            _, layers = await self._build_psi_layers(chunks, children, callback, task_id)
            if self._error_count:
                raise RuntimeError("RAPTOR tree is incomplete after summary failures")
            return materialize(layers)

        layers = [(0, len(chunks))]
        start, end = 0, len(chunks)

        @timeout(60 * 20)
        async def summarize(ck_idx: list[int]) -> None:
            """Summarize one classic RAPTOR cluster into the chunk list."""
            nonlocal chunks

            texts = [chunks[i][0] for i in ck_idx]
            result = await self._summarize_texts(texts, callback, task_id)
            if result is not None:
                children[len(chunks)] = list(ck_idx)
                chunks.append(result)

        while end - start > 1:
            self._check_task_canceled(task_id, "layer processing")

            if end - start <= self._small_layer_collapse:
                await summarize(list(range(start, end)))
                produced = len(chunks) - end
                if produced == 0:
                    logging.warning("RAPTOR layer produced no summaries; stopping materialization")
                    break
                logging.info("RAPTOR small layer collapsed from %d to %d", end - start, produced)
                layers.append((end, len(chunks)))
                if callback:
                    callback(msg=f"Cluster one layer: {end - start} -> {produced} (small-N collapse)")
                break

            embeddings = [embd for _, embd in chunks[start:end]]
            n_clusters, lbls = self.clustering(np.asarray(embeddings), random_state, task_id)

            groups: list[list[int]] = [[] for _ in range(n_clusters)]
            for i, label in enumerate(lbls, start):
                groups[label].append(i)
            tasks = []
            try:
                for ck_idx in groups:
                    if not ck_idx:
                        continue
                    self._check_task_canceled(task_id, "before cluster processing")
                    tasks.append(asyncio.create_task(summarize(ck_idx)))
                await asyncio.gather(*tasks, return_exceptions=False)
            except BaseException as e:
                logging.error(f"Error in RAPTOR cluster processing: {e}")
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            if self._clustering_method == AHC_CLUSTERING_METHOD:
                # Summaries finish concurrently. Restore the original order before
                # measuring adjacent links in the next layer.
                ordered = {children[i][0]: (chunks[i], children[i]) for i in range(end, len(chunks))}
                index = end
                for group in groups:
                    if group and group[0] in ordered:
                        chunks[index], children[index] = ordered[group[0]]
                        index += 1
            produced = len(chunks) - end
            assert produced <= n_clusters, f"{produced} vs. {n_clusters}"
            if produced < n_clusters:
                logging.warning(
                    "RAPTOR layer produced %d/%d cluster summaries; skipped %d cluster(s) due to errors",
                    produced,
                    n_clusters,
                    n_clusters - produced,
                )
            if produced == 0:
                logging.warning("RAPTOR layer produced no summaries; stopping materialization")
                break
            if produced >= end - start:
                raise RuntimeError("RAPTOR clustering did not reduce the layer")
            layers.append((end, len(chunks)))
            if callback:
                callback(msg=f"Cluster one layer: {end - start} -> {produced}")
            start = end
            end = len(chunks)

        if self._error_count:
            raise RuntimeError("RAPTOR tree is incomplete after summary failures")
        return materialize(layers)

    @staticmethod
    def _materialize_tree(chunks: list[tuple[Any, ...]], layers: list[tuple[int, int]], parent_child_map: dict[int, list[int]], n_originals: int) -> dict[str, Any] | None:
        """Walk ``parent_child_map`` from the top layer down to layer-1
        and emit the user-facing tree dict. See ``__call__``'s
        ``is_tree=True`` contract for the shape.
        chunks: [(summary_text, summary_vec, merged_ids, summary_ti)]"""
        if not layers or len(chunks) == 0:
            return None
        top_start, top_end = layers[-1]
        if top_end <= top_start:
            return None

        def _title_at(idx: int) -> str:
            # Summary tuples are (text, vec, merged_ids, summary_ti)
            # — title is the 4th slot. Layer-0 originals are 3-tuples
            # and don't appear as tree nodes themselves (they collapse
            # into source_chunk_ids on their layer-1 parent).
            return chunks[idx][3] if len(chunks[idx]) >= 4 else ""

        def _desc_at(idx: int) -> str:
            return chunks[idx][0] if chunks[idx] else ""

        def _build_node(idx: int) -> dict:
            children_idx = parent_child_map.get(idx, [])
            # If every immediate child is a layer-0 original, this
            # node is a "leaf" in the tree contract — collapse to
            # source_chunk_ids.
            if children_idx and all(c < n_originals for c in children_idx):
                ids: list[str] = []
                seen: set[str] = set()
                for c in children_idx:
                    for s in chunks[c][2]:
                        if s and s not in seen:
                            seen.add(s)
                            ids.append(s)
                return {"title": _title_at(idx), "source_chunk_ids": ids, "description": _desc_at(idx)}
            return {"children": [_build_node(c) for c in children_idx], "title": _title_at(idx), "description": _desc_at(idx)}

        top_nodes = [_build_node(i) for i in range(top_start, top_end)]
        if len(top_nodes) == 1:
            return top_nodes[0]
        # Multiple top-layer summaries — clustering didn't collapse to
        # a single root. Wrap in a synthetic root so the caller always
        # sees one dict.
        return {"title": "(root)", "children": top_nodes}
