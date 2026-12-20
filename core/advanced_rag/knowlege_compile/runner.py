"""Bound extraction and merge work for both document and pipeline templates."""

import asyncio
from collections.abc import Callable
from typing import Any

from common.exceptions import TaskCanceledException
from core.advanced_rag.knowlege_compile import structure

DOC_STRUCTURE_COMPILE_BATCH_CHUNKS = 4
DOC_STRUCTURE_MERGE_MAX_DOCS = 512
STRUCTURE_CHAIN_CORRECTION_TIMEOUT_S = 120.0

Row = dict[str, Any]


async def run_structure_compile_over_batches(chunks: list[Row], template: Row, chat: Any, embedding: Any, tenant: str, kb: str, doc_id: str, language: str, cancel_check: Callable[[], bool]) -> None:
    key, config = template["id"], template["config"]
    kind = config.get("kind", template["kind"])
    texts = {row["id"]: row["content_with_weight"] for row in chunks}

    def check() -> None:
        if cancel_check():
            raise TaskCanceledException("Structure compilation cancelled")

    async def flush(docs: list[Row]) -> None:
        check()
        if kind in structure.CHAIN_KINDS:
            async with asyncio.timeout(STRUCTURE_CHAIN_CORRECTION_TIMEOUT_S):
                docs = await structure.validate_and_correct_chain(docs, texts, chat, kind)
        check()
        stats = await structure.merge_compiled_structures(docs, chat, embedding, tenant, kb, compilation_template_id=key, cancel_check=cancel_check)
        if not stats.get("graphs") or stats["inserted"] + stats["updated"] + stats["duplicates_dropped"] != len(docs):
            raise ValueError("Incomplete structure compilation")

    pending: list[Row] = []
    produced = False
    for start in range(0, len(chunks), DOC_STRUCTURE_COMPILE_BATCH_CHUNKS):
        check()
        batch = chunks[start : start + DOC_STRUCTURE_COMPILE_BATCH_CHUNKS]
        docs = await structure.compile_structure_from_text(batch, config, chat, embedding, doc_id, language=language, compilation_template_id=key)
        for row in docs:
            produced = True
            pending.append(row)
            if len(pending) == DOC_STRUCTURE_MERGE_MAX_DOCS:
                await flush(pending)
                pending = []
    check()
    if not produced:
        raise ValueError("No compiled structure was produced")
    if pending:
        await flush(pending)
    check()
