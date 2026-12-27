#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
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

"""Incremental document and topic navigation over the active KB publication."""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Any

import xxhash

from common.doc_store.doc_store_base import MatchDenseExpr, OrderByExpr
from common.misc_utils import thread_pool_exec
from core.advanced_rag.knowlege_compile._common import encode, knowledge_compile_gen_conf, tokenize_for_search
from core.utils.compilation_index import CompilationIndex
from core.utils.compilation_store import current_store, similarity

Row = dict[str, Any]
_COMPILE_KWD = "dataset_nav"
_MERGE_THRESHOLD = 0.80
_RECURSE_THRESHOLD = 0.65
_MIN_SIM = 0.50
_MAX_FANOUT = 64
_MAX_DOCS_PER_CLUSTER = 50


def _nav_doc_id(doc_id: str) -> str:
    """Stable row id for a nav_doc (deterministic by doc_id)."""
    return xxhash.xxh64(
        f"dataset_nav:doc:{doc_id}".encode("utf-8", "surrogatepass"),
    ).hexdigest()


def _nav_cluster_id(kb_id: str, name: str) -> str:
    """Stable row id for a nav_cluster (deterministic by kb_id + name)."""
    return xxhash.xxh64(
        f"dataset_nav:{kb_id}:cluster:{name}".encode("utf-8", "surrogatepass"),
    ).hexdigest()


def _extract_root_summary_from_tree(tree: dict | None) -> str:
    """Extract the doc-level summary from a RAPTOR tree (or bare string)."""
    if not isinstance(tree, dict):
        return ""
    title = tree.get("title") or ""
    if isinstance(title, str) and title.strip():
        return title.strip()
    for alt in ("summary", "content_with_weight", "content"):
        v = tree.get(alt)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def page_index_summary(graph: Row) -> str:
    """Keep the active document order, cap the prompt and discard placeholders."""
    lines = []
    for item in graph.get("entities") or []:
        name = str(item.get("name") or "").strip()
        if not name or name == "-1":
            continue
        body = str(item.get("description") or item.get("discription") or "").strip()
        lines.append(f"{name}: {body}" if body and body != "-1" else name)
        if len(lines) == 80:
            break
    return "\n".join(lines)


def _vec_field(dim: int) -> str:
    return f"q_{dim}_vec"


async def _store_knn(tenant_id: str, kb_id: str, vec: list[float], vec_dim: int, filter_condition: Row, top_k: int = 1) -> list[Row]:
    store = current_store()
    if store.tenant_id != tenant_id:
        raise PermissionError("Navigation outside the active tenant")
    match = MatchDenseExpr(_vec_field(vec_dim), vec, "float", "cosine", top_k, {"similarity": -1.0})
    return await thread_pool_exec(store.search, [], [], filter_condition, [match], OrderByExpr(), 0, top_k, kb_id, [kb_id])


async def _embed(embd_mdl: Any, text: str) -> list[float]:
    vectors = await encode(embd_mdl, [text])
    if vectors is None or len(vectors) == 0 or vectors[0] is None:
        return []
    (vec,) = vectors
    result = [float(v) for v in vec]
    if not all(map(math.isfinite, result)):
        raise ValueError("Invalid navigation embedding")
    return result if any(result) else []


def _make_nav_doc_row(kb_id: str, doc_id: str, summary: str, parent_kwd: str, depth_int: int, embedding: list[float]) -> Row:
    ltks, fine = tokenize_for_search(summary)
    return {
        "id": _nav_doc_id(doc_id),
        "doc_id": doc_id,
        "kb_id": kb_id,
        "compile_kwd": _COMPILE_KWD,
        "knowledge_graph_kwd": "entity",
        "type_kwd": "nav_doc",
        "name": doc_id,
        "parent_kwd": parent_kwd,
        "depth_int": depth_int,
        "available_int": 0,
        "content_with_weight": json.dumps({"type": "nav_doc", "description": summary}, ensure_ascii=False),
        "content_ltks": ltks,
        "content_sm_ltks": fine,
        **({_vec_field(len(embedding)): embedding} if embedding else {}),
    }


