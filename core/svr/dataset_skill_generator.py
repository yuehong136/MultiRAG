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

"""Compile a dataset into a tree of source-linked skill documents."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import xxhash

from common.exceptions import TaskCanceledException
from common.misc_utils import thread_pool_exec
from common.token_utils import num_tokens_from_string
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor

SKILL_MAX_TOP_CLUSTERS = 8
# Per-doc summary is built from a budget of this fraction of the chat
# model's context window. Stops adding chunks once cumulative tokens
# hit the cap.
SKILL_DOC_BUDGET_FRACTION = 0.5
# Concurrency caps for the two LLM-bound stages.
SKILL_DOC_SUMMARY_CONCURRENCY = 8
SKILL_LABEL_CONCURRENCY = 10
# Defensive cap on the clustering loop — a degenerate clustering that
# keeps returning N clusters for N inputs would otherwise loop forever.
SKILL_MAX_TREE_ITERATIONS = 12


# Page size for the streaming chunk reader used during per-doc
# summarization.
@dataclass
class SkillNode:
    """One node in the corpus → skill hierarchy.

    Leaves wrap a single doc; branch nodes wrap a cluster of child
    nodes plus the LLM summary of their summaries. ``doc_ids`` is the
    flattened leaf set under this node, so any branch can quickly
    report ``num_documents``. ``doc_texts`` carries first-page
    previews keyed by ``doc_id`` only for leaves whose markdown nav
    file needs the first-line title — branches inherit it as a no-op
    union so the dict is non-empty across the tree.
    """

    level: int
    label: str
    summary: str
    vec: np.ndarray
    doc_ids: list[str]
    doc_texts: dict[str, str] = field(default_factory=dict)
    children: list[SkillNode] = field(default_factory=list)
    folder_name: str = ""


# ----- helpers -------------------------------------------------------


def skill_safe_name(text: str, max_len: int = 50) -> str:
    """Lowercase, hyphen-only, max-len-clamped slug. Mirrors
    Corpus2Skill ``_safe_name`` for cross-system stability of folder
    names."""
    name = (text or "").lower().strip()
    name = re.sub(r"[^a-z0-9\s-]", "", name)
    name = re.sub(r"\s+", "-", name)
    name = name.strip("-")[:max_len]
    return name


async def label_skill_node_one(
    summary: str,
    chat_mdl: Any,
    semaphore: asyncio.Semaphore,
) -> str:
    """Generate a single fs-safe label: 2–5 word lowercase
    hyphenated label, max_tokens=20, sanitized to [a-z0-9-], capped
    at 50 chars, falls back to "cluster" on any failure.
    """
    async with semaphore:
        try:
            cnt = await chat_mdl.async_chat(
                "You generate short filesystem-safe cluster labels. Reply with the label only.",
                [
                    {
                        "role": "user",
                        "content": (
                            "Generate a short (2-5 word) filesystem-safe label for this cluster. "
                            "Use lowercase(MUST be in the same language as 'Summary'), hyphens instead of spaces. No quotes.\n\n"
                            f"Summary: {(summary or '')[:500]}"
                        ),
                    }
                ],
                {"max_tokens": 20, "temperature": 0.0},
            )
            raw = (cnt or "").strip().lower()
            label = re.sub(r"[^a-z0-9-]", "-", raw)
            label = re.sub(r"-+", "-", label).strip("-")[:50]
            return label or "cluster"
        except TaskCanceledException:
            raise
        except Exception:
            logging.exception("skill: label generation failed; using fallback")
            return "cluster"


async def doc_summary_for_skill(document: dict[str, Any], raptor: Raptor, chat_mdl: Any) -> SkillNode | None:
    budget = max(512, int((chat_mdl.max_length or 4096) * SKILL_DOC_BUDGET_FRACTION))
    accumulated = []
    for chunk in document["chunks"]:
        text = chunk.get("content_with_weight")
        if not text or not isinstance(text, str):
            continue
        budget -= num_tokens_from_string(text)
        if accumulated and budget < 0:
            break
        accumulated.append(text)
    if not accumulated:
        return None
    result = await raptor._summarize_texts(accumulated)
    if result is None:
        raise RuntimeError("Skill document summary failed")
    summary, vec = result
    doc_id = document["id"]
    return SkillNode(0, "", summary, np.asarray(vec), [doc_id], {doc_id: accumulated[0][:600]})


def build_skill_md(node: SkillNode) -> str:
    """SKILL.md (depth 0) / INDEX.md (deeper) text. Mirrors
    Corpus2Skill's ``_format_skill_md`` (skill_builder.py:193): YAML
    frontmatter (name / description / level / num_documents), then
    ``## Overview`` with the full summary, then ``## Contents`` —
    sub-groups for branches, ``- `doc_id`: <first 120 chars>`` for
    leaves.
    """
    depth = node.level
    name = node.folder_name or node.label or f"cluster-{depth}"
    desc = (node.summary or "")[:300].replace("\n", " ").strip()
    lines: list[str] = [
        "---",
        f"name: {name}",
        "description: >",
        f"  {desc}",
        f"level: {depth}",
        f"num_documents: {len(node.doc_ids)}",
        "---",
        "",
        "## Overview",
        "",
        (node.summary or "").strip() or "(no summary)",
        "",
        "## Contents",
        "",
    ]
    if node.children:
        lines.append("### Sub-groups (directories)")
        lines.append("")
        for child in node.children:
            child_name = child.folder_name or child.label or "cluster"
            summary_snip = (child.summary or "")[:200].replace("\n", " ").strip()
            lines.append(f"- **{child_name}/** ({len(child.doc_ids)} docs): {summary_snip}")
        lines.append("")
    else:
        lines.append(f"### Documents ({len(node.doc_ids)} items)")
        lines.append("")
        for doc_id in node.doc_ids:
            preview = node.doc_texts.get(doc_id, "")
            first_line = (preview.split("\n", 1)[0] if preview else "").strip()[:120]
            lines.append(f"- `{doc_id}`: {first_line}")
        lines.append("")
    return "\n".join(lines)


def skill_node_es_row(kb_id: str, node: SkillNode) -> dict:
    """Build the ES row for one tree node. Stable id from
    (kb_id, folder_name) so re-runs upsert cleanly."""
    kb_id_str = str(kb_id)
    row_id = xxhash.xxh64(
        f"skill:{kb_id_str}:{node.folder_name}".encode("utf-8", "surrogatepass"),
    ).hexdigest()
    return {
        "id": row_id,
        "kb_id": kb_id_str,
        "doc_id": kb_id_str,  # KB-scoped sentinel
        "compile_kwd": "skill",
        "skill_kwd": node.folder_name,
        "depth_int": int(node.level),
        "children_kwd": [c.folder_name for c in node.children],
        "source_doc_ids": list(node.doc_ids),
        "md_with_weight": build_skill_md(node),
        "available_int": 1,
    }


def skill_tree_md_snippet(node: SkillNode) -> str:
    """Return only the frontmatter/preamble before the Overview body.

    The one-shot tree browser needs enough metadata to render the skill
    directory without loading every full node body up front.
    """
    md = build_skill_md(node)
    return md.split("\n## Overview", 1)[0].strip()


def skill_tree_node(node: SkillNode) -> dict:
    return {
        "skill_kwd": node.folder_name,
        "md_with_weight": skill_tree_md_snippet(node),
        "children_kwd": [skill_tree_node(child) for child in node.children],
    }


def skill_all_es_row(kb_id: str, roots: list[SkillNode]) -> dict:
    """Build the aggregate tree row loaded by the Skills sidebar."""
    kb_id_str = str(kb_id)
    row_id = xxhash.xxh64(
        f"skill_all:{kb_id_str}".encode("utf-8", "surrogatepass"),
    ).hexdigest()
    return {
        "id": row_id,
        "kb_id": kb_id_str,
        "doc_id": kb_id_str,
        "compile_kwd": "skill_all",
        "skill_with_weight": json.dumps(
            [skill_tree_node(root) for root in roots],
            ensure_ascii=False,
            indent=2,
        ),
        "available_int": 1,
    }


# ----- main entry ----------------------------------------------------


async def generate_skills(kb_id: str, documents: list[dict[str, Any]], chat_model: Any, embedding_model: Any, cancel: Callable[[], bool]) -> list[dict[str, Any]]:
    """Produce a complete replacement. Only the worker can publish it atomically."""

    def check_cancel() -> None:
        if cancel():
            raise TaskCanceledException("Skill compilation cancelled")

    check_cancel()
    raptor = Raptor(128, chat_model, embedding_model, "Please write a concise summary of the following texts:\n{cluster_content}", max_token=256)
    sem = asyncio.Semaphore(SKILL_DOC_SUMMARY_CONCURRENCY)

    async def summarize(doc: dict[str, Any]) -> SkillNode | None:
        async with sem:
            check_cancel()
            return await doc_summary_for_skill(doc, raptor, chat_model)

    async def summarize_cluster(children: list[SkillNode]) -> SkillNode:
        async with sem:
            check_cancel()
            result = await raptor._summarize_texts([c.summary for c in children])
            if result is None:
                raise RuntimeError("Skill cluster summary failed")
            summary, vec = result
            ids = list(dict.fromkeys(doc for c in children for doc in c.doc_ids))
            return SkillNode(children[0].level + 1, "", summary, np.asarray(vec), ids, children=children)

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(summarize(d)) for d in documents]
    roots = [leaf for task in tasks if (leaf := task.result()) is not None]
    if not roots:
        raise ValueError("No source text available for skills")
    for _ in range(SKILL_MAX_TREE_ITERATIONS):
        check_cancel()
        if len(roots) <= SKILL_MAX_TOP_CLUSTERS:
            break
        count, labels = await thread_pool_exec(raptor.clustering, np.asarray([node.vec for node in roots]), 0)
        if count <= 0 or count >= len(roots):
            break
        buckets: dict[int, list[SkillNode]] = {}
        for node, label in zip(roots, labels, strict=True):
            buckets.setdefault(label, []).append(node)
        async with asyncio.TaskGroup() as group:
            parents = [group.create_task(summarize_cluster(children)) for children in buckets.values()]
        roots = [parent.result() for parent in parents]
    check_cancel()
    nodes = []

    def collect(node: SkillNode) -> None:
        nodes.append(node)
        for child in node.children:
            collect(child)

    for root in roots:
        collect(root)
    label_sem = asyncio.Semaphore(SKILL_LABEL_CONCURRENCY)
    labels_out = await asyncio.gather(*(label_skill_node_one(n.summary, chat_model, label_sem) for n in nodes))
    check_cancel()
    for node, label in zip(nodes, labels_out, strict=True):
        node.label = label

    def assign(node: SkillNode, path: str) -> None:
        node.folder_name = f"{path}-{skill_safe_name(node.label) or 'cluster'}"
        for i, child in enumerate(node.children):
            assign(child, f"{path}-group-{i:02d}")

    for index, root in enumerate(roots):
        assign(root, f"skill-{index:02d}")
    return [*(skill_node_es_row(kb_id, node) for node in nodes), skill_all_es_row(kb_id, roots)]