def _make_nav_cluster_row(kb_id: str, name: str, description: str, parent_kwd: str, depth_int: int, doc_ids: list[str], embedding: list[float]) -> Row:
    ltks, fine = tokenize_for_search(description)
    return {
        "id": _nav_cluster_id(kb_id, name),
        "doc_id": kb_id,
        "kb_id": kb_id,
        "compile_kwd": _COMPILE_KWD,
        "knowledge_graph_kwd": "entity",
        "type_kwd": "nav_cluster",
        "name": name,
        "parent_kwd": parent_kwd,
        "depth_int": depth_int,
        "available_int": 0,
        "doc_ids_kwd": doc_ids,
        "doc_count_int": len(doc_ids),
        "content_with_weight": json.dumps({"type": "nav_cluster", "description": description}, ensure_ascii=False),
        "content_ltks": ltks,
        "content_sm_ltks": fine,
        **({_vec_field(len(embedding)): embedding} if embedding else {}),
    }


def normalize_navigation_row(row: Row) -> Row:
    """Unwrap historical keyword arrays without changing a publication snapshot."""
    kind = row.get("type_kwd")
    if isinstance(kind, list | tuple | set):
        if len(kind) > 1:
            raise ValueError("Ambiguous navigation type")
        kind = next(iter(kind), None)
    if not kind and row.get("content_with_weight"):
        payload = json.loads(row["content_with_weight"])
        kind = payload.get("type") if isinstance(payload, dict) else None
    if not kind:
        # The original markdown-only document rows have no type.
        return row
    if kind not in ("nav_doc", "nav_cluster"):
        raise ValueError("Invalid navigation type")
    return row if kind == row.get("type_kwd") else {**row, "type_kwd": kind}


def _description(row: Row) -> str:
    return json.loads(row["content_with_weight"])["description"]


def _read_navigation_rows(index: CompilationIndex, manifests: list[Row]) -> list[Row]:
    rows = index.read(manifests)
    for manifest, row in zip(manifests, rows, strict=True):
        if row.get("tenant_id", index.tenant_id) != index.tenant_id or any(row.get(key) != manifest.get(key) for key in ("kb_id", "id", "compile_kwd", "type_kwd", "doc_id", "doc_ids_kwd")):
            raise PermissionError("Invalid dataset navigation binding")
        if manifest.get("tenant_id", index.tenant_id) != index.tenant_id or manifest.get("kb_id") != index.kb_id or manifest.get("compile_kwd") != _COMPILE_KWD:
            raise PermissionError("Invalid dataset navigation scope")
    return rows


def navigation_groups(index: CompilationIndex, manifests: list[Row]) -> list[list[str]]:
    """Resolve published roots to leaves within a single bounded index page.

    Only document IDs leave this function. Even a cluster title may describe
    material outside the reader's ACL. Never join by a display name across
    datasets or publications.
    """
    if not any(row.get("doc_ids_kwd") for row in manifests):
        return []
    page = manifests[:1000]
    roots: list[Row] = []
    children: dict[str, list[Row]] = {}
    for raw in _read_navigation_rows(index, page):
        row = normalize_navigation_row(raw)
        parent = row.get("parent_kwd")
        if not isinstance(parent, str) or not parent:
            continue
        if parent == "root" and row.get("type_kwd") == "nav_cluster":
            roots.append(row)
        else:
            children.setdefault(parent, []).append(row)
    groups: list[list[str]] = []
    seen: set[str] = set()
    for root in roots[:500]:
        group: list[str] = []
        pending = [root]
        visited: set[str] = set()
        for _ in range(6):
            level, pending = pending, []
            for node in level:
                name, members = node.get("name"), node.get("doc_ids_kwd")
                if not isinstance(name, str) or not name or name == "root" or name in visited or node.get("doc_id") != index.kb_id or not isinstance(members, list):
                    continue
                visited.add(name)
                allowed = {doc for doc in members if isinstance(doc, str) and doc}
                for child in children.get(name, ()):
                    if child.get("type_kwd") == "nav_cluster":
                        refs = child.get("doc_ids_kwd")
                        if isinstance(refs, list) and refs and all(isinstance(ref, str) and ref in allowed for ref in refs):
                            pending.append(child)
                        continue
                    doc = child.get("doc_id")
                    if child.get("type_kwd") != "nav_doc" or not isinstance(doc, str) or doc == index.kb_id or doc not in allowed or doc in seen:
                        continue
                    group.append(doc)
                    seen.add(doc)
                    if len(seen) == 300:
                        return [*groups, group]
            if not pending:
                break
        if group:
            groups.append(group)
    return groups


def search_dataset_nav(index: CompilationIndex, manifests: list[Row], query: str, embd_mdl: Any = None, top_k: int = 8) -> list[Row]:
    """Rank the active publication, never the worker's private staging tree."""
    if not manifests or top_k < 1 or not query.strip():
        return []
    for row in manifests:
        if row.get("compile_kwd") != _COMPILE_KWD or row.get("kb_id") != index.kb_id or row.get("tenant_id", index.tenant_id) != index.tenant_id:
            raise PermissionError("Invalid dataset navigation scope")

    ranked: list[Row] = []
    if embd_mdl is not None:
        try:
            encoded, _ = embd_mdl.encode_queries(query)
            ranked = index.rank(manifests, [float(value) for value in encoded], top_k)
        except PermissionError:
            raise
        except Exception:
            logging.warning("Dataset navigation vector search unavailable. Using published text.")

    terms = set(re.findall(r"\w+", query.casefold()))
    sample = ranked or manifests[: max(top_k * 20, 100)]
    hits: list[Row] = []
    for manifest, row in zip(sample, _read_navigation_rows(index, sample), strict=True):
        try:
            payload = json.loads(row.get("content_with_weight") or "{}")
        except (ValueError, TypeError, RecursionError):
            payload = {}
        description = str(payload.get("description") or "") if isinstance(payload, dict) else ""
        name = str(row.get("name") or "")
        if ranked:
            score = float(manifest["_score"])
        else:
            text = f"{name} {description}".casefold()
            score = sum(term in text for term in terms) / max(len(terms), 1)
        if score <= 0 or not math.isfinite(score):
            continue
        kind = normalize_navigation_row(row).get("type_kwd") or ("nav_cluster" if row.get("doc_ids_kwd") else "nav_doc")
        doc_id = row.get("doc_id")
        if kind == "nav_cluster" and doc_id == index.kb_id:
            refs = row.get("doc_ids_kwd")
            if isinstance(refs, str):
                refs = [refs]
            if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref.strip() for ref in refs):
                continue
            docs = list(dict.fromkeys(refs))
            doc_id = None
        elif kind == "nav_doc" and isinstance(doc_id, str) and doc_id and doc_id != index.kb_id:
            docs = [doc_id]
        else:
            continue
        if kind == "nav_cluster" and name.startswith("navc_") and description.strip():
            name = " ".join(description.split())[:48]
        hits.append({"type": kind, "doc_id": doc_id, "doc_ids": docs, "name": name, "description": description, "doc_count": len(docs), "score": score})
    return sorted(hits, key=lambda hit: -hit["score"])[:top_k]


async def _find_best_cluster(tenant_id: str, kb_id: str, doc_embedding: list[float], vec_dim: int) -> tuple[str | None, str | None, float]:
    if not vec_dim:
        return None, None, 0.0
    condition = {"compile_kwd": _COMPILE_KWD, "type_kwd": "nav_cluster", "parent_kwd": "root"}
    best: Row | None = None
    visited: set[str] = set()
    score = 0.0
    while True:
        matches = await _store_knn(tenant_id, kb_id, doc_embedding, vec_dim, condition)
        if not matches:
            break
        child = matches[0]
        if any(child.get(key) != value for key, value in condition.items()):
            raise ValueError("Navigation search escaped its parent")
        sim = similarity(doc_embedding, child[_vec_field(vec_dim)])
        if best and sim < _RECURSE_THRESHOLD:
            break
        if child["name"] in visited:
            raise ValueError("Cycle in dataset navigation")
        best, score = child, sim
        if score < _RECURSE_THRESHOLD:
            break
        visited.add(best["name"])
        condition["parent_kwd"] = best["name"]
    return (best["name"], best["parent_kwd"], score) if best else (None, None, 0.0)


async def _llm_merge(chat_mdl: Any, cluster_desc: str, doc_summary: str) -> str:
    if cluster_desc == doc_summary:
        return cluster_desc
    prompt = f"Merge the following descriptions of the same topic in 1-3 sentences. Return only the merged text.\nExisting: {cluster_desc}\nNew: {doc_summary}"
    merged = await chat_mdl.async_chat("", [{"role": "user", "content": prompt}], gen_conf=knowledge_compile_gen_conf(chat_mdl, {"temperature": 0.1}))
    if not merged or not merged.strip() or merged.startswith("**ERROR**"):
        raise ValueError("Navigation summary merge failed")
    return merged.strip()


async def _llm_create_summary(chat_mdl: Any, doc_summaries: list[str]) -> str:
    if len(doc_summaries) == 1:
        return doc_summaries[0]
    prompt = "Summarize the common topic of these excerpts in 1-3 sentences. Return only the summary.\n" + "\n---\n".join(doc_summaries)
    summary = await chat_mdl.async_chat("", [{"role": "user", "content": prompt}], gen_conf=knowledge_compile_gen_conf(chat_mdl, {"temperature": 0.1}))
    if not summary or not summary.strip() or summary.startswith("**ERROR**"):
        raise ValueError("Navigation summary generation failed")
    return summary.strip()


async def upsert_dataset_nav_doc(tenant_id: str, kb_id: str, doc_id: str, summary_or_tree: str | Row, embd_mdl: Any, chat_mdl: Any) -> None:
    """Stage a leaf and its ancestors. Publication checks the snapshot again under the KB lock."""
    store = current_store()
    if tenant_id != store.tenant_id or kb_id != store.kb_id or not doc_id:
        raise ValueError("Invalid navigation scope")
    summary = _extract_root_summary_from_tree(summary_or_tree) if isinstance(summary_or_tree, dict) else summary_or_tree.strip()
    if not summary:
        raise ValueError("Empty document summary")
    # Removal retires every summary containing a deleted source. Promote the
    # surviving subtrees and reattach their orphan leaves before ranking.
    clusters = {r["name"]: r for r in store.rows.values() if r.get("type_kwd") == "nav_cluster"}
    orphans = []
    for row in list(store.rows.values()):
        if row["compile_kwd"] != _COMPILE_KWD or "parent_kwd" not in row:
            continue
        if row["parent_kwd"] != "root" and row["parent_kwd"] not in clusters:
            if row["type_kwd"] == "nav_doc":
                orphans.append(row)
                store.delete({"id": row["id"]}, kb_id, kb_id)
            else:
                store.insert([{**row, "parent_kwd": "root", "depth_int": 0}], kb_id, kb_id)
                promoted = set(row["doc_ids_kwd"])
                for descendant in list(store.rows.values()):
                    if descendant.get("depth_int", 0) > row["depth_int"] and descendant["compile_kwd"] == _COMPILE_KWD and promoted.issuperset(descendant.get("doc_ids_kwd", [descendant["doc_id"]])):
                        store.insert([{**descendant, "depth_int": descendant["depth_int"] - row["depth_int"]}], kb_id, kb_id)
    for orphan in orphans:
        if orphan["doc_id"] == doc_id:
            continue
        await upsert_dataset_nav_doc(tenant_id, kb_id, orphan["doc_id"], _description(orphan), embd_mdl, chat_mdl)
        store.rows[orphan["id"]]["compilation_template_ids"] = orphan.get("compilation_template_ids", [])
    existing = store.get(_nav_doc_id(doc_id), kb_id, [kb_id])
    if existing:
        if _description(existing) == summary:
            return
        await remove_dataset_nav_doc(tenant_id, kb_id, doc_id, embd_mdl, chat_mdl)

    vector = await _embed(embd_mdl, summary)
    dim = len(vector)
    best, parent, sim = await _find_best_cluster(tenant_id, kb_id, vector, dim)
    if best and sim >= _MERGE_THRESHOLD:
        name = best
    else:
        parent = (parent if parent and parent != "root" else best) if best and sim >= _MIN_SIM else "root"
        ancestor = store.rows.get(_nav_cluster_id(kb_id, parent))
        depth = ancestor["depth_int"] + 1 if ancestor else 0
        name = "navc_" + xxhash.xxh64((summary + ":" + doc_id).encode()).hexdigest()[:12]
        store.insert([_make_nav_cluster_row(kb_id, name, summary, parent, depth, [], vector)], kb_id, kb_id)

    cluster = store.rows[_nav_cluster_id(kb_id, name)]
    leaf = _make_nav_doc_row(kb_id, doc_id, summary, name, cluster["depth_int"] + 1, vector)
    store.insert([leaf], kb_id, kb_id)
    visited: set[str] = set()
    while name != "root":
        if name in visited:
            raise ValueError("Cycle in dataset navigation")
        visited.add(name)
        cluster = store.rows[_nav_cluster_id(kb_id, name)]
        old = _description(cluster)
        merged = await _llm_merge(chat_mdl, old, summary)
        embedding = await _embed(embd_mdl, merged) if merged != old else cluster.get(_vec_field(dim), [])
        members = [*cluster["doc_ids_kwd"], doc_id]
        store.insert([_make_nav_cluster_row(kb_id, name, merged, cluster["parent_kwd"], cluster["depth_int"], members, embedding)], kb_id, kb_id)
        await _maybe_split_cluster(tenant_id, kb_id, name, embd_mdl, chat_mdl, dim)
        name = cluster["parent_kwd"]


async def remove_dataset_nav_doc(tenant_id: str, kb_id: str, doc_id: str, embd_mdl: Any, chat_mdl: Any) -> None:
    store = current_store()
    if tenant_id != store.tenant_id or kb_id != store.kb_id:
        raise ValueError("Invalid navigation scope")
    leaf = store.get(_nav_doc_id(doc_id), kb_id, [kb_id])
    if not leaf:
        return
    name = leaf["parent_kwd"]
    ancestors: dict[str, Row] = {}
    while name != "root":
        if name in ancestors:
            raise ValueError("Cycle in dataset navigation")
        ancestors[name] = store.rows[_nav_cluster_id(kb_id, name)]
        name = ancestors[name]["parent_kwd"]
    store.delete({"id": leaf["id"], "compile_kwd": _COMPILE_KWD}, kb_id, kb_id)
    for name, cluster in ancestors.items():
        children = [r for r in store.rows.values() if r.get("parent_kwd") == name and r["compile_kwd"] == _COMPILE_KWD]
        if not children:
            store.delete({"id": cluster["id"]}, kb_id, kb_id)
        else:
            desc = await _llm_create_summary(chat_mdl, [_description(r) for r in children])
            members = [d for d in cluster["doc_ids_kwd"] if d != doc_id]
            store.insert([_make_nav_cluster_row(kb_id, name, desc, cluster["parent_kwd"], cluster["depth_int"], members, await _embed(embd_mdl, desc))], kb_id, kb_id)


async def _maybe_split_cluster(tenant_id: str, kb_id: str, cluster_name: str, embd_mdl: Any, chat_mdl: Any, dim: int) -> None:
    """Bisect the immediate children. Ties must also yield two non-empty groups."""
    store = current_store()
    children = [r for r in store.rows.values() if r.get("parent_kwd") == cluster_name and r["compile_kwd"] == _COMPILE_KWD]
    if len(children) <= _MAX_FANOUT and sum(r["type_kwd"] == "nav_doc" for r in children) <= _MAX_DOCS_PER_CLUSTER:
        return
    vectors = [r.get(_vec_field(dim)) or [0.0] * dim for r in children]
    centroids = [vectors[0], vectors[len(vectors) // 2]]
    for _ in range(10):
        groups: list[list[int]] = [[], []]
        for i, vector in enumerate(vectors):
            groups[int(math.dist(vector, centroids[0]) > math.dist(vector, centroids[1]))].append(i)
        if not all(groups):
            groups = [list(range(0, len(vectors), 2)), list(range(1, len(vectors), 2))]
            break
        centroids = [[sum(axis) / len(group) for axis in zip(*(vectors[i] for i in group), strict=True)] for group in groups]

    depth = store.rows[_nav_cluster_id(kb_id, cluster_name)]["depth_int"] + 1
    for group in groups:
        kids = [children[i] for i in group]
        members = [d for r in kids for d in r.get("doc_ids_kwd", [r["doc_id"]])]
        desc = await _llm_create_summary(chat_mdl, [_description(r) for r in kids])
        name = "navc_split_" + xxhash.xxh64(json.dumps([cluster_name, sorted(members)]).encode()).hexdigest()[:12]
        store.insert([_make_nav_cluster_row(kb_id, name, desc, cluster_name, depth, members, await _embed(embd_mdl, desc))], kb_id, kb_id)
        for child in kids:
            store.insert([{**child, "parent_kwd": name, "depth_int": depth + 1}], kb_id, kb_id)
            if child["type_kwd"] == "nav_cluster":
                descendants = set(child["doc_ids_kwd"])
                for row in list(store.rows.values()):
                    if row.get("depth_int", 0) <= depth or row["compile_kwd"] != _COMPILE_KWD or row["id"] == child["id"]:
                        continue
                    if descendants.issuperset(row.get("doc_ids_kwd", [row["doc_id"]])):
                        store.insert([{**row, "depth_int": row["depth_int"] + 1}], kb_id, kb_id)
